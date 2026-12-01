"""Ask the data chat UI. LLM and warehouse calls are mocked."""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

FRONT = Path(__file__).resolve().parents[1] / "frontend"
ROOT = Path(__file__).resolve().parents[2]
PAGE = FRONT / "pages" / "6_Ask_the_data.py"
for _path in (str(ROOT), str(FRONT)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from lib.ask_chat import (  # noqa: E402
    CHAT_CSS,
    EXAMPLE_QUESTIONS,
    FRIENDLY_ERROR,
    answer_question,
    display_answer,
    downgrade_markdown_headings,
    format_measure,
    metric_context,
    source_badge,
)
from src.semantic.llm_client import SYSTEM_PROMPT  # noqa: E402

_SECRET = "Traceback (most recent call last): DeepSeek boom sk-should-not-leak"


def _result(**kwargs):
    base = dict(
        answer="# Doanh thu theo vùng\n\nSudeste đạt **R$ 1.234.567**.",
        tier="tier_1",
        badge_label="Certified metric",
        sql_queries=["SELECT 1 AS gmv"],
        dataframe=pd.DataFrame({"region": ["Sudeste"], "gmv": [1234567.0]}),
        metric_name="GMV",
        unit="BRL",
    )
    base.update(kwargs)
    return SimpleNamespace(**base)


def _blob(nodes) -> str:
    return "\n".join(getattr(node, "value", "") for node in nodes)


def test_system_prompt_forbids_markdown_headings():
    assert "Do NOT use Markdown headings" in SYSTEM_PROMPT


def test_headings_become_bold_and_numbers_keep_vietnamese_format():
    raw = "# Doanh thu\n\n## Năm 2018\n\nGMV là **R$ 1.234.567**."
    cleaned = downgrade_markdown_headings(raw)
    assert "# " not in cleaned
    assert "**Doanh thu**" in cleaned
    assert "**Năm 2018**" in cleaned
    assert format_measure(1234567, "gmv", "BRL") == "R$ 1.234.567"
    assert format_measure(0.123, "cancel_rate", "ratio") == "12,3%"
    assert "0.95rem" in CHAT_CSS
    assert "1.05rem" in CHAT_CSS
    assert "0.85rem" in CHAT_CSS
    assert "stChatMessage" in CHAT_CSS


def test_answer_payload_has_summary_and_certified_badge():
    reply = answer_question("GMV theo vùng?", [], lambda question, history=None: _result())
    assert reply["role"] == "assistant"
    assert reply["error"] is False
    assert reply["badge"] == "✅ Số liệu chuẩn (Certified)"
    assert source_badge("tier_2") == "⚠️ Suy luận (Inferred)"
    assert reply["content"].startswith("**Doanh thu theo vùng**")
    assert not reply["content"].lstrip().startswith("#")
    assert "1.234.567" in reply["content"]
    assert "query_metric" not in reply["content"]
    description, caveat, snapshot = metric_context("GMV")
    assert "Gross Merchandise Value" in description
    assert caveat
    assert snapshot == "2018-10-17"
    assert reply["definition"] == description
    assert reply["snapshot_date"] == "2018-10-17"
    shown = display_answer('{"gmv": 1}', None, None, None)
    assert shown == FRIENDLY_ERROR
    assert "{" not in shown


def test_error_path_logs_detail_and_hides_it_from_the_answer(caplog):
    def _boom(question, history=None):
        raise RuntimeError(_SECRET)

    with caplog.at_level(logging.ERROR, logger="olist.ask_chat"):
        reply = answer_question("ngoài phạm vi", [], _boom)

    assert reply["content"] == FRIENDLY_ERROR
    assert reply["badge"] == ""
    assert "Traceback" not in reply["content"]
    assert "DeepSeek" not in reply["content"]
    assert "Traceback" in reply["dev_detail"] or "RuntimeError" in reply["dev_detail"]
    assert any("Ask the data failed" in rec.message for rec in caplog.records)


def _patch_page(monkeypatch, ask_fn):
    monkeypatch.setattr("src.semantic.llm_client.get_deepseek_api_key", lambda *a, **k: "sk-test")
    monkeypatch.setattr("src.semantic.llm_client.ask_data", ask_fn)


def test_example_click_adds_user_message_and_renders_badge(monkeypatch):
    pytest.importorskip("streamlit.testing.v1")
    from streamlit.testing.v1 import AppTest

    seen: list[str] = []

    def _ask(question, history=None, **kwargs):
        seen.append(question)
        return _result()

    _patch_page(monkeypatch, _ask)
    app = AppTest.from_file(PAGE, default_timeout=60)
    app.run(timeout=60)
    assert app.exception == []
    assert app.chat_input[0].placeholder == "Hỏi về doanh thu, đơn hàng, seller..."
    assert len(app.sidebar.toggle) == 0

    app.button(key="sample_q_0").click().run(timeout=60)
    assert app.exception == []
    assert seen == [EXAMPLE_QUESTIONS[0]]
    # Starter suggestion buttons must be hidden once a question is picked
    assert not any(btn.key == "sample_q_0" for btn in app.button)
    messages = app.session_state["llm_chat_messages"]
    assert messages[0]["role"] == "user"
    assert messages[0]["content"] == EXAMPLE_QUESTIONS[0]
    assert messages[1]["badge"] == "✅ Số liệu chuẩn (Certified)"
    rendered = _blob(app.markdown) + "\n" + _blob(app.caption)
    assert "✅ Số liệu chuẩn (Certified)" in rendered
    assert "**Doanh thu theo vùng**" in rendered
    assert "# Doanh thu" not in rendered
    assert "Traceback" not in rendered


def test_ui_error_path_shows_friendly_message_only(monkeypatch):
    pytest.importorskip("streamlit.testing.v1")
    from streamlit.testing.v1 import AppTest

    def _ask(question, history=None, **kwargs):
        raise RuntimeError(_SECRET)

    _patch_page(monkeypatch, _ask)
    app = AppTest.from_file(PAGE, default_timeout=60)
    app.run(timeout=60)
    app.chat_input[0].set_value("câu này nằm ngoài phạm vi").run(timeout=60)
    assert app.exception == []
    messages = app.session_state["llm_chat_messages"]
    assert messages[0]["role"] == "user"
    assert messages[1]["content"] == FRIENDLY_ERROR
    rendered = _blob(app.markdown) + "\n" + _blob(app.code) + "\n" + _blob(app.caption)
    assert FRIENDLY_ERROR in rendered
    assert "Traceback" not in rendered
    assert "DeepSeek" not in rendered
    assert "sk-should-not-leak" not in rendered


def test_missing_key_notice_blocks_the_chat(monkeypatch):
    pytest.importorskip("streamlit.testing.v1")
    from streamlit.testing.v1 import AppTest

    monkeypatch.setattr("src.semantic.llm_client.get_deepseek_api_key", lambda *a, **k: "")
    app = AppTest.from_file(PAGE, default_timeout=60)
    app.run(timeout=60)
    assert app.exception == []
    assert app.chat_input == []
    assert "DEEPSEEK_API_KEY" in app.warning[0].value
