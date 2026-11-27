"""Function-calling tools for Tier-1 semantic metrics and Tier-2 guarded SQL."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
import json
import math
import re
from typing import Any

import pandas as pd

from src.semantic.guardrails import (
    QueryTimeoutError,
    SQLGuardrailError,
    run_with_timeout,
    validate_and_rewrite_sql,
)
from src.semantic.sql_builder import build_query, load_semantic_layer

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
DEFAULT_TIMEOUT_SECONDS = 30.0
DEFAULT_MAX_LLM_ROWS = 50


@dataclass(frozen=True)
class ExecutedQuery:
    """Metadata and result DataFrame captured for UI display."""

    tool_name: str
    tier: str  # "tier_1" ("Certified metric") or "tier_2" ("Inferred")
    sql: str
    dataframe: pd.DataFrame
    metric_name: str | None = None
    unit: str | None = None


OPENAI_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "query_metric",
            "description": (
                "Tier 1 (Preferred — Certified metric). Query one locked Olist warehouse metric "
                "from semantic_layer.yaml so you never compute numbers yourself. "
                "Supported metrics: "
                "'gmv' (SUM(price) on fact_order_item excluding canceled/unavailable, no freight), "
                "'cancel_rate' (canceled/unavailable orders on fact_order divided by n_orders_placed = ALL 99,441 placed orders including itemless cancellations; supports month, year, customer_state, customer_region), "
                "'n_orders_placed' (all placed distinct orders on fact_order across every status), "
                "'aov' (GMV divided by n_orders_valid = valid orders excluding canceled/unavailable), "
                "'late_delivery_rate' (late orders / eligible delivered orders), "
                "'n_orders_valid' (distinct valid orders on fact_order_item). "
                "Multi-seller note: when order-level counts/rates on fact_order_item are grouped by "
                "seller_id, region, or seller_state, multi-seller orders count once per participating seller group. "
                "Supported dimensions: 'month' (YYYY-MM), 'year', 'customer_state' (2-letter UF), "
                "'customer_region' (buyer IBGE region), 'region' (seller IBGE region, fact_order_item only), "
                "'seller_state' (seller 2-letter UF, fact_order_item only), 'product_category' (English category, fact_order_item only), "
                "'category_group' (8 macro groups, fact_order_item only), 'seller_id' (fact_order_item only)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "metric": {
                        "type": "string",
                        "enum": [
                            "gmv",
                            "cancel_rate",
                            "n_orders_placed",
                            "aov",
                            "late_delivery_rate",
                            "n_orders_valid",
                        ],
                        "description": "Certified metric key from semantic_layer.yaml (one metric per call).",
                    },
                    "dimensions": {
                        "type": "array",
                        "items": {
                            "type": "string",
                            "enum": [
                                "month",
                                "year",
                                "customer_state",
                                "region",
                                "customer_region",
                                "seller_state",
                                "product_category",
                                "category_group",
                                "seller_id",
                            ],
                        },
                        "description": "Zero or more dimensions to GROUP BY.",
                    },
                    "filters": {
                        "type": "object",
                        "description": (
                            "Optional dimension filters, e.g. {'customer_state': 'SP'} or "
                            "{'region': ['Sudeste', 'Sul']}."
                        ),
                    },
                    "time_range": {
                        "type": "object",
                        "properties": {
                            "start": {
                                "type": "string",
                                "description": "Inclusive start in YYYY, YYYY-MM, or YYYY-MM-DD format.",
                            },
                            "end": {
                                "type": "string",
                                "description": "Inclusive end in YYYY, YYYY-MM, or YYYY-MM-DD format.",
                            },
                        },
                        "description": "Optional purchase-date range (2016-09 to 2018-10).",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 1000,
                        "description": "Max grouped rows to return (default 100, max 1000).",
                    },
                },
                "required": ["metric"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_tables",
            "description": (
                "List available tables and views in the 'gold' and 'dss' schemas only. "
                "Use before describe_table / run_sql when Tier 1 query_metric does not cover the question."
            ),
            "parameters": {
                "type": "object",
                "properties": {},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "describe_table",
            "description": (
                "Inspect column names, types, and comments for a table in the 'gold' or 'dss' "
                "schema (e.g. 'gold.fact_seller_monthly' or 'dss.seller_risk_score'). "
                "Never returns row-level data."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Schema-qualified table name such as 'gold.fact_order' or 'dss.policy_scenario'.",
                    },
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_sql",
            "description": (
                "Tier 2 fallback (Inferred). Execute a read-only aggregated Spark/Databricks SELECT "
                "query on 'gold.*' or 'dss.*' ONLY when query_metric cannot answer the question. "
                "Guardrails: SELECT only, gold/dss schemas only, aggregate functions/GROUP BY required "
                "on order/item/customer tables, LIMIT 1000 auto-appended."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Single SELECT SQL statement referencing gold.* or dss.* tables.",
                    },
                },
                "required": ["query"],
            },
        },
    },
]


def _json_safe(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return None
        return round(value, 6)
    if isinstance(value, (int, str, bool)):
        return value
    try:
        if pd.isna(value):
            return None
    except TypeError:
        pass
    return str(value)


def _frame_to_llm_rows(frame: pd.DataFrame, max_rows: int) -> tuple[list[dict[str, Any]], bool]:
    """Convert an aggregated DataFrame into bounded JSON records for the LLM."""
    if frame is None or frame.empty:
        return [], False
    truncated = len(frame) > max_rows
    head = frame.head(max_rows)
    records: list[dict[str, Any]] = []
    for raw_row in head.to_dict(orient="records"):
        records.append({str(col): _json_safe(val) for col, val in raw_row.items()})
    return records, truncated


def _default_warehouse_executor(
    sql_text: str,
    params: tuple[Any, ...] = (),
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
) -> pd.DataFrame:
    """Run a warehouse query with cursor cancellation on timeout."""
    from src.frontend.lib import db

    cfg = db.settings()
    missing = db.missing_connection(cfg)
    if missing:
        raise RuntimeError("Missing warehouse settings: " + ", ".join(missing))

    from databricks import sql as dbsql

    holder: dict[str, Any] = {}

    def _run() -> pd.DataFrame:
        conn = dbsql.connect(
            server_hostname=cfg["host"],
            http_path=cfg["http_path"],
            access_token=cfg["token"],
        )
        holder["conn"] = conn
        try:
            cursor = conn.cursor()
            holder["cursor"] = cursor
            try:
                if params:
                    cursor.execute(sql_text, params)
                else:
                    cursor.execute(sql_text)
                rows = cursor.fetchall()
                cols = (
                    [str(item[0]).lower() for item in cursor.description]
                    if cursor.description
                    else []
                )
                return pd.DataFrame(rows, columns=cols)
            finally:
                cursor.close()
        finally:
            conn.close()

    def _cancel() -> None:
        cur = holder.get("cursor")
        if cur is not None:
            try:
                cur.cancel()
            except Exception:  # noqa: BLE001
                pass
        conn = holder.get("conn")
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    return run_with_timeout(_run, timeout_seconds=timeout_seconds, on_timeout=_cancel)


def _parse_table_reference(
    name: str,
    *,
    catalog: str,
    allowed_schemas: tuple[str, ...],
) -> tuple[str, str]:
    if not isinstance(name, str) or not name.strip():
        raise SQLGuardrailError("Table name cannot be empty.")
    cleaned = name.strip().replace("`", "")
    parts = [part.strip() for part in cleaned.split(".")]
    allowed_map = {schema.lower(): schema for schema in allowed_schemas}

    if len(parts) == 2:
        schema_part, table_part = parts
    elif len(parts) == 3:
        cat_part, schema_part, table_part = parts
        if cat_part.lower() != catalog.lower():
            raise SQLGuardrailError(
                f"Catalog {cat_part!r} is blocked. Expected {catalog!r}."
            )
    else:
        raise SQLGuardrailError(
            f"Table name {name!r} must be written as 'gold.<table>' or 'dss.<table>'."
        )

    if not _IDENT_RE.match(schema_part) or not _IDENT_RE.match(table_part):
        raise SQLGuardrailError(f"Invalid table identifier {name!r}.")
    if schema_part.lower() not in allowed_map:
        raise SQLGuardrailError(
            f"Schema {schema_part!r} is blocked. Allowed schemas: {', '.join(allowed_schemas)}."
        )
    return allowed_map[schema_part.lower()], table_part


class SemanticToolkit:
    """Executes validated LLM tool calls and tracks executed SQL + DataFrames."""

    def __init__(
        self,
        *,
        query_fn: Callable[[str, tuple[Any, ...]], pd.DataFrame] | None = None,
        catalog: str | None = None,
        gold_schema: str | None = None,
        dss_schema: str | None = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        max_llm_rows: int = DEFAULT_MAX_LLM_ROWS,
    ) -> None:
        layer = load_semantic_layer()
        defaults = layer.get("defaults") or {}
        if catalog is None or gold_schema is None or dss_schema is None:
            try:
                from src.frontend.lib import db

                cfg = db.settings()
                catalog = catalog or cfg["catalog"]
                gold_schema = gold_schema or cfg["gold"]
                dss_schema = dss_schema or cfg["dss"]
            except Exception:  # noqa: BLE001
                pass
        self.catalog = catalog or str(defaults.get("catalog", "olist_catalog"))
        self.gold_schema = gold_schema or str(defaults.get("gold_schema", "gold"))
        self.dss_schema = dss_schema or str(defaults.get("dss_schema", "dss"))
        self.timeout_seconds = float(timeout_seconds)
        self.max_llm_rows = int(max_llm_rows)
        self._query_fn = query_fn
        self.executed_queries: list[ExecutedQuery] = []

    @property
    def allowed_schemas(self) -> tuple[str, str]:
        return (self.gold_schema, self.dss_schema)

    def _execute_sql(self, sql_text: str, params: tuple[Any, ...] = ()) -> pd.DataFrame:
        if self._query_fn is None:
            return _default_warehouse_executor(
                sql_text, params, timeout_seconds=self.timeout_seconds
            )
        return run_with_timeout(
            self._query_fn,
            sql_text,
            params,
            timeout_seconds=self.timeout_seconds,
        )

    def query_metric(
        self,
        metric: str,
        dimensions: list[str] | None = None,
        filters: dict[str, Any] | None = None,
        time_range: dict[str, Any] | list[Any] | str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        built = build_query(
            {
                "metric": metric,
                "dimensions": dimensions or [],
                "filters": filters or {},
                "time_range": time_range,
                "limit": limit,
            },
            catalog=self.catalog,
            gold_schema=self.gold_schema,
        )
        frame = self._execute_sql(built.sql, built.params)
        self.executed_queries.append(
            ExecutedQuery(
                tool_name="query_metric",
                tier="tier_1",
                sql=built.rendered_sql,
                dataframe=frame,
                metric_name=built.metric_name,
                unit=built.unit,
            )
        )
        rows, truncated = _frame_to_llm_rows(frame, self.max_llm_rows)
        return {
            "tier": "tier_1",
            "label": "Certified metric",
            "metric": built.metric_key,
            "metric_name": built.metric_name,
            "unit": built.unit,
            "denominator_note": built.denominator_note,
            "dimensions": list(built.dimensions),
            "row_count": int(len(frame)),
            "rows_truncated_for_llm": truncated,
            "rows": rows,
        }

    def list_tables(self) -> dict[str, Any]:
        sql_text = (
            f"SELECT table_schema, table_name, table_type, comment "
            f"FROM {self.catalog}.information_schema.tables "
            f"WHERE table_schema IN (?, ?) "
            f"ORDER BY table_schema, table_name"
        )
        frame = self._execute_sql(sql_text, (self.gold_schema, self.dss_schema))
        tables: list[dict[str, Any]] = []
        for row in frame.to_dict(orient="records"):
            tables.append(
                {
                    "schema": _json_safe(row.get("table_schema")),
                    "table": _json_safe(row.get("table_name")),
                    "qualified_name": f"{row.get('table_schema')}.{row.get('table_name')}",
                    "type": _json_safe(row.get("table_type")),
                    "comment": _json_safe(row.get("comment")),
                }
            )
        return {
            "catalog": self.catalog,
            "allowed_schemas": list(self.allowed_schemas),
            "tables": tables,
        }

    def describe_table(self, name: str) -> dict[str, Any]:
        schema_name, table_name = _parse_table_reference(
            name,
            catalog=self.catalog,
            allowed_schemas=self.allowed_schemas,
        )
        sql_text = f"DESCRIBE TABLE {self.catalog}.{schema_name}.{table_name}"
        frame = self._execute_sql(sql_text, ())
        columns: list[dict[str, Any]] = []
        for row in frame.to_dict(orient="records"):
            col_name = str(row.get("col_name") or "").strip()
            if not col_name or col_name.startswith("#"):
                break
            columns.append(
                {
                    "name": col_name,
                    "type": _json_safe(row.get("data_type")),
                    "comment": _json_safe(row.get("comment")),
                }
            )
        return {
            "table": f"{schema_name}.{table_name}",
            "columns": columns,
        }

    def run_sql(self, query: str) -> dict[str, Any]:
        safe_sql = validate_and_rewrite_sql(
            query,
            catalog=self.catalog,
            allowed_schemas=self.allowed_schemas,
            max_limit=1000,
            allow_row_level=False,
        )
        frame = self._execute_sql(safe_sql, ())
        self.executed_queries.append(
            ExecutedQuery(
                tool_name="run_sql",
                tier="tier_2",
                sql=safe_sql,
                dataframe=frame,
            )
        )
        rows, truncated = _frame_to_llm_rows(frame, self.max_llm_rows)
        return {
            "tier": "tier_2",
            "label": "Inferred",
            "sql_executed": safe_sql,
            "row_count": int(len(frame)),
            "rows_truncated_for_llm": truncated,
            "rows": rows,
        }

    def dispatch(self, tool_name: str, raw_arguments: str | dict[str, Any]) -> str:
        """Execute a tool call by name and return a JSON payload string for the LLM."""
        try:
            if isinstance(raw_arguments, str):
                args = json.loads(raw_arguments) if raw_arguments.strip() else {}
            elif isinstance(raw_arguments, dict):
                args = dict(raw_arguments)
            else:
                args = {}

            if tool_name == "query_metric":
                payload = self.query_metric(
                    metric=args.get("metric", ""),
                    dimensions=args.get("dimensions"),
                    filters=args.get("filters"),
                    time_range=args.get("time_range"),
                    limit=args.get("limit"),
                )
            elif tool_name == "list_tables":
                payload = self.list_tables()
            elif tool_name == "describe_table":
                payload = self.describe_table(name=args.get("name", ""))
            elif tool_name == "run_sql":
                payload = self.run_sql(query=args.get("query", ""))
            else:
                payload = {"error": f"Unknown tool {tool_name!r}."}
        except (ValueError, SQLGuardrailError, QueryTimeoutError, RuntimeError) as exc:
            payload = {"error": str(exc)}
        return json.dumps(payload, ensure_ascii=False)
