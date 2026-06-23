import json
import logging

import azure.functions as func

from shared.db import MAX_PREVIEW_ROWS, get_connection, rows_to_dicts, validate_select_query


MAX_RESULT_COLUMNS = 25
MAX_WIDE_RESULT_ROWS = 5
MAX_CELL_CHARS = 300


def main(req: func.HttpRequest) -> func.HttpResponse:
    try:
        body = req.get_json()
        query = body.get("query", "").strip()
        validate_select_query(query)
    except ValueError as exc:
        return func.HttpResponse(str(exc), status_code=403)
    except Exception:
        return func.HttpResponse("Invalid JSON body", status_code=400)

    try:
        conn = get_connection(timeout=60)
        cursor = conn.cursor()
        cursor.execute(query)
        columns = [column[0] for column in cursor.description]
        fetch_limit = MAX_WIDE_RESULT_ROWS if _is_wide_result(columns, query) else MAX_PREVIEW_ROWS
        rows = rows_to_dicts(columns, cursor.fetchmany(fetch_limit))
        conn.close()

        omitted_columns = []
        if _is_wide_result(columns, query):
            omitted_columns = columns[MAX_RESULT_COLUMNS:]
            columns, rows = _compact_wide_result(columns, rows)

        result = {
            "columns": columns,
            "rows": rows,
            "row_count": len(rows),
            "truncated": len(rows) == fetch_limit,
            "message": _result_message(len(rows), fetch_limit, bool(omitted_columns)),
        }
        if omitted_columns:
            result["omitted_columns"] = omitted_columns
        return func.HttpResponse(json.dumps(result), mimetype="application/json")
    except Exception as exc:
        logging.exception("SQL executor failed")
        return func.HttpResponse(f"SQL error: {exc}", status_code=500)


def _is_wide_result(columns: list[str], query: str) -> bool:
    normalized_query = " ".join(query.lower().split())
    return len(columns) > MAX_RESULT_COLUMNS or "select *" in normalized_query


def _compact_wide_result(columns: list[str], rows: list[dict]) -> tuple[list[str], list[dict]]:
    kept_columns = columns[:MAX_RESULT_COLUMNS]
    compact_rows = []
    for row in rows:
        compact_rows.append(
            {
                column: _compact_cell(row.get(column))
                for column in kept_columns
            }
        )
    return kept_columns, compact_rows


def _compact_cell(value):
    if not isinstance(value, str) or len(value) <= MAX_CELL_CHARS:
        return value
    return f"{value[:MAX_CELL_CHARS]}..."


def _result_message(row_count: int, fetch_limit: int, wide_result: bool) -> str:
    if wide_result:
        return (
            f"Returned compact preview of {row_count} rows and first {MAX_RESULT_COLUMNS} columns. "
            "Use explicit columns for focused previews or export tool for full data."
        )
    if row_count == MAX_PREVIEW_ROWS:
        return f"Showing first {MAX_PREVIEW_ROWS} rows. Use the export tool for full data."
    return f"Returned {row_count} rows."
