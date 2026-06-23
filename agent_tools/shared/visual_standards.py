import json
from pathlib import Path


STANDARDS_PATH = Path(__file__).with_name("visual_standards.json")


def load_visual_standards() -> dict:
    with STANDARDS_PATH.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def normalize_key(value) -> str:
    return str(value or "").strip().lower().replace("-", " ").replace("/", " ").replace(" ", "_")


def get_color_for_value(value, standards: dict | None = None) -> str | None:
    standards = standards or load_visual_standards()
    key = normalize_key(value)
    for color_group in ("status_colors", "semantic_colors"):
        color = standards.get(color_group, {}).get(key)
        if color:
            return color
    return None


def get_chart_rule(chart_intent: str | None, standards: dict | None = None) -> dict:
    standards = standards or load_visual_standards()
    if not chart_intent:
        return {}
    return standards.get("chart_rules", {}).get(normalize_key(chart_intent), {})


def default_palette(standards: dict | None = None) -> list[str]:
    standards = standards or load_visual_standards()
    return standards.get("categorical_palette", [standards["brand"]["primary"]])


def metric_type_for(name: str, explicit_metric_type: str | None = None, standards: dict | None = None) -> str:
    if explicit_metric_type:
        return normalize_key(explicit_metric_type)

    standards = standards or load_visual_standards()
    lowered = str(name or "").lower()
    for keyword in standards.get("formatting", {}).get("percent_keywords", []):
        if keyword.lower() in lowered:
            return "percent"
    for keyword in standards.get("formatting", {}).get("currency_keywords", []):
        if keyword.lower() in lowered:
            return "currency"
    return "number"


def is_identifier_column(name: str, standards: dict | None = None) -> bool:
    standards = standards or load_visual_standards()
    lowered = str(name or "").lower()
    return any(
        keyword.lower() in lowered
        for keyword in standards.get("formatting", {}).get("identifier_keywords", [])
    )


def clamp_top_n(value, rule: dict) -> int | None:
    if value in (None, ""):
        value = rule.get("top_n_default")
    if value in (None, ""):
        return None

    top_n = int(value)
    minimum = int(rule.get("top_n_min", top_n))
    maximum = int(rule.get("top_n_max", top_n))
    return max(minimum, min(maximum, top_n))
