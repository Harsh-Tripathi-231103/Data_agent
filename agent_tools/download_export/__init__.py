import os
from pathlib import Path

import azure.functions as func
from azure.identity import (
    InteractiveBrowserCredential,
    ManagedIdentityCredential,
    TokenCachePersistenceOptions,
)
from azure.storage.filedatalake import DataLakeServiceClient


def main(req: func.HttpRequest) -> func.HttpResponse:
    filename = Path(req.params.get("file", "")).name
    if not filename:
        return func.HttpResponse("Missing file parameter.", status_code=400)

    try:
        workspace = os.environ["ONELAKE_WORKSPACE"]
        filesystem = os.environ["ONELAKE_FILESYSTEM"]
        file_path = f"{filesystem}/Files/exports/{filename}"
        service = DataLakeServiceClient(
            account_url="https://onelake.dfs.fabric.microsoft.com",
            credential=_get_onelake_credential(),
        )
        file_client = service.get_file_system_client(workspace).get_file_client(file_path)
        data = file_client.download_file().readall()
    except Exception as exc:
        return func.HttpResponse(f"Could not download export from OneLake: {exc}", status_code=500)

    return func.HttpResponse(
        data,
        mimetype="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


def _get_onelake_credential():
    if os.environ.get("WEBSITE_INSTANCE_ID"):
        return ManagedIdentityCredential()
    return InteractiveBrowserCredential(
        cache_persistence_options=TokenCachePersistenceOptions(
            name="fabric-data-agent"
        )
    )
