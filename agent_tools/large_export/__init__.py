import csv
import io
import json
import logging
import os
from urllib.parse import quote
import uuid

import azure.functions as func
from azure.core.exceptions import ResourceExistsError
from azure.identity import (
    InteractiveBrowserCredential,
    ManagedIdentityCredential,
    TokenCachePersistenceOptions,
)
from azure.storage.filedatalake import DataLakeServiceClient

from shared.db import get_connection, validate_select_query

CSV_FLUSH_CHARS = 4 * 1024 * 1024


def get_onelake_credential():
    if os.environ.get("WEBSITE_INSTANCE_ID"):
        return ManagedIdentityCredential()
    return InteractiveBrowserCredential(
        cache_persistence_options=TokenCachePersistenceOptions(
            name="fabric-data-agent"
        )
    )


def main(req: func.HttpRequest) -> func.HttpResponse:
    conn = None
    try:
        body = req.get_json()
        query = body.get("query", "").strip()
        validate_select_query(query)
        filename = body.get("filename") or f"export_{uuid.uuid4().hex[:8]}.csv"
        if not filename.lower().endswith(".csv"):
            filename += ".csv"
    except ValueError as exc:
        return func.HttpResponse(str(exc), status_code=403)
    except Exception:
        return func.HttpResponse("Invalid JSON body", status_code=400)

    try:
        workspace = os.environ["ONELAKE_WORKSPACE"]
        filesystem = os.environ["ONELAKE_FILESYSTEM"]
        service = DataLakeServiceClient(
            account_url="https://onelake.dfs.fabric.microsoft.com",
            credential=get_onelake_credential(),
        )
        fs = service.get_file_system_client(workspace)
        export_directory = f"{filesystem}/Files/exports"
        try:
            fs.get_directory_client(export_directory).create_directory()
        except ResourceExistsError:
            pass

        file_path = f"{export_directory}/{filename}"
        file_client = fs.get_file_client(file_path)
        file_client.create_file()
        file_client.flush_data(0)
        file_client.get_file_properties()

        conn = get_connection(timeout=120)
        cursor = conn.cursor()
        cursor.execute(query)
        columns = [column[0] for column in cursor.description]

        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=columns)
        offset = 0

        def append_buffer() -> None:
            nonlocal buffer, writer, offset
            data = buffer.getvalue().encode("utf-8")
            if not data:
                return
            file_client.append_data(data=data, offset=offset, length=len(data))
            offset += len(data)
            buffer = io.StringIO()
            writer = csv.DictWriter(buffer, fieldnames=columns)

        writer.writeheader()

        row_count = 0
        while True:
            batch = cursor.fetchmany(10000)
            if not batch:
                break
            for row in batch:
                writer.writerow(
                    {
                        column: (
                            ""
                            if value is None
                            else value.isoformat()
                            if hasattr(value, "isoformat")
                            else str(value)
                        )
                        for column, value in zip(columns, row)
                    }
                )
                row_count += 1
                if buffer.tell() >= CSV_FLUSH_CHARS:
                    append_buffer()

        append_buffer()
        file_client.flush_data(offset)
        conn.close()
        conn = None
        download_url = _download_url(filename)

        return func.HttpResponse(
            json.dumps(
                {
                    "status": "success",
                    "row_count": row_count,
                    "filename": filename,
                    "onelake_path": f"{workspace}/{file_path}",
                    "download_url": download_url,
                    "message": (
                        f"Export complete. {row_count:,} rows saved to OneLake. "
                        "Use the download button to retrieve the OneLake file."
                    ),
                }
            ),
            mimetype="application/json",
        )
    except Exception as exc:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                logging.exception("Failed to close database connection")
        logging.exception("Large export failed")
        return func.HttpResponse(f"Export error: {exc}", status_code=500)


def _safe_filename(filename: str) -> str:
    return filename.split("/")[-1].split("\\")[-1].replace("\\", "_").replace("/", "_")


def _download_url(filename: str) -> str:
    base_url = os.environ.get("TOOLS_BASE_URL", "http://localhost:7071/api").rstrip("/")
    return f"{base_url}/download_export?file={quote(_safe_filename(filename))}"
