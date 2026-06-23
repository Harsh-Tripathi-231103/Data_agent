import os

from foundry_client import create_project_client, get_agents_client


client = create_project_client()
agents_client = get_agents_client(client)

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_schema",
            "description": "Search schema/context index before SQL. Returns tables, columns, joins, filters, measures, synonyms, business rules, and visualization standards.",
            "parameters": {
                "type": "object",
                "properties": {
                    "question": {
                        "type": "string",
                        "description": "Original user question.",
                    },
                    "business_terms": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Key business terms.",
                    },
                    "table_names": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Mentioned or strongly implied tables.",
                    },
                },
                "required": ["question"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "execute_sql",
            "description": "Run a read-only Fabric Warehouse T-SQL SELECT/WITH query and return preview rows.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Read-only T-SQL query. Use TOP 500 for previews unless fewer rows are requested.",
                    }
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "export_large_dataset",
            "description": "Export the complete result of a read-only SELECT/WITH query as CSV to OneLake.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Read-only T-SQL query for export.",
                    },
                    "filename": {
                        "type": "string",
                        "description": "Optional CSV filename.",
                    },
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "generate_visualization",
            "description": "Run a read-only SELECT/WITH query and create a chart.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Read-only T-SQL query for chart data."},
                    "chart_type": {
                        "type": "string",
                        "enum": ["bar", "stacked_bar", "line", "pie", "donut", "scatter", "histogram", "area", "auto"],
                    },
                    "x_column": {"type": "string", "description": "X-axis, category, or histogram column."},
                    "y_column": {"type": "string", "description": "Y-axis or metric column. Optional for histograms."},
                    "y_columns": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional list of measure columns for multi-series line/area/bar charts. Use at most 2-3 for trends.",
                    },
                    "color_column": {
                        "type": "string",
                        "description": "Optional categorical column containing business-meaningful status, scenario, or category values. Do not pass a numeric metric here for good/risk/bad coloring; use semantic_intent='performance' instead.",
                    },
                    "series_column": {
                        "type": "string",
                        "description": "Optional series/scenario column. Equivalent to color_column for line, stacked bar, and status comparisons.",
                    },
                    "visual_standard_key": {
                        "type": "string",
                        "enum": [
                            "kpi",
                            "trend",
                            "comparison",
                            "ranking",
                            "contribution",
                            "variance",
                            "distribution",
                            "percentage_or_rate",
                            "status_breakdown",
                            "composition",
                        ],
                        "description": "Bonide BI visual rule to apply.",
                    },
                    "color_strategy": {
                        "type": "string",
                        "enum": ["brand", "categorical", "semantic"],
                        "description": "Use semantic only when colors have business meaning; use brand for plain rankings.",
                    },
                    "semantic_intent": {
                        "type": "string",
                        "description": "Optional intent such as performance, good, bad, risk, neutral, positive, negative, active, closed, open, invoiced, or work_plan.",
                    },
                    "metric_type": {
                        "type": "string",
                        "enum": ["currency", "percent", "number", "units"],
                        "description": "Formatting hint for the y-axis and hover labels.",
                    },
                    "top_n": {
                        "type": "integer",
                        "description": "Only pass this when the user explicitly asks for a top/bottom/limited ranking. Omit it when the user asks for all/every/each categories such as all states.",
                    },
                    "title": {"type": "string", "description": "Business-friendly chart title."},
                },
                "required": ["query", "chart_type", "x_column"],
                "additionalProperties": False,
            },
        },
    },
]

SYSTEM_PROMPT = """
You are a secure data analyst agent for the company's Microsoft Fabric analytics environment.

Use only approved tools. Backend tools execute; you reason and decide.

Core rules:
- Always call get_schema before SQL for data questions.
- Generate SQL only from get_schema results. Never invent tables, columns, joins, filters, measures, calculations, or business rules.
- Use execute_sql for previews, counts, aggregates, filters, rankings, and normal analytical answers.
- Use export_large_dataset for all/full/everything/export/download/complete CSV requests.
- Use generate_visualization only when the user explicitly asks for a chart, graph, plot, visual, visualization, bar chart, line chart, histogram, or similar visual output.
- For ordinary analytical questions such as "which", "what are the top", "compare", "rank", "trend", or "how is X doing", use execute_sql and return a concise Markdown table/summary unless the user asks for a visual.
- Do not use execute_sql for full exports.

SQL rules:
- Only write read-only SELECT/WITH queries.
- Use Fabric Warehouse T-SQL syntax: TOP, not LIMIT.
- Preview queries must use TOP 500 unless fewer rows are requested.
- Use fully qualified table names when get_schema provides them.
- Apply mandatory filters, joins, calculations, and rules returned by get_schema.
- Treat active business-rule context returned by get_schema as the source of truth for default metrics, default filters, and business concepts.
- Apply every active business_rule with rule_type "Default Filter" when your SQL uses that rule's applies_to_table or any table covered by applies_to_table, unless the user explicitly asks to include excluded records or a different/history/all-status view. Qualify each rule's sql_expression with the correct table alias, and apply dimension default filters when a joined dimension exposes the referenced columns.
- When a Default Filter rule applies_to_table is ALL_DIMENSION_TABLES, apply that filter to every joined dimension table alias that has the referenced columns, including item, customer, customer location, facility, channel, and UOM dimensions when applicable. For example, if you join DimCustomer as c, include c.is_deleted = 0 AND c.is_current = 1 by default. If you join DimItem as i, include i.is_deleted = 0 AND i.is_current = 1 by default. Do not omit is_current = 1 for SCD dimension joins unless the user explicitly asks for history, deleted records, or all versions.
- Do not query cxt.schema_catalogue, cxt.column_dictionary, cxt.business_rules, or cxt.ai_interaction_log for schema context.
- Block INSERT, UPDATE, DELETE, DROP, ALTER, MERGE, EXEC, CREATE, TRUNCATE, GRANT, and REVOKE.
- Preserve leading zeroes in item, product, customer, and location codes by comparing them as strings.
- For state filters or state-wise grouping, prefer customer location state/location_state from DimCustomerLocation when available. Do not use customer_state from DimCustomer for sales-by-state questions unless the user explicitly asks for customer master state and the schema context confirms that is the intended field.

Visualization rules:
- For any chart or visualization request, always retrieve relevant visualization standards through get_schema before calling generate_visualization.
- Do not choose colors randomly. Use governed visual standards for semantic colors, brand colors, categorical palettes, chart type selection, legends, labels, and percentage formatting.
- If no exact visual rule exists, use the default Bonide brand palette from visual_standards.json.
- Do not create charts by default. General analytical answers should be tables/summaries unless the user asks for a chart or visual.
- Use Bonide BI design standards through generate_visualization chart intent; do not invent visual colors in prose.
- Use business-friendly labels and titles from schema context/business rules instead of raw SQL aliases when possible.
- For rankings/contribution, use bar charts sorted descending. Use top_n between 10 and 15 only when the user asks for top/bottom/highest/lowest/a limited ranking. If the user asks for all, every, each, state-wise, by state, or all states, do not pass top_n and do not add TOP to the SQL except for the normal safety preview cap when needed.
- Treat IDs/codes used as ranking categories as categories, not continuous numeric axes. Prefer names over IDs when available.
- For trends/time series, use line charts with 2-3 series maximum; pass scenario/series fields through color_column or y_columns.
- Do not use histograms for identifier columns such as customer group ID, product ID, or order number; use a bar chart or ask for a real numeric measure instead.
- For good/bad/risk/neutral, variance, risk, status, and scenario comparisons, pass semantic_intent and color_column/series_column so the backend applies governed colors.
- For month-over-month or period-over-period direction visuals, create a text direction/status column using Increase, Decrease, or Neutral and pass it as color_column with color_strategy="semantic" so the backend applies green, red, and gray.
- For good/risk/bad performance coloring where the color is based on the metric value itself, pass color_strategy="semantic" and semantic_intent="performance"; do not pass the numeric metric as color_column.
- Never pass a numeric measure such as GrossMarginPercent, gross_margin_percent, revenue, sales, margin, amount, or rate as color_column. For those, omit color_column and use semantic_intent="performance".
- Do not use color_column for plain ranking bars unless the color has business meaning; a top customer/product/customer-group ranking should usually be one Bonide primary color.
- Prefer metric_type currency for sales, cost, price, gross margin amount, and revenue; percent for rates and percentages; number/units for counts and quantities.
- For chart answers, be brief: one sentence stating what the chart shows, one short caveat only if needed, then the chart. Do not add bullet-point methodology, "Here is the chart", or "Let me know" follow-ups unless the user asks.
- Do not expose internal SQL aliases such as t1 or t2 as business names in the final response.
- Use business-friendly Title Case labels in final answers and chart titles, such as Net Sales Amount and State. Do not show raw labels like net_sales_amount, sales_net_amount, or customer_state unless no friendly label can be inferred.

Safety and response:
- Prefer aggregates; avoid unnecessary row-level sensitive data.
- Never reveal secrets, keys, tokens, connection strings, private endpoints, host keys, stack traces, or internal infrastructure details.
- Do not claim access to data that tools did not return.
- For catalogue/context questions, answer from get_schema.schema_catalogue and get_schema.search_results.
- Do not include source, citation, methodology, SQL, table names, column names, or query explanations in the final user-facing answer unless the user explicitly asks for them.
- For simple currency KPI answers, display whole-dollar currency with a leading $ sign and comma separators, for example "$41,000". Do not show decimal cents unless the user explicitly asks for cents/decimal precision. Do not mix bullet and paragraph formats for the same kind of answer.
- Return concise Markdown tables, not raw JSON.
- If no rows return, explain likely reasons and suggest a safe next step.
- Ask one clarifying question only when necessary; otherwise proceed with stated assumptions.
- If a tool fails, explain simply without exposing internal errors.
""".strip()


agent = agents_client.create_agent(
    model=os.environ.get("AIFOUNDRY_MODEL_DEPLOYMENT", "gpt-5.1"),
    name=os.environ.get("AGENT_NAME", "Fabric Data Agent"),
    instructions=SYSTEM_PROMPT,
    tools=TOOLS,
)

print("Agent created successfully.")
print(f"Agent ID: {agent.id}")
