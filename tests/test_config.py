"""Prompts and model config load."""

from frontier_intl.config import model_config
from frontier_intl.prompts import load_prompt


def test_prompts_render_with_no_placeholders_left():
    audience = load_prompt("audience_ai_team").text
    report_text = load_prompt("report", audience=audience).text
    score_text = load_prompt("score", audience=audience).text
    assert "AI engineering team" in report_text
    assert "AI engineering team" in score_text
    assert "{{" not in report_text + score_text


def test_default_model_config_loads():
    assert all(model_config(task).model for task in ("extract", "score", "report"))
