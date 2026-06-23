import calendar
import os
import struct
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

import pyodbc
from azure.identity import (
    DeviceCodeCredential,
    InteractiveBrowserCredential,
    ManagedIdentityCredential,
    TokenCachePersistenceOptions,
)


DEFAULT_SECURITY_DATABASE = "Bonide_Silver_Common_WH"
DEFAULT_SECURITY_SCHEMA = "security"
DEFAULT_APPLICATION_CODE = "DATA_MINION"

_TOKEN_ATTR = None
_TOKEN_EXPIRES_ON = 0
_BROWSER_CREDENTIAL = None
_DEVICE_CODE_CREDENTIAL = None
_MANAGED_IDENTITY_CREDENTIAL = None


class QuotaError(Exception):
    pass


class QuotaAccessDenied(QuotaError):
    pass


class QuotaExceeded(QuotaError):
    pass


class QuotaAdminDenied(QuotaError):
    pass


@dataclass
class QuotaReservation:
    user_key: int
    user_agent_quota_id: int
    usage_period_id: int
    application_id: int
    period_start_date: date
    period_end_date: date
    used_requests: int
    remaining_requests: int
    quota_period_type: str
    request_quota: int


def get_quota_admin_status(user_email: str | None) -> dict:
    conn = _get_connection()
    try:
        cursor = conn.cursor()
        user = _get_current_user(cursor, (user_email or "").strip().lower())
        application = _get_application(cursor)
        is_admin = _is_application_admin(cursor, user["UserKey"], application["ApplicationID"])
        return {
            "is_admin": is_admin,
            "user": user,
            "application": application,
        }
    finally:
        conn.close()


def search_quota_users(admin_email: str | None, search_text: str = "", limit: int = 25) -> list[dict]:
    conn = _get_connection()
    try:
        cursor = conn.cursor()
        application = _require_quota_admin(cursor, admin_email)
        like_value = f"%{(search_text or '').strip().lower()}%"
        cursor.execute(
            f"""
            SELECT TOP {max(1, min(int(limit), 100))}
                du.[du_sk] AS [UserKey],
                du.[du_id] AS [UserID],
                du.[du_email] AS [Email],
                du.[du_display_name] AS [DisplayName],
                du.[du_job_title] AS [JobTitle],
                du.[du_account_enabled] AS [IsActive],
                du.[du_is_current] AS [IsCurrent],
                q.[UserAgentQuotaID],
                q.[QuotaPeriodType],
                q.[RequestQuota],
                q.[EffectiveStartDate],
                q.[EffectiveEndDate],
                q.[IsActive] AS [QuotaIsActive]
            FROM {_security_schema()}.dim_user du
            OUTER APPLY (
                SELECT TOP 1
                    [UserAgentQuotaID],
                    [QuotaPeriodType],
                    [RequestQuota],
                    [EffectiveStartDate],
                    [EffectiveEndDate],
                    [IsActive]
                FROM {_quota_table()}
                WHERE [UserKey] = du.[du_sk]
                  AND [ApplicationID] = ?
                  AND [IsActive] = 1
                ORDER BY [EffectiveStartDate] DESC, [UserAgentQuotaID] DESC
            ) q
            WHERE du.[du_account_enabled] = 1
              AND du.[du_is_current] = 1
              AND du.[du_is_deleted] = 0
              AND (
                    LOWER(du.[du_email]) LIKE ?
                 OR LOWER(du.[du_display_name]) LIKE ?
                 OR LOWER(du.[du_user_principal_name]) LIKE ?
              )
            ORDER BY du.[du_display_name], du.[du_email]
            """,
            application["ApplicationID"],
            like_value,
            like_value,
            like_value,
        )
        return [
            {
                "user_key": int(row.UserKey),
                "user_id": row.UserID,
                "email": row.Email,
                "display_name": row.DisplayName,
                "job_title": row.JobTitle,
                "is_active": bool(row.IsActive),
                "is_current": bool(row.IsCurrent),
                "user_agent_quota_id": int(row.UserAgentQuotaID) if row.UserAgentQuotaID is not None else None,
                "quota_period_type": row.QuotaPeriodType,
                "request_quota": int(row.RequestQuota) if row.RequestQuota is not None else None,
                "effective_start_date": _date_or_none(row.EffectiveStartDate),
                "effective_end_date": _date_or_none(row.EffectiveEndDate),
                "quota_is_active": bool(row.QuotaIsActive) if row.QuotaIsActive is not None else False,
            }
            for row in cursor.fetchall()
        ]
    finally:
        conn.close()


def get_user_quota_detail(admin_email: str | None, user_key: int) -> dict:
    conn = _get_connection()
    try:
        cursor = conn.cursor()
        application = _require_quota_admin(cursor, admin_email)
        user = _get_user_by_key(cursor, user_key)
        quotas = _list_user_quotas(cursor, user_key, application["ApplicationID"])
        usage = _list_user_usage(cursor, user_key, application["ApplicationID"])
        return {
            "user": user,
            "application": application,
            "quotas": quotas,
            "usage_periods": usage,
        }
    finally:
        conn.close()


def create_user_quota(admin_email: str | None, payload: dict) -> dict:
    conn = _get_connection()
    try:
        cursor = conn.cursor()
        admin = _get_current_user(cursor, (admin_email or "").strip().lower())
        application = _require_quota_admin(cursor, admin_email)
        user_key = int(payload.get("user_key"))
        _get_user_by_key(cursor, user_key)
        period_type = _validated_period_type(payload.get("quota_period_type"))
        request_quota = _validated_request_quota(payload.get("request_quota"))
        start_date = _parse_date(payload.get("effective_start_date"), "effective_start_date")
        end_date = _parse_date(payload.get("effective_end_date"), "effective_end_date", allow_none=True)
        if end_date and end_date < start_date:
            raise ValueError("Effective end date must be on or after start date.")

        now = _datetime_now_utc()
        cursor.execute(
            f"""
            INSERT INTO {_quota_table()}
            (
                [UserKey],
                [ApplicationID],
                [QuotaPeriodType],
                [RequestQuota],
                [EffectiveStartDate],
                [EffectiveEndDate],
                [IsActive],
                [CreatedTimestamp],
                [UpdatedTimestamp],
                [CreatedBy],
                [UpdatedBy]
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            user_key,
            application["ApplicationID"],
            period_type,
            request_quota,
            start_date,
            end_date,
            1 if _bool_value(payload.get("is_active"), True) else 0,
            now,
            now,
            admin["Email"],
            admin["Email"],
        )
        quota_id = _latest_quota_id(cursor, user_key, application["ApplicationID"], now)
        conn.commit()
        return get_user_quota_detail(admin_email, user_key) | {"created_quota_id": quota_id}
    finally:
        conn.close()


def update_user_quota(admin_email: str | None, quota_id: int, payload: dict) -> dict:
    conn = _get_connection()
    try:
        cursor = conn.cursor()
        admin = _get_current_user(cursor, (admin_email or "").strip().lower())
        application = _require_quota_admin(cursor, admin_email)
        quota = _get_quota_by_id(cursor, quota_id, application["ApplicationID"])
        period_type = _validated_period_type(payload.get("quota_period_type", quota["QuotaPeriodType"]))
        request_quota = _validated_request_quota(payload.get("request_quota", quota["RequestQuota"]))
        start_date = _parse_date(payload.get("effective_start_date", quota["EffectiveStartDate"]), "effective_start_date")
        end_date = _parse_date(payload.get("effective_end_date", quota["EffectiveEndDate"]), "effective_end_date", allow_none=True)
        if end_date and end_date < start_date:
            raise ValueError("Effective end date must be on or after start date.")
        is_active = 1 if _bool_value(payload.get("is_active", quota["IsActive"]), bool(quota["IsActive"])) else 0
        cursor.execute(
            f"""
            UPDATE {_quota_table()}
            SET
                [QuotaPeriodType] = ?,
                [RequestQuota] = ?,
                [EffectiveStartDate] = ?,
                [EffectiveEndDate] = ?,
                [IsActive] = ?,
                [UpdatedTimestamp] = ?,
                [UpdatedBy] = ?
            WHERE [UserAgentQuotaID] = ?
            """,
            period_type,
            request_quota,
            start_date,
            end_date,
            is_active,
            _datetime_now_utc(),
            admin["Email"],
            quota_id,
        )
        conn.commit()
        return get_user_quota_detail(admin_email, quota["UserKey"])
    finally:
        conn.close()


def deactivate_user_quota(admin_email: str | None, quota_id: int) -> dict:
    conn = _get_connection()
    try:
        cursor = conn.cursor()
        admin = _get_current_user(cursor, (admin_email or "").strip().lower())
        application = _require_quota_admin(cursor, admin_email)
        quota = _get_quota_by_id(cursor, quota_id, application["ApplicationID"])
        cursor.execute(
            f"""
            UPDATE {_quota_table()}
            SET [IsActive] = 0,
                [UpdatedTimestamp] = ?,
                [UpdatedBy] = ?
            WHERE [UserAgentQuotaID] = ?
            """,
            _datetime_now_utc(),
            admin["Email"],
            quota_id,
        )
        conn.commit()
        return get_user_quota_detail(admin_email, quota["UserKey"])
    finally:
        conn.close()


def recalculate_current_usage_period(admin_email: str | None, quota_id: int) -> dict:
    conn = _get_connection()
    try:
        cursor = conn.cursor()
        application = _require_quota_admin(cursor, admin_email)
        quota = _get_quota_by_id(cursor, quota_id, application["ApplicationID"])
        period_start, period_end = _usage_period_window(
            quota_period_type=quota["QuotaPeriodType"],
            quota_start=quota["EffectiveStartDate"],
            quota_end=quota["EffectiveEndDate"],
            today=_today_utc(),
        )
        usage = _get_or_create_usage_period(
            cursor,
            user_agent_quota_id=quota["UserAgentQuotaID"],
            request_quota=quota["RequestQuota"],
            period_start=period_start,
            period_end=period_end,
        )
        remaining = max(int(quota["RequestQuota"]) - int(usage["UsedRequests"]), 0)
        cursor.execute(
            f"""
            UPDATE {_usage_period_table()}
            SET [RemainingRequests] = ?,
                [UpdatedTimestamp] = ?
            WHERE [UserAgentQuotaUsagePeriodID] = ?
            """,
            remaining,
            _datetime_now_utc(),
            usage["UserAgentQuotaUsagePeriodID"],
        )
        conn.commit()
        return get_user_quota_detail(admin_email, quota["UserKey"])
    finally:
        conn.close()


def reserve_request_quota(user_email: str | None) -> QuotaReservation:
    cleaned_email = (user_email or "").strip().lower()
    if not cleaned_email:
        raise QuotaAccessDenied("Please sign in with your Bonide account to use CJ's Data Minion.")

    conn = _get_connection()
    try:
        cursor = conn.cursor()
        user = _get_current_user(cursor, cleaned_email)
        application = _get_application(cursor)
        _ensure_application_access(cursor, user["UserKey"], application["ApplicationID"])
        quota = _get_active_quota(cursor, user["UserKey"], application["ApplicationID"])
        period_start, period_end = _usage_period_window(
            quota_period_type=quota["QuotaPeriodType"],
            quota_start=quota["EffectiveStartDate"],
            quota_end=quota["EffectiveEndDate"],
            today=_today_utc(),
        )
        usage = _get_or_create_usage_period(
            cursor,
            user_agent_quota_id=quota["UserAgentQuotaID"],
            request_quota=quota["RequestQuota"],
            period_start=period_start,
            period_end=period_end,
        )
        if int(usage["RemainingRequests"]) <= 0:
            raise QuotaExceeded(
                "Your quota for CJ's Data Minion has been reached. Please contact admin for access extension."
            )
        conn.commit()
        return QuotaReservation(
            user_key=int(user["UserKey"]),
            user_agent_quota_id=int(quota["UserAgentQuotaID"]),
            usage_period_id=int(usage["UserAgentQuotaUsagePeriodID"]),
            application_id=int(application["ApplicationID"]),
            period_start_date=period_start,
            period_end_date=period_end,
            used_requests=int(usage["UsedRequests"]),
            remaining_requests=int(usage["RemainingRequests"]),
            quota_period_type=str(quota["QuotaPeriodType"]),
            request_quota=int(quota["RequestQuota"]),
        )
    finally:
        conn.close()


def consume_reserved_quota(reservation: QuotaReservation | None) -> dict | None:
    if reservation is None:
        return None

    conn = _get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            f"""
            UPDATE {_usage_period_table()}
            SET
                [UsedRequests] = [UsedRequests] + 1,
                [RemainingRequests] = CASE
                    WHEN [RemainingRequests] > 0 THEN [RemainingRequests] - 1
                    ELSE 0
                END,
                [LastRequestTimestamp] = ?,
                [UpdatedTimestamp] = ?
            WHERE [UserAgentQuotaUsagePeriodID] = ?
            """,
            _datetime_now_utc(),
            _datetime_now_utc(),
            reservation.usage_period_id,
        )
        cursor.execute(
            f"""
            SELECT
                [UsedRequests],
                [RemainingRequests],
                [LastRequestTimestamp]
            FROM {_usage_period_table()}
            WHERE [UserAgentQuotaUsagePeriodID] = ?
            """,
            reservation.usage_period_id,
        )
        row = cursor.fetchone()
        conn.commit()
        if not row:
            return None
        return {
            "used_requests": int(row.UsedRequests),
            "remaining_requests": int(row.RemainingRequests),
            "last_request_timestamp": _iso_or_none(row.LastRequestTimestamp),
        }
    finally:
        conn.close()


def _require_quota_admin(cursor, user_email: str | None) -> dict:
    admin = _get_current_user(cursor, (user_email or "").strip().lower())
    application = _get_application(cursor)
    if not _is_application_admin(cursor, admin["UserKey"], application["ApplicationID"]):
        raise QuotaAdminDenied("Only Data Minion admins can manage quota.")
    return application


def _is_application_admin(cursor, user_key: int, application_id: int) -> bool:
    cursor.execute(
        f"""
        SELECT TOP 1 1
        FROM {_security_schema()}.UserApplicationAccess
        WHERE [UserKey] = ?
          AND [ApplicationID] = ?
          AND [IsActive] = 1
          AND UPPER([AccessType]) = 'ADMIN'
        """,
        user_key,
        application_id,
    )
    return cursor.fetchone() is not None


def _get_user_by_key(cursor, user_key: int) -> dict:
    cursor.execute(
        f"""
        SELECT TOP 1
            [du_sk] AS [UserKey],
            [du_id] AS [UserID],
            [du_email] AS [Email],
            [du_display_name] AS [DisplayName],
            [du_job_title] AS [JobTitle],
            [du_account_enabled] AS [IsActive],
            [du_is_current] AS [IsCurrent]
        FROM {_security_schema()}.dim_user
        WHERE [du_sk] = ?
          AND [du_account_enabled] = 1
          AND [du_is_current] = 1
          AND [du_is_deleted] = 0
        """,
        int(user_key),
    )
    row = cursor.fetchone()
    if not row:
        raise ValueError("Selected user was not found.")
    return {
        "user_key": int(row.UserKey),
        "user_id": row.UserID,
        "email": row.Email,
        "display_name": row.DisplayName,
        "job_title": row.JobTitle,
        "is_active": bool(row.IsActive),
        "is_current": bool(row.IsCurrent),
    }


def _list_user_quotas(cursor, user_key: int, application_id: int) -> list[dict]:
    cursor.execute(
        f"""
        SELECT
            [UserAgentQuotaID],
            [UserKey],
            [ApplicationID],
            [QuotaPeriodType],
            [RequestQuota],
            [EffectiveStartDate],
            [EffectiveEndDate],
            [IsActive],
            [CreatedTimestamp],
            [UpdatedTimestamp],
            [CreatedBy],
            [UpdatedBy]
        FROM {_quota_table()}
        WHERE [UserKey] = ?
          AND [ApplicationID] = ?
        ORDER BY [IsActive] DESC, [EffectiveStartDate] DESC, [UserAgentQuotaID] DESC
        """,
        int(user_key),
        int(application_id),
    )
    return [
        {
            "user_agent_quota_id": int(row.UserAgentQuotaID),
            "user_key": int(row.UserKey),
            "application_id": int(row.ApplicationID),
            "quota_period_type": row.QuotaPeriodType,
            "request_quota": int(row.RequestQuota),
            "effective_start_date": _date_or_none(row.EffectiveStartDate),
            "effective_end_date": _date_or_none(row.EffectiveEndDate),
            "is_active": bool(row.IsActive),
            "created_timestamp": _iso_or_none(row.CreatedTimestamp),
            "updated_timestamp": _iso_or_none(row.UpdatedTimestamp),
            "created_by": row.CreatedBy,
            "updated_by": row.UpdatedBy,
        }
        for row in cursor.fetchall()
    ]


def _list_user_usage(cursor, user_key: int, application_id: int) -> list[dict]:
    cursor.execute(
        f"""
        SELECT TOP 80
            up.[UserAgentQuotaUsagePeriodID],
            up.[UserAgentQuotaID],
            q.[QuotaPeriodType],
            q.[RequestQuota],
            up.[PeriodStartDate],
            up.[PeriodEndDate],
            up.[UsedRequests],
            up.[RemainingRequests],
            up.[LastRequestTimestamp],
            up.[CreatedTimestamp],
            up.[UpdatedTimestamp]
        FROM {_usage_period_table()} up
        INNER JOIN {_quota_table()} q
            ON up.[UserAgentQuotaID] = q.[UserAgentQuotaID]
        WHERE q.[UserKey] = ?
          AND q.[ApplicationID] = ?
        ORDER BY up.[PeriodStartDate] DESC, up.[UserAgentQuotaUsagePeriodID] DESC
        """,
        int(user_key),
        int(application_id),
    )
    return [
        {
            "usage_period_id": int(row.UserAgentQuotaUsagePeriodID),
            "user_agent_quota_id": int(row.UserAgentQuotaID),
            "quota_period_type": row.QuotaPeriodType,
            "request_quota": int(row.RequestQuota),
            "period_start_date": _date_or_none(row.PeriodStartDate),
            "period_end_date": _date_or_none(row.PeriodEndDate),
            "used_requests": int(row.UsedRequests),
            "remaining_requests": int(row.RemainingRequests),
            "last_request_timestamp": _iso_or_none(row.LastRequestTimestamp),
            "created_timestamp": _iso_or_none(row.CreatedTimestamp),
            "updated_timestamp": _iso_or_none(row.UpdatedTimestamp),
        }
        for row in cursor.fetchall()
    ]


def _get_quota_by_id(cursor, quota_id: int, application_id: int) -> dict:
    cursor.execute(
        f"""
        SELECT TOP 1
            [UserAgentQuotaID],
            [UserKey],
            [ApplicationID],
            [QuotaPeriodType],
            [RequestQuota],
            [EffectiveStartDate],
            [EffectiveEndDate],
            [IsActive]
        FROM {_quota_table()}
        WHERE [UserAgentQuotaID] = ?
          AND [ApplicationID] = ?
        """,
        int(quota_id),
        int(application_id),
    )
    row = cursor.fetchone()
    if not row:
        raise ValueError("Quota row was not found.")
    return {
        "UserAgentQuotaID": int(row.UserAgentQuotaID),
        "UserKey": int(row.UserKey),
        "ApplicationID": int(row.ApplicationID),
        "QuotaPeriodType": row.QuotaPeriodType,
        "RequestQuota": int(row.RequestQuota),
        "EffectiveStartDate": row.EffectiveStartDate,
        "EffectiveEndDate": row.EffectiveEndDate,
        "IsActive": bool(row.IsActive),
    }


def _latest_quota_id(cursor, user_key: int, application_id: int, created_timestamp: datetime | None = None) -> int | None:
    cursor.execute(
        f"""
        SELECT TOP 1 [UserAgentQuotaID]
        FROM {_quota_table()}
        WHERE [UserKey] = ?
          AND [ApplicationID] = ?
        ORDER BY [CreatedTimestamp] DESC, [UserAgentQuotaID] DESC
        """,
        int(user_key),
        int(application_id),
    )
    row = cursor.fetchone()
    return int(row[0]) if row and row[0] is not None else None


def _validated_period_type(value) -> str:
    period_type = str(value or "").strip().upper()
    if period_type not in {"DAILY", "WEEKLY", "MONTHLY"}:
        raise ValueError("Quota period type must be DAILY, WEEKLY, or MONTHLY.")
    return period_type


def _validated_request_quota(value) -> int:
    try:
        quota = int(value)
    except Exception as exc:
        raise ValueError("Request quota must be a positive whole number.") from exc
    if quota < 1:
        raise ValueError("Request quota must be at least 1.")
    return quota


def _parse_date(value, field_name: str, allow_none: bool = False) -> date | None:
    if value in (None, "") and allow_none:
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    text = str(value or "").strip()
    try:
        return datetime.strptime(text[:10], "%Y-%m-%d").date()
    except Exception as exc:
        raise ValueError(f"{field_name} must be in YYYY-MM-DD format.") from exc


def _bool_value(value, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "y", "active"}


def _get_current_user(cursor, user_email: str) -> dict:
    cursor.execute(
        f"""
        SELECT TOP 1
            [du_sk] AS [UserKey],
            [du_id] AS [UserID],
            [du_email] AS [Email],
            [du_display_name] AS [DisplayName]
        FROM {_security_schema()}.dim_user
        WHERE LOWER([du_email]) = ?
          AND [du_account_enabled] = 1
          AND [du_is_current] = 1
          AND [du_is_deleted] = 0
        ORDER BY [du_sk]
        """,
        user_email,
    )
    row = cursor.fetchone()
    if not row:
        raise QuotaAccessDenied(
            "You do not currently have enough quota to CJ's Data Minion. Please contact admin for access."
        )
    return {
        "UserKey": int(row.UserKey),
        "UserID": row.UserID,
        "Email": row.Email,
        "DisplayName": row.DisplayName,
    }


def _get_application(cursor) -> dict:
    application_id = os.environ.get("DATA_MINION_APPLICATION_ID", "").strip()
    application_code = os.environ.get("DATA_MINION_APPLICATION_CODE", DEFAULT_APPLICATION_CODE).strip()
    if application_id:
        cursor.execute(
            f"""
            SELECT TOP 1 [da_id] AS [ApplicationID], [da_name] AS [ApplicationName], [da_code] AS [ApplicationCode]
            FROM {_security_schema()}.dim_application
            WHERE [da_id] = ?
              AND [da_is_active] = 1
              AND [da_is_deleted] = 0
            """,
            int(application_id),
        )
    else:
        cursor.execute(
            f"""
            SELECT TOP 1 [da_id] AS [ApplicationID], [da_name] AS [ApplicationName], [da_code] AS [ApplicationCode]
            FROM {_security_schema()}.dim_application
            WHERE UPPER([da_code]) = ?
              AND [da_is_active] = 1
              AND [da_is_deleted] = 0
            ORDER BY [da_id]
            """,
            application_code.upper(),
        )
    row = cursor.fetchone()
    if not row:
        raise QuotaAccessDenied(
            "CJ's Data Minion is not configured for quota checks yet. Please contact admin."
        )
    return {
        "ApplicationID": int(row.ApplicationID),
        "ApplicationName": row.ApplicationName,
        "ApplicationCode": row.ApplicationCode,
    }


def _ensure_application_access(cursor, user_key: int, application_id: int) -> None:
    if os.environ.get("ENFORCE_USER_APPLICATION_ACCESS", "false").lower() not in {"1", "true", "yes"}:
        return

    cursor.execute(
        f"""
        SELECT TOP 1 1
        FROM {_security_schema()}.UserApplicationAccess
        WHERE [UserKey] = ?
          AND [ApplicationID] = ?
          AND [IsActive] = 1
        """,
        user_key,
        application_id,
    )
    if cursor.fetchone():
        return
    raise QuotaAccessDenied(
        "You do not currently have enough quota to CJ's Data Minion. Please contact admin for access."
    )


def _get_active_quota(cursor, user_key: int, application_id: int) -> dict:
    today = _today_utc()
    cursor.execute(
        f"""
        SELECT TOP 1
            [UserAgentQuotaID],
            [UserKey],
            [ApplicationID],
            [QuotaPeriodType],
            [RequestQuota],
            [EffectiveStartDate],
            [EffectiveEndDate]
        FROM {_quota_table()}
        WHERE [UserKey] = ?
          AND [ApplicationID] = ?
          AND [IsActive] = 1
          AND [EffectiveStartDate] <= ?
          AND ([EffectiveEndDate] IS NULL OR [EffectiveEndDate] >= ?)
        ORDER BY [EffectiveStartDate] DESC, [UserAgentQuotaID] DESC
        """,
        user_key,
        application_id,
        today,
        today,
    )
    row = cursor.fetchone()
    if not row:
        raise QuotaAccessDenied(
            "You do not currently have enough quota to CJ's Data Minion. Please contact admin for access."
        )
    return {
        "UserAgentQuotaID": int(row.UserAgentQuotaID),
        "UserKey": int(row.UserKey),
        "ApplicationID": int(row.ApplicationID),
        "QuotaPeriodType": str(row.QuotaPeriodType),
        "RequestQuota": int(row.RequestQuota),
        "EffectiveStartDate": row.EffectiveStartDate,
        "EffectiveEndDate": row.EffectiveEndDate,
    }


def _get_or_create_usage_period(cursor, *, user_agent_quota_id: int, request_quota: int, period_start: date, period_end: date) -> dict:
    cursor.execute(
        f"""
        SELECT TOP 1
            [UserAgentQuotaUsagePeriodID],
            [UsedRequests],
            [RemainingRequests]
        FROM {_usage_period_table()}
        WHERE [UserAgentQuotaID] = ?
          AND [PeriodStartDate] = ?
          AND [PeriodEndDate] = ?
        ORDER BY [UserAgentQuotaUsagePeriodID] DESC
        """,
        user_agent_quota_id,
        period_start,
        period_end,
    )
    row = cursor.fetchone()
    if row:
        return {
            "UserAgentQuotaUsagePeriodID": int(row.UserAgentQuotaUsagePeriodID),
            "UsedRequests": int(row.UsedRequests),
            "RemainingRequests": int(row.RemainingRequests),
        }

    now = _datetime_now_utc()
    cursor.execute(
        f"""
        INSERT INTO {_usage_period_table()}
        (
            [UserAgentQuotaID],
            [PeriodStartDate],
            [PeriodEndDate],
            [UsedRequests],
            [RemainingRequests],
            [LastRequestTimestamp],
            [CreatedTimestamp],
            [UpdatedTimestamp]
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        user_agent_quota_id,
        period_start,
        period_end,
        0,
        request_quota,
        None,
        now,
        now,
    )
    cursor.execute(
        f"""
        SELECT TOP 1
            [UserAgentQuotaUsagePeriodID]
        FROM {_usage_period_table()}
        WHERE [UserAgentQuotaID] = ?
          AND [PeriodStartDate] = ?
          AND [PeriodEndDate] = ?
        ORDER BY [UserAgentQuotaUsagePeriodID] DESC
        """,
        user_agent_quota_id,
        period_start,
        period_end,
    )
    inserted_row = cursor.fetchone()
    next_id = int(inserted_row[0] if inserted_row and inserted_row[0] is not None else 0)
    return {
        "UserAgentQuotaUsagePeriodID": next_id,
        "UsedRequests": 0,
        "RemainingRequests": int(request_quota),
    }


def _usage_period_window(*, quota_period_type: str, quota_start: date, quota_end: date | None, today: date) -> tuple[date, date]:
    period_type = str(quota_period_type or "").strip().upper()
    if period_type == "DAILY":
        period_start = today
        period_end = today
    elif period_type == "WEEKLY":
        period_start = today - timedelta(days=today.weekday())
        period_end = period_start + timedelta(days=6)
    elif period_type == "MONTHLY":
        period_start = today.replace(day=1)
        period_end = today.replace(day=calendar.monthrange(today.year, today.month)[1])
    else:
        raise QuotaError(f"Unsupported quota period type: {quota_period_type}")

    if quota_start and quota_start > period_start:
        period_start = quota_start
    if quota_end and quota_end < period_end:
        period_end = quota_end
    return period_start, period_end


def _get_connection(timeout: int = 60) -> pyodbc.Connection:
    server = os.environ.get("SECURITY_FABRIC_SERVER") or os.environ["FABRIC_SERVER"]
    database = os.environ.get("SECURITY_FABRIC_DATABASE") or DEFAULT_SECURITY_DATABASE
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


def _security_schema() -> str:
    return os.environ.get("SECURITY_SCHEMA", DEFAULT_SECURITY_SCHEMA)


def _quota_table() -> str:
    return f"{_security_schema()}.UserAgentQuota"


def _usage_period_table() -> str:
    return f"{_security_schema()}.UserAgentQuotaUsagePeriod"


def _today_utc() -> date:
    return datetime.now(timezone.utc).date()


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


def _date_or_none(value) -> str | None:
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)
