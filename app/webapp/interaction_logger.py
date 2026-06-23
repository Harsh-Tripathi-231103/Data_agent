import os
import json
import re
import struct
import time
import uuid
from datetime import datetime, timezone

import pyodbc
from azure.identity import (
    DeviceCodeCredential,
    InteractiveBrowserCredential,
    ManagedIdentityCredential,
    TokenCachePersistenceOptions,
)


DEFAULT_LOG_TABLE = "cxt.ai_interaction_log"
_TOKEN_ATTR = None
_TOKEN_EXPIRES_ON = 0
_BROWSER_CREDENTIAL = None
_DEVICE_CODE_CREDENTIAL = None
_MANAGED_IDENTITY_CREDENTIAL = None
_LOG_TABLE_COLUMNS = {}

def log_interaction(
    *,
    user_question: str,
    thread_id: str | None = None,
    agent_response: str | None = None,
    status: str | None = None,
    error_message: str | None = None,
    display_name: str | None = None,
    user_email: str | None = None,
    generated_sql: str | None = None,
    query_result_summary: str | None = None,
    result_row_count: int | None = None,
    image_base64: str | None = None,
    chart_json=None,
    download_info_json=None,
    response_time_seconds: float | None = None,
    response_time_ms: int | None = None,
) -> int | None:
    """Best-effort Fabric Warehouse audit log. Never raises into the chat flow."""
    if os.environ.get("ENABLE_INTERACTION_LOGGING", "true").lower() in {"0", "false", "no"}:
        return None

    try:
        conn = _get_connection()
        try:
            table = _log_table()
            cursor = conn.cursor()
            interaction_id = _insert_interaction_row(
                cursor,
                table=table,
                user_question=user_question,
                thread_id=thread_id,
                agent_response=agent_response,
                status=status,
                error_message=error_message,
                display_name=display_name,
                user_email=user_email,
                generated_sql=generated_sql,
                query_result_summary=query_result_summary,
                result_row_count=result_row_count,
                image_base64=image_base64,
                chart_json=chart_json,
                download_info_json=download_info_json,
                response_time_seconds=response_time_seconds,
                response_time_ms=response_time_ms,
            )
            conn.commit()
            return interaction_id
        finally:
            conn.close()
    except Exception as exc:
        print(f"Interaction logging failed: {exc}")
        return None


def update_interaction_feedback(
    *,
    interaction_id: int,
    was_helpful: int | None = None,
    feedback_note: str | None = None,
) -> bool:
    """Best-effort update for thumbs up/down and text feedback."""
    if os.environ.get("ENABLE_INTERACTION_LOGGING", "true").lower() in {"0", "false", "no"}:
        return False

    updates = []
    values = []
    if was_helpful is not None:
        updates.append("[was_helpful] = ?")
        values.append(1 if int(was_helpful) == 1 else 0)
    if feedback_note is not None:
        updates.append("[feedback_note] = ?")
        values.append(feedback_note[:4000])
    if not updates:
        return False

    values.append(interaction_id)
    try:
        conn = _get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute(
                f"UPDATE {_log_table()} SET {', '.join(updates)} WHERE [id] = ?",
                *values,
            )
            conn.commit()
            return _feedback_values_match(cursor, interaction_id, was_helpful, feedback_note)
        finally:
            conn.close()
    except Exception as exc:
        print(f"Interaction feedback update failed: {exc}")
        return False


def list_chat_threads(user_email: str, limit: int = 40) -> list[dict]:
    if not user_email:
        return []

    try:
        conn = _get_connection()
        try:
            cursor = conn.cursor()
            table = _log_table()
            cursor.execute(
                f"""
                SELECT TOP {max(int(limit) * 8, 80)}
                    [thread_id],
                    [turn_number],
                    [user_request],
                    [created_at]
                    {_thread_title_select_list(cursor, table)}
                FROM {table}
                WHERE [user_email] = ?
                  AND [thread_id] IS NOT NULL
                  AND [thread_id] <> 'unknown'
                ORDER BY [created_at] DESC
                """,
                user_email[:320],
            )
            grouped = {}
            for row in cursor.fetchall():
                item = grouped.setdefault(
                    row.thread_id,
                    {
                        "thread_id": row.thread_id,
                        "first_turn": row.turn_number,
                        "first_user_request": row.user_request,
                        "latest_user_request": row.user_request,
                        "custom_title": getattr(row, "thread_title", None),
                        "created_at": row.created_at,
                        "updated_at": row.created_at,
                        "turn_count": 0,
                    },
                )
                item["turn_count"] += 1
                row_title = getattr(row, "thread_title", None)
                if row_title:
                    item["custom_title"] = row_title
                if row.created_at and (not item["updated_at"] or row.created_at > item["updated_at"]):
                    item["updated_at"] = row.created_at
                    item["latest_user_request"] = row.user_request
                if row.turn_number is not None and (
                    item["first_turn"] is None or row.turn_number < item["first_turn"]
                ):
                    item["first_turn"] = row.turn_number
                    item["first_user_request"] = row.user_request
                    item["created_at"] = row.created_at

            threads = sorted(
                grouped.values(),
                key=lambda item: item["updated_at"] or "",
                reverse=True,
            )[: int(limit)]
            return [
                {
                    "thread_id": item["thread_id"],
                    "title": item["custom_title"]
                    or _thread_title(item["first_user_request"] or item["latest_user_request"]),
                    "is_custom_title": bool(item["custom_title"]),
                    "latest_user_request": item["latest_user_request"],
                    "turn_count": item["turn_count"],
                    "created_at": _iso_or_none(item["created_at"]),
                    "updated_at": _iso_or_none(item["updated_at"]),
                }
                for item in threads
            ]
        finally:
            conn.close()
    except Exception as exc:
        print(f"Chat thread list failed: {exc}")
        return []


def update_chat_thread_title(user_email: str, thread_id: str, title: str) -> bool:
    if not user_email or not thread_id:
        return False

    cleaned = _thread_title(title)
    try:
        conn = _get_connection()
        try:
            cursor = conn.cursor()
            table = _log_table()
            if "thread_title" not in _table_columns(cursor, table):
                print("Chat thread rename skipped: thread_title column is missing")
                return False
            cursor.execute(
                f"""
                UPDATE {table}
                SET [thread_title] = ?
                WHERE [user_email] = ?
                  AND [thread_id] = ?
                """,
                cleaned,
                user_email[:320],
                thread_id,
            )
            conn.commit()
            return cursor.rowcount != 0
        finally:
            conn.close()
    except Exception as exc:
        print(f"Chat thread rename failed: {exc}")
        return False


def load_chat_thread(user_email: str, thread_id: str) -> list[dict]:
    if not user_email or not thread_id:
        return []

    try:
        conn = _get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute(
                f"""
                SELECT
                    [id],
                    [thread_id],
                    [message_id],
                    [turn_number],
                    [user_request],
                    [agent_response],
                    [generated_sql],
                    [query_result_summary],
                    [result_row_count],
                    [was_helpful],
                    [feedback_note],
                    [response_time_seconds],
                    [request_timestamp],
                    [response_timestamp],
                    [created_at],
                    [status],
                    [error_message]
                    {_artifact_select_list(cursor, _log_table())}
                FROM {_log_table()}
                WHERE [user_email] = ?
                  AND [thread_id] = ?
                ORDER BY [turn_number], [created_at], [id]
                """,
                user_email[:320],
                thread_id,
            )
            rows = []
            for row in cursor.fetchall():
                rows.append(
                    {
                        "id": int(row.id),
                        "thread_id": row.thread_id,
                        "message_id": row.message_id,
                        "turn_number": int(row.turn_number or 0),
                        "user_request": row.user_request,
                        "agent_response": row.agent_response,
                        "generated_sql": row.generated_sql,
                        "query_result_summary": row.query_result_summary,
                        "result_row_count": row.result_row_count,
                        "was_helpful": row.was_helpful,
                        "feedback_note": row.feedback_note,
                        "response_time_seconds": float(row.response_time_seconds) if row.response_time_seconds is not None else None,
                        "request_timestamp": _iso_or_none(row.request_timestamp),
                        "response_timestamp": _iso_or_none(row.response_timestamp),
                        "created_at": _iso_or_none(row.created_at),
                        "status": row.status,
                        "error_message": row.error_message,
                        "image_base64": getattr(row, "image_base64", None),
                        "chart": _json_or_none(getattr(row, "chart_json", None)),
                        "download_info": _json_or_none(getattr(row, "download_info_json", None)),
                    }
                )
            return rows
        finally:
            conn.close()
    except Exception as exc:
        print(f"Chat thread load failed: {exc}")
        return []


def _get_connection(timeout: int = 60) -> pyodbc.Connection:
    server = os.environ.get("AI_INTERACTION_LOG_SERVER") or os.environ["FABRIC_SERVER"]
    database = os.environ.get("AI_INTERACTION_LOG_DATABASE") or os.environ["FABRIC_DATABASE"]
    auth = os.environ.get("FABRIC_AUTH", "ActiveDirectoryInteractive")
    user = os.environ.get("FABRIC_USER", "").strip()
    driver = os.environ.get("FABRIC_ODBC_DRIVER") or _default_driver()

    conn_str = (
        f"Driver={{{driver}}};"
        f"Server={server};"
        f"Database={database};"
        "Encrypt=yes;"
        "TrustServerCertificate=no;"
    )
    auth_key = auth.lower()
    if auth_key in {"azureidentitydevicecode", "azureidentitybrowser", "azureidentitymsi"}:
        return pyodbc.connect(
            conn_str,
            attrs_before={1256: _get_sql_access_token(auth_key)},
            timeout=timeout,
        )

    conn_str = f"{conn_str}Authentication={auth};"
    if user:
        conn_str = f"{conn_str}UID={user};"
    return pyodbc.connect(conn_str, timeout=timeout)


def _get_sql_access_token(auth_key: str) -> bytes:
    global _TOKEN_ATTR, _TOKEN_EXPIRES_ON
    if _TOKEN_ATTR and time.time() < _TOKEN_EXPIRES_ON - 300:
        return _TOKEN_ATTR

    credential = _get_credential(auth_key)
    token = credential.get_token("https://database.windows.net/.default")
    token_bytes = token.token.encode("utf-16-le")
    _TOKEN_ATTR = struct.pack(f"<I{len(token_bytes)}s", len(token_bytes), token_bytes)
    _TOKEN_EXPIRES_ON = token.expires_on
    return _TOKEN_ATTR


def _get_credential(auth_key: str):
    global _BROWSER_CREDENTIAL, _DEVICE_CODE_CREDENTIAL, _MANAGED_IDENTITY_CREDENTIAL
    if auth_key == "azureidentitybrowser":
        if _BROWSER_CREDENTIAL is None:
            username = os.environ.get("FABRIC_USER", "").strip() or None
            _BROWSER_CREDENTIAL = InteractiveBrowserCredential(
                login_hint=username,
                cache_persistence_options=_cache_options(),
        )
        return _BROWSER_CREDENTIAL

    if auth_key == "azureidentitymsi":
        if _MANAGED_IDENTITY_CREDENTIAL is None:
            _MANAGED_IDENTITY_CREDENTIAL = ManagedIdentityCredential()
        return _MANAGED_IDENTITY_CREDENTIAL

    if _DEVICE_CODE_CREDENTIAL is None:
        _DEVICE_CODE_CREDENTIAL = DeviceCodeCredential(
            cache_persistence_options=_cache_options()
        )
    return _DEVICE_CODE_CREDENTIAL


def _cache_options() -> TokenCachePersistenceOptions:
    return TokenCachePersistenceOptions(name="fabric-data-agent")


def _default_driver() -> str:
    drivers = set(pyodbc.drivers())
    if "ODBC Driver 18 for SQL Server" in drivers:
        return "ODBC Driver 18 for SQL Server"
    if "ODBC Driver 17 for SQL Server" in drivers:
        return "ODBC Driver 17 for SQL Server"
    return "ODBC Driver 18 for SQL Server"


def _log_table() -> str:
    return os.environ.get("AI_INTERACTION_LOG_TABLE", DEFAULT_LOG_TABLE)


def _new_message_id() -> str:
    return str(uuid.uuid4())


def _datetime_now_utc() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _iso_or_none(value) -> str | None:
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        text = value.isoformat()
        if getattr(value, "tzinfo", None) is None:
            return text + "Z"
        return text
    return str(value)


def _json_text(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return json.dumps(value)


def _json_or_none(value):
    if not value:
        return None
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except Exception:
        return None


def _split_table_name(table: str) -> tuple[str, str]:
    parts = [part.strip("[] ") for part in table.split(".")]
    if len(parts) >= 2:
        return parts[-2], parts[-1]
    return "dbo", parts[-1]


def _table_columns(cursor, table: str) -> set[str]:
    cached = _LOG_TABLE_COLUMNS.get(table)
    if cached is not None:
        return cached

    schema, name = _split_table_name(table)
    cursor.execute(
        """
        SELECT COLUMN_NAME
        FROM INFORMATION_SCHEMA.COLUMNS
        WHERE TABLE_SCHEMA = ?
          AND TABLE_NAME = ?
        """,
        schema,
        name,
    )
    columns = {str(row[0]).lower() for row in cursor.fetchall()}
    _LOG_TABLE_COLUMNS[table] = columns
    return columns


def _artifact_select_list(cursor, table: str) -> str:
    columns = _table_columns(cursor, table)
    select_parts = []
    if "image_base64" in columns:
        select_parts.append(", [image_base64]")
    if "chart_json" in columns:
        select_parts.append(", [chart_json]")
    if "download_info_json" in columns:
        select_parts.append(", [download_info_json]")
    return "".join(select_parts)


def _thread_title_select_list(cursor, table: str) -> str:
    return ", [thread_title]" if "thread_title" in _table_columns(cursor, table) else ""


def _thread_title(text: str | None) -> str:
    cleaned = _smart_thread_title(text)
    if len(cleaned) <= 56:
        return cleaned
    return cleaned[:53].rstrip(" -_:;,.") + "..."


def _smart_thread_title(text: str | None) -> str:
    raw = " ".join(str(text or "New chat").split()).strip(" -_:;,.")
    if not raw:
        return "New chat"

    title = raw
    title = re.sub(r"(?i)\b(show|give|get|tell)\s+me\s+", "", title)
    title = re.sub(r"(?i)\b(can you|could you|please)\s+", "", title)
    title = re.sub(r"(?i)\b(for the same|again)\b", "", title)
    title = re.sub(r"(?i)\bbased\s+on\b", "by", title)
    title = re.sub(r"(?i)\bthey\s+(are\s+)?(make|making)\b", "", title)
    title = re.sub(r"(?i)\bin\s+(a\s+)?(bar|line|pie)\s+(graph|chart)\b", "", title)
    title = re.sub(r"(?i)\bshow\s+(a\s+)?(bar|line|pie)\s+(graph|chart)\s+of\b", "", title)
    title = re.sub(r"(?i)\bwhat\s+(is|are)\s+", "", title)
    title = re.sub(r"(?i)\btop\s+(\d+)\s+", r"Top \1 ", title)
    title = re.sub(r"\s+", " ", title).strip(" -_:;,.")

    if not title:
        title = raw
    words = title.split()
    if len(words) > 9:
        title = " ".join(words[:9])

    small_words = {"a", "an", "and", "as", "at", "by", "for", "in", "of", "on", "or", "the", "to", "vs"}
    titled_words = []
    for index, word in enumerate(title.split()):
        clean = word.strip()
        if clean.isupper() or any(char.isdigit() for char in clean):
            titled_words.append(clean)
        elif index > 0 and clean.lower() in small_words:
            titled_words.append(clean.lower())
        else:
            titled_words.append(clean[:1].upper() + clean[1:].lower())

    return " ".join(titled_words).strip(" -_:;,.") or "New chat"


def _response_seconds(
    response_time_seconds: float | None,
    response_time_ms: int | None,
) -> float | None:
    if response_time_seconds is not None:
        return round(float(response_time_seconds), 3)
    if response_time_ms is not None:
        return round(float(response_time_ms) / 1000, 3)
    return None


def _next_turn_number(cursor, table: str, thread_id: str) -> int:
    cursor.execute(
        f"SELECT COALESCE(MAX([turn_number]), 0) + 1 FROM {table} WHERE [thread_id] = ?",
        thread_id,
    )
    row = cursor.fetchone()
    return int(row[0] if row and row[0] is not None else 1)


def _insert_interaction_row(
    cursor,
    *,
    table: str,
    user_question: str,
    thread_id: str | None = None,
    agent_response: str | None = None,
    status: str | None = None,
    error_message: str | None = None,
    display_name: str | None = None,
    user_email: str | None = None,
    generated_sql: str | None = None,
    query_result_summary: str | None = None,
    result_row_count: int | None = None,
    image_base64: str | None = None,
    chart_json=None,
    download_info_json=None,
    response_time_seconds: float | None = None,
    response_time_ms: int | None = None,
) -> int | None:
    thread_value = thread_id or "unknown"
    turn_number = _next_turn_number(cursor, table, thread_value)
    response_seconds = _response_seconds(response_time_seconds, response_time_ms)
    columns = [
        "[user_email]",
        "[user_display_name]",
        "[agent_id]",
        "[thread_id]",
        "[message_id]",
        "[turn_number]",
        "[user_request]",
        "[agent_response]",
        "[generated_sql]",
        "[query_result_summary]",
        "[result_row_count]",
        "[was_helpful]",
        "[feedback_note]",
        "[response_time_seconds]",
        "[request_timestamp]",
        "[response_timestamp]",
        "[status]",
        "[error_message]",
    ]
    values = [
        (user_email or "unknown")[:320],
        (display_name or "")[:255] or None,
        os.environ.get("AGENT_ID"),
        thread_value,
        _new_message_id(),
        turn_number,
        user_question,
        agent_response,
        generated_sql or "N/A - no SQL generated for this request.",
        query_result_summary,
        result_row_count,
        None,
        None,
        response_seconds,
        _datetime_now_utc(),
        _datetime_now_utc(),
        status or "success",
        error_message,
    ]
    table_columns = _table_columns(cursor, table)
    optional_values = {
        "image_base64": image_base64,
        "chart_json": _json_text(chart_json),
        "download_info_json": _json_text(download_info_json),
    }
    for column, value in optional_values.items():
        if column in table_columns:
            columns.append(f"[{column}]")
            values.append(value)

    placeholders = ", ".join("?" for _ in columns)
    cursor.execute(
        f"""
        INSERT INTO {table}
        (
            {", ".join(columns)}
        )
        OUTPUT INSERTED.[id]
        VALUES ({placeholders})
        """,
        *values,
    )
    row = cursor.fetchone()
    return int(row[0]) if row and row[0] is not None else None


def _feedback_values_match(cursor, interaction_id: int, was_helpful, feedback_note) -> bool:
    cursor.execute(
        f"SELECT [was_helpful], [feedback_note] FROM {_log_table()} WHERE [id] = ?",
        interaction_id,
    )
    row = cursor.fetchone()
    if not row:
        print(f"Interaction feedback verification found no row for id={interaction_id}")
        return False

    if was_helpful is not None:
        actual_helpful = row[0]
        expected_helpful = 1 if int(was_helpful) == 1 else 0
        if actual_helpful is None or int(actual_helpful) != expected_helpful:
            print(
                "Interaction feedback verification failed for "
                f"id={interaction_id}: was_helpful={actual_helpful}, expected={expected_helpful}"
            )
            return False

    if feedback_note is not None:
        actual_note = row[1] or ""
        expected_note = feedback_note[:4000]
        if actual_note != expected_note:
            print(
                "Interaction feedback verification failed for "
                f"id={interaction_id}: feedback_note did not match expected value"
            )
            return False

    return True
