import csv
import io
import json
import logging
import os
import re

import azure.functions as func

from shared.visual_standards import load_visual_standards


MAX_TERMS = 12
MAX_TABLES = 12
MAX_COLUMNS = 32
MAX_RULES = 18
MAX_SEARCH_RESULTS = 3
MAX_CONTENT_CHARS = 800

STOP_WORDS = {
    "about",
    "after",
    "all",
    "also",
    "and",
    "are",
    "between",
    "can",
    "could",
    "does",
    "fall",
    "for",
    "from",
    "give",
    "have",
    "how",
    "into",
    "latest",
    "list",
    "many",
    "most",
    "need",
    "over",
    "per",
    "please",
    "present",
    "show",
    "structured",
    "that",
    "the",
    "their",
    "then",
    "they",
    "this",
    "tell",
    "top",
    "total",
    "what",
    "when",
    "where",
    "which",
    "with",
    "would",
    "year",
    "you",
    "your",
}


def main(req: func.HttpRequest) -> func.HttpResponse:
    try:
        payload = _request_payload(req)
        question = str(payload.get("question") or payload.get("user_question") or "").strip()
        requested_tables = _clean_list(payload.get("table_names") or payload.get("tables") or [])
        business_terms = _clean_list(payload.get("business_terms") or payload.get("terms") or [])
        terms = _search_terms(question, business_terms, requested_tables)
        catalogue_overview = _is_catalogue_overview_request(question)
        visual_context_requested = _is_visual_context_request(question, business_terms)
    except Exception:
        return func.HttpResponse("Invalid schema context request", status_code=400)

    try:
        context = _load_context(
            terms,
            requested_tables,
            catalogue_overview,
            visual_context_requested,
        )

        return func.HttpResponse(
            json.dumps(context, separators=(",", ":")),
            mimetype="application/json",
            status_code=200,
        )
    except Exception as exc:
        logging.exception("Schema tool failed")
        return func.HttpResponse(f"Schema error: {exc}", status_code=500)


def _request_payload(req: func.HttpRequest) -> dict:
    if req.method == "GET":
        return {
            "question": req.params.get("question", ""),
            "table_names": req.params.get("table_names", ""),
            "business_terms": req.params.get("business_terms", ""),
        }
    return req.get_json() or {}


def _clean_list(value) -> list[str]:
    if isinstance(value, str):
        value = re.split(r"[,|]", value)
    if not isinstance(value, list):
        return []
    cleaned = []
    for item in value:
        text = str(item).strip()
        if text and text not in cleaned:
            cleaned.append(text)
    return cleaned


def _search_terms(question: str, business_terms: list[str], table_names: list[str]) -> list[str]:
    terms = []
    domain_terms = _domain_search_terms(question, business_terms, table_names)
    terms.extend(domain_terms)
    for value in [*business_terms, *table_names]:
        terms.extend(re.findall(r"[A-Za-z0-9_]+", value.lower()))
    terms.extend(re.findall(r"[A-Za-z0-9_]+", question.lower()))

    cleaned = []
    for term in terms:
        if len(term) < 3 or term in STOP_WORDS or term in cleaned:
            continue
        cleaned.append(term)
        if len(cleaned) == MAX_TERMS:
            break
    return cleaned


def _domain_search_terms(question: str, business_terms: list[str], table_names: list[str]) -> list[str]:
    normalized = " ".join(
        re.findall(r"[A-Za-z0-9_]+", " ".join([question, *business_terms, *table_names]).lower())
    )
    tokens = set(normalized.split())
    terms = []

    if tokens & {"item", "items", "product", "products"}:
        terms.extend(["dimitem", "item_name", "item_description", "item_id"])

    return terms


def _is_catalogue_overview_request(question: str) -> bool:
    normalized = " ".join(re.findall(r"[A-Za-z0-9_]+", question.lower()))
    table_words = {"table", "tables", "catalogue", "catalog", "context", "schema"}
    overview_words = {"available", "domain", "domains", "exist", "have", "list", "overview", "show"}
    tokens = set(normalized.split())
    return bool(tokens & table_words) and bool(tokens & overview_words)


def _is_visual_context_request(question: str, business_terms: list[str]) -> bool:
    normalized = " ".join(
        re.findall(r"[A-Za-z0-9_]+", " ".join([question, *business_terms]).lower())
    )
    visual_words = {
        "bar",
        "chart",
        "color",
        "colour",
        "graph",
        "histogram",
        "line",
        "plot",
        "trend",
        "visual",
        "visualization",
        "waterfall",
    }
    return bool(set(normalized.split()) & visual_words)


def _load_context(
    terms: list[str],
    requested_tables: list[str],
    catalogue_overview: bool,
    visual_context_requested: bool,
) -> dict:
    client = _get_search_client()
    documents = _search_context_documents(client, terms, requested_tables, catalogue_overview)

    include_search_content = catalogue_overview or os.environ.get(
        "SCHEMA_TOOL_INCLUDE_SEARCH_CONTENT", "false"
    ).lower() in {"1", "true", "yes"}
    parsed = _extract_schema_context(documents, include_search_content)
    catalogue = _dedupe_rows(parsed["schema_catalogue"], "table_name")[:MAX_TABLES]
    relevant_tables = _relevant_tables(terms, requested_tables, catalogue)
    columns = [] if catalogue_overview else _top_relevant_rows(
        _dedupe_rows(parsed["column_dictionary"], "table_name|column_name"),
        terms,
        requested_tables,
        relevant_tables,
        MAX_COLUMNS,
        "column",
    )
    rules = [] if catalogue_overview else _top_relevant_rows(
        _dedupe_rows(parsed["business_rules"], "rule_name|applies_to_table|applies_to_column"),
        terms,
        requested_tables,
        relevant_tables,
        MAX_RULES,
        "rule",
    )
    visual_standards = parsed["visual_standards"]
    if visual_context_requested:
        visual_standards.append(load_visual_standards())

    return {
        "source": f"Azure AI Search index '{_search_index_name()}' over blob schema context files",
        "data_retrieval_source": "Fabric Warehouse remains the SQL data source; this tool is schema/context only.",
        "ignored_tables": ["cxt.ai_interaction_log"],
        "mode": "catalogue_overview" if catalogue_overview else "targeted_context",
        "search_terms": terms,
        "schema_catalogue": catalogue,
        "column_dictionary": columns,
        "business_rules": rules,
        "visual_standards": visual_standards,
        "search_results": parsed["search_results"][:MAX_SEARCH_RESULTS],
        "context_counts": {
            "schema_catalogue": len(catalogue),
            "column_dictionary": len(columns),
            "business_rules": len(rules),
            "search_results": min(len(parsed["search_results"]), MAX_SEARCH_RESULTS),
        },
        "instructions": [
            "Use this Azure AI Search response as schema/context only.",
            "Continue querying Fabric Warehouse tables directly when SQL data retrieval is needed.",
            "Use only active catalogue rows and active business rules when those fields are present.",
            "Use column_dictionary business labels and descriptions to choose the correct physical columns.",
            "Apply relevant business_rules.sql_expression snippets when generating SQL.",
            "For chart requests, use visual_standards for governed chart type, color, legend, label, and formatting decisions before calling generate_visualization.",
            "Do not query cxt.ai_interaction_log for schema context.",
        ],
    }


def _get_search_client():
    from azure.core.credentials import AzureKeyCredential
    from azure.identity import DefaultAzureCredential
    from azure.search.documents import SearchClient

    endpoint = os.environ.get("AZURE_SEARCH_ENDPOINT", "").strip()
    index_name = _search_index_name()
    if not endpoint or not index_name:
        raise ValueError(
            "Set AZURE_SEARCH_ENDPOINT and AZURE_SEARCH_INDEX_NAME for schema context retrieval."
        )
    api_key = os.environ.get("AZURE_SEARCH_API_KEY", "").strip()
    credential = AzureKeyCredential(api_key) if api_key else DefaultAzureCredential()
    return SearchClient(endpoint=endpoint, index_name=index_name, credential=credential)


def _search_index_name() -> str:
    return os.environ.get("AZURE_SEARCH_INDEX_NAME", "").strip()


def _search_context_documents(
    client,
    terms: list[str],
    requested_tables: list[str],
    catalogue_overview: bool,
) -> list[dict]:
    search_text = "*" if catalogue_overview and not requested_tables else " ".join(
        [*requested_tables, *terms]
    )
    if not search_text.strip():
        search_text = "*"

    top = int(os.environ.get("AZURE_SEARCH_TOP", "25"))
    results = client.search(search_text=search_text, top=top)
    return [dict(result) for result in results]


def _extract_schema_context(documents: list[dict], include_search_content: bool = False) -> dict:
    extracted = {
        "schema_catalogue": [],
        "column_dictionary": [],
        "business_rules": [],
        "visual_standards": [],
        "search_results": [],
    }

    for document in documents:
        _classify_object(document, extracted)
        content = _document_content(document)
        if content:
            _classify_content(content, extracted)
        extracted["search_results"].append(
            _search_result_summary(document, content, include_search_content)
        )

    return extracted


def _classify_content(content: str, extracted: dict) -> None:
    parsed_json = _try_parse_json(content)
    if parsed_json is not None:
        _classify_object(parsed_json, extracted)
        return

    for row in _try_parse_csv(content):
        _classify_object(row, extracted)


def _classify_object(value, extracted: dict) -> None:
    if isinstance(value, list):
        for item in value:
            _classify_object(item, extracted)
        return

    if not isinstance(value, dict):
        return

    for key, target in (
        ("schema_catalogue", "schema_catalogue"),
        ("catalogue", "schema_catalogue"),
        ("column_dictionary", "column_dictionary"),
        ("business_rules", "business_rules"),
        ("rules", "business_rules"),
        ("visual_standards", "visual_standards"),
        ("visualization_standards", "visual_standards"),
        ("chart_rules", "visual_standards"),
    ):
        nested = value.get(key)
        if isinstance(nested, list):
            extracted[target].extend(_clean_rows(nested))
        elif target == "visual_standards" and isinstance(nested, dict):
            extracted[target].append(_clean_row(nested))

    cleaned = _clean_row(value)
    keys = set(cleaned)
    if {"brand", "semantic_colors"} <= keys or {"chart_type", "color_strategy"} & keys:
        extracted["visual_standards"].append(cleaned)
    elif {"table_name", "column_name"} <= keys:
        extracted["column_dictionary"].append(cleaned)
    elif {"rule_name", "sql_expression"} & keys:
        extracted["business_rules"].append(cleaned)
    elif "table_name" in keys:
        extracted["schema_catalogue"].append(cleaned)


def _clean_rows(rows: list[dict]) -> list[dict]:
    return [_clean_row(row) for row in rows if isinstance(row, dict)]


def _clean_row(row: dict) -> dict:
    ignored_prefixes = ("@",)
    return {
        _normalize_key(key): _json_safe(value)
        for key, value in row.items()
        if value not in (None, "") and not str(key).startswith(ignored_prefixes)
    }


def _normalize_key(key) -> str:
    return re.sub(r"[^a-z0-9_]+", "_", str(key).strip().lstrip("\ufeff").lower()).strip("_")


def _document_content(document: dict) -> str:
    content_field = os.environ.get("AZURE_SEARCH_CONTENT_FIELD", "content")
    for field in [content_field, "content", "text", "chunk", "merged_content"]:
        value = document.get(field)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _document_source(document: dict) -> str:
    source_field = os.environ.get("AZURE_SEARCH_SOURCE_FIELD", "metadata_storage_name")
    for field in [
        source_field,
        "metadata_storage_name",
        "metadata_storage_path",
        "source",
        "sourcefile",
        "filepath",
        "file_name",
    ]:
        value = document.get(field)
        if value:
            return str(value)
    return ""


def _search_result_summary(document: dict, content: str, include_content: bool = False) -> dict:
    summary = {
        "source": _document_source(document),
        "score": document.get("@search.score"),
    }
    if include_content and content:
        summary["content"] = content[:MAX_CONTENT_CHARS]
    metadata = {
        key: _json_safe(value)
        for key, value in document.items()
        if key not in {"content", "text", "chunk", "merged_content"}
        and not str(key).startswith("@search.")
    }
    if metadata:
        summary["metadata"] = metadata
    return summary


def _relevant_tables(
    terms: list[str],
    requested_tables: list[str],
    catalogue: list[dict],
) -> set[str]:
    normalized_terms = _normalized_term_set([*terms, *requested_tables])
    tables = {_normalize_identifier(table) for table in requested_tables}
    for row in catalogue:
        table_name = _normalize_identifier(row.get("table_name", ""))
        if not table_name:
            continue
        row_text = _row_text(row)
        if table_name in normalized_terms or any(term in row_text for term in normalized_terms):
            tables.add(table_name)
    return tables


def _top_relevant_rows(
    rows: list[dict],
    terms: list[str],
    requested_tables: list[str],
    relevant_tables: set[str],
    limit: int,
    row_type: str,
) -> list[dict]:
    scored = [
        (_relevance_score(row, terms, requested_tables, relevant_tables, row_type), index, row)
        for index, row in enumerate(rows)
    ]
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [row for score, _, row in scored[:limit] if score > 0 or len(scored) <= limit]


def _relevance_score(
    row: dict,
    terms: list[str],
    requested_tables: list[str],
    relevant_tables: set[str],
    row_type: str,
) -> int:
    normalized_terms = _normalized_term_set([*terms, *requested_tables])
    row_text = _row_text(row)
    table_name = _normalize_identifier(row.get("table_name") or row.get("applies_to_table") or "")
    column_name = _normalize_identifier(row.get("column_name") or row.get("applies_to_column") or "")

    score = 0
    if str(row.get("is_active", "")).lower() in {"1", "true", "yes"}:
        score += 4
    if table_name in relevant_tables:
        score += 25
    if table_name in {_normalize_identifier(table) for table in requested_tables}:
        score += 20
    if table_name == "all_dimension_tables" and row_type == "rule":
        score += 12
    if table_name == "all_tables" and row_type == "rule":
        score += 8

    for term in normalized_terms:
        if not term:
            continue
        if term == table_name or term == column_name:
            score += 30
        elif term in table_name or term in column_name:
            score += 18
        elif term in row_text:
            score += 8

    if row_type == "column":
        if str(row.get("is_join_key", "")).lower() in {"1", "true", "yes"}:
            score += 8
        if any(word in column_name for word in ("amount", "sales", "date", "status", "deleted")):
            score += 8
        if any(word in column_name for word in ("isdeleted", "deleted", "status", "iscurrent")):
            score += 28
        if table_name.startswith("fact") or table_name.startswith("fct"):
            score += 10
    elif row_type == "rule":
        rule_type = str(row.get("rule_type", "")).lower()
        if "default filter" in rule_type:
            score += 60
        if "base measure" in rule_type:
            score += 15
        if "display formatting" in rule_type:
            score += 80
        if "dollar" in row_text or "currency" in row_text:
            score += 35
        if "time intelligence" in rule_type and not _has_time_intelligence_term(normalized_terms):
            score -= 20
        try:
            score += max(0, 8 - int(str(row.get("priority", "8")).strip()))
        except Exception:
            pass

    return score


def _normalized_term_set(values: list[str]) -> set[str]:
    terms = set()
    for value in values:
        terms.update(
            _normalize_identifier(part)
            for part in re.findall(r"[A-Za-z0-9_]+", str(value).lower())
            if len(part) >= 3 and part.lower() not in STOP_WORDS
        )
    return {term for term in terms if term}


def _has_time_intelligence_term(terms: set[str]) -> bool:
    return bool(
        terms
        & {
            "mtd",
            "qtd",
            "ytd",
            "prior",
            "previous",
            "last",
            "rolling",
            "trailing",
            "month",
            "quarter",
            "yearover",
        }
    )


def _normalize_identifier(value) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value).lower())


def _row_text(row: dict) -> str:
    return _normalize_identifier(" ".join(str(value) for value in row.values()))


def _try_parse_json(content: str):
    try:
        return json.loads(content)
    except Exception:
        return None


def _try_parse_csv(content: str) -> list[dict]:
    schema_markers = {
        "table_name",
        "column_name",
        "rule_name",
        "sql_expression",
        "chart_type",
        "color_strategy",
        "visual_standard_key",
        "semantic_intent",
    }

    for delimiter in [",", "\t"]:
        try:
            text = _trim_to_header_line(content, delimiter, schema_markers)
            reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
            if not reader.fieldnames:
                continue
            normalized = {_normalize_key(name) for name in reader.fieldnames if name}
            if not normalized & schema_markers:
                continue
            return [row for row in reader]
        except Exception:
            continue
    return _try_parse_known_tabular_rows(content)


def _trim_to_header_line(content: str, delimiter: str, schema_markers: set[str]) -> str:
    lines = content.splitlines()
    for index, line in enumerate(lines):
        normalized = {_normalize_key(part) for part in line.split(delimiter) if part.strip()}
        if normalized & schema_markers:
            return "\n".join(lines[index:])
    return content


def _try_parse_known_tabular_rows(content: str) -> list[dict]:
    rows = []
    for raw_line in content.splitlines():
        parts = [part.strip() for part in raw_line.split("\t")]
        if parts and not parts[0]:
            parts = parts[1:]
        if len(parts) < 4 or not parts[0].isdigit():
            continue

        if len(parts) >= 10 and parts[2].lower() in {"fact", "dimension"}:
            rows.append(
                {
                    "id": parts[0],
                    "table_name": parts[1],
                    "table_type": parts[2],
                    "domain": parts[3],
                    "grain": parts[4] if len(parts) > 4 else "",
                    "primary_key": parts[5] if len(parts) > 5 else "",
                    "refresh_frequency": parts[6] if len(parts) > 6 else "",
                    "business_area": parts[7] if len(parts) > 7 else "",
                    "is_active": parts[8] if len(parts) > 8 else "",
                    "last_updated": parts[9] if len(parts) > 9 else "",
                }
            )
            continue

        if len(parts) >= 11 and re.match(r"^(dim|fact|fct)", parts[1], re.IGNORECASE):
            rows.append(
                {
                    "id": parts[0],
                    "table_name": parts[1],
                    "column_name": parts[2],
                    "data_type": parts[3],
                    "is_active": parts[4],
                    "is_nullable": parts[5],
                    "is_join_key": parts[6],
                    "business_label": parts[7],
                    "description": parts[8],
                    "sample_values": parts[9],
                    "related_table": parts[10],
                }
            )

    return rows


def _dedupe_rows(rows: list[dict], key_spec: str) -> list[dict]:
    keys = key_spec.split("|")
    deduped = []
    seen = set()
    for row in rows:
        key = tuple(str(row.get(part, "")).lower() for part in keys)
        if key in seen:
            continue
        deduped.append(row)
        seen.add(key)
    return deduped


def _json_safe(value):
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if isinstance(value, list):
        return [_json_safe(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    return str(value)
