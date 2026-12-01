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
    is_numeric_series,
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
        if str(col).lower() not in _TIME_COLS and is_numeric_series(frame[col])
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

    with st.expander("Xem chi tiết & SQL"):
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


def _render_user(content: str) -> None:
    safe_html = escape(content or "").replace("\n", "<br>")
    st.markdown(
        f"<div class='ask-user-row'><div class='ask-user-bubble'>{safe_html}</div></div>",
        unsafe_allow_html=True,
    )


def _render_assistant(message: dict[str, Any], index: int, dev_mode: bool) -> None:
    st.markdown(message.get("content") or "")
    badge = message.get("badge") or ""
    if badge:
        bg = "#e4eeed" if message.get("tier") == "tier_1" else "#fef3c7"
        fg = "#1b7f79" if message.get("tier") == "tier_1" else "#b45309"
        meta_parts: list[str] = []
        if message.get("row_count"):
            meta_parts.append(f"{message['row_count']} dòng")
        if message.get("elapsed_ms") is not None:
            meta_parts.append(f"{message['elapsed_ms']} ms")
        stat_html = (
            f"<span class='ask-meta-stat'>{' · '.join(escape(p) for p in meta_parts)}</span>"
            if meta_parts
            else ""
        )
        st.markdown(
            f"<div class='ask-meta-row'>"
            f"<span style='background:{bg};color:{fg};padding:3px 10px;"
            f"border-radius:999px;font-size:0.78rem;font-weight:600;'>"
            f"{escape(badge)}</span>{stat_html}</div>",
            unsafe_allow_html=True,
        )

    frame = message.get("dataframe")
    if isinstance(frame, pd.DataFrame) and not frame.empty and not message.get("error"):
        chart = _build_chart(frame, message.get("unit"), message.get("metric_name"))
        if chart is not None:
            with st.container(border=True):
                st.plotly_chart(chart, width="stretch", key=f"ask_chart_{index}")
        elif len(frame) > 1 or len(frame.columns) > 1:
            preview = frame.head(PREVIEW_ROWS)
            with st.container(border=True):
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


def _sidebar() -> None:
    st.sidebar.markdown("**Trợ lý có thể làm gì**")
    st.sidebar.caption(CAN_DO)
    st.sidebar.markdown("**Giới hạn dữ liệu**")
    st.sidebar.caption(CANNOT_DO)


def _clear_chat() -> None:
    st.session_state[_MESSAGES] = []


def _render_hero() -> None:
    pills = ("GMV", "AOV", "Số đơn", "Tỷ lệ hủy", "Tỷ lệ giao trễ", "09/2016 – 10/2018")
    pills_html = "".join(f"<span class='ask-topic-pill'>{escape(item)}</span>" for item in pills)
    st.markdown(
        "<div class='ask-hero'>"
        "<div class='ask-hero-icon'>✦</div>"
        "<div class='ask-hero-title'>Hỏi dữ liệu Olist</div>"
        f"<div class='ask-hero-sub'>{escape(WELCOME)}</div>"
        f"<div class='ask-topic-pills'>{pills_html}</div>"
        "</div>",
        unsafe_allow_html=True,
    )


def _clicked_example() -> str | None:
    chosen: str | None = None
    total = len(EXAMPLE_QUESTIONS)
    paired_end = total - (total % 2)
    with st.container():
        st.markdown("<div class='ask-suggestions-anchor'></div>", unsafe_allow_html=True)
        st.markdown("<div class='ask-suggest-label'>Gợi ý câu hỏi</div>", unsafe_allow_html=True)
        for start in range(0, paired_end, 2):
            cols = st.columns(2, gap="small")
            for offset in (0, 1):
                index = start + offset
                sample = EXAMPLE_QUESTIONS[index]
                with cols[offset]:
                    if st.button(sample, key=f"sample_q_{index}", width="stretch"):
                        chosen = sample
        if total % 2 == 1:
            last_idx = total - 1
            last_sample = EXAMPLE_QUESTIONS[last_idx]
            if st.button(last_sample, key=f"sample_q_{last_idx}", width="stretch"):
                chosen = last_sample
    return chosen


def _render_topbar() -> None:
    left, right = st.columns([4.2, 1.5], vertical_alignment="center")
    with left:
        st.markdown(
            "<div><div class='ask-topbar-title'>Ask the data</div>"
            "<div class='ask-topbar-sub'>Đơn hàng Olist 09/2016 – 10/2018 · Số liệu do kho dữ liệu tính</div></div>",
            unsafe_allow_html=True,
        )
    with right:
        st.button(
            "＋ Trò chuyện mới",
            key="new_llm_chat_header",
            on_click=_clear_chat,
            width="stretch",
        )
    st.markdown("<div style='border-bottom:1px solid #E8DFCC;margin:0.35rem 0 0.85rem;'></div>", unsafe_allow_html=True)


def render(settings: Any = None) -> None:
    del settings
    st.markdown(CHAT_CSS, unsafe_allow_html=True)
    _sidebar()

    if not get_deepseek_api_key():
        st.warning(
            "`DEEPSEEK_API_KEY` is not configured. Add it to `.streamlit/secrets.toml` "
            "or set the `DEEPSEEK_API_KEY` environment variable (or local `.env`) and reload."
        )
        st.stop()

    messages: list[dict[str, Any]] = st.session_state.setdefault(_MESSAGES, [])
    header_slot = st.empty()
    if messages:
        with header_slot.container():
            _render_topbar()

    for index, message in enumerate(messages):
        if message["role"] == "assistant":
            with st.chat_message("assistant", avatar=":material/auto_awesome:"):
                _render_assistant(message, index, False)
        else:
            with st.chat_message("user"):
                _render_user(message.get("content") or "")

    empty_slot = st.empty()
    question = ""
    if not messages:
        with empty_slot.container():
            _render_hero()
            question = _clicked_example() or ""

    typed = st.chat_input(CHAT_PLACEHOLDER)
    if not question and typed and typed.strip():
        question = typed.strip()

    if not question:
        return

    if not messages:
        empty_slot.empty()
        with header_slot.container():
            _render_topbar()

    messages.append(user_message(question))
    with st.chat_message("user"):
        _render_user(question)
    with st.chat_message("assistant", avatar=":material/auto_awesome:"):
        with st.spinner("Đang truy vấn kho dữ liệu…"):
            reply = answer_question(question, messages[:-1], ask_data)
        messages.append(reply)
        _render_assistant(reply, len(messages) - 1, False)


if __name__ == "__main__":
    render()
