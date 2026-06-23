import base64
import json
import logging
import re

import azure.functions as func
import pandas as pd
import plotly.express as px
import plotly.io as pio

from shared.db import get_connection, validate_select_query
from shared.visual_standards import (
    clamp_top_n,
    default_palette,
    get_chart_rule,
    get_color_for_value,
    is_identifier_column,
    load_visual_standards,
    metric_type_for,
)


def main(req: func.HttpRequest) -> func.HttpResponse:
    try:
        body = req.get_json()
        query = (body.get("query") or body.get("sql") or "").strip()
        validate_select_query(query)
        chart_type = str(body.get("chart_type", "bar")).lower()
        x_column = body.get("x_column", "")
        y_column = body.get("y_column", "")
        y_columns = body.get("y_columns") or []
        if isinstance(y_columns, str):
            y_columns = [item.strip() for item in y_columns.split(",") if item.strip()]
        title = body.get("title", "Query Results")
        color_column = body.get("color_column") or body.get("series_column")
        visual_standard_key = body.get("visual_standard_key") or body.get("chart_intent")
        color_strategy = str(body.get("color_strategy", "")).lower()
        semantic_intent = body.get("semantic_intent")
        if not color_strategy and _looks_like_semantic_request(body, title):
            color_strategy = "semantic"
        if not semantic_intent and color_strategy == "semantic":
            semantic_intent = "performance"
        metric_type = body.get("metric_type")
        top_n = body.get("top_n")
    except ValueError as exc:
        return func.HttpResponse(str(exc), status_code=403)
    except Exception:
        return func.HttpResponse("Invalid JSON body", status_code=400)

    if not x_column:
        return func.HttpResponse("Missing required field: x_column", status_code=400)

    try:
        standards = load_visual_standards()
        chart_rule = get_chart_rule(visual_standard_key, standards)
        resolved_chart_type = _resolve_chart_type(chart_type, chart_rule)

        if resolved_chart_type == "histogram" and is_identifier_column(x_column, standards):
            return func.HttpResponse(
                f"Histogram is not appropriate for identifier column '{x_column}'. Use a bar chart with a real measure instead.",
                status_code=400,
            )

        conn = get_connection(timeout=60)
        df = pd.read_sql(query, conn)
        conn.close()

        if df.empty:
            return func.HttpResponse(
                json.dumps({"error": "Query returned no rows. Cannot generate chart."}),
                mimetype="application/json",
                status_code=200,
            )

        y_value = y_columns or y_column or None
        df = _prepare_dataframe(df, resolved_chart_type, x_column, y_value, top_n, chart_rule)
        color_column = _prepare_semantic_color_column(
            df,
            color_column,
            y_value,
            semantic_intent,
            color_strategy,
        )
        color_map = _color_map(df, color_column, semantic_intent, standards, color_strategy)
        palette = default_palette(standards)

        labels = _business_labels(df.columns)
        fig = _build_chart(
            df=df,
            chart_type=resolved_chart_type,
            x_column=x_column,
            y_value=y_value,
            title=title,
            color_column=color_column,
            color_map=color_map,
            palette=palette,
            labels=labels,
        )
        _apply_bonide_layout(fig, standards, y_value, metric_type, labels, x_column)

        image_base64 = None
        output_format = "png"
        try:
            image_bytes = pio.to_image(fig, format="png", width=1200, height=700, scale=2)
            image_base64 = base64.b64encode(image_bytes).decode("utf-8")
        except Exception as exc:
            output_format = "interactive_plotly"
            logging.warning("PNG chart export skipped; returning Plotly chart JSON only: %s", exc)

        return func.HttpResponse(
            json.dumps(
                {
                    "image_base64": image_base64,
                    "plotly_json": json.loads(fig.to_json()),
                    "format": output_format,
                    "row_count": len(df),
                    "chart_type": resolved_chart_type,
                    "visual_standard_key": visual_standard_key,
                    "color_strategy": color_strategy or "default",
                    "title": title,
                }
            ),
            mimetype="application/json",
        )
    except KeyError as exc:
        return func.HttpResponse(
            f"Column not found: {exc}. Check x_column, y_column, y_columns, and color_column aliases.",
            status_code=400,
        )
    except Exception as exc:
        logging.exception("Visualization generation failed")
        return func.HttpResponse(f"Viz error: {exc}", status_code=500)


def _resolve_chart_type(chart_type: str, chart_rule: dict) -> str:
    preferred = str(chart_rule.get("preferred_chart", "")).lower()
    if chart_type in {"auto", "standard", ""} and preferred:
        return preferred.split("_or_")[0]
    if chart_type in {"stacked_bar", "stacked bar"}:
        return "stacked_bar"
    if chart_type in {"donut", "doughnut"}:
        return "donut"
    return chart_type


def _looks_like_semantic_request(body: dict, title: str) -> bool:
    haystack = " ".join(
        str(value or "")
        for value in [
            body.get("semantic_intent"),
            body.get("color_strategy"),
            body.get("visual_standard_key"),
            body.get("chart_intent"),
            title,
        ]
    ).lower()
    return any(word in haystack for word in ("good", "risk", "bad", "performance", "semantic"))


def _prepare_dataframe(df, chart_type, x_column, y_value, top_n, chart_rule):
    if chart_rule.get("sort") == "descending" and y_value:
        sort_column = y_value[0] if isinstance(y_value, list) else y_value
        if sort_column in df.columns:
            df = df.sort_values(sort_column, ascending=False)

    if chart_type in {"bar", "stacked_bar"} or chart_rule.get("preferred_chart") == "bar":
        limit = clamp_top_n(top_n, chart_rule) if chart_rule and top_n not in (None, "") else None
        if limit:
            df = df.head(limit)

    return df


def _color_map(df, color_column, semantic_intent, standards, color_strategy):
    if color_strategy == "brand" or (not color_column and not semantic_intent):
        return None

    values = []
    if color_column and color_column in df.columns:
        values.extend(df[color_column].dropna().unique().tolist())
    if semantic_intent:
        values.append(semantic_intent)

    mapped = {
        str(value): get_color_for_value(value, standards)
        for value in values
        if get_color_for_value(value, standards)
    }
    return mapped or None


def _prepare_semantic_color_column(df, color_column, y_value, semantic_intent, color_strategy):
    if color_strategy != "semantic":
        return color_column

    y_column = y_value[0] if isinstance(y_value, list) and y_value else y_value
    semantic_words = str(semantic_intent or "").lower()
    wants_performance = any(word in semantic_words for word in ("good", "risk", "bad", "performance"))
    color_is_numeric = (
        color_column in df.columns
        and pd.api.types.is_numeric_dtype(df[color_column])
    )
    color_matches_metric = color_column and y_column and str(color_column).lower() == str(y_column).lower()
    metric_like_color = color_column and any(
        word in str(color_column).lower()
        for word in ("margin", "percent", "percentage", "rate", "sales", "revenue", "amount", "cost")
    )

    if not y_column or y_column not in df.columns:
        return color_column

    if color_column and not color_is_numeric and not color_matches_metric and not metric_like_color:
        df[color_column] = df[color_column].astype(str)
        return color_column

    if wants_performance or color_is_numeric or color_matches_metric or metric_like_color or not color_column:
        df["Performance"] = df[y_column].apply(_performance_band)
        return "Performance"

    return color_column


def _performance_band(value):
    try:
        number = float(value)
    except Exception:
        return "neutral"

    # Gross margin percent is expected as a ratio. If the query returns 25 for
    # 25%, normalize it so thresholds still behave.
    if abs(number) > 1:
        number = number / 100

    if number >= 0.30:
        return "good"
    if number >= 0.15:
        return "risk"
    return "bad"


def _build_chart(df, chart_type, x_column, y_value, title, color_column, color_map, palette, labels):
    color_arg = color_column if color_column in df.columns else None
    common = {
        "title": title,
        "color": color_arg,
        "color_discrete_map": color_map,
        "color_discrete_sequence": palette,
        "labels": labels,
    }

    if chart_type == "line":
        return px.line(df, x=x_column, y=y_value, markers=True, **common)
    if chart_type == "pie":
        return px.pie(df, names=x_column, values=y_value, title=title, color=x_column, color_discrete_map=color_map, color_discrete_sequence=palette, labels=labels)
    if chart_type == "donut":
        fig = px.pie(df, names=x_column, values=y_value, title=title, color=x_column, color_discrete_map=color_map, color_discrete_sequence=palette, hole=0.45, labels=labels)
        return fig
    if chart_type == "scatter":
        return px.scatter(df, x=x_column, y=y_value, **common)
    if chart_type == "histogram":
        return px.histogram(df, x=x_column, title=title, color_discrete_sequence=palette, labels=labels)
    if chart_type == "area":
        return px.area(df, x=x_column, y=y_value, **common)
    if chart_type == "stacked_bar":
        fig = px.bar(df, x=x_column, y=y_value, barmode="stack", **common)
        return fig

    fig = px.bar(df, x=x_column, y=y_value, **common)
    if not color_arg:
        fig.update_traces(marker_color=palette[0])
    return fig


def _apply_bonide_layout(fig, standards, y_value, explicit_metric_type, labels, x_column):
    brand = standards.get("brand", {})
    y_name = y_value[0] if isinstance(y_value, list) and y_value else y_value
    resolved_metric_type = metric_type_for(str(y_name or ""), explicit_metric_type, standards)
    y_tickformat = None
    hoverformat = None
    if resolved_metric_type == "percent":
        y_tickformat = ".0%"
        hoverformat = ".1%"
    elif resolved_metric_type == "currency":
        y_tickformat = "$,.0f"
        hoverformat = "$,.2f"

    fig.update_layout(
        template="plotly_white",
        paper_bgcolor=brand.get("background", "#FFFFFF"),
        plot_bgcolor=brand.get("background", "#FFFFFF"),
        font_family="Arial",
        font_color=brand.get("text", "#111827"),
        title_font_size=20,
        title_font_color=brand.get("text", "#111827"),
        margin=dict(l=60, r=60, t=80, b=60),
        legend_title_text="",
    )
    fig.update_xaxes(showgrid=False, zeroline=False, title_font_color=brand.get("muted_text", "#6B7280"))
    fig.update_yaxes(
        showgrid=False,
        zeroline=False,
        title_font_color=brand.get("muted_text", "#6B7280"),
        tickformat=y_tickformat,
    )
    if x_column:
        fig.update_xaxes(title_text=labels.get(x_column, _human_label(x_column)))
    if y_name:
        fig.update_yaxes(title_text=labels.get(y_name, _human_label(y_name)))
    if hoverformat:
        fig.update_traces(hovertemplate="%{x}<br>%{y:" + hoverformat + "}<extra></extra>")


def _business_labels(columns) -> dict:
    return {column: _human_label(column) for column in columns}


def _human_label(value) -> str:
    text = str(value or "").strip()
    if not text:
        return text

    replacements = {
        "sales_net_amount": "Net Sales Amount",
        "net_sales_amount": "Net Sales Amount",
        "net_sales": "Net Sales",
        "state": "State",
        "customer_state": "State",
        "customerlocationstate": "Customer Location State",
        "item_name": "Item Name",
        "item_description": "Item Description",
        "item_id": "Item ID",
        "invoice_year": "Year",
        "year": "Year",
        "netsalesamount": "Net Sales Amount",
    }
    key = text.lower().replace(" ", "_")
    if key in replacements:
        return replacements[key]
    compact_key = key.replace("_", "")
    if compact_key in replacements:
        return replacements[compact_key]

    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", text)
    words = spaced.replace("_", " ").replace("-", " ").split()
    acronyms = {"id": "ID", "sku": "SKU", "upc": "UPC", "ytd": "YTD", "mtd": "MTD"}
    return " ".join(acronyms.get(word.lower(), word.capitalize()) for word in words)
