"""Build validated Spark/Databricks SQL from semantic_layer.yaml requests."""

from __future__ import annotations

import calendar
from dataclasses import dataclass
import datetime
from functools import lru_cache
import json
from pathlib import Path
import re
from typing import Any

import yaml

SEMANTIC_YAML_PATH = Path(__file__).resolve().parent / "semantic_layer.yaml"
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_YEAR_RE = re.compile(r"^\d{4}$")
_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_DATE_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$")

_ALLOWED_OPS = {"=", "!=", "<>", "in", "not in", ">=", "<=", ">", "<"}


@dataclass(frozen=True)
class BuiltQuery:
    """Validated Tier-1 query with bound `?` parameters and display SQL."""

    sql: str
    params: tuple[Any, ...]
    rendered_sql: str
    metric_key: str
    metric_name: str
    base_table: str
    unit: str
    dimensions: tuple[str, ...]
    denominator_note: str


@lru_cache(maxsize=4)
def _load_cached_yaml(resolved_path: str) -> dict[str, Any]:
    raw = Path(resolved_path).read_text(encoding="utf-8")
    loaded = yaml.safe_load(raw)
    if not isinstance(loaded, dict):
        raise ValueError("semantic_layer.yaml must parse to a mapping")
    return loaded


def load_semantic_layer(path: Path | str | None = None) -> dict[str, Any]:
    """Load semantic_layer.yaml (cached by path)."""
    target = Path(path).resolve() if path is not None else SEMANTIC_YAML_PATH.resolve()
    return _load_cached_yaml(str(target))


def _resolve_metric(metric_input: Any, semantic: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    if not isinstance(metric_input, str) or not metric_input.strip():
        raise ValueError("Request 'metric' must be a non-empty string.")
    token = metric_input.strip()
    metrics = semantic.get("metrics") or {}
    if token in metrics:
        return token, metrics[token]
    lowered = token.lower()
    if lowered in metrics:
        return lowered, metrics[lowered]
    for key, spec in metrics.items():
        aliases = [str(item).lower() for item in (spec.get("aliases") or [])]
        if lowered == str(spec.get("name", "")).lower() or lowered in aliases:
            return key, spec
    allowed = ", ".join(sorted(metrics.keys()))
    raise ValueError(f"Unknown metric {token!r}. Allowed metrics: {allowed}")


def _resolve_dimension(dim_input: Any, semantic: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    if not isinstance(dim_input, str) or not dim_input.strip():
        raise ValueError("Each dimension name must be a non-empty string.")
    token = dim_input.strip()
    dims = semantic.get("dimensions") or {}
    if token in dims:
        return token, dims[token]
    lowered = token.lower()
    if lowered in dims:
        return lowered, dims[lowered]
    allowed = ", ".join(sorted(dims.keys()))
    raise ValueError(f"Unknown dimension {token!r}. Allowed dimensions: {allowed}")


def _join_path_for_fact(
    dim_key: str,
    dim_spec: dict[str, Any],
    base_fact_name: str,
    metric_key: str,
) -> list[dict[str, Any]]:
    """Return the join list for `base_fact_name`, raising ValueError if unsupported."""
    join_paths = dim_spec.get("join_paths")
    if isinstance(join_paths, dict):
        if base_fact_name not in join_paths:
            supported = sorted(join_paths.keys())
            extra_hint = ""
            if base_fact_name == "gold.fact_order" and dim_key in {
                "seller_id",
                "region",
                "seller_state",
            }:
                extra_hint = (
                    " Order-level metrics on gold.fact_order include itemless orders with no "
                    "seller; for seller-assigned monthly cancellation, query "
                    "gold.fact_seller_monthly via run_sql."
                )
            raise ValueError(
                f"Dimension {dim_key!r} is not available for base fact {base_fact_name!r} "
                f"(metric {metric_key!r}). Supported facts for {dim_key!r}: {supported}."
                f"{extra_hint}"
            )
        return list(join_paths[base_fact_name] or [])

    # Backward-compatible fallback if a custom test YAML uses single `join_path`
    if "join_path" in dim_spec:
        return list(dim_spec.get("join_path") or [])

    raise ValueError(f"Dimension {dim_key!r} does not define join_paths.")


def _coerce_value(value: Any, value_type: str) -> Any:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"Filter value cannot be {value!r}.")
    if value_type == "int":
        if isinstance(value, str) and value.strip().lower() == "unknown":
            return "Unknown"
        try:
            return int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Expected integer filter value, got {value!r}") from exc
    return str(value)


def _literal(value: Any) -> str:
    """Format a bound value for human-readable SQL display only."""
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, float)):
        return str(value)
    escaped = str(value).replace("'", "''")
    return f"'{escaped}'"


def render_sql(sql: str, params: tuple[Any, ...] | list[Any] = ()) -> str:
    """Substitute `?` placeholders for display/inspection only (never executed directly)."""
    values = tuple(params or ())
    pieces = sql.split("?")
    if len(pieces) != len(values) + 1:
        raise ValueError("Placeholder count does not match bound parameters.")
    out: list[str] = []
    for piece, value in zip(pieces, values):
        out.append(piece)
        out.append(_literal(value))
    out.append(pieces[-1])
    return "".join(out)


def _add_join(
    joins_by_key: dict[str, str],
    join_spec: dict[str, Any],
    catalog: str,
    gold_schema: str,
) -> None:
    key = str(join_spec["key"])
    if key in joins_by_key:
        return
    join_type = str(join_spec.get("join_type", "INNER JOIN")).strip()
    table = str(join_spec["table"]).format(catalog=catalog, gold=gold_schema)
    alias = str(join_spec["alias"]).strip()
    raw_on = join_spec.get("on") or join_spec.get("on_clause") or join_spec.get(True)
    if not raw_on:
        raise ValueError(f"Join spec {key!r} is missing an 'on' condition.")
    on_clause = str(raw_on).strip()
    joins_by_key[key] = f"{join_type} {table} AS {alias} ON {on_clause}"


def _add_unique(items: list[str], clause: str) -> None:
    cleaned = " ".join(clause.strip().split())
    if cleaned and cleaned not in items:
        items.append(cleaned)


def _apply_filter_entry(
    dim_key: str,
    dim_spec: dict[str, Any],
    op: str,
    raw_value: Any,
    where_clauses: list[str],
    params: list[Any],
) -> None:
    norm_op = " ".join(str(op).strip().lower().split())
    if norm_op not in _ALLOWED_OPS:
        raise ValueError(f"Unsupported filter operator {op!r} on dimension {dim_key!r}.")
    select_expr = str(dim_spec["sql_expression"]).strip()
    filter_expr = str(dim_spec.get("filter_expression") or select_expr).strip()
    value_type = str(dim_spec.get("value_type", "string"))

    if norm_op in ("in", "not in"):
        if not isinstance(raw_value, (list, tuple, set)) or not raw_value:
            raise ValueError(f"Filter '{dim_key} {norm_op.upper()}' expects a non-empty list.")
        coerced = [_coerce_value(item, value_type) for item in raw_value]
        expr = select_expr if any(item == "Unknown" for item in coerced) else filter_expr
        if expr == select_expr and value_type == "int":
            coerced = [str(item) for item in coerced]
        placeholders = ", ".join("?" for _ in coerced)
        sql_op = "IN" if norm_op == "in" else "NOT IN"
        where_clauses.append(f"{expr} {sql_op} ({placeholders})")
        params.extend(coerced)
        return

    if isinstance(raw_value, (list, tuple, set)):
        if norm_op != "=":
            raise ValueError(f"Scalar operator {op!r} on {dim_key!r} cannot take a list.")
        if not raw_value:
            raise ValueError(f"Filter list for {dim_key!r} cannot be empty.")
        coerced = [_coerce_value(item, value_type) for item in raw_value]
        expr = select_expr if any(item == "Unknown" for item in coerced) else filter_expr
        if expr == select_expr and value_type == "int":
            coerced = [str(item) for item in coerced]
        placeholders = ", ".join("?" for _ in coerced)
        where_clauses.append(f"{expr} IN ({placeholders})")
        params.extend(coerced)
        return

    sql_op = "<>" if norm_op in ("!=", "<>") else norm_op.upper()
    coerced_one = _coerce_value(raw_value, value_type)
    expr = select_expr if coerced_one == "Unknown" else filter_expr
    where_clauses.append(f"{expr} {sql_op} ?")
    params.append(coerced_one)


def _token_date_span(bound: Any) -> tuple[datetime.date, datetime.date]:
    """Parse a YYYY, YYYY-MM, or YYYY-MM-DD token into its inclusive calendar [start, end] dates."""
    text = str(bound).strip()
    if _YEAR_RE.match(text):
        year = int(text)
        return datetime.date(year, 1, 1), datetime.date(year, 12, 31)
    if _MONTH_RE.match(text):
        year_s, month_s = text.split("-", 1)
        year, month = int(year_s), int(month_s)
        last_day = calendar.monthrange(year, month)[1]
        return datetime.date(year, month, 1), datetime.date(year, month, last_day)
    if _DATE_RE.match(text):
        year_s, month_s, day_s = text.split("-", 2)
        try:
            exact = datetime.date(int(year_s), int(month_s), int(day_s))
        except ValueError as exc:
            raise ValueError(
                f"Invalid calendar date in time_range: {bound!r}."
            ) from exc
        return exact, exact
    raise ValueError(
        f"Invalid time_range value {bound!r}. Use YYYY, YYYY-MM, or YYYY-MM-DD."
    )


def _validate_time_bounds(start: Any, end: Any) -> None:
    """Shared validator used by both sequence and dict time_range inputs."""
    start_span = None if start in (None, "") else _token_date_span(start)
    end_span = None if end in (None, "") else _token_date_span(end)
    if start_span is not None and end_span is not None:
        # Range [start, end] is non-empty iff the earliest day of `start` <= latest day of `end`
        if start_span[0] > end_span[1]:
            raise ValueError(f"time_range start {start!r} is after end {end!r}.")


def _apply_time_bound(
    bound: Any,
    operator: str,
    base_fact_name: str,
    metric_key: str,
    joins_by_key: dict[str, str],
    where_clauses: list[str],
    params: list[Any],
    semantic: dict[str, Any],
    catalog: str,
    gold_schema: str,
) -> None:
    if bound is None or bound == "":
        return
    _token_date_span(bound)
    text = str(bound).strip()
    if _YEAR_RE.match(text):
        year_dim = semantic["dimensions"]["year"]
        for join_spec in _join_path_for_fact("year", year_dim, base_fact_name, metric_key):
            _add_join(joins_by_key, join_spec, catalog, gold_schema)
        where_clauses.append(f"d.year {operator} ?")
        params.append(int(text))
        return
    if _MONTH_RE.match(text):
        month_dim = semantic["dimensions"]["month"]
        for join_spec in _join_path_for_fact("month", month_dim, base_fact_name, metric_key):
            _add_join(joins_by_key, join_spec, catalog, gold_schema)
        for mandatory in month_dim.get("mandatory_filters") or []:
            _add_unique(where_clauses, mandatory)
        where_clauses.append(f"m.year_month {operator} ?")
        params.append(text)
        return
    if _DATE_RE.match(text):
        year_dim = semantic["dimensions"]["year"]
        for join_spec in _join_path_for_fact("year", year_dim, base_fact_name, metric_key):
            _add_join(joins_by_key, join_spec, catalog, gold_schema)
        where_clauses.append(f"d.full_date {operator} CAST(? AS DATE)")
        params.append(text)
        return


def _parse_time_range(
    time_range: Any,
    base_fact_name: str,
    metric_key: str,
    joins_by_key: dict[str, str],
    where_clauses: list[str],
    params: list[Any],
    semantic: dict[str, Any],
    catalog: str,
    gold_schema: str,
) -> None:
    if time_range is None or time_range == {} or time_range == [] or time_range == "":
        return
    if isinstance(time_range, (int, str)) and not isinstance(time_range, bool):
        _apply_time_bound(
            time_range,
            "=",
            base_fact_name,
            metric_key,
            joins_by_key,
            where_clauses,
            params,
            semantic,
            catalog,
            gold_schema,
        )
        return
    if isinstance(time_range, (list, tuple)):
        if len(time_range) != 2:
            raise ValueError("Sequence time_range must have exactly [start, end].")
        start, end = time_range
        _validate_time_bounds(start, end)
        _apply_time_bound(
            start,
            ">=",
            base_fact_name,
            metric_key,
            joins_by_key,
            where_clauses,
            params,
            semantic,
            catalog,
            gold_schema,
        )
        _apply_time_bound(
            end,
            "<=",
            base_fact_name,
            metric_key,
            joins_by_key,
            where_clauses,
            params,
            semantic,
            catalog,
            gold_schema,
        )
        return
    if isinstance(time_range, dict):
        allowed_keys = {"start", "end", "from", "to", "month_from", "month_to", "year"}
        unknown = set(time_range.keys()) - allowed_keys
        if unknown:
            raise ValueError(f"Unsupported time_range keys: {sorted(unknown)}")
        if time_range.get("year") is not None:
            _apply_time_bound(
                time_range["year"],
                "=",
                base_fact_name,
                metric_key,
                joins_by_key,
                where_clauses,
                params,
                semantic,
                catalog,
                gold_schema,
            )
        start = (
            time_range.get("start")
            if time_range.get("start") is not None
            else time_range.get("from", time_range.get("month_from"))
        )
        end = (
            time_range.get("end")
            if time_range.get("end") is not None
            else time_range.get("to", time_range.get("month_to"))
        )
        _validate_time_bounds(start, end)
        _apply_time_bound(
            start,
            ">=",
            base_fact_name,
            metric_key,
            joins_by_key,
            where_clauses,
            params,
            semantic,
            catalog,
            gold_schema,
        )
        _apply_time_bound(
            end,
            "<=",
            base_fact_name,
            metric_key,
            joins_by_key,
            where_clauses,
            params,
            semantic,
            catalog,
            gold_schema,
        )
        return
    raise ValueError(f"Unsupported time_range format: {type(time_range).__name__}")


def build_query(
    request: dict[str, Any] | str,
    *,
    catalog: str | None = None,
    gold_schema: str | None = None,
    semantic: dict[str, Any] | None = None,
) -> BuiltQuery:
    """Validate `{metric, dimensions, filters, time_range, limit}` and build a SQL query."""
    if isinstance(request, str):
        try:
            payload = json.loads(request)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON request: {exc}") from exc
    elif isinstance(request, dict):
        payload = dict(request)
    else:
        raise ValueError("Request must be a dict or JSON string.")

    allowed_fields = {"metric", "dimensions", "filters", "time_range", "limit"}
    extra_fields = set(payload.keys()) - allowed_fields
    if extra_fields:
        raise ValueError(f"Unknown request fields: {sorted(extra_fields)}")

    layer = semantic if semantic is not None else load_semantic_layer()
    defaults = layer.get("defaults") or {}
    cat = catalog or str(defaults.get("catalog", "olist_catalog"))
    gold = gold_schema or str(defaults.get("gold_schema", "gold"))
    if not _IDENT_RE.match(cat) or not _IDENT_RE.match(gold):
        raise ValueError("Invalid catalog or gold_schema identifier.")

    metric_key, metric_spec = _resolve_metric(payload.get("metric"), layer)

    raw_dims = payload.get("dimensions")
    if raw_dims is None:
        raw_dims = []
    if not isinstance(raw_dims, (list, tuple)):
        raise ValueError("Request 'dimensions' must be a list of dimension names.")

    resolved_dims: list[tuple[str, dict[str, Any]]] = []
    seen_dims: set[str] = set()
    for item in raw_dims:
        dim_key, dim_spec = _resolve_dimension(item, layer)
        if dim_key in seen_dims:
            raise ValueError(f"Duplicate dimension {dim_key!r} in request.")
        seen_dims.add(dim_key)
        resolved_dims.append((dim_key, dim_spec))

    base_fact_name = str(metric_spec["base_table"])
    fact_spec = (layer.get("facts") or {}).get(base_fact_name)
    if not fact_spec:
        raise ValueError(f"Base table {base_fact_name!r} is missing from semantic_layer.yaml.")

    base_from = (
        f"FROM {str(fact_spec['table']).format(catalog=cat, gold=gold)} "
        f"AS {fact_spec['alias']}"
    )
    joins_by_key: dict[str, str] = {}
    for join_spec in fact_spec.get("base_joins") or []:
        _add_join(joins_by_key, join_spec, cat, gold)

    where_clauses: list[str] = []
    params: list[Any] = []
    for mandatory in metric_spec.get("mandatory_filters") or []:
        _add_unique(where_clauses, mandatory)

    select_parts: list[str] = []
    group_parts: list[str] = []
    for dim_key, dim_spec in resolved_dims:
        join_list = _join_path_for_fact(dim_key, dim_spec, base_fact_name, metric_key)
        for join_spec in join_list:
            _add_join(joins_by_key, join_spec, cat, gold)
        for mandatory in dim_spec.get("mandatory_filters") or []:
            _add_unique(where_clauses, mandatory)
        expr = str(dim_spec["sql_expression"]).strip()
        select_parts.append(f"{expr} AS {dim_key}")
        group_parts.append(expr)

    raw_filters = payload.get("filters")
    if raw_filters is not None:
        if isinstance(raw_filters, dict):
            for filter_dim_raw, filter_val in raw_filters.items():
                if filter_val is None:
                    continue
                f_key, f_spec = _resolve_dimension(filter_dim_raw, layer)
                join_list = _join_path_for_fact(f_key, f_spec, base_fact_name, metric_key)
                for join_spec in join_list:
                    _add_join(joins_by_key, join_spec, cat, gold)
                for mandatory in f_spec.get("mandatory_filters") or []:
                    _add_unique(where_clauses, mandatory)
                if isinstance(filter_val, dict):
                    if "value" not in filter_val:
                        raise ValueError(f"Filter dict on {f_key!r} must include 'value'.")
                    op = str(filter_val.get("op", "="))
                    _apply_filter_entry(f_key, f_spec, op, filter_val["value"], where_clauses, params)
                else:
                    _apply_filter_entry(f_key, f_spec, "=", filter_val, where_clauses, params)
        elif isinstance(raw_filters, list):
            for entry in raw_filters:
                if not isinstance(entry, dict) or "dimension" not in entry or "value" not in entry:
                    raise ValueError(
                        "List filters must contain dicts with 'dimension' and 'value'."
                    )
                if entry["value"] is None:
                    continue
                f_key, f_spec = _resolve_dimension(entry["dimension"], layer)
                join_list = _join_path_for_fact(f_key, f_spec, base_fact_name, metric_key)
                for join_spec in join_list:
                    _add_join(joins_by_key, join_spec, cat, gold)
                for mandatory in f_spec.get("mandatory_filters") or []:
                    _add_unique(where_clauses, mandatory)
                op = str(entry.get("op", "="))
                _apply_filter_entry(f_key, f_spec, op, entry["value"], where_clauses, params)
        else:
            raise ValueError("Request 'filters' must be a dict or list of filter dicts.")

    _parse_time_range(
        payload.get("time_range"),
        base_fact_name,
        metric_key,
        joins_by_key,
        where_clauses,
        params,
        layer,
        cat,
        gold,
    )

    default_limit = int(defaults.get("default_limit", 100))
    max_limit = int(defaults.get("max_limit", 1000))
    raw_limit = payload.get("limit")
    if raw_limit is None:
        limit = 1 if not resolved_dims else default_limit
    else:
        if isinstance(raw_limit, bool):
            raise ValueError("Request 'limit' must be a positive integer.")
        try:
            limit = int(raw_limit)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Request 'limit' must be an integer, got {raw_limit!r}") from exc
        if limit <= 0:
            raise ValueError("Request 'limit' must be >= 1.")
        limit = min(limit, max_limit)

    metric_expr = " ".join(str(metric_spec["sql_expression"]).strip().split())
    select_parts.append(f"{metric_expr} AS {metric_key}")

    lines = [
        "SELECT",
        "  " + ",\n  ".join(select_parts),
        base_from,
    ]
    for join_clause in joins_by_key.values():
        lines.append(join_clause)
    if where_clauses:
        lines.append("WHERE " + "\n  AND ".join(where_clauses))
    if group_parts:
        lines.append("GROUP BY " + ", ".join(group_parts))
        all_time = all(bool(spec.get("is_time")) for _, spec in resolved_dims)
        first_is_time = bool(resolved_dims[0][1].get("is_time"))
        if all_time:
            order_cols = ", ".join(key for key, _ in resolved_dims)
            lines.append(f"ORDER BY {order_cols} ASC")
        elif first_is_time and len(resolved_dims) > 1:
            lines.append(f"ORDER BY {resolved_dims[0][0]} ASC, {metric_key} DESC")
        else:
            lines.append(f"ORDER BY {metric_key} DESC")
    lines.append(f"LIMIT {limit}")

    sql = "\n".join(lines)
    bound_params = tuple(params)
    rendered = render_sql(sql, bound_params)

    return BuiltQuery(
        sql=sql,
        params=bound_params,
        rendered_sql=rendered,
        metric_key=metric_key,
        metric_name=str(metric_spec.get("name", metric_key)),
        base_table=base_fact_name,
        unit=str(metric_spec.get("unit", "")),
        dimensions=tuple(key for key, _ in resolved_dims),
        denominator_note=str(metric_spec.get("denominator_note", "")),
    )


def build_sql(
    request: dict[str, Any] | str,
    *,
    catalog: str | None = None,
    gold_schema: str | None = None,
    semantic: dict[str, Any] | None = None,
) -> str:
    """Build and return the rendered SQL string for a validated semantic request."""
    return build_query(
        request,
        catalog=catalog,
        gold_schema=gold_schema,
        semantic=semantic,
    ).rendered_sql
