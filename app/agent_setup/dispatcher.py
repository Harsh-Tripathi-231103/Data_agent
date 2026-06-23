import json
import os

import requests


TOOLS_BASE = os.environ.get("TOOLS_BASE_URL", "http://localhost:7071/api").rstrip("/")
FUNCTION_KEY = os.environ.get("FUNCTION_HOST_KEY", "")


def _headers() -> dict:
    headers = {"Content-Type": "application/json"}
    if FUNCTION_KEY:
        headers["x-functions-key"] = FUNCTION_KEY
    return headers


def dispatch_tool(tool_name: str, tool_args: dict) -> str:
    routes = {
        "get_schema": ("POST", "schema_tool"),
        "execute_sql": ("POST", "sql_executor"),
        "export_large_dataset": ("POST", "large_export"),
        "generate_visualization": ("POST", "viz_generator"),
    }
    if tool_name not in routes:
        return json.dumps({"error": f"Unknown tool: {tool_name}"})

    method, route = routes[tool_name]
    url = f"{TOOLS_BASE}/{route}"

    try:
        if method == "GET":
            response = requests.get(url, headers=_headers(), timeout=300)
        else:
            response = requests.post(url, headers=_headers(), json=tool_args, timeout=300)
        return response.text
    except Exception as exc:
        return json.dumps({"error": f"Tool call failed: {exc}"})
