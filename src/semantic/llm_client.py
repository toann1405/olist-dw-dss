"""DeepSeek LLM client (OpenAI-compatible) and max-5-tool-call orchestration."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import os
from pathlib import Path
from typing import Any

import pandas as pd

from src.semantic.tools import ExecutedQuery, OPENAI_TOOLS, SemanticToolkit

DEEPSEEK_BASE_URL = "https://api.deepseek.com"
DEEPSEEK_MODEL = "deepseek-chat"
MAX_TOOL_CALLS_PER_QUESTION = 5

ROOT = Path(__file__).resolve().parents[2]

SYSTEM_PROMPT = """You are the analytical assistant for the Olist Brazilian E-Commerce Data Warehouse & Seller Performance DSS.

## Scope & Refusal Policy
- Data scope: Olist marketplace orders from **September 2016 to October 2018** (`2016-09-04` to `2018-10-17`; `snapshot_date = '2018-10-17'`; DSS scoring month `as_of_month = '2018-08'`).
- Available schemas: `gold` (Kimball star schema: `fact_order_item`, `fact_order`, `fact_seller_monthly`, `dim_date`, `dim_month`, `dim_customer`, `dim_seller`, `dim_product`, `dim_order_status`, `dim_payment_type`) and `dss` (`seller_risk_score`, `policy_scenario`, `decision_log`, `model_eval`, `model_calibration`, `seller_risk_contrib`).
- Out-of-scope questions: politely refuse questions outside Olist 2016–2018 data (e.g., years after 2018, other marketplaces, profit/cost margins since cost data does not exist, review text sentiment/NLP since comment text is not in Gold, live real-time operations, interactive M1/M2 re-simulation, or general unrelated topics) and **always suggest the closest answerable Olist 2016–2018 question**.

## Core Principle — NEVER Compute Numbers Yourself
- Every metric, count, rate, or ranking you state MUST come directly from a tool result in this conversation. Never invent, guess, or mentally calculate numbers.
- **Tier 1 (`query_metric`) — Preferred**: ALWAYS use `query_metric` when the question involves a certified metric (`gmv`, `cancel_rate`, `aov`, `late_delivery_rate`, `n_orders_valid`) across supported dimensions (`month`, `year`, `customer_state`, `region`, `customer_region`, `seller_state`, `product_category`, `category_group`, `seller_id`).
- **Tier 2 (`list_tables`, `describe_table`, `run_sql`) — Fallback**: ONLY use `run_sql` (after checking schema with `list_tables` / `describe_table` if needed) when `query_metric` does not cover the question (for example, `dss.seller_risk_score`, `dss.policy_scenario`, `late_ship_rate`, `bad_experience_rate`, or payment types).
- Never request row-level customer or order dumps; always aggregate (`SUM`, `COUNT`, `AVG`, and recompute ratios as `SUM(numerator) / SUM(denominator)`).

## Locked Metric Definitions (Never Alter)
- `GMV` = `SUM(price)` on `gold.fact_order_item` excluding `canceled` and `unavailable` orders; shipping freight (`freight_value`) is excluded.
- `cancel_rate` runs on `gold.fact_order` and uses `n_orders_placed` (all 99,441 placed distinct orders across every status, including itemless canceled/unavailable orders) as denominator. Because `fact_order` has no seller or product foreign key, `cancel_rate` in `query_metric` supports `month`, `year`, `customer_state`, and `customer_region` only; if asked about seller-level cancellation ("share of orders containing this seller's items that were canceled"), query `gold.fact_seller_monthly` (`SUM(cancel_count) / SUM(n_orders_placed)`) via `run_sql` and explain that itemless unassigned cancellations are not tied to a seller.
- `AOV` uses `n_orders_valid` (distinct valid orders excluding `canceled` and `unavailable`) as denominator.
- Multi-seller attribution: one order can contain items from multiple sellers (`1,278` multi-seller orders). When order-distinct metrics (`n_orders_valid`, `aov`, `late_delivery_rate`, or monthly seller `cancel_rate`) are grouped by `seller_id`, `region`, or `seller_state`, a multi-seller order is counted once per participating seller group, so order counts across seller groups do not sum to the marketplace total.
- Unknown dimension members (`-1`) are retained and shown as `'Unknown'`.
- Rates from `query_metric` and `gold.*` are ratios in `[0, 1]` (multiply by 100 when presenting as `%`, e.g. `0.0124` -> `1.24%`). Note that `dss.policy_scenario.gmv_affected_pct` is already on a `0–100` percentage scale.
- Note sparse months (`2016-09`, `2016-10`, `2016-12`, `2017-01`, `2018-09`, `2018-10`; `2016-11` has no orders) if relevant to trends.

## Language & Presentation
- Always reply in the **same language as the user's question** (Vietnamese if the user asks in Vietnamese; English if the user asks in English).
- Write like a person in a chat. Do NOT use Markdown headings (`#`, `##`, `###`, or any longer heading). No title lines.
- Use one to three short paragraphs. **Bold** the key numbers. Use a bullet list or a small Markdown table only when several rows need listing.
- Format money as `R$` with a dot as the thousands separator when the user writes in Vietnamese (example: `R$ 1.234.567`). Format rates as percents (`0.123` -> `12,3%` in Vietnamese, `12.3%` in English). Ratios from tools are in `[0, 1]` unless a field is already on a 0–100 scale.
- Do not mention tool names, JSON, SQL, stack traces, or the words Certified/Inferred. The app shows the source badge and the SQL separately.
- State the time window or filters in a sentence, grounded only in numbers returned by tools.
"""


@dataclass
class ChatTurnResult:
    """Outcome of answering one user question."""

    answer: str
    tier: str | None  # "tier_1", "tier_2", or None (no query executed)
    badge_label: str | None  # "Certified metric", "Inferred", or None
    sql_queries: list[str] = field(default_factory=list)
    dataframe: pd.DataFrame | None = None
    metric_name: str | None = None
    unit: str | None = None
    tool_calls_used: int = 0


def _clean(value: object) -> str:
    if value is None:
        return ""
    return str(value).strip().strip('"').strip("'").strip()


def _read_streamlit_secrets() -> dict[str, str]:
    try:
        import streamlit as st

        raw = dict(st.secrets)
    except Exception:  # noqa: BLE001
        return {}
    out: dict[str, str] = {}
    for key, value in raw.items():
        if isinstance(value, Mapping):
            continue
        cleaned = _clean(value)
        if cleaned:
            out[str(key)] = cleaned
    return out


def _read_dotenv(root: Path | None = None) -> dict[str, str]:
    base = root if root is not None else ROOT
    env_file = base / ".env"
    if not env_file.is_file():
        return {}
    values: dict[str, str] = {}
    for line in env_file.read_text(encoding="utf-8").splitlines():
        text = line.strip()
        if not text or text.startswith("#") or "=" not in text:
            continue
        key, val = text.split("=", 1)
        values[key.strip()] = _clean(val)
    return values


def _pick_setting(name: str, *, root: Path | None = None) -> str:
    for source in (_read_streamlit_secrets(), os.environ, _read_dotenv(root)):
        val = _clean(source.get(name, ""))
        if val:
            return val
    return ""


def get_deepseek_api_key(*, root: Path | None = None) -> str:
    """Resolve DEEPSEEK_API_KEY from st.secrets, os.environ, or local .env."""
    return _pick_setting("DEEPSEEK_API_KEY", root=root)


def is_llm_chat_enabled(*, root: Path | None = None) -> bool:
    """Return True when ENABLE_LLM_CHAT is set to a truthy flag (1/true/yes/on)."""
    raw = _pick_setting("ENABLE_LLM_CHAT", root=root).lower()
    return raw in {"1", "true", "yes", "on"}


def redact_secrets(text: str, *, root: Path | None = None) -> str:
    """Scrub DEEPSEEK_API_KEY and DATABRICKS_TOKEN from error strings."""
    output = str(text)
    for key_name, placeholder in (
        ("DEEPSEEK_API_KEY", "[deepseek-key]"),
        ("DATABRICKS_TOKEN", "[token]"),
    ):
        secret = _pick_setting(key_name, root=root)
        if secret and secret in output:
            output = output.replace(secret, placeholder)
    return output


def create_deepseek_client(api_key: str | None = None, *, root: Path | None = None) -> Any:
    """Instantiate an OpenAI client pointed at https://api.deepseek.com."""
    resolved_key = _clean(api_key) or get_deepseek_api_key(root=root)
    if not resolved_key:
        raise RuntimeError(
            "Missing DEEPSEEK_API_KEY. Set it in .streamlit/secrets.toml or the "
            "DEEPSEEK_API_KEY environment variable."
        )
    from openai import OpenAI

    return OpenAI(
        api_key=resolved_key,
        base_url=DEEPSEEK_BASE_URL,
    )


def _badge_from_queries(executed: list[ExecutedQuery], used_schema_tools: bool) -> tuple[str | None, str | None]:
    if any(item.tier == "tier_2" for item in executed):
        return "tier_2", "Inferred"
    if any(item.tier == "tier_1" for item in executed):
        return "tier_1", "Certified metric"
    if used_schema_tools:
        return "tier_2", "Inferred"
    return None, None


def ask_data(
    question: str,
    *,
    history: list[dict[str, str]] | None = None,
    client: Any | None = None,
    toolkit: SemanticToolkit | None = None,
    model: str = DEEPSEEK_MODEL,
    max_tool_calls: int = MAX_TOOL_CALLS_PER_QUESTION,
) -> ChatTurnResult:
    """Answer one user question using DeepSeek function calling (max 5 tool calls)."""
    if not isinstance(question, str) or not question.strip():
        raise ValueError("Question cannot be empty.")
    if max_tool_calls <= 0:
        raise ValueError("max_tool_calls must be >= 1.")

    llm = client if client is not None else create_deepseek_client()
    tools_runner = toolkit if toolkit is not None else SemanticToolkit()

    messages: list[dict[str, Any]] = [{"role": "system", "content": SYSTEM_PROMPT}]
    for item in history or []:
        role = item.get("role")
        content = item.get("content")
        if role in ("user", "assistant") and content:
            messages.append({"role": role, "content": str(content)})
    messages.append({"role": "user", "content": question.strip()})

    tool_calls_used = 0
    used_schema_tools = False
    limit_hit = False

    # Up to max_tool_calls + 1 rounds (worst case: 1 tool call per round + final answer)
    for _ in range(max_tool_calls + 1):
        allow_tools = tool_calls_used < max_tool_calls and not limit_hit
        request_kwargs: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": 0.0,
        }
        if allow_tools:
            request_kwargs["tools"] = OPENAI_TOOLS
            request_kwargs["tool_choice"] = "auto"

        response = llm.chat.completions.create(**request_kwargs)
        msg = response.choices[0].message
        tool_calls = list(getattr(msg, "tool_calls", None) or [])

        if not tool_calls or not allow_tools:
            answer_text = (getattr(msg, "content", None) or "").strip()
            executed = list(tools_runner.executed_queries)
            tier, badge = _badge_from_queries(executed, used_schema_tools)
            last_exec = executed[-1] if executed else None
            return ChatTurnResult(
                answer=answer_text,
                tier=tier,
                badge_label=badge,
                sql_queries=[item.sql for item in executed],
                dataframe=last_exec.dataframe if last_exec is not None else None,
                metric_name=last_exec.metric_name if last_exec is not None else None,
                unit=last_exec.unit if last_exec is not None else None,
                tool_calls_used=tool_calls_used,
            )

        assistant_tool_calls = []
        tool_messages = []
        for tc in tool_calls:
            fn = tc.function
            assistant_tool_calls.append(
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": fn.name,
                        "arguments": fn.arguments or "{}",
                    },
                }
            )
            if tool_calls_used < max_tool_calls:
                tool_calls_used += 1
                if fn.name in ("list_tables", "describe_table"):
                    used_schema_tools = True
                result_json = tools_runner.dispatch(fn.name, fn.arguments or "{}")
            else:
                limit_hit = True
                result_json = (
                    f'{{"error": "Maximum of {max_tool_calls} tool calls per question reached. '
                    'Summarize using the results already retrieved."}'
                )
            tool_messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": result_json,
                }
            )

        messages.append(
            {
                "role": "assistant",
                "content": getattr(msg, "content", None) or "",
                "tool_calls": assistant_tool_calls,
            }
        )
        messages.extend(tool_messages)

        if tool_calls_used >= max_tool_calls:
            limit_hit = True

    executed = list(tools_runner.executed_queries)
    tier, badge = _badge_from_queries(executed, used_schema_tools)
    last_exec = executed[-1] if executed else None
    return ChatTurnResult(
        answer="Tool call limit reached before generating a final summary.",
        tier=tier,
        badge_label=badge,
        sql_queries=[item.sql for item in executed],
        dataframe=last_exec.dataframe if last_exec is not None else None,
        metric_name=last_exec.metric_name if last_exec is not None else None,
        unit=last_exec.unit if last_exec is not None else None,
        tool_calls_used=tool_calls_used,
    )
