"""Presentation helpers for the Ask the data chat. No warehouse or LLM calls."""

from __future__ import annotations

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
[data-testid="stChatMessage"] {
  font-size: 0.95rem;
  line-height: 1.45;
}
[data-testid="stChatMessage"] [data-testid="stMarkdownContainer"] p,
[data-testid="stChatMessage"] [data-testid="stMarkdownContainer"] li,
[data-testid="stChatMessage"] [data-testid="stMarkdownContainer"] {
  font-size: 0.95rem;
  line-height: 1.45;
}
[data-testid="stChatMessage"] [data-testid="stMarkdownContainer"] p {
  margin-top: 0.15rem;
  margin-bottom: 0.35rem;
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
    if isinstance(value, (int, float)) and float(value).is_integer():
        return fmt_int(value)
    return str(value)


def format_frame(frame: pd.DataFrame, unit: str | None) -> pd.DataFrame:
    shown = frame.copy()
    for col in shown.columns:
        if str(col).lower() in _TIME_COLS or not pd.api.types.is_numeric_dtype(shown[col]):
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
        if str(col).lower() not in _TIME_COLS and pd.api.types.is_numeric_dtype(frame[col])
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
    """Return description, caveat, and snapshot date from the semantic YAML."""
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
    spec: dict[str, Any] | None = None
    for key, item in (layer.get("metrics") or {}).items():
        if not isinstance(item, dict):
            continue
        names = {str(key).lower(), str(item.get("name") or "").lower()}
        names.update(str(alias).lower() for alias in (item.get("aliases") or []))
        if token in names:
            spec = item
            break
    if spec is None:
        return "", "", snapshot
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
