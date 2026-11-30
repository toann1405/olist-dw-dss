"""Unit and warehouse-reconciliation tests for semantic_layer, sql_builder, guardrails, and LLM tools."""

from __future__ import annotations

from types import SimpleNamespace
import json
import subprocess
import sys
import time
from pathlib import Path

import pandas as pd
import pytest
import sqlglot

FRONT = Path(__file__).resolve().parents[1] / "frontend"
if str(FRONT) not in sys.path:
    sys.path.insert(0, str(FRONT))

from lib import db  # noqa: E402
from src.semantic.guardrails import (  # noqa: E402
    QueryTimeoutError,
    SQLGuardrailError,
    run_with_timeout,
    validate_and_rewrite_sql,
)
from src.semantic.llm_client import (  # noqa: E402
    DEEPSEEK_BASE_URL,
    DEEPSEEK_MODEL,
    MAX_TOOL_CALLS_PER_QUESTION,
    ask_data,
    get_deepseek_api_key,
    is_llm_chat_enabled,
    redact_secrets,
)
from src.semantic.sql_builder import (  # noqa: E402
    build_query,
    build_sql,
    load_semantic_layer,
)
from src.semantic.tools import SemanticToolkit  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
EXPECTED_TOTAL_GMV = 13494400.74


def _warehouse_available() -> bool:
    try:
        cfg = db.settings()
        return not db.missing_connection(cfg)
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------------------
# 1. Semantic YAML contract tests (two facts, denominators, multi-seller docs)
# ---------------------------------------------------------------------------


def test_semantic_yaml_defines_facts_metrics_and_explicit_denominators():
    layer = load_semantic_layer()
    facts = layer["facts"]
    assert "gold.fact_order_item" in facts
    assert "gold.fact_order" in facts
    assert facts["gold.fact_order"]["alias"] == "o"

    metrics = layer["metrics"]
    required_metrics = {
        "gmv",
        "cancel_rate",
        "n_orders_placed",
        "aov",
        "late_delivery_rate",
        "n_orders_valid",
    }
    assert required_metrics.issubset(metrics.keys())

    # Order-level cancellation metrics live on gold.fact_order; item metrics on fact_order_item
    assert metrics["cancel_rate"]["base_table"] == "gold.fact_order"
    assert metrics["n_orders_placed"]["base_table"] == "gold.fact_order"
    for item_metric in ("gmv", "aov", "late_delivery_rate", "n_orders_valid"):
        assert metrics[item_metric]["base_table"] == "gold.fact_order_item"

    # GMV excludes freight and canceled/unavailable orders
    assert "freight" not in metrics["gmv"]["sql_expression"].lower()
    assert "canceled" in metrics["gmv"]["sql_expression"].lower()
    assert "unavailable" in metrics["gmv"]["sql_expression"].lower()

    # Explicit denominator contrast: cancel_rate -> n_orders_placed vs AOV -> n_orders_valid
    assert metrics["cancel_rate"]["denominator"]["name"] == "n_orders_placed"
    assert metrics["aov"]["denominator"]["name"] == "n_orders_valid"
    assert metrics["cancel_rate"]["denominator"]["sql_expression"] == "COUNT(DISTINCT o.order_id)"
    assert metrics["cancel_rate"]["mandatory_filters"] == []

    # Multi-seller attribution documented on order-distinct metrics
    for key in ("n_orders_valid", "aov", "late_delivery_rate", "cancel_rate"):
        assert "seller" in metrics[key]["description"].lower()


def test_semantic_yaml_dimensions_declare_per_fact_join_paths_and_unknown_labels():
    layer = load_semantic_layer()
    dims = layer["dimensions"]
    required_dims = {
        "month",
        "year",
        "customer_state",
        "region",
        "product_category",
        "seller_id",
    }
    assert required_dims.issubset(dims.keys())
    for key, spec in dims.items():
        assert isinstance(spec.get("join_paths"), dict) and len(spec["join_paths"]) >= 1
        assert "Unknown" in spec["sql_expression"], f"{key} should render unknown member as 'Unknown'"
        for filt in spec.get("mandatory_filters") or []:
            assert "-1" not in filt


# ---------------------------------------------------------------------------
# 2. sql_builder unit tests (fact_order FROM, no <> -1, fact availability, time_range)
# ---------------------------------------------------------------------------


def test_cancel_rate_uses_fact_order_as_from_and_supports_order_dimensions():
    scalar = build_query({"metric": "cancel_rate"})
    assert scalar.base_table == "gold.fact_order"
    assert "FROM olist_catalog.gold.fact_order AS o" in scalar.sql
    assert "fact_order_item" not in scalar.sql
    assert "<> -1" not in scalar.sql
    assert "!= -1" not in scalar.sql
    assert sqlglot.parse_one(scalar.rendered_sql, read="databricks") is not None

    by_month_state = build_query(
        {
            "metric": "cancel_rate",
            "dimensions": ["month", "customer_state"],
            "time_range": ["2017-01", "2018-08"],
        }
    )
    assert "FROM olist_catalog.gold.fact_order AS o" in by_month_state.sql
    assert "fact_order_item" not in by_month_state.sql
    assert "COALESCE(d.month_key, -1) = m.month_key" in by_month_state.sql
    assert "COALESCE(o.customer_state_code, 'Unknown') AS customer_state" in by_month_state.sql
    assert "<> -1" not in by_month_state.sql


@pytest.mark.parametrize(
    "metric_name,dims",
    [
        ("gmv", []),
        ("gmv", ["month"]),
        ("gmv", ["year"]),
        ("gmv", ["customer_state"]),
        ("gmv", ["region"]),
        ("gmv", ["seller_state"]),
        ("gmv", ["product_category"]),
        ("gmv", ["category_group"]),
        ("gmv", ["seller_id"]),
        ("aov", ["region", "month"]),
        ("late_delivery_rate", ["product_category"]),
        ("n_orders_valid", ["customer_state"]),
        ("cancel_rate", ["year", "customer_state"]),
        ("n_orders_placed", ["month"]),
    ],
)
def test_no_neg_one_dimension_key_filter_in_generated_sql(metric_name: str, dims: list[str]):
    built = build_query(
        {
            "metric": metric_name,
            "dimensions": dims,
            "time_range": {"start": "2017-02", "end": "2018-08"},
        }
    )
    where_part = built.sql.split("WHERE", 1)[1] if "WHERE" in built.sql else ""
    assert "<> -1" not in where_part
    assert "!= -1" not in where_part
    assert sqlglot.parse_one(built.rendered_sql, read="databricks") is not None


@pytest.mark.parametrize(
    "unavailable_dim",
    ["product_category", "category_group", "seller_id", "region", "seller_state"],
)
def test_dimension_unavailable_for_fact_order_raises_clear_value_error(unavailable_dim: str):
    with pytest.raises(ValueError, match="not available for base fact 'gold.fact_order'"):
        build_query({"metric": "cancel_rate", "dimensions": [unavailable_dim]})

    with pytest.raises(ValueError, match="not available for base fact 'gold.fact_order'"):
        build_query({"metric": "n_orders_placed", "filters": {unavailable_dim: "x"}})


@pytest.mark.parametrize(
    "start,end,should_pass",
    [
        ("2018-03", "2018", True),        # mixed month->year (2018-03-01 .. 2018-12-31)
        ("2018", "2018-03", True),        # mixed year->month (2018-01-01 .. 2018-03-31)
        ("2017-02-15", "2018-08", True),  # mixed date->month
        ("2017-02", "2018-08", True),
        ("2018-08", "2017-02", False),    # inverted same format
        ("2019", "2018-03", False),       # inverted mixed year->month
        ("2018-05-10", "2018-04", False), # inverted mixed date->month
        ("2018-13", "2018-14", False),    # invalid month
        ("2018-02-30", "2018-03-01", False),  # invalid calendar date
    ],
)
def test_time_range_list_and_dict_share_identical_validation(
    start: str, end: str, should_pass: bool
):
    list_req = {"metric": "gmv", "time_range": [start, end]}
    dict_req = {"metric": "gmv", "time_range": {"start": start, "end": end}}

    if should_pass:
        from_list = build_query(list_req)
        from_dict = build_query(dict_req)
        assert from_list.sql == from_dict.sql
        assert from_list.params == from_dict.params
    else:
        with pytest.raises(ValueError):
            build_query(list_req)
        with pytest.raises(ValueError):
            build_query(dict_req)


def test_sql_builder_joins_product_and_seller_and_escapes_filter_literals():
    injection = "SP'); DROP TABLE gold.fact_order; --"
    built = build_query(
        {
            "metric": "late_delivery_rate",
            "dimensions": ["product_category", "seller_id"],
            "filters": {"customer_state": injection},
            "limit": 5000,
        }
    )
    assert injection not in built.sql
    assert built.params == (injection,)
    assert "INNER JOIN olist_catalog.gold.dim_product AS p" in built.sql
    assert "INNER JOIN olist_catalog.gold.dim_seller AS s" in built.sql
    assert built.sql.endswith("LIMIT 1000")
    assert len(sqlglot.parse(built.rendered_sql, read="databricks")) == 1


def test_sql_builder_rejects_unknown_metrics_dimensions_and_bad_inputs():
    with pytest.raises(ValueError, match="Unknown metric"):
        build_sql({"metric": "net_profit_margin"})
    with pytest.raises(ValueError, match="Unknown dimension"):
        build_sql({"metric": "gmv", "dimensions": ["customer_email"]})
    with pytest.raises(ValueError, match="Unknown dimension"):
        build_sql({"metric": "gmv", "filters": {"unknown_col": "x"}})
    with pytest.raises(ValueError, match="Duplicate dimension"):
        build_sql({"metric": "gmv", "dimensions": ["region", "region"]})
    with pytest.raises(ValueError, match=">= 1"):
        build_sql({"metric": "gmv", "limit": 0})


# ---------------------------------------------------------------------------
# 3. Guardrail unit tests (sqlglot AST, schemas, LIMIT 1000, timeout)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_sql",
    [
        "DROP TABLE gold.fact_order",
        "UPDATE gold.fact_order SET late_flag = 0",
        "DELETE FROM dss.decision_log WHERE policy_code = 'P0'",
        "INSERT INTO dss.decision_log VALUES ('1')",
        "CREATE TABLE gold.hacked AS SELECT 1",
        "ALTER TABLE gold.fact_order DROP COLUMN late_flag",
        "TRUNCATE TABLE gold.fact_seller_monthly",
        "SELECT COUNT(*) FROM gold.fact_order; DROP TABLE gold.fact_order",
        "SHOW TABLES IN gold",
        "DESCRIBE TABLE gold.fact_order",
    ],
)
def test_guardrails_block_ddl_dml_and_multistatement(bad_sql: str):
    with pytest.raises(SQLGuardrailError):
        validate_and_rewrite_sql(bad_sql)


@pytest.mark.parametrize(
    "disallowed_schema_sql",
    [
        "SELECT COUNT(*) FROM bronze.orders",
        "SELECT COUNT(*) FROM silver.orders",
        "SELECT COUNT(*) FROM olist_catalog.silver.order_items",
        "SELECT * FROM information_schema.tables",
        "SELECT * FROM system.billing.usage",
        "SELECT COUNT(*) FROM fact_order",
        "SELECT COUNT(*) FROM other_catalog.gold.fact_order",
    ],
)
def test_guardrails_block_other_schemas_and_catalogs(disallowed_schema_sql: str):
    with pytest.raises(SQLGuardrailError):
        validate_and_rewrite_sql(disallowed_schema_sql)


def test_guardrails_block_row_level_queries_on_order_and_customer_tables():
    with pytest.raises(SQLGuardrailError, match="Row-level queries"):
        validate_and_rewrite_sql("SELECT * FROM gold.fact_order")
    with pytest.raises(SQLGuardrailError, match="Row-level queries"):
        validate_and_rewrite_sql("SELECT order_id, price FROM gold.fact_order_item")
    with pytest.raises(SQLGuardrailError, match="Row-level queries"):
        validate_and_rewrite_sql("SELECT customer_unique_id FROM gold.dim_customer")


def test_guardrails_auto_append_and_clamp_limit_and_allow_ctes():
    no_limit = validate_and_rewrite_sql(
        "WITH m AS (SELECT year_month, SUM(gmv) AS gmv FROM gold.fact_seller_monthly GROUP BY year_month) "
        "SELECT year_month, gmv FROM m ORDER BY year_month"
    )
    assert "olist_catalog.gold.fact_seller_monthly" in no_limit
    assert no_limit.upper().endswith("LIMIT 1000")

    small_limit = validate_and_rewrite_sql(
        "SELECT policy_code, expected_bad_orders FROM dss.policy_scenario LIMIT 10"
    )
    assert "olist_catalog.dss.policy_scenario" in small_limit
    assert small_limit.upper().endswith("LIMIT 10")

    huge_limit = validate_and_rewrite_sql(
        "SELECT seller_id, p_bad FROM dss.seller_risk_score ORDER BY p_bad DESC LIMIT 99999"
    )
    assert huge_limit.upper().endswith("LIMIT 1000")


def test_describe_table_blocks_non_gold_dss_schemas():
    toolkit = SemanticToolkit(
        query_fn=lambda sql, params: pd.DataFrame(),
        catalog="olist_catalog",
        gold_schema="gold",
        dss_schema="dss",
    )
    with pytest.raises(SQLGuardrailError):
        toolkit.describe_table("bronze.orders")
    with pytest.raises(SQLGuardrailError):
        toolkit.describe_table("silver.order_reviews")
    with pytest.raises(SQLGuardrailError):
        toolkit.describe_table("fact_order")


def test_timeout_guardrail_aborts_slow_query():
    cancelled = {"called": False}

    def slow_query():
        time.sleep(0.3)
        return "never"

    with pytest.raises(QueryTimeoutError):
        run_with_timeout(
            slow_query,
            timeout_seconds=0.05,
            on_timeout=lambda: cancelled.__setitem__("called", True),
        )
    assert cancelled["called"] is True


# ---------------------------------------------------------------------------
# 4. Mocked DeepSeek LLM tool-calling tests (no real API calls)
# ---------------------------------------------------------------------------


def _mock_response(content: str = "", tool_calls: list[tuple[str, str, dict]] | None = None):
    calls = []
    for call_id, name, args in tool_calls or []:
        calls.append(
            SimpleNamespace(
                id=call_id,
                function=SimpleNamespace(name=name, arguments=json.dumps(args)),
            )
        )
    msg = SimpleNamespace(content=content, tool_calls=calls or None)
    return SimpleNamespace(choices=[SimpleNamespace(message=msg)])


class _FakeCompletions:
    def __init__(self, responses: list[SimpleNamespace]):
        self._responses = list(responses)
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return self._responses.pop(0)


def _fake_client(responses: list[SimpleNamespace]):
    completions = _FakeCompletions(responses)
    client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    return client, completions


def test_ask_data_tier_1_certified_metric_with_mocked_llm():
    client, completions = _fake_client(
        [
            _mock_response(
                tool_calls=[
                    (
                        "call_1",
                        "query_metric",
                        {
                            "metric": "gmv",
                            "dimensions": ["region"],
                            "time_range": {"start": "2018-01", "end": "2018-08"},
                        },
                    )
                ]
            ),
            _mock_response(content="Sudeste had the highest GMV (R$ 5,100,000.00)."),
        ]
    )

    def fake_warehouse(sql: str, params: tuple):
        assert "olist_catalog.gold.fact_order_item" in sql
        assert params == ("2018-01", "2018-08")
        return pd.DataFrame(
            {"region": ["Sudeste", "Sul"], "gmv": [5100000.0, 1200000.0]}
        )

    toolkit = SemanticToolkit(
        query_fn=fake_warehouse,
        catalog="olist_catalog",
        gold_schema="gold",
        dss_schema="dss",
    )
    result = ask_data("GMV by region in 2018?", client=client, toolkit=toolkit)

    assert result.tier == "tier_1"
    assert result.badge_label == "Certified metric"
    assert result.tool_calls_used == 1
    assert len(result.sql_queries) == 1
    assert "2018-01" in result.sql_queries[0]
    assert list(result.dataframe["region"]) == ["Sudeste", "Sul"]
    assert completions.calls[0]["model"] == DEEPSEEK_MODEL


def test_ask_data_tier_2_inferred_and_max_5_tool_calls():
    client, completions = _fake_client(
        [
            _mock_response(
                tool_calls=[
                    ("c1", "list_tables", {}),
                    ("c2", "describe_table", {"name": "dss.policy_scenario"}),
                    (
                        "c3",
                        "run_sql",
                        {
                            "query": "SELECT policy_code, expected_bad_orders FROM dss.policy_scenario"
                        },
                    ),
                    ("c4", "list_tables", {}),
                    ("c5", "list_tables", {}),
                    ("c6", "list_tables", {}),
                    ("c7", "list_tables", {}),
                ]
            ),
            _mock_response(content="Policy P2 achieves the lowest expected bad orders."),
        ]
    )

    executed_sql: list[str] = []

    def fake_warehouse(sql: str, params: tuple):
        executed_sql.append(sql)
        if "information_schema.tables" in sql:
            return pd.DataFrame(
                {
                    "table_schema": ["dss"],
                    "table_name": ["policy_scenario"],
                    "table_type": ["MANAGED"],
                    "comment": ["Scenarios"],
                }
            )
        if sql.startswith("DESCRIBE TABLE"):
            return pd.DataFrame(
                {
                    "col_name": ["policy_code", "expected_bad_orders"],
                    "data_type": ["string", "double"],
                    "comment": ["code", "bad orders"],
                }
            )
        return pd.DataFrame(
            {"policy_code": ["P0", "P1", "P2"], "expected_bad_orders": [420.0, 390.0, 355.0]}
        )

    toolkit = SemanticToolkit(
        query_fn=fake_warehouse,
        catalog="olist_catalog",
        gold_schema="gold",
        dss_schema="dss",
    )
    result = ask_data("Compare P0, P1, P2", client=client, toolkit=toolkit)

    assert MAX_TOOL_CALLS_PER_QUESTION == 5
    assert result.tool_calls_used == 5
    assert len(executed_sql) == 5
    assert result.tier == "tier_2"
    assert result.badge_label == "Inferred"
    assert result.sql_queries[-1].upper().endswith("LIMIT 1000")
    assert "tools" not in completions.calls[1]


# ---------------------------------------------------------------------------
# 5. Config, secret redaction, and gitignore safety tests
# ---------------------------------------------------------------------------


def test_deepseek_key_and_feature_flag_resolution_and_redaction(monkeypatch, tmp_path):
    monkeypatch.setattr("src.semantic.llm_client._read_streamlit_secrets", lambda: {})
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("ENABLE_LLM_CHAT", raising=False)

    assert get_deepseek_api_key(root=tmp_path) == ""
    assert is_llm_chat_enabled(root=tmp_path) is False
    assert DEEPSEEK_BASE_URL == "https://api.deepseek.com"

    (tmp_path / ".env").write_text(
        'DEEPSEEK_API_KEY="sk-test-dummy-000"\nENABLE_LLM_CHAT=true\n',
        encoding="utf-8",
    )
    assert get_deepseek_api_key(root=tmp_path) == "sk-test-dummy-000"
    assert is_llm_chat_enabled(root=tmp_path) is True
    scrubbed = redact_secrets("Auth failed for sk-test-dummy-000", root=tmp_path)
    assert "sk-test-dummy-000" not in scrubbed


def test_secrets_and_dotenv_remain_gitignored():
    for rel_path in (".env", ".streamlit/secrets.toml", "src/frontend/.streamlit/secrets.toml"):
        proc = subprocess.run(
            ["git", "-c", f"safe.directory={REPO_ROOT.as_posix()}", "check-ignore", "-q", "--", rel_path],
            cwd=REPO_ROOT,
            check=False,
        )
        assert proc.returncode == 0, f"{rel_path} must be gitignored"


# ---------------------------------------------------------------------------
# 6. Warehouse reconciliation tests (integration — skipped when no credentials)
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.skipif(not _warehouse_available(), reason="No Databricks SQL Warehouse credentials")
@pytest.mark.parametrize(
    "dimension",
    [
        "month",
        "year",
        "customer_state",
        "region",
        "seller_state",
        "product_category",
        "category_group",
    ],
)
def test_reconcile_gmv_across_single_dimensions(dimension: str):
    cfg = db.settings()
    built = build_query(
        {"metric": "gmv", "dimensions": [dimension], "limit": 1000},
        catalog=cfg["catalog"],
        gold_schema=cfg["gold"],
    )
    frame = db.query_uncached(built.sql, built.params)
    dim_sum = float(pd.to_numeric(frame["gmv"], errors="coerce").sum())
    assert abs(dim_sum - EXPECTED_TOTAL_GMV) < 0.05, (
        f"GMV sum over {dimension} ({dim_sum:.2f}) != {EXPECTED_TOTAL_GMV:.2f}"
    )


@pytest.mark.integration
@pytest.mark.skipif(not _warehouse_available(), reason="No Databricks SQL Warehouse credentials")
@pytest.mark.parametrize(
    "dimension",
    ["month", "year", "customer_state", "customer_region"],
)
def test_reconcile_n_orders_valid_across_additive_order_dimensions(dimension: str):
    cfg = db.settings()
    total_q = build_query(
        {"metric": "n_orders_valid"},
        catalog=cfg["catalog"],
        gold_schema=cfg["gold"],
    )
    expected_orders = int(db.query_uncached(total_q.sql, total_q.params).iloc[0]["n_orders_valid"])

    grouped_q = build_query(
        {"metric": "n_orders_valid", "dimensions": [dimension], "limit": 1000},
        catalog=cfg["catalog"],
        gold_schema=cfg["gold"],
    )
    frame = db.query_uncached(grouped_q.sql, grouped_q.params)
    dim_sum = int(pd.to_numeric(frame["n_orders_valid"], errors="coerce").sum())
    assert dim_sum == expected_orders, (
        f"n_orders_valid sum over {dimension} ({dim_sum}) != {expected_orders}"
    )


@pytest.mark.integration
@pytest.mark.skipif(not _warehouse_available(), reason="No Databricks SQL Warehouse credentials")
def test_reconcile_cancel_rate_and_n_orders_placed_on_fact_order():
    cfg = db.settings()
    placed_q = build_query(
        {"metric": "n_orders_placed"},
        catalog=cfg["catalog"],
        gold_schema=cfg["gold"],
    )
    total_placed = int(db.query_uncached(placed_q.sql, placed_q.params).iloc[0]["n_orders_placed"])
    assert total_placed == 99441

    by_year_q = build_query(
        {"metric": "n_orders_placed", "dimensions": ["year"], "limit": 1000},
        catalog=cfg["catalog"],
        gold_schema=cfg["gold"],
    )
    year_frame = db.query_uncached(by_year_q.sql, by_year_q.params)
    assert int(pd.to_numeric(year_frame["n_orders_placed"]).sum()) == 99441

    cancel_q = build_query(
        {"metric": "cancel_rate"},
        catalog=cfg["catalog"],
        gold_schema=cfg["gold"],
    )
    rate = float(db.query_uncached(cancel_q.sql, cancel_q.params).iloc[0]["cancel_rate"])
    assert abs(rate - (1234 / 99441)) < 1e-6
