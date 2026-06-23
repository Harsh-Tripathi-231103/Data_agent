import json
import os
import re
import sys
import threading
import time
import uuid
from datetime import datetime, timezone

from flask import Flask, jsonify, render_template, request

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "agent_setup")))
from dispatcher import dispatch_tool
from foundry_client import create_project_client, get_agents_client
from interaction_logger import (
    list_chat_threads,
    load_chat_thread,
    log_interaction,
    update_chat_thread_title,
    update_interaction_feedback,
)
from quota_manager import (
    QuotaAdminDenied,
    QuotaAccessDenied,
    QuotaExceeded,
    consume_reserved_quota,
    create_user_quota,
    deactivate_user_quota,
    get_quota_admin_status,
    get_user_quota_detail,
    recalculate_current_usage_period,
    reserve_request_quota,
    search_quota_users,
    update_user_quota,
)
from sql_defaults import apply_default_dimension_filters


app = Flask(__name__)
CHAT_TASKS = {}
CHAT_TASKS_LOCK = threading.Lock()
CHAT_TASK_RETENTION_SECONDS = 1800
SHARED_RESPONSES = {}
SHARED_RESPONSES_LOCK = threading.Lock()
ACTIVE_RUN_STATUSES = {"queued", "in_progress", "requires_action", "cancelling"}
ACTIVE_RUN_ERROR_RE = re.compile(r"while a run\s+(run_[A-Za-z0-9]+)\s+is active", re.IGNORECASE)


def _load_local_settings() -> None:
    settings_path = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "local.settings.json")
    )
    if not os.path.exists(settings_path):
        return

    with open(settings_path, "r", encoding="utf-8") as settings_file:
        settings = json.load(settings_file)

    for key, value in settings.get("Values", {}).items():
        os.environ.setdefault(key, str(value))


_load_local_settings()

AGENT_ID = os.environ["AGENT_ID"]
RUN_TIMEOUT_SECONDS = int(os.environ.get("RUN_TIMEOUT_SECONDS", "180"))

client = create_project_client()
agents_client = get_agents_client(client)


def _add_trace_milestone(trace, message) -> None:
    if not trace or trace[-1] != message:
        trace.append(message)


def _record_trace(trace, message, trace_callback=None) -> None:
    _add_trace_milestone(trace, message)
    if trace_callback:
        trace_callback(list(trace))


def _tool_milestone(tool_name: str) -> str:
    tool_messages = {
        "get_schema": "Searching the relevant schema context.",
        "execute_sql": "Querying the Fabric warehouse for the answer.",
        "generate_visualization": "Building the visualization.",
        "export_large_dataset": "Preparing the export file.",
    }
    return tool_messages.get(tool_name, "Using the right tool for this request.")


def _describe_failed_run(client, thread_id, run) -> str:
    details = [f"Agent run ended with status: {run.status}"]

    last_error = getattr(run, "last_error", None)
    if last_error:
        code = getattr(last_error, "code", None)
        message = getattr(last_error, "message", None)
        details.append(f"Last error: {code or ''} {message or last_error}".strip())

    try:
        if hasattr(client, "list_run_steps"):
            steps = client.list_run_steps(thread_id=thread_id, run_id=run.id)
            step_data = getattr(steps, "data", steps)
        else:
            step_data = list(client.run_steps.list(thread_id=thread_id, run_id=run.id))

        for step in step_data:
            step_error = getattr(step, "last_error", None)
            if step_error:
                code = getattr(step_error, "code", None)
                message = getattr(step_error, "message", None)
                details.append(f"Step error: {code or ''} {message or step_error}".strip())
    except Exception as exc:
        details.append(f"Could not read run steps: {exc}")

    return "\n".join(details)


def _update_chat_task(request_id, **values) -> None:
    if not request_id:
        return
    with CHAT_TASKS_LOCK:
        task = CHAT_TASKS.get(request_id)
        if task:
            task.update(values)
            task["updated_at"] = time.time()


def _is_chat_task_cancelled(request_id) -> bool:
    if not request_id:
        return False
    with CHAT_TASKS_LOCK:
        task = CHAT_TASKS.get(request_id)
        return bool(task and task.get("cancel_requested"))


def _chat_task_stop_started_at(request_id):
    if not request_id:
        return None
    with CHAT_TASKS_LOCK:
        task = CHAT_TASKS.get(request_id)
        return task.get("stop_requested_at") if task else None


def _cancel_agent_run(thread_id, run_id) -> bool:
    if not thread_id or not run_id:
        return False
    try:
        if hasattr(agents_client, "cancel_run"):
            agents_client.cancel_run(thread_id=thread_id, run_id=run_id)
            return True
        if hasattr(agents_client, "runs") and hasattr(agents_client.runs, "cancel"):
            agents_client.runs.cancel(thread_id=thread_id, run_id=run_id)
            return True
    except Exception as exc:
        print(f"Agent run cancel failed: {exc}")
    return False


def _get_agent_run(thread_id, run_id):
    if hasattr(agents_client, "get_run"):
        return agents_client.get_run(thread_id=thread_id, run_id=run_id)
    return agents_client.runs.get(thread_id=thread_id, run_id=run_id)


def _run_is_active(run) -> bool:
    return getattr(run, "status", None) in ACTIVE_RUN_STATUSES


def _wait_for_run_to_stop(thread_id, run_id, timeout_seconds: int = 90):
    if not thread_id or not run_id:
        return None
    deadline = time.time() + timeout_seconds
    last_run = None
    while time.time() < deadline:
        try:
            last_run = _get_agent_run(thread_id, run_id)
            if not _run_is_active(last_run):
                return last_run
        except Exception as exc:
            print(f"Run stop status check failed: {exc}")
            return last_run
        time.sleep(1)
    return last_run


def _active_run_id_from_error(exc: Exception) -> str | None:
    match = ACTIVE_RUN_ERROR_RE.search(str(exc or ""))
    return match.group(1) if match else None


def _create_user_message_with_retry(
    thread_id: str,
    content: str,
    *,
    trace=None,
    trace_callback=None,
    timeout_seconds: int = 90,
):
    deadline = time.time() + timeout_seconds
    has_recorded_wait = False
    while True:
        try:
            if hasattr(agents_client, "create_message"):
                return agents_client.create_message(thread_id=thread_id, role="user", content=content)
            return agents_client.messages.create(thread_id=thread_id, role="user", content=content)
        except Exception as exc:
            active_run_id = _active_run_id_from_error(exc)
            if not active_run_id or time.time() >= deadline:
                raise

            if not has_recorded_wait:
                _record_trace(
                    trace,
                    "Waiting for the previous request to finish stopping.",
                    trace_callback,
                )
                has_recorded_wait = True
            _cancel_agent_run(thread_id, active_run_id)
            _wait_for_run_to_stop(thread_id, active_run_id, timeout_seconds=10)
            time.sleep(1)


def _clean_agent_text(text: str) -> str:
    cleaned = re.sub(r"!\[[^\]]*]\(\s*attachment:[^)]+\)", "", text or "", flags=re.IGNORECASE)
    cleaned = re.sub(r"!\[[^\]]*]\(\s*https?://[^)]+\.(?:png|jpg|jpeg|gif|webp)(?:\?[^)]*)?\)", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+\[[^\]]+]\(\s*https?://[^)]+\.(?:png|jpg|jpeg|gif|webp)(?:\?[^)]*)?\)", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\[[^\]]+]\(\s*attachment:[^)]+\)", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"(?im)^\s*attachment:\S+\s*$", "", cleaned)
    cleaned = re.sub(r"(?im)^\s*https?://\S+\.(?:png|jpg|jpeg|gif|webp)(?:\?\S*)?\s*$", "", cleaned)
    cleaned = re.sub(r"(?im)^\s*(source|sources|citation|citations|query|sql|methodology)\s*:.*$", "", cleaned)
    cleaned = re.sub(
        r"(?ims)^\s*this is based on\b.*?(?=\n\s*\n|\Z)",
        "",
        cleaned,
    )
    cleaned = re.sub(
        r"(?ims)^\s*based on\b.*?(?=\n\s*\n|\Z)",
        "",
        cleaned,
    )
    cleaned = re.sub(
        r"(?ims)^\s*(the\s+)?(sql\s+)?query\b.*?(?=\n\s*\n|\Z)",
        "",
        cleaned,
    )
    cleaned = _format_response_labels(cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _format_response_labels(text: str) -> str:
    replacements = {
        "sales_net_amount": "Net Sales Amount",
        "net_sales_amount": "Net Sales Amount",
        "net_sales": "Net Sales",
        "item_name": "Item Name",
        "item_description": "Item Description",
        "item_id": "Item ID",
        "invoice_year": "Year",
        "customer_state": "State",
    }
    for raw, label in replacements.items():
        text = re.sub(rf"\b{re.escape(raw)}\b", label, text, flags=re.IGNORECASE)
    return text


def _normalize_agent_message(message: str) -> str:
    normalized = message or ""
    normalized = re.sub(
        r"\ball\s+states\b",
        "all customer location states",
        normalized,
        flags=re.IGNORECASE,
    )
    normalized = re.sub(
        r"\bby\s+state\b",
        "by customer location state",
        normalized,
        flags=re.IGNORECASE,
    )
    normalized = re.sub(
        r"(?<!customer location )\bstate(?:\s+is|\s+of)?\s*[:=]?\s*([A-Za-z]{2})\b",
        r"customer location state \1",
        normalized,
        flags=re.IGNORECASE,
    )
    return normalized


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/feedback", methods=["POST"])
def feedback():
    data = request.json or {}
    interaction_id = data.get("interaction_id")
    if not interaction_id:
        return jsonify({"error": "Missing interaction_id"}), 400
    ok = update_interaction_feedback(
        interaction_id=int(interaction_id),
        was_helpful=data.get("was_helpful"),
        feedback_note=data.get("feedback_note"),
    )
    if not ok:
        return jsonify({"ok": False, "error": "Feedback row was not updated."}), 500
    return jsonify({"ok": True})


@app.route("/share", methods=["POST"])
def share_response():
    data = request.json or {}
    share_id = str(uuid.uuid4())
    with SHARED_RESPONSES_LOCK:
        SHARED_RESPONSES[share_id] = {
            "share_id": share_id,
            "thread_id": data.get("thread_id"),
            "user_question": data.get("user_question") or "",
            "agent_response": data.get("agent_response") or "",
            "image_base64": data.get("image_base64"),
            "chart_json": data.get("chart"),
            "download_info": data.get("download_info"),
            "interaction_id": data.get("interaction_id"),
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
    return jsonify({"share_id": share_id, "url": _public_url(f"/share/{share_id}")})


@app.route("/share/<share_id>", methods=["GET"])
def shared_response(share_id):
    with SHARED_RESPONSES_LOCK:
        item = SHARED_RESPONSES.get(share_id)
    if not item:
        return "Shared response was not found.", 404
    return render_template("share.html", item=item)


def _public_url(path: str) -> str:
    configured = os.environ.get("APP_BASE_URL", "").strip().rstrip("/")
    if configured:
        return configured + path
    scheme = request.headers.get("X-Forwarded-Proto", request.scheme).split(",")[0].strip()
    if request.host.endswith(".azurewebsites.net"):
        scheme = "https"
    return f"{scheme}://{request.host}{path}"


@app.route("/chat", methods=["POST"])
def chat():
    payload, status_code = _run_agent_chat(request.json or {})
    return jsonify(payload), status_code


@app.route("/chat/start", methods=["POST"])
def chat_start():
    data = request.json or {}
    user_message = data.get("message", "").strip()
    if not user_message:
        return jsonify({"error": "Empty message"}), 400

    _cleanup_chat_tasks()
    request_id = str(uuid.uuid4())
    now = time.time()
    with CHAT_TASKS_LOCK:
        CHAT_TASKS[request_id] = {
            "created_at": now,
            "updated_at": now,
            "done": False,
            "trace": ["Reading your question."],
            "payload": None,
            "status_code": None,
            "error": None,
            "cancel_requested": False,
            "thread_id": data.get("thread_id"),
            "run_id": None,
        }

    def trace_callback(trace):
        with CHAT_TASKS_LOCK:
            task = CHAT_TASKS.get(request_id)
            if task:
                task["trace"] = trace
                task["updated_at"] = time.time()

    def worker():
        try:
            payload, status_code = _run_agent_chat(
                data,
                trace_callback=trace_callback,
                request_id=request_id,
            )
        except Exception as exc:
            payload = {"error": f"Unexpected chat failure: {exc}", "trace": ["Something stopped the agent before it could finish."]}
            status_code = 500
        with CHAT_TASKS_LOCK:
            task = CHAT_TASKS.get(request_id)
            if task:
                task["done"] = True
                task["payload"] = payload
                task["status_code"] = status_code
                task["trace"] = payload.get("trace") or task.get("trace") or []
                task["error"] = payload.get("error")
                task["updated_at"] = time.time()

    threading.Thread(target=worker, daemon=True).start()
    return jsonify({"request_id": request_id, "trace": ["Reading your question."]})


@app.route("/chat/status/<request_id>", methods=["GET"])
def chat_status(request_id):
    with CHAT_TASKS_LOCK:
        task = CHAT_TASKS.get(request_id)
        if not task:
            return jsonify({"error": "Chat request was not found or has expired."}), 404
        response = {
            "request_id": request_id,
            "done": task["done"],
            "trace": task.get("trace") or [],
            "status_code": task.get("status_code"),
            "error": task.get("error"),
        }
        if task["done"]:
            response["payload"] = task.get("payload") or {}
    return jsonify(response)


@app.route("/chat/stop/<request_id>", methods=["POST"])
def chat_stop(request_id):
    with CHAT_TASKS_LOCK:
        task = CHAT_TASKS.get(request_id)
        if not task:
            return jsonify({"ok": True, "message": "Request already finished or expired."})
        task["cancel_requested"] = True
        task["stop_requested_at"] = task.get("stop_requested_at") or time.time()
        task["trace"] = ["Stopping the current request."]
        task["updated_at"] = time.time()
        thread_id = task.get("thread_id")
        run_id = task.get("run_id")
    cancel_sent = _cancel_agent_run(thread_id, run_id)
    return jsonify({"ok": True, "cancel_sent": cancel_sent})


@app.route("/chat/threads", methods=["GET"])
def chat_threads():
    user_email = (request.args.get("user_email") or request.args.get("user_id") or "").strip()
    return jsonify({"threads": list_chat_threads(user_email)})


@app.route("/chat/threads/<thread_id>/title", methods=["PUT"])
def chat_thread_title(thread_id):
    data = request.get_json(silent=True) or {}
    user_email = (data.get("user_email") or data.get("user_id") or "").strip()
    title = (data.get("title") or "").strip()
    if not user_email:
        return jsonify({"error": "Missing user email."}), 400
    if not title:
        return jsonify({"error": "Missing chat title."}), 400
    ok = update_chat_thread_title(user_email, thread_id, title)
    if not ok:
        return jsonify({"error": "Could not rename this chat."}), 500
    return jsonify({"ok": True, "title": title})


@app.route("/chat/history/<thread_id>", methods=["GET"])
def chat_history(thread_id):
    user_email = (request.args.get("user_email") or request.args.get("user_id") or "").strip()
    return jsonify({"thread_id": thread_id, "turns": load_chat_thread(user_email, thread_id)})


@app.route("/admin/quota/me", methods=["GET"])
def admin_quota_me():
    user_email = (request.args.get("user_email") or request.args.get("user_id") or "").strip()
    try:
        return jsonify(get_quota_admin_status(user_email))
    except Exception as exc:
        return jsonify({"is_admin": False, "error": str(exc)}), 200


@app.route("/admin/quota/users", methods=["GET"])
def admin_quota_users():
    admin_email = (request.args.get("admin_email") or request.args.get("user_email") or "").strip()
    search_text = (request.args.get("search") or "").strip()
    try:
        return jsonify({"users": search_quota_users(admin_email, search_text)})
    except QuotaAdminDenied as exc:
        return jsonify({"error": str(exc)}), 403
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/admin/quota/users/<int:user_key>", methods=["GET"])
def admin_quota_user_detail(user_key):
    admin_email = (request.args.get("admin_email") or request.args.get("user_email") or "").strip()
    try:
        return jsonify(get_user_quota_detail(admin_email, user_key))
    except QuotaAdminDenied as exc:
        return jsonify({"error": str(exc)}), 403
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/admin/quota", methods=["POST"])
def admin_quota_create():
    data = request.get_json(silent=True) or {}
    admin_email = (data.get("admin_email") or data.get("user_email") or "").strip()
    try:
        return jsonify(create_user_quota(admin_email, data))
    except QuotaAdminDenied as exc:
        return jsonify({"error": str(exc)}), 403
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400


@app.route("/admin/quota/<int:quota_id>", methods=["PUT"])
def admin_quota_update(quota_id):
    data = request.get_json(silent=True) or {}
    admin_email = (data.get("admin_email") or data.get("user_email") or "").strip()
    try:
        return jsonify(update_user_quota(admin_email, quota_id, data))
    except QuotaAdminDenied as exc:
        return jsonify({"error": str(exc)}), 403
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400


@app.route("/admin/quota/<int:quota_id>/deactivate", methods=["POST"])
def admin_quota_deactivate(quota_id):
    data = request.get_json(silent=True) or {}
    admin_email = (data.get("admin_email") or data.get("user_email") or "").strip()
    try:
        return jsonify(deactivate_user_quota(admin_email, quota_id))
    except QuotaAdminDenied as exc:
        return jsonify({"error": str(exc)}), 403
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400


@app.route("/admin/quota/<int:quota_id>/recalculate-current-period", methods=["POST"])
def admin_quota_recalculate(quota_id):
    data = request.get_json(silent=True) or {}
    admin_email = (data.get("admin_email") or data.get("user_email") or "").strip()
    try:
        return jsonify(recalculate_current_usage_period(admin_email, quota_id))
    except QuotaAdminDenied as exc:
        return jsonify({"error": str(exc)}), 403
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400


def _cleanup_chat_tasks():
    cutoff = time.time() - CHAT_TASK_RETENTION_SECONDS
    with CHAT_TASKS_LOCK:
        expired = [
            request_id
            for request_id, task in CHAT_TASKS.items()
            if task.get("updated_at", task.get("created_at", 0)) < cutoff
        ]
        for request_id in expired:
            CHAT_TASKS.pop(request_id, None)


def _run_agent_chat(data, trace_callback=None, request_id=None):
    user_message = data.get("message", "").strip()
    agent_message = _normalize_agent_message(user_message)
    thread_id = data.get("thread_id")
    display_name = (
        data.get("display_name")
        or data.get("user_name")
        or data.get("user_label")
        or ""
    ).strip() or None
    user_email = (data.get("user_email") or data.get("user_id") or "").strip() or None

    if not user_message:
        return {"error": "Empty message"}, 400

    started_at = time.time()
    generated_sql = None
    query_result_summary = None
    result_row_count = None
    quota_reservation = None
    trace = ["Reading your question."]
    if trace_callback:
        trace_callback(list(trace))

    _record_trace(trace, "Checking your access and available quota.", trace_callback)
    try:
        quota_reservation = reserve_request_quota(user_email)
    except QuotaExceeded as exc:
        _record_trace(trace, "Quota reached for CJ's Data Minion.", trace_callback)
        return {
            "error": str(exc),
            "message": str(exc),
            "alert_type": "quota",
            "thread_id": thread_id,
            "trace": trace,
        }, 429
    except QuotaAccessDenied as exc:
        _record_trace(trace, "Access to CJ's Data Minion is not available for this user.", trace_callback)
        return {
            "error": str(exc),
            "message": str(exc),
            "alert_type": "quota",
            "thread_id": thread_id,
            "trace": trace,
        }, 403

    if not thread_id:
        if hasattr(agents_client, "create_thread"):
            thread = agents_client.create_thread()
        else:
            thread = agents_client.threads.create()
        thread_id = thread.id
        _update_chat_task(request_id, thread_id=thread_id)
        _record_trace(trace, "Starting a new conversation with the agent.", trace_callback)
    else:
        _update_chat_task(request_id, thread_id=thread_id)
        _record_trace(trace, "Continuing the conversation with the agent.", trace_callback)

    _create_user_message_with_retry(
        thread_id,
        agent_message,
        trace=trace,
        trace_callback=trace_callback,
    )
    _record_trace(trace, "Agent is understanding what you need.", trace_callback)

    if hasattr(agents_client, "create_run"):
        run = agents_client.create_run(thread_id=thread_id, agent_id=AGENT_ID)
    else:
        run = agents_client.runs.create(thread_id=thread_id, agent_id=AGENT_ID)
    _update_chat_task(request_id, thread_id=thread_id, run_id=getattr(run, "id", None))
    _record_trace(trace, "Agent is working on your request.", trace_callback)
    image_base64 = None
    chart_payload = None
    download_info = None
    last_status = run.status

    while _run_is_active(run):
        if _is_chat_task_cancelled(request_id):
            run_id = getattr(run, "id", None)
            _cancel_agent_run(thread_id, run_id)
            _record_trace(trace, "Stopping the current request.", trace_callback)
            stopped_run = _wait_for_run_to_stop(thread_id, run_id)
            if stopped_run is not None:
                run = stopped_run
            if _run_is_active(run):
                _record_trace(
                    trace,
                    "The agent is still stopping. Please wait a moment before sending again.",
                    trace_callback,
                )
                continue
            stop_started_at = _chat_task_stop_started_at(request_id)
            stop_elapsed_seconds = (
                round(time.time() - stop_started_at, 2) if stop_started_at else None
            )
            if stop_elapsed_seconds is not None:
                print(f"Agent stop completed in {stop_elapsed_seconds}s for thread {thread_id}")
            return {
                "stopped": True,
                "message": "Stopped. The agent is taking a short break before the next request.",
                "thread_id": thread_id,
                "stop_elapsed_seconds": stop_elapsed_seconds,
                "trace": ["Stopped by user."],
            }, 499
        if time.time() - started_at > RUN_TIMEOUT_SECONDS:
            error_message = f"Agent run timed out after {RUN_TIMEOUT_SECONDS} seconds."
            log_interaction(
                user_question=user_message,
                thread_id=thread_id,
                status="timeout",
                error_message=error_message,
                display_name=display_name,
                user_email=user_email,
                generated_sql=generated_sql,
                query_result_summary=error_message,
                result_row_count=result_row_count,
                response_time_seconds=time.time() - started_at,
            )
            return {
                "error": (
                    f"{error_message} "
                    "Try a simpler question first, or check the Functions terminal for a slow tool call."
                ),
                "thread_id": thread_id,
                "trace": trace,
            }, 504
        time.sleep(1)
        if hasattr(agents_client, "get_run"):
            run = agents_client.get_run(thread_id=thread_id, run_id=run.id)
        else:
            run = agents_client.runs.get(thread_id=thread_id, run_id=run.id)
        _update_chat_task(request_id, thread_id=thread_id, run_id=getattr(run, "id", None))
        if run.status != last_status:
            if run.status == "requires_action":
                _record_trace(trace, "Agent is choosing the next step.", trace_callback)
            elif run.status == "in_progress":
                _record_trace(trace, "Agent is working on your request.", trace_callback)
            last_status = run.status

        if run.status == "requires_action":
            tool_outputs = []
            for tool_call in run.required_action.submit_tool_outputs.tool_calls:
                tool_name = tool_call.function.name
                tool_args = json.loads(tool_call.function.arguments or "{}")
                if tool_name == "get_schema" and not tool_args.get("question"):
                    tool_args["question"] = agent_message
                _record_trace(trace, _tool_milestone(tool_name), trace_callback)
                if tool_name in {"execute_sql", "generate_visualization", "export_large_dataset"}:
                    raw_sql = tool_args.get("query") or tool_args.get("sql")
                    if raw_sql:
                        filtered_sql = apply_default_dimension_filters(raw_sql)
                        if "query" in tool_args:
                            tool_args["query"] = filtered_sql
                        if "sql" in tool_args:
                            tool_args["sql"] = filtered_sql
                        generated_sql = filtered_sql
                    if generated_sql:
                        _record_trace(trace, "Writing a safe read-only query.", trace_callback)

                result = dispatch_tool(tool_name, tool_args)
                _record_trace(trace, "Reviewing the results.", trace_callback)

                if tool_name == "execute_sql":
                    try:
                        result_obj = json.loads(result)
                        result_row_count = result_obj.get("row_count", result_row_count)
                        query_result_summary = result_obj.get("message") or query_result_summary
                    except Exception:
                        query_result_summary = str(result)[:1000]

                if tool_name == "generate_visualization":
                    try:
                        result_obj = json.loads(result)
                        image_base64 = result_obj.pop("image_base64", None)
                        chart_payload = result_obj.pop("plotly_json", None)
                        result = json.dumps(result_obj)
                        _record_trace(trace, "Finishing the chart.", trace_callback)
                    except Exception:
                        pass

                if tool_name == "export_large_dataset":
                    try:
                        download_info = json.loads(result)
                        _record_trace(trace, "Finishing the export details.", trace_callback)
                    except Exception:
                        pass

                tool_outputs.append({"tool_call_id": tool_call.id, "output": result})

            if hasattr(agents_client, "submit_tool_outputs_to_run"):
                run = agents_client.submit_tool_outputs_to_run(
                    thread_id=thread_id,
                    run_id=run.id,
                    tool_outputs=tool_outputs,
                )
            else:
                run = agents_client.runs.submit_tool_outputs(
                    thread_id=thread_id,
                    run_id=run.id,
                    tool_outputs=tool_outputs,
                )
            _record_trace(trace, "Agent is turning the results into an answer.", trace_callback)

    if run.status != "completed":
        error_message = _describe_failed_run(agents_client, thread_id, run)
        _record_trace(trace, "Something stopped the agent before it could finish.", trace_callback)
        interaction_id = log_interaction(
            user_question=user_message,
            thread_id=thread_id,
            status="error",
            error_message=error_message,
            display_name=display_name,
            user_email=user_email,
            generated_sql=generated_sql,
            query_result_summary=error_message,
            result_row_count=result_row_count,
            response_time_seconds=time.time() - started_at,
        )
        return {
            "error": error_message,
            "thread_id": thread_id,
            "interaction_id": interaction_id,
            "trace": trace,
        }, 500

    if hasattr(agents_client, "list_messages"):
        messages = agents_client.list_messages(thread_id=thread_id)
        last_message = messages.data[0]
    else:
        messages = list(agents_client.messages.list(thread_id=thread_id, order="desc", limit=1))
        last_message = messages[0]
    text = " ".join(
        block.text.value for block in last_message.content if block.type == "text"
    )
    text = _clean_agent_text(text)
    _record_trace(trace, "Preparing the final response.", trace_callback)

    interaction_id = log_interaction(
        user_question=user_message,
        thread_id=thread_id,
        agent_response=text,
        status="success",
        display_name=display_name,
        user_email=user_email,
        generated_sql=generated_sql,
        query_result_summary=query_result_summary,
        result_row_count=result_row_count,
        image_base64=image_base64,
        chart_json=chart_payload,
        download_info_json=download_info,
        response_time_seconds=time.time() - started_at,
    )
    quota_state = None
    try:
        quota_state = consume_reserved_quota(quota_reservation)
    except Exception as exc:
        print(f"Quota usage update failed: {exc}")
    return {
        "thread_id": thread_id,
        "interaction_id": interaction_id,
        "message": text,
        "image_base64": image_base64,
        "chart": chart_payload,
        "download_info": download_info,
        "quota": quota_state,
        "trace": trace,
    }, 200


if __name__ == "__main__":
    app.run(debug=True, use_reloader=False, port=int(os.environ.get("PORT", "5000")))
