"""SQL guardrails and execution timeout enforcement for Tier-2 queries."""

from __future__ import annotations

from collections.abc import Callable
import threading
from typing import Any

import sqlglot
from sqlglot import exp


class SQLGuardrailError(ValueError):
    """Raised when an LLM-generated SQL statement violates security or schema rules."""


class QueryTimeoutError(TimeoutError):
    """Raised when a warehouse query exceeds the allowed execution time."""


class ToolCallLimitError(RuntimeError):
    """Raised when a single question exceeds the maximum number of tool calls."""


_FORBIDDEN_NODE_NAMES = (
    "Drop",
    "Delete",
    "Update",
    "Insert",
    "Merge",
    "Create",
    "Alter",
    "AlterTable",
    "TruncateTable",
    "Command",
    "Use",
    "Set",
    "Describe",
    "Show",
    "Grant",
    "Revoke",
    "Copy",
    "LoadData",
    "Cache",
    "Uncache",
    "Refresh",
    "Analyze",
    "Kill",
    "Commit",
    "Rollback",
    "Transaction",
)

_FORBIDDEN_TYPES: tuple[type[exp.Expression], ...] = tuple(
    cls
    for name in _FORBIDDEN_NODE_NAMES
    if (cls := getattr(exp, name, None)) is not None
)

_FORBIDDEN_FUNCTIONS = frozenset(
    {
        "read_files",
        "remote_query",
        "java_method",
        "reflect",
    }
)

# Row-level order/item/customer tables must be aggregated before results go to the LLM.
_ROW_LEVEL_TABLES = frozenset(
    {
        "fact_order",
        "fact_order_item",
        "dim_customer",
    }
)


def _unwrap_select_roots(node: exp.Expression) -> list[exp.Select]:
    """Verify the statement root is a SELECT or set operation of SELECTs."""
    current = node
    while isinstance(current, exp.Subquery) and current.this is not None:
        current = current.this
    if isinstance(current, exp.Select):
        return [current]
    if isinstance(current, exp.SetOperation):
        left = _unwrap_select_roots(current.left) if current.left is not None else []
        right = _unwrap_select_roots(current.right) if current.right is not None else []
        if not left or not right:
            raise SQLGuardrailError("Only SELECT statements are allowed.")
        return left + right
    raise SQLGuardrailError(
        f"Only SELECT statements are allowed (got {type(current).__name__})."
    )


def _is_aggregated_query(selects: list[exp.Select], full_tree: exp.Expression) -> bool:
    """True when the query aggregates rows rather than returning raw row-level records."""
    if any(full_tree.find_all(exp.AggFunc)):
        return True
    for sel in selects:
        if sel.args.get("group") is not None:
            return True
        if sel.args.get("distinct") is not None:
            # Allow SELECT DISTINCT on coarse attributes (e.g. customer_state_code),
            # but reject SELECT DISTINCT * or raw order/customer identifiers.
            raw_id_cols = {"order_id", "order_item_id", "customer_unique_id", "customer_zip_prefix"}
            for proj in sel.expressions:
                if isinstance(proj, exp.Star):
                    return False
                for col in proj.find_all(exp.Column):
                    if (col.name or "").lower() in raw_id_cols:
                        return False
            return True
    return False


def validate_and_rewrite_sql(
    query: str,
    *,
    catalog: str = "olist_catalog",
    allowed_schemas: tuple[str, ...] = ("gold", "dss"),
    max_limit: int = 1000,
    allow_row_level: bool = False,
) -> str:
    """Validate SQL with sqlglot and rewrite with catalog qualification and LIMIT 1000.

    Guardrails enforced:
    1. Parse with sqlglot (Databricks/Spark dialect); reject empty or multi-statement SQL.
    2. Allow SELECT only; block all DDL/DML/administrative statements (DROP, UPDATE, etc.).
    3. Allow references to `gold` and `dss` schemas only (plus query-local CTEs).
    4. Block unaggregated row-level queries on order/item/customer tables unless explicitly overridden.
    5. Auto-append `LIMIT 1000` (or clamp any larger/non-literal LIMIT to 1000).
    """
    if not isinstance(query, str) or not query.strip():
        raise SQLGuardrailError("SQL query cannot be empty.")
    if max_limit <= 0:
        raise ValueError("max_limit must be positive.")

    try:
        parsed = sqlglot.parse(query, read="databricks")
    except Exception as exc:
        raise SQLGuardrailError(f"Invalid SQL syntax: {exc}") from exc

    statements = [stmt for stmt in parsed if stmt is not None]
    if len(statements) != 1:
        raise SQLGuardrailError("Exactly one SELECT statement is allowed per call.")

    tree = statements[0].copy()
    select_roots = _unwrap_select_roots(tree)

    for node in tree.walk():
        if _FORBIDDEN_TYPES and isinstance(node, _FORBIDDEN_TYPES):
            raise SQLGuardrailError(
                f"Forbidden SQL statement or clause: {type(node).__name__}."
            )
        if isinstance(node, exp.Select):
            if node.args.get("into") is not None:
                raise SQLGuardrailError("SELECT INTO is not allowed.")
            if node.args.get("locks"):
                raise SQLGuardrailError("Locking clauses (FOR UPDATE) are not allowed.")
        if isinstance(node, exp.Anonymous):
            fn_name = (node.name or "").lower()
            if fn_name in _FORBIDDEN_FUNCTIONS:
                raise SQLGuardrailError(f"Function {fn_name!r} is not allowed.")

    cte_names = {
        cte.alias_or_name.lower()
        for cte in tree.find_all(exp.CTE)
        if cte.alias_or_name
    }
    allowed_set = {schema.lower() for schema in allowed_schemas}
    touched_tables: set[str] = set()

    for table in tree.find_all(exp.Table):
        tbl_name = (table.name or "").strip()
        tbl_db = (table.db or "").strip()
        tbl_cat = (table.catalog or "").strip()

        if not tbl_db and not tbl_cat and tbl_name.lower() in cte_names:
            continue

        if not tbl_db:
            raise SQLGuardrailError(
                f"Table {tbl_name!r} must specify an allowed schema ({', '.join(allowed_schemas)})."
            )
        if tbl_db.lower() not in allowed_set:
            raise SQLGuardrailError(
                f"Schema {tbl_db!r} is blocked. Allowed schemas: {', '.join(allowed_schemas)}."
            )
        if tbl_cat:
            if tbl_cat.lower() != catalog.lower():
                raise SQLGuardrailError(
                    f"Catalog {tbl_cat!r} is blocked. Expected {catalog!r}."
                )
        else:
            table.set("catalog", exp.to_identifier(catalog))

        touched_tables.add(tbl_name.lower())

    if not touched_tables:
        raise SQLGuardrailError(
            "Query must read from at least one table in the gold or dss schema."
        )

    if not allow_row_level and (touched_tables & _ROW_LEVEL_TABLES):
        if not _is_aggregated_query(select_roots, tree):
            blocked = ", ".join(sorted(touched_tables & _ROW_LEVEL_TABLES))
            raise SQLGuardrailError(
                f"Row-level queries on {blocked} are not allowed. "
                "Use aggregate functions (SUM, COUNT, AVG, etc.) and GROUP BY."
            )

    existing_limit = tree.args.get("limit")
    if existing_limit is None:
        tree = tree.limit(max_limit)
    else:
        limit_expr = existing_limit.expression
        keep_existing = False
        if isinstance(limit_expr, exp.Literal) and limit_expr.is_int:
            try:
                val = int(limit_expr.this)
                keep_existing = 0 <= val <= max_limit
            except (TypeError, ValueError):
                keep_existing = False
        if not keep_existing:
            tree.set("limit", exp.Limit(expression=exp.Literal.number(max_limit)))

    return tree.sql(dialect="databricks")


def run_with_timeout(
    fn: Callable[..., Any],
    *args: Any,
    timeout_seconds: float = 30.0,
    on_timeout: Callable[[], None] | None = None,
    **kwargs: Any,
) -> Any:
    """Execute `fn` with a hard wall-clock timeout without blocking on hung worker threads."""
    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive.")

    outcome: dict[str, Any] = {}

    def _target() -> None:
        try:
            outcome["result"] = fn(*args, **kwargs)
        except BaseException as exc:  # noqa: BLE001
            outcome["error"] = exc

    worker = threading.Thread(target=_target, daemon=True)
    worker.start()
    worker.join(timeout=timeout_seconds)

    if worker.is_alive():
        if on_timeout is not None:
            try:
                on_timeout()
            except Exception:  # noqa: BLE001
                pass
        raise QueryTimeoutError(
            f"SQL execution timed out after {timeout_seconds:.1f} seconds."
        )

    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("result")
