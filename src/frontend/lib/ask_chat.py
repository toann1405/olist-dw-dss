"""Presentation helpers for the Ask the data chat. No warehouse or LLM calls."""

from __future__ import annotations

from decimal import Decimal
import logging
import re
import time
import traceback
from typing import Any, Callable

import pandas as pd

from lib.ui import fmt_brl, fmt_int, fmt_pct
from src.semantic.llm_client import redact_secrets
from src.semantic.sql_builder import load_semantic_layer

logger = logging.getLogger("olist.ask_chat")

EXAMPLE_QUESTIONS: tuple[str, ...] = (
    "Doanh thu (GMV) theo vùng trong năm 2018 là bao nhiêu?",
    "Giá trị đơn trung bình (AOV) từng tháng năm 2017?",
    "Tỷ lệ hủy đơn theo tháng trong năm 2018?",
    "Bang khách hàng nào có tỷ lệ giao trễ cao nhất?",
    "Top 5 nhóm hàng theo doanh thu từ 2016 đến 2018?",
)

WELCOME = (
    "Chào bạn. Mình trả lời câu hỏi về đơn hàng Olist từ tháng 9/2016 đến tháng 10/2018. "
    "Mình có thể nêu doanh thu (GMV), giá trị đơn trung bình (AOV), số đơn, tỷ lệ hủy và tỷ lệ giao trễ "
    "theo thời gian, vùng, bang, nhóm hàng hoặc seller. Số liệu do kho dữ liệu tính."
)

CAN_DO = (
    "GMV, AOV, số đơn, tỷ lệ hủy, tỷ lệ giao trễ theo tháng, vùng, bang, nhóm hàng hoặc seller "
    "(đơn Olist 2016–2018)."
)
CANNOT_DO = (
    "Lợi nhuận, sàn khác, dữ liệu sau tháng 10/2018, nội dung review, "
    "hoặc chạy lại mô phỏng chính sách."
)

FRIENDLY_ERROR = (
    "Mình chưa hỗ trợ câu này, bạn thử hỏi về doanh thu (GMV), số đơn, "
    "giá trị đơn trung bình, tỷ lệ hủy hoặc tỷ lệ giao trễ trong giai đoạn 2016–2018."
)

CHAT_PLACEHOLDER = "Hỏi về doanh thu, đơn hàng, seller..."

CHAT_CSS = """
<style>
[data-testid="stMainBlockContainer"],
.main .block-container {
  max-width: 820px !important;
  margin-left: auto !important;
  margin-right: auto !important;
  padding-top: 1.5rem !important;
  padding-bottom: 4.5rem !important;
}
[data-testid="stBottom"] > div {
  background: linear-gradient(180deg, rgba(250, 246, 238, 0) 0%, #FAF6EE 30%) !important;
}
[data-testid="stBottomBlockContainer"] {
  max-width: 820px !important;
  margin-left: auto !important;
  margin-right: auto !important;
  padding-top: 0.4rem !important;
  padding-bottom: 1.35rem !important;
}
[data-testid="stChatInput"] {
  background-color: #FFFDF8 !important;
  border: 1px solid #D8CEB8 !important;
  border-radius: 24px !important;
  box-shadow: 0 6px 24px rgba(31, 42, 68, 0.08) !important;
  padding: 4px 8px !important;
  transition: border-color 0.18s ease, box-shadow 0.18s ease;
}
[data-testid="stChatInput"]:focus-within {
  border-color: #1f3a5f !important;
  box-shadow: 0 8px 28px rgba(31, 58, 95, 0.14) !important;
}
[data-testid="stChatInput"] > div {
  background: transparent !important;
  border: none !important;
}
[data-testid="stChatInput"] textarea {
  font-size: 0.95rem !important;
  line-height: 1.5 !important;
  color: #1E2533 !important;
  padding: 0.5rem 0.6rem !important;
}
[data-testid="stChatInputSubmitButton"] {
  background-color: #1f3a5f !important;
  color: #FFFDF8 !important;
  border-radius: 999px !important;
  width: 36px !important;
  height: 36px !important;
  margin: auto 2px !important;
  transition: background-color 0.15s ease, transform 0.12s ease;
}
[data-testid="stChatInputSubmitButton"] svg {
  fill: #FFFDF8 !important;
  color: #FFFDF8 !important;
}
[data-testid="stChatInputSubmitButton"]:hover:not(:disabled) {
  background-color: #2c4f80 !important;
  transform: scale(1.04);
}
[data-testid="stChatInputSubmitButton"]:disabled {
  background-color: #DFD6C5 !important;
  opacity: 0.65 !important;
}
.ask-hero {
  text-align: center;
  padding: 2rem 1rem 1.25rem;
}
.ask-hero-icon {
  width: 50px;
  height: 50px;
  margin: 0 auto 0.9rem;
  border-radius: 15px;
  background: linear-gradient(135deg, #1f3a5f 0%, #2e5384 100%);
  color: #FFFDF8;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 1.35rem;
  box-shadow: 0 8px 20px rgba(31, 58, 95, 0.18);
}
.ask-hero-title {
  font-size: 1.6rem;
  font-weight: 700;
  color: #1c2b33;
  letter-spacing: -0.015em;
  margin: 0 0 0.5rem;
}
.ask-hero-sub {
  max-width: 600px;
  margin: 0 auto 0.9rem;
  font-size: 0.95rem;
  line-height: 1.55;
  color: #4f5d6b;
}
.ask-topic-pills {
  display: flex;
  flex-wrap: wrap;
  justify-content: center;
  gap: 6px;
  margin-top: 0.5rem;
}
.ask-topic-pill {
  background: #F2ECE0;
  border: 1px solid #E3D9C6;
  color: #2f435e;
  font-size: 0.78rem;
  font-weight: 600;
  padding: 3px 10px;
  border-radius: 999px;
}
.ask-suggest-label {
  font-size: 0.8rem;
  font-weight: 600;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  color: #6c7785;
  margin: 0.5rem 0 0.25rem;
}
.ask-suggestions-anchor {
  display: none;
}
div:has(> [data-testid="stMarkdown"] .ask-suggestions-anchor),
div:has(> .ask-suggestions-anchor) {
  display: none !important;
}
[data-testid="stVerticalBlock"]:has(.ask-suggestions-anchor):not(:has([data-testid="stVerticalBlock"] .ask-suggestions-anchor)) [data-testid="stButton"] button,
[data-testid="stVerticalBlock"]:has(.ask-suggestions-anchor):not(:has([data-testid="stVerticalBlock"] .ask-suggestions-anchor)) button {
  background-color: #FFFDF8 !important;
  border: 1px solid #E4DAC7 !important;
  border-radius: 14px !important;
  padding: 0.78rem 1rem !important;
  min-height: 3.35rem !important;
  text-align: left !important;
  justify-content: flex-start !important;
  box-shadow: 0 2px 6px rgba(31, 42, 68, 0.04) !important;
  transition: all 0.16s ease !important;
}
[data-testid="stVerticalBlock"]:has(.ask-suggestions-anchor):not(:has([data-testid="stVerticalBlock"] .ask-suggestions-anchor)) button > div,
[data-testid="stVerticalBlock"]:has(.ask-suggestions-anchor):not(:has([data-testid="stVerticalBlock"] .ask-suggestions-anchor)) button p {
  text-align: left !important;
  justify-content: flex-start !important;
  font-size: 0.9rem !important;
  font-weight: 500 !important;
  line-height: 1.4 !important;
  color: #1E2533 !important;
  white-space: normal !important;
}
[data-testid="stVerticalBlock"]:has(.ask-suggestions-anchor):not(:has([data-testid="stVerticalBlock"] .ask-suggestions-anchor)) button:hover {
  background-color: #FFFFFF !important;
  border-color: #1f3a5f !important;
  box-shadow: 0 6px 16px rgba(31, 58, 95, 0.10) !important;
  transform: translateY(-1px);
}
.ask-topbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding-bottom: 0.65rem;
  margin-bottom: 0.75rem;
  border-bottom: 1px solid #E8DFCC;
}
.ask-topbar-title {
  font-size: 1.05rem;
  font-weight: 700;
  color: #1c2b33;
}
.ask-topbar-sub {
  font-size: 0.8rem;
  color: #6c7785;
}
[data-testid="stChatMessage"] {
  font-size: 0.95rem;
  line-height: 1.55;
}
[data-testid="stChatMessage"]:has(.ask-user-bubble) {
  background: transparent !important;
  border: none !important;
  box-shadow: none !important;
  padding: 0.35rem 0 !important;
  margin-bottom: 0.4rem !important;
  width: 100% !important;
}
[data-testid="stChatMessage"]:has(.ask-user-bubble) [data-testid*="Avatar"] {
  display: none !important;
}
[data-testid="stChatMessage"]:has(.ask-user-bubble) *:not(.ask-user-bubble):not(.ask-user-bubble *) {
  width: 100% !important;
  max-width: 100% !important;
}
[data-testid="stChatMessage"]:has(.ask-user-bubble) [data-testid="stChatMessageContent"] {
  flex: 1 1 100% !important;
  padding: 0 !important;
}
.ask-user-row {
  display: flex !important;
  justify-content: flex-end !important;
  width: 100% !important;
}
.ask-user-bubble,
.ask-user-bubble * {
  color: #FFFDF8 !important;
}
.ask-user-bubble {
  background: #1F2A44;
  width: fit-content !important;
  max-width: 78% !important;
  margin-left: auto !important;
  padding: 0.72rem 1.1rem;
  border-radius: 20px 20px 4px 20px;
  font-size: 0.95rem;
  line-height: 1.5;
  text-align: left;
  box-shadow: 0 2px 10px rgba(31, 42, 68, 0.12);
  word-break: break-word;
}
[data-testid="stChatMessage"]:not(:has(.ask-user-bubble)) {
  background-color: #FFFDF8 !important;
  border: 1px solid #EAE1CF !important;
  border-radius: 18px !important;
  padding: 1.05rem 1.2rem !important;
  margin-bottom: 0.85rem !important;
  box-shadow: 0 2px 10px rgba(31, 42, 68, 0.04) !important;
}
[data-testid="stChatMessage"]:not(:has(.ask-user-bubble)) [data-testid*="ChatMessageAvatar"] {
  background: linear-gradient(135deg, #1f3a5f 0%, #2e5384 100%) !important;
  color: #FFFDF8 !important;
  border-radius: 12px !important;
  width: 34px !important;
  height: 34px !important;
  min-width: 34px !important;
  box-shadow: 0 2px 6px rgba(31, 58, 95, 0.18) !important;
}
[data-testid="stChatMessage"]:not(:has(.ask-user-bubble)) [data-testid*="ChatMessageAvatar"] * {
  color: #FFFDF8 !important;
  fill: #FFFDF8 !important;
}
[data-testid="stChatMessage"] [data-testid="stMarkdownContainer"] p,
[data-testid="stChatMessage"] [data-testid="stMarkdownContainer"] li,
[data-testid="stChatMessage"] [data-testid="stMarkdownContainer"] {
  font-size: 0.95rem;
  line-height: 1.55;
}
[data-testid="stChatMessage"] [data-testid="stMarkdownContainer"] p {
  margin-top: 0.15rem;
  margin-bottom: 0.4rem;
}
[data-testid="stChatMessage"] h1,
[data-testid="stChatMessage"] h2,
[data-testid="stChatMessage"] h3,
[data-testid="stChatMessage"] h4,
[data-testid="stChatMessage"] h5,
[data-testid="stChatMessage"] h6 {
  font-size: 1.05rem !important;
  line-height: 1.35 !important;
  margin: 0.25rem 0 0.15rem !important;
  font-weight: 650;
}
[data-testid="stChatMessage"] table,
[data-testid="stChatMessage"] pre,
[data-testid="stChatMessage"] code,
[data-testid="stChatMessage"] [data-testid="stDataFrame"] {
  font-size: 0.85rem !important;
}
.ask-meta-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  margin: 0.35rem 0 0.45rem;
}
.ask-meta-stat {
  font-size: 0.78rem;
  color: #6c7785;
}
</style>
"""

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_CURRENCY_RE = re.compile(r"R\$(?=\s*\d)")
_TECH_RE = re.compile(
    r"\b(query_metric|run_sql|list_tables|describe_table|tool_calls)\b"
    r"|Traceback \(most recent call last\)"
)
_TIME_COLS = {"month", "year", "year_month", "quarter", "full_date"}

PREVIEW_ROWS = 8

_METRIC_NOTES_VI: dict[str, tuple[str, str]] = {
    "gmv": (
        "Tổng giá trị hàng hóa (GMV — Gross Merchandise Value): tổng giá bán sản phẩm "
        "(SUM(price)) của các đơn hợp lệ (đã loại đơn canceled và unavailable), không bao gồm "
        "phí vận chuyển (freight_value). Có thể cộng gộp theo mọi chiều phân tích vì giá được "
        "ghi nhận trên từng dòng sản phẩm.",
        "Chỉ số cộng dồn theo tiền tệ (BRL), không có mẫu số. Đã loại đơn hủy/không khả dụng "
        "và không tính phí vận chuyển.",
    ),
    "n_orders_valid": (
        "Số đơn hàng hợp lệ: số đơn phân biệt (COUNT(DISTINCT order_id)) có sản phẩm trên "
        "gold.fact_order_item, không tính đơn ở trạng thái canceled hoặc unavailable. "
        "Đây là mẫu số dùng để tính AOV.",
        "Đơn hàng có sản phẩm từ nhiều seller hoặc nhiều nhóm hàng sẽ được tính một lần ở "
        "từng nhóm tham gia, nên tổng các nhóm thành phần có thể lớn hơn tổng đơn toàn sàn.",
    ),
    "n_orders_placed": (
        "Tổng số đơn đã đặt: số đơn phân biệt (COUNT(DISTINCT order_id)) trên mọi trạng thái "
        "trong gold.fact_order, bao gồm cả đơn canceled, unavailable và các đơn không có dòng "
        "sản phẩm. Đây là mẫu số dùng để tính tỷ lệ hủy đơn.",
        "Chỉ nhóm theo các chiều cấp đơn hàng (tháng, năm, vùng/bang khách hàng); không chia "
        "theo seller hay sản phẩm vì một số đơn hủy không có dòng hàng.",
    ),
    "aov": (
        "Giá trị đơn hàng trung bình (AOV): bằng tổng doanh thu hàng hóa (GMV) chia cho số "
        "đơn hàng hợp lệ (n_orders_valid, đã loại đơn canceled và unavailable), không bao gồm "
        "phí vận chuyển.",
        "Mẫu số là số đơn hợp lệ (khác với tỷ lệ hủy đơn dùng tổng đơn đã đặt). Khi nhóm theo "
        "seller hoặc vùng seller, AOV thể hiện doanh thu trung bình của nhóm seller đó trên "
        "mỗi đơn hợp lệ có tham gia.",
    ),
    "cancel_rate": (
        "Tỷ lệ hủy đơn toàn sàn: số đơn phân biệt có trạng thái canceled hoặc unavailable "
        "chia cho tổng số đơn đã đặt (n_orders_placed) trên bảng gold.fact_order (bao gồm cả "
        "các đơn hủy không có dòng sản phẩm).",
        "Mẫu số là tổng tất cả đơn đã đặt trên sàn (khác với AOV chỉ chia cho đơn hợp lệ). "
        "Ở cấp đơn hàng chỉ nhóm theo thời gian hoặc vùng/bang khách hàng.",
    ),
    "late_delivery_rate": (
        "Tỷ lệ giao hàng trễ tới khách: số đơn phân biệt giao thực tế sau ngày hẹn "
        "(late_delivery_flag = 1) chia cho tổng số đơn đủ điều kiện tính cờ giao trễ "
        "(đã giao và có đầy đủ ngày giao thực tế lẫn ngày hẹn).",
        "Đã loại đơn hủy/không khả dụng hoặc thiếu ngày giao hàng. Với đơn nhiều seller, "
        "cờ giao trễ cấp đơn được tính một lần cho mỗi nhóm seller tham gia.",
    ),
}


def is_numeric_series(series: pd.Series) -> bool:
    """True for int/float dtypes as well as Decimal columns from Databricks SQL."""
    if pd.api.types.is_bool_dtype(series):
        return False
    if pd.api.types.is_numeric_dtype(series):
        return True
    non_null = series.dropna()
    if non_null.empty:
        return False
    return all(isinstance(val, (int, float, Decimal)) and not isinstance(val, bool) for val in non_null)


def downgrade_markdown_headings(text: str) -> str:
    """Turn Markdown headings into bold lines. Leave fenced code untouched."""
    lines = str(text or "").splitlines()
    out: list[str] = []
    fence = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("```"):
            fence = not fence
            out.append(line)
            continue
        if not fence:
            match = _HEADING_RE.match(line.strip())
            if match:
                title = match.group(2).strip().strip("*").strip()
                if title:
                    out.append(f"**{title}**")
                    continue
        out.append(line)
    return "\n".join(out)


def escape_currency_dollars(text: str) -> str:
    """Keep `R$ 1.234` from being parsed as inline LaTeX."""
    return _CURRENCY_RE.sub(r"R\\$", text)


def prepare_assistant_text(text: str) -> str:
    cleaned = downgrade_markdown_headings(text)
    kept: list[str] = []
    for line in cleaned.splitlines():
        if _TECH_RE.search(line):
            continue
        kept.append(line)
    body = "\n".join(kept).strip()
    if body.startswith("{") or body.startswith("["):
        return ""
    return escape_currency_dollars(body)


def source_badge(tier: str | None) -> str:
    if tier == "tier_1":
        return "✅ Số liệu chuẩn (Certified)"
    if tier == "tier_2":
        return "⚠️ Suy luận (Inferred)"
    return ""


def _missing(value: object) -> bool:
    if value is None:
        return True
    try:
        return bool(pd.isna(value))
    except TypeError:
        return False


def format_measure(value: object, column: str, unit: str | None) -> str:
    """Vietnamese money, percent, or count for one cell."""
    if _missing(value):
        return "—"
    lowered = column.lower()
    if unit == "BRL" or lowered in {"gmv", "aov", "items_value", "payment_total"}:
        amount = float(value)  # type: ignore[arg-type]
        if abs(amount - round(amount)) < 0.005:
            sign = "−" if amount < 0 else ""
            text = f"{abs(amount):,.0f}".replace(",", "X").replace(".", ",").replace("X", ".")
            return f"{sign}R$ {text}"
        return fmt_brl(amount, compact=False)
    if unit == "ratio" or lowered.endswith("_rate") or lowered in {"p_bad"}:
        return fmt_pct(value)
    if lowered.endswith("_pct"):
        number = float(value)  # type: ignore[arg-type]
        sign = "−" if number < 0 else ""
        text = f"{abs(number):,.1f}".replace(",", "X").replace(".", ",").replace("X", ".")
        return f"{sign}{text}%"
    if isinstance(value, (int, float, Decimal)) and float(value).is_integer():
        return fmt_int(value)
    return str(value)


def format_frame(frame: pd.DataFrame, unit: str | None) -> pd.DataFrame:
    shown = frame.copy()
    for col in shown.columns:
        if str(col).lower() in _TIME_COLS or not is_numeric_series(shown[col]):
            shown[col] = shown[col].where(shown[col].notna(), "Unknown").astype(str)
            continue
        shown[col] = shown[col].map(lambda v, name=str(col): format_measure(v, name, unit))
    return shown


def fallback_summary(
    frame: pd.DataFrame | None,
    metric_name: str | None,
    unit: str | None,
) -> str:
    """One or two sentences when the model text is missing or technical."""
    label = metric_name or "Kết quả"
    if frame is None or frame.empty:
        return FRIENDLY_ERROR
    measure_cols = [
        col
        for col in frame.columns
        if str(col).lower() not in _TIME_COLS and is_numeric_series(frame[col])
    ]
    if not measure_cols:
        return f"Mình tìm được **{len(frame)}** dòng cho {label}."
    measure = str(measure_cols[0])
    dim_cols = [col for col in frame.columns if col not in measure_cols]
    if len(frame) == 1 and not dim_cols:
        value = format_measure(frame.iloc[0][measure], measure, unit)
        return f"{label} là **{value}**."
    top = frame.iloc[0]
    value = format_measure(top[measure], measure, unit)
    if dim_cols:
        where = " · ".join(str(top[col]) for col in dim_cols[:2])
        return (
            f"{label} cao nhất trong kết quả là **{value}** ({where}). "
            f"Có **{len(frame)}** dòng."
        )
    return f"{label} có **{len(frame)}** dòng. Giá trị đầu là **{value}**."


def display_answer(
    raw: str,
    frame: pd.DataFrame | None,
    metric_name: str | None,
    unit: str | None,
) -> str:
    text = prepare_assistant_text(raw)
    if text:
        return text
    return fallback_summary(frame, metric_name, unit)


def metric_context(metric_name: str | None) -> tuple[str, str, str]:
    """Return Vietnamese description, caveat, and snapshot date for a certified metric."""
    try:
        layer = load_semantic_layer()
    except Exception:
        logger.exception("Could not read semantic_layer.yaml")
        return "", "", ""
    defaults = layer.get("defaults") or {}
    snapshot = str(defaults.get("snapshot_date") or "")
    if not metric_name or not str(metric_name).strip():
        return "", "", snapshot
    token = str(metric_name).strip().lower()
    matched_key: str | None = None
    spec: dict[str, Any] | None = None
    for key, item in (layer.get("metrics") or {}).items():
        if not isinstance(item, dict):
            continue
        names = {str(key).lower(), str(item.get("name") or "").lower()}
        names.update(str(alias).lower() for alias in (item.get("aliases") or []))
        if token in names:
            matched_key = str(key).lower()
            spec = item
            break
    if spec is None:
        return "", "", snapshot
    if matched_key and matched_key in _METRIC_NOTES_VI:
        vi_desc, vi_caveat = _METRIC_NOTES_VI[matched_key]
        return vi_desc, vi_caveat, snapshot
    description = " ".join(str(spec.get("description") or "").split())
    caveat = " ".join(str(spec.get("denominator_note") or "").split())
    return description, caveat, snapshot


def llm_history(messages: list[dict[str, Any]], limit: int = 6) -> list[dict[str, str]]:
    """Last few user/assistant texts for the model. Skips empty replies."""
    pairs: list[tuple[str, str]] = []
    index = 0
    while index < len(messages):
        item = messages[index]
        if item.get("role") != "user":
            index += 1
            continue
        question = str(item.get("content") or "")
        answer = ""
        if index + 1 < len(messages) and messages[index + 1].get("role") == "assistant":
            answer = str(messages[index + 1].get("content") or "")
            index += 2
        else:
            index += 1
        pairs.append((question, answer))
    history: list[dict[str, str]] = []
    for question, answer in pairs[-limit:]:
        history.append({"role": "user", "content": question})
        if answer:
            history.append({"role": "assistant", "content": answer})
    return history


def assistant_from_result(result: Any, elapsed_ms: int) -> dict[str, Any]:
    frame = result.dataframe if isinstance(result.dataframe, pd.DataFrame) else None
    metric_name = result.metric_name
    unit = result.unit
    description, caveat, snapshot = metric_context(metric_name)
    text = display_answer(getattr(result, "answer", "") or "", frame, metric_name, unit)
    row_count = 0 if frame is None else int(len(frame))
    return {
        "role": "assistant",
        "content": text,
        "error": False,
        "tier": result.tier,
        "badge": source_badge(result.tier),
        "sql_queries": list(result.sql_queries or []),
        "dataframe": frame,
        "metric_name": metric_name,
        "unit": unit,
        "elapsed_ms": int(elapsed_ms),
        "row_count": row_count,
        "snapshot_date": snapshot,
        "definition": description,
        "caveat": caveat,
        "raw_answer": getattr(result, "answer", "") or "",
        "dev_detail": "",
    }


def assistant_from_error(exc: BaseException) -> dict[str, Any]:
    detail = redact_secrets(traceback.format_exc())
    logger.error("Ask the data failed: %s", detail)
    _description, _caveat, snapshot = metric_context(None)
    return {
        "role": "assistant",
        "content": FRIENDLY_ERROR,
        "error": True,
        "tier": None,
        "badge": "",
        "sql_queries": [],
        "dataframe": None,
        "metric_name": None,
        "unit": None,
        "elapsed_ms": None,
        "row_count": 0,
        "snapshot_date": snapshot,
        "definition": "",
        "caveat": "",
        "raw_answer": "",
        "dev_detail": redact_secrets(f"{type(exc).__name__}: {exc}"),
    }


def answer_question(
    question: str,
    messages: list[dict[str, Any]],
    ask_fn: Callable[..., Any],
) -> dict[str, Any]:
    """Ask once and return an assistant message. Does not append to `messages`."""
    prior = llm_history(messages)
    try:
        started = time.perf_counter()
        result = ask_fn(question, history=prior)
        elapsed_ms = int(round((time.perf_counter() - started) * 1000))
        return assistant_from_result(result, elapsed_ms)
    except Exception as exc:  # noqa: BLE001
        return assistant_from_error(exc)


def user_message(question: str) -> dict[str, Any]:
    return {"role": "user", "content": question.strip()}
