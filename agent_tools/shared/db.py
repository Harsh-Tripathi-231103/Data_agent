import os
import re
import struct
import time
from typing import Iterable

import pyodbc
from azure.identity import (
    DeviceCodeCredential,
    InteractiveBrowserCredential,
    ManagedIdentityCredential,
    TokenCachePersistenceOptions,
)


MAX_PREVIEW_ROWS = 500
_TOKEN_ATTR = None
_TOKEN_EXPIRES_ON = 0
_BROWSER_CREDENTIAL = None
_DEVICE_CODE_CREDENTIAL = None
_MANAGED_IDENTITY_CREDENTIAL = None

FORBIDDEN_KEYWORDS = (
    "INSERT",
    "UPDATE",
    "DELETE",
    "DROP",
    "TRUNCATE",
    "ALTER",
    "CREATE",
    "EXEC",
    "EXECUTE",
    "MERGE",
    "GRANT",
    "REVOKE",
)


def get_connection(timeout: int = 60) -> pyodbc.Connection:
    server = os.environ["FABRIC_SERVER"]
    database = os.environ["FABRIC_DATABASE"]
    auth = os.environ.get("FABRIC_AUTH", "ActiveDirectoryMsi")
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


def validate_select_query(query: str) -> None:
    cleaned = query.strip()
    if not cleaned:
        raise ValueError("Missing SQL query.")

    head = re.sub(r"\s+", " ", cleaned[:250]).upper()
    if not (head.startswith("SELECT") or head.startswith("WITH")):
        raise ValueError("Only SELECT queries or WITH CTE queries are permitted.")

    for keyword in FORBIDDEN_KEYWORDS:
        if re.search(rf"\b{keyword}\b", head):
            raise ValueError(
                "Only read-only SELECT queries are permitted. Modification queries are blocked."
            )


def json_safe(value):
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if isinstance(value, (int, float, bool)):
        return value
    return str(value)


def rows_to_dicts(columns: Iterable[str], rows: Iterable[object]) -> list[dict]:
    return [
        {column: json_safe(value) for column, value in zip(columns, row)}
        for row in rows
    ]
