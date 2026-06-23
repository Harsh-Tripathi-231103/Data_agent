import os
import re


DEFAULT_SCD_DIMENSIONS = {
    "dimcustomer",
    "dimcustomergroup",
    "dimcustomerlocation",
    "dimitem",
    "dimfacility",
    "dimchannel",
    "dimuom",
}


def apply_default_dimension_filters(query: str | None) -> str | None:
    """Apply active/current SCD dimension filters when the model misses them."""
    if not query or not isinstance(query, str):
        return query

    dimensions = _scd_dimensions()
    aliases = _dimension_aliases(query, dimensions)
    if not aliases:
        return query

    missing_conditions = []
    for alias in aliases:
        if not _has_alias_filter(query, alias, "is_deleted"):
            missing_conditions.append(f"{alias}.is_deleted = 0")
        if not _has_alias_filter(query, alias, "is_current"):
            missing_conditions.append(f"{alias}.is_current = 1")

    if not missing_conditions:
        return query

    return _append_where_conditions(query, missing_conditions)


def _scd_dimensions() -> set[str]:
    configured = os.environ.get("SCD_DIMENSION_TABLES", "").strip()
    if not configured:
        return DEFAULT_SCD_DIMENSIONS
    return {item.strip().lower() for item in configured.split(",") if item.strip()}


def _dimension_aliases(query: str, dimensions: set[str]) -> list[str]:
    aliases = []
    pattern = re.compile(
        r"\b(?:from|join)\s+(?:\[[^\]]+]\.)?(?:\[?(Dim\w+)\]?)"
        r"(?:\s+(?:as\s+)?(?!where\b|join\b|on\b|group\b|order\b|having\b)(\[?\w+\]?))?",
        re.IGNORECASE,
    )
    for match in pattern.finditer(query):
        table = match.group(1)
        if not table or table.lower() not in dimensions:
            continue
        alias = match.group(2) or table
        alias = alias.strip("[]")
        if alias and alias not in aliases:
            aliases.append(alias)
    return aliases


def _has_alias_filter(query: str, alias: str, column: str) -> bool:
    escaped_alias = re.escape(alias.strip("[]"))
    return bool(
        re.search(
            rf"(?:\b{escaped_alias}\b|\[{escaped_alias}])\s*\.\s*(?:\b{column}\b|\[{column}])",
            query,
            re.IGNORECASE,
        )
    )


def _append_where_conditions(query: str, conditions: list[str]) -> str:
    suffix = ""
    working = query.strip()
    if working.endswith(";"):
        working = working[:-1].rstrip()
        suffix = ";"

    condition_text = " AND ".join(conditions)
    keyword_match = re.search(
        r"\b(group\s+by|having|order\s+by|offset|fetch|option)\b",
        working,
        re.IGNORECASE,
    )
    insert_at = keyword_match.start() if keyword_match else len(working)
    before = working[:insert_at].rstrip()
    after = working[insert_at:].lstrip()

    if re.search(r"\bwhere\b", before, re.IGNORECASE):
        updated = f"{before} AND {condition_text}"
    else:
        updated = f"{before} WHERE {condition_text}"

    if after:
        updated = f"{updated} {after}"
    return updated + suffix
