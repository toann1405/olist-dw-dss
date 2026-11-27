"""Ask the data — bilingual natural-language analytics grounded in Gold/DSS SQL."""

from __future__ import annotations

from html import escape
import re
import sys
from pathlib import Path
from typing import Any

FRONT = Path(__file__).resolve().parents[1]
ROOT = FRONT.parents[1]
for _path in (str(ROOT), str(FRONT)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from lib.ui import INK, LATE, NAVY, REVIEW, fmt_brl, fmt_int, fmt_pct, style_fig
from src.semantic.llm_client import (
    ask_data,
    get_deepseek_api_key,
    redact_secrets,
)

_TIME_COLS = {"month", "year", "year_month", "quarter", "full_date"}
_EXAMPLE_QUESTIONS = (
    "GMV và số đơn hợp lệ theo vùng năm 2018 là bao nhiêu?",
    "Compare monthly AOV and cancel_rate in 2018.",
    "Top 10 product categories by GMV across 2016–2018.",
    "Tỷ lệ giao trễ (late_delivery_rate) theo bang khách hàng cao nhất ở đâu?",
)


def _escape_currency_dollars(text: str) -> str:
    """Prevent Streamlit KaTeX from treating pairs of `R$` as inline LaTeX math."""
    return re.sub(r"R\$(?=\s*\d)", r"R\\$", text)


def _tier_badge_html(tier: str | None, label: str | None) -> str:
    if not label:
        return ""
    if tier == "tier_1":
        bg, fg = "#e4eeed", REVIEW
    else:
        bg, fg = "#fef3c7", "#b45309"
    return (
        f"<span style='background:{bg};color:{fg};padding:3px 10px;"
        f"border-radius:999px;font-size:0.82rem;font-weight:600;"
        f"display:inline-block;margin-bottom:6px'>{escape(label)}</span>"
    )


def _infer_value_kind(col_name: str, unit: str | None) -> str:
    lowered = col_name.lower()
    if unit == "BRL" or lowered in {"gmv", "aov", "items_value", "payment_total"}:
        return "brl"
    if unit == "ratio" or lowered.endswith("_rate") or lowered in {"p_bad"}:
        return "pct"
    if lowered.endswith("_pct"):
        return "pct_points"
    return "num"


def _format_table_for_display(frame: pd.DataFrame, unit: str | None) -> pd.DataFrame:
    shown = frame.copy()
    for col in shown.columns:
        if col.lower() in _TIME_COLS or not pd.api.types.is_numeric_dtype(shown[col]):
            shown[col] = shown[col].where(shown[col].notna(), "Unknown")
            continue
        kind = _infer_value_kind(col, unit if len(shown.columns) <= 2 else None)
        if kind == "brl":
            shown[col] = shown[col].map(lambda v: fmt_brl(v, compact=False))
        elif kind == "pct":
            shown[col] = shown[col].map(fmt_pct)
        elif kind == "pct_points":
            shown[col] = shown[col].map(
                lambda v: "—" if pd.isna(v) else f"{float(v):.1f}%"
            )
    return shown


def _build_auto_chart(
    frame: pd.DataFrame,
    unit: str | None,
    metric_name: str | None,
) -> go.Figure | None:
    if frame is None or len(frame) < 2 or len(frame.columns) < 2:
        return None

    work = frame.copy()
    dim_cols = [
        col
        for col in work.columns
        if col.lower() in _TIME_COLS or not pd.api.types.is_numeric_dtype(work[col])
    ]
    num_cols = [
        col
        for col in work.columns
        if col not in dim_cols and pd.api.types.is_numeric_dtype(work[col])
    ]
    if not num_cols:
        for col in work.columns[1:]:
            converted = pd.to_numeric(work[col], errors="coerce")
            if converted.notna().any():
                work[col] = converted
                num_cols.append(col)
        dim_cols = [col for col in work.columns if col not in num_cols]

    if not dim_cols or not num_cols:
        return None

    x_col = dim_cols[0]
    y_col = num_cols[0]
    if len(dim_cols) >= 2:
        labels = work[dim_cols[0]].astype(str) + " · " + work[dim_cols[1]].astype(str)
    else:
        labels = work[x_col].astype(str)

    values = pd.to_numeric(work[y_col], errors="coerce")
    if values.notna().sum() < 2:
        return None

    kind = _infer_value_kind(y_col, unit)
    y_title = metric_name or y_col
    if kind == "pct" and "%" not in y_title:
        y_title = f"{y_title} (%)"
    elif kind == "brl" and "R$" not in y_title:
        y_title = f"{y_title} (R$)"

    is_time = x_col.lower() in _TIME_COLS
    fig = go.Figure()
    if is_time:
        fig.add_scatter(
            x=labels,
            y=values,
            mode="lines+markers",
            name=y_title,
            line=dict(color=NAVY, width=2),
            marker=dict(color=NAVY, size=7),
        )
        fig.update_xaxes(title=x_col, type="category")
        if kind == "pct":
            fig.update_yaxes(title=y_title, tickformat=".1%")
        elif kind == "brl":
            fig.update_yaxes(title=y_title, tickprefix="R$ ", tickformat=",.0f")
        else:
            fig.update_yaxes(title=y_title)
        return style_fig(fig, f"{metric_name or y_col} by {x_col}", legend=False)

    top = work.assign(_label=labels, _val=values).dropna(subset=["_val"]).head(20)
    top = top.iloc[::-1]
    fig.add_bar(
        x=top["_val"],
        y=top["_label"],
        orientation="h",
        name=y_title,
        marker_color=LATE if kind == "pct" else NAVY,
    )
    fig.update_layout(height=max(280, 30 * len(top) + 110), margin_l=140)
    fig.update_yaxes(title=x_col, type="category", automargin=True)
    if kind == "pct":
        fig.update_xaxes(title=y_title, tickformat=".1%")
    elif kind == "brl":
        fig.update_xaxes(title=y_title, tickprefix="R$ ", tickformat=",.0f")
    else:
        fig.update_xaxes(title=y_title)
    return style_fig(fig, f"{metric_name or y_col} by {x_col}", legend=False)


def _render_turn_artifacts(turn: dict[str, Any], index: int) -> None:
    badge_html = _tier_badge_html(turn.get("tier"), turn.get("badge_label"))
    if badge_html:
        st.markdown(badge_html, unsafe_allow_html=True)

    answer = turn.get("answer") or ""
    if answer:
        st.markdown(_escape_currency_dollars(answer))

    frame: pd.DataFrame | None = turn.get("dataframe")
    unit: str | None = turn.get("unit")
    metric_name: str | None = turn.get("metric_name")

    if isinstance(frame, pd.DataFrame) and not frame.empty:
        if len(frame) == 1 and len(frame.columns) == 1:
            col_name = str(frame.columns[0])
            raw_val = frame.iloc[0, 0]
            kind = _infer_value_kind(col_name, unit)
            if kind == "brl":
                formatted = fmt_brl(raw_val, compact=False)
            elif kind == "pct":
                formatted = fmt_pct(raw_val)
            elif pd.api.types.is_integer_dtype(frame[col_name]):
                formatted = fmt_int(raw_val)
            else:
                formatted = str(raw_val)
            st.metric(label=metric_name or col_name, value=formatted)

        fig = _build_auto_chart(frame, unit, metric_name)
        if fig is not None:
            st.plotly_chart(fig, width="stretch", key=f"ask_chart_{index}")

        st.dataframe(
            _format_table_for_display(frame, unit),
            width="stretch",
            hide_index=True,
            key=f"ask_table_{index}",
        )

    sql_queries: list[str] = list(turn.get("sql_queries") or [])
    with st.expander("SQL executed"):
        if sql_queries:
            for stmt in sql_queries:
                st.code(stmt, language="sql")
        else:
            st.caption("No SQL query was executed for this response.")


def _submit_question(question: str) -> None:
    history_items = st.session_state.setdefault("llm_chat_turns", [])
    prior_messages: list[dict[str, str]] = []
    for item in history_items[-6:]:
        prior_messages.append({"role": "user", "content": item["question"]})
        if item.get("answer"):
            prior_messages.append({"role": "assistant", "content": item["answer"]})

    try:
        result = ask_data(question, history=prior_messages)
        history_items.append(
            {
                "question": question,
                "answer": result.answer,
                "tier": result.tier,
                "badge_label": result.badge_label,
                "sql_queries": result.sql_queries,
                "dataframe": result.dataframe,
                "metric_name": result.metric_name,
                "unit": result.unit,
            }
        )
    except Exception as exc:  # noqa: BLE001
        history_items.append(
            {
                "question": question,
                "answer": f"Error while answering question: `{redact_secrets(str(exc))}`",
                "tier": None,
                "badge_label": None,
                "sql_queries": [],
                "dataframe": None,
                "metric_name": None,
                "unit": None,
            }
        )


def render(settings: Any = None) -> None:
    del settings
    head_col, clear_col = st.columns([5.5, 1.2], vertical_alignment="center")
    with head_col:
        st.markdown(
            f"<span style='font-size:28px;font-weight:600;color:{INK}'>Ask the data</span>",
            unsafe_allow_html=True,
        )
        st.caption(
            "Ask in Vietnamese or English about Olist marketplace performance (2016–2018). "
            "Every number is computed on Databricks SQL Warehouse (`gold` / `dss`) — never by the LLM."
        )
    with clear_col:
        if st.button("Clear chat", key="clear_llm_chat", width="stretch"):
            st.session_state["llm_chat_turns"] = []
            st.rerun()

    if not get_deepseek_api_key():
        st.warning(
            "`DEEPSEEK_API_KEY` is not configured. Add it to `.streamlit/secrets.toml` "
            "or set the `DEEPSEEK_API_KEY` environment variable (or local `.env`) and reload."
        )
        st.stop()

    turns: list[dict[str, Any]] = st.session_state.setdefault("llm_chat_turns", [])

    if not turns:
        st.markdown("**Try an example question:**")
        cols = st.columns(2)
        for idx, sample in enumerate(_EXAMPLE_QUESTIONS):
            with cols[idx % 2]:
                if st.button(sample, key=f"sample_q_{idx}", width="stretch"):
                    with st.spinner("Querying warehouse and generating explanation…"):
                        _submit_question(sample)
                    st.rerun()

    for idx, turn in enumerate(turns):
        with st.chat_message("user"):
            st.write(turn["question"])
        with st.chat_message("assistant"):
            _render_turn_artifacts(turn, idx)

    prompt = st.chat_input("Hỏi dữ liệu Olist (2016–2018) / Ask a question about Olist data…")
    if prompt and prompt.strip():
        with st.chat_message("user"):
            st.write(prompt.strip())
        with st.chat_message("assistant"):
            with st.spinner("Querying warehouse and generating explanation…"):
                _submit_question(prompt.strip())
            _render_turn_artifacts(st.session_state["llm_chat_turns"][-1], len(turns) - 1)


if __name__ == "__main__":
    render()
