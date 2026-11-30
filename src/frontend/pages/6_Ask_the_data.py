"""Ask the data — chat UI over certified Gold/DSS metrics."""

from __future__ import annotations

from html import escape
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

from lib.ask_chat import (
    CAN_DO,
    CANNOT_DO,
    CHAT_CSS,
    CHAT_PLACEHOLDER,
    EXAMPLE_QUESTIONS,
    PREVIEW_ROWS,
    WELCOME,
    answer_question,
    format_frame,
    user_message,
)
from lib.ui import LATE, NAVY, apply_theme
from src.semantic.llm_client import ask_data, get_deepseek_api_key

_TIME_COLS = {"month", "year", "year_month", "quarter", "full_date"}
_MESSAGES = "llm_chat_messages"


def _numeric_columns(frame: pd.DataFrame) -> list[str]:
    return [
        str(col)
        for col in frame.columns
        if str(col).lower() not in _TIME_COLS and pd.api.types.is_numeric_dtype(frame[col])
    ]


def _build_chart(frame: pd.DataFrame, unit: str | None, metric_name: str | None) -> go.Figure | None:
    if frame is None or len(frame) < 2:
        return None
    measures = _numeric_columns(frame)
    if not measures:
        return None
    y_col = measures[0]
    dim_cols = [str(col) for col in frame.columns if str(col) != y_col]
    if not dim_cols:
        return None
    work = frame.head(12).copy()
    if len(dim_cols) >= 2:
        labels = work[dim_cols[0]].astype(str) + " · " + work[dim_cols[1]].astype(str)
    else:
        labels = work[dim_cols[0]].astype(str)
    values = pd.to_numeric(work[y_col], errors="coerce")
    if values.notna().sum() < 2:
        return None
    title = metric_name or y_col
    fig = go.Figure()
    if dim_cols[0].lower() in _TIME_COLS:
        fig.add_scatter(
            x=labels,
            y=values,
            mode="lines+markers",
            line=dict(color=NAVY, width=2),
            marker=dict(color=NAVY, size=6),
        )
    else:
        ordered = work.assign(_label=labels, _val=values).dropna(subset=["_val"]).iloc[::-1]
        fig.add_bar(
            x=ordered["_val"],
            y=ordered["_label"].astype(str),
            orientation="h",
            marker_color=LATE if (unit == "ratio" or y_col.lower().endswith("_rate")) else NAVY,
        )
        fig.update_yaxes(type="category", automargin=True)
    fig.update_layout(
        title=dict(text=title, font=dict(size=13)),
        margin=dict(l=8, r=8, t=36, b=8),
        showlegend=False,
    )
    return apply_theme(fig, height=240)


def _render_details(message: dict[str, Any], index: int, dev_mode: bool) -> None:
    frame = message.get("dataframe")
    sql_queries = list(message.get("sql_queries") or [])
    has_table = isinstance(frame, pd.DataFrame) and not frame.empty
    has_notes = bool(message.get("definition") or message.get("caveat") or sql_queries)
    if message.get("error") and not dev_mode:
        return
    if not has_table and not has_notes and not (dev_mode and message.get("dev_detail")):
        return

    with st.expander("Xem chi tiết"):
        if has_table:
            st.dataframe(
                format_frame(frame, message.get("unit")),
                width="stretch",
                hide_index=True,
                height=min(420, 36 * (len(frame) + 1) + 8),
                key=f"ask_full_{index}",
            )
            st.download_button(
                "Tải CSV",
                data=frame.to_csv(index=False).encode("utf-8-sig"),
                file_name="ket_qua.csv",
                mime="text/csv",
                key=f"ask_csv_{index}",
            )
        if message.get("definition"):
            st.markdown("**Định nghĩa**")
            st.write(message["definition"])
        if message.get("caveat"):
            st.markdown("**Lưu ý**")
            st.write(message["caveat"])
        st.markdown("**SQL đã chạy**")
        if sql_queries:
            for stmt in sql_queries:
                st.code(stmt, language="sql")
        else:
            st.caption("Không chạy câu SQL cho câu trả lời này.")
        snapshot = message.get("snapshot_date") or "—"
        elapsed = message.get("elapsed_ms")
        elapsed_text = "—" if elapsed is None else f"{elapsed} ms"
        st.caption(
            f"Ngày chốt dữ liệu: {snapshot} · Thời gian xử lý: {elapsed_text} · "
            f"Số dòng: {message.get('row_count', 0)}"
        )
        if dev_mode and message.get("dev_detail"):
            st.markdown("**Chế độ dev**")
            st.code(str(message["dev_detail"]))
        if dev_mode and message.get("raw_answer") and message.get("raw_answer") != message.get("content"):
            st.markdown("**Câu trả lời gốc**")
            st.code(str(message["raw_answer"]))


def _render_assistant(message: dict[str, Any], index: int, dev_mode: bool) -> None:
    st.markdown(message.get("content") or "")
    badge = message.get("badge") or ""
    if badge:
        bg = "#e4eeed" if message.get("tier") == "tier_1" else "#fef3c7"
        fg = "#1b7f79" if message.get("tier") == "tier_1" else "#b45309"
        st.markdown(
            f"<span style='background:{bg};color:{fg};padding:2px 8px;"
            f"border-radius:999px;font-size:0.8rem;font-weight:600;'>"
            f"{escape(badge)}</span>",
            unsafe_allow_html=True,
        )

    frame = message.get("dataframe")
    if isinstance(frame, pd.DataFrame) and not frame.empty and not message.get("error"):
        chart = _build_chart(frame, message.get("unit"), message.get("metric_name"))
        if chart is not None:
            st.plotly_chart(chart, width="stretch", key=f"ask_chart_{index}")
        elif len(frame) > 1 or len(frame.columns) > 1:
            preview = frame.head(PREVIEW_ROWS)
            st.dataframe(
                format_frame(preview, message.get("unit")),
                width="stretch",
                hide_index=True,
                height=min(280, 36 * (len(preview) + 1) + 8),
                key=f"ask_preview_{index}",
            )
            if len(frame) > PREVIEW_ROWS:
                st.caption(f"Đang xem {PREVIEW_ROWS} / {len(frame)} dòng.")

    _render_details(message, index, dev_mode)


def _sidebar() -> bool:
    st.sidebar.button("Cuộc trò chuyện mới", key="new_llm_chat", on_click=_clear_chat)
    st.sidebar.markdown("**Trợ lý có thể làm gì**")
    st.sidebar.caption(CAN_DO)
    st.sidebar.markdown("**Không làm được**")
    st.sidebar.caption(CANNOT_DO)
    return bool(st.sidebar.toggle("Chế độ dev", value=False, key="ask_dev_mode"))


def _clear_chat() -> None:
    st.session_state[_MESSAGES] = []


def _clicked_example() -> str | None:
    for index, sample in enumerate(EXAMPLE_QUESTIONS):
        if st.button(sample, key=f"sample_q_{index}", width="stretch"):
            return sample
    return None


def render(settings: Any = None) -> None:
    del settings
    st.markdown(CHAT_CSS, unsafe_allow_html=True)
    dev_mode = _sidebar()

    if not get_deepseek_api_key():
        st.warning(
            "`DEEPSEEK_API_KEY` is not configured. Add it to `.streamlit/secrets.toml` "
            "or set the `DEEPSEEK_API_KEY` environment variable (or local `.env`) and reload."
        )
        st.stop()

    messages: list[dict[str, Any]] = st.session_state.setdefault(_MESSAGES, [])
    for index, message in enumerate(messages):
        with st.chat_message(message["role"]):
            if message["role"] == "assistant":
                _render_assistant(message, index, dev_mode)
            else:
                st.write(message.get("content") or "")

    question = ""
    if not messages:
        with st.chat_message("assistant"):
            st.markdown(WELCOME)
        st.caption("Một vài câu hỏi gợi ý")
        question = _clicked_example() or ""

    typed = st.chat_input(CHAT_PLACEHOLDER)
    if not question and typed and typed.strip():
        question = typed.strip()

    if not question:
        return

    messages.append(user_message(question))
    with st.chat_message("user"):
        st.write(question)
    with st.chat_message("assistant"):
        with st.status("Đang hiểu câu hỏi…", expanded=False) as status:
            status.update(label="Đang truy vấn dữ liệu…")
            reply = answer_question(question, messages[:-1], ask_data)
            if reply.get("error"):
                status.update(label="Chưa trả lời được", state="error", expanded=False)
            else:
                status.update(label="Đã có kết quả", state="complete", expanded=False)
        messages.append(reply)
        _render_assistant(reply, len(messages) - 1, dev_mode)


if __name__ == "__main__":
    render()
