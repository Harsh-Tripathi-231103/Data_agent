import os

from auth import get_credential


def create_project_client():
    connection_string = os.environ.get("AIPROJECT_CONNECTION_STRING")
    if connection_string:
        from azure.ai.projects import AIProjectClient

        return AIProjectClient.from_connection_string(
            conn_str=connection_string,
            credential=get_credential(),
        )

    endpoint = os.environ["AIPROJECT_ENDPOINT"]
    from azure.ai.agents import AgentsClient

    return AgentsClient(
        endpoint=endpoint,
        credential=get_credential(),
    )


def get_agents_client(client):
    return getattr(client, "agents", client)

