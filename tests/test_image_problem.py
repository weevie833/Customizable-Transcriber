"""The IMAGE PROBLEM line: the model's fixed way to report an image with
nothing to transcribe (reviews/HARNESS_REVIEW_UNHOBBLING.md finding 7)."""

from __future__ import annotations

from unittest import mock

import pytest

from customizable_transcriber import core
from prompt_builder_content import (
    COLLAPSE_LINE_BREAKS_CORE_RULE,
    ENTRY_NUMBER_CORE_RULE,
    PRESERVE_ABBREVIATIONS_CORE_RULES,
    PROMPT_BUILDER_CORE_RULES,
)
from xls_conversion import ai_parser


def test_the_core_rules_ask_for_the_line_and_keep_their_indexed_rules():
    assert any("IMAGE PROBLEM:" in rule for rule in PROMPT_BUILDER_CORE_RULES)
    assert all("abbreviation" in rule.lower() for rule in PRESERVE_ABBREVIATIONS_CORE_RULES)
    assert "line breaks" in COLLAPSE_LINE_BREAKS_CORE_RULE
    assert "Entry N - " in ENTRY_NUMBER_CORE_RULE


@pytest.mark.parametrize(
    "text, reason",
    [
        ("IMAGE PROBLEM: blank page", "blank page"),
        ("**IMAGE PROBLEM:** cover of the volume.", "cover of the volume"),
        ("Latin Transcription: Ego baptizavi", None),
        ("", None),
    ],
)
def test_image_problem_reads_the_reason(text, reason):
    assert core.image_problem(text) == reason


def test_run_logs_and_counts_an_image_problem(tmp_path, monkeypatch):
    folder = tmp_path / "images"
    folder.mkdir()
    for number in (1, 2):
        (folder / f"img_00{number}.jpg").write_bytes(b"\xff\xd8\xff\xe0placeholder")

    def fake(*args, image_path, **kwargs):
        return "IMAGE PROBLEM: blank page" if image_path.name == "img_002.jpg" else "Latin Transcription: Ego"

    monkeypatch.setattr(core, "make_client", lambda *a, **k: core.LLMClient(provider="gemini"))
    monkeypatch.setattr(core, "create_gemini_prompt_cache", lambda *a, **k: None)
    monkeypatch.setattr(core, "transcribe_image_with_retry", fake)
    logged: list[str] = []
    config = core.TranscriptionConfig(
        image_folder=folder, output_file=tmp_path / "out.md", prompt_file=tmp_path / "unused",
        model="gemini-3.1-pro-preview", delay_seconds=0, system_prompt="sys",
    )
    results = core.run_batch(config, tmp_path, progress=logged.append)
    assert any("img_002.jpg: the model reported nothing to transcribe (blank page)" in line for line in logged)
    assert core.incomplete_summary_suffix(results) == ", 1 with nothing to transcribe (see the Progress Console)"


TEXT = (
    "--- START OF RECORD: reg_001.jpg ---\n\n"
    "Page 1 - Entry 1:\n\nDate: x\n\nLatin Transcription: Ego\n\nEnglish Translation: I\n\n"
    "--- START OF RECORD: reg_002.jpg ---\n\nIMAGE PROBLEM: blank page\n"
)


def test_xls_preflight_warns_without_failing_or_calling_the_ai():
    with mock.patch.object(ai_parser, "call_ai_json", side_effect=AssertionError("no AI call expected")):
        result = ai_parser.preflight_generic(
            text=TEXT, image_range="", api_key="key", model="gemini-3.1-pro-preview",
            target_language="English", target_role="translation", process_all=True,
        )
    assert result["ok"] and result["entries_reviewed"] == 1
    [issue] = result["issues"]
    assert issue["code"] == "image_problem" and issue["severity"] == "warning" and issue["image_number"] == "002"


def test_xls_conversion_skips_the_image_without_an_ai_call():
    sent: list[str] = []

    def fake_call_ai(api_key, model, system_prompt, user_message, *args, **kwargs):
        sent.append(user_message)
        return []

    with mock.patch.object(ai_parser, "call_ai", side_effect=fake_call_ai), \
            mock.patch.object(ai_parser, "create_gemini_prompt_cache", lambda *a, **k: None):
        result = ai_parser.parse_generic(
            config=ai_parser.RECORD_TYPES["civil_death"], text=TEXT, image_range="", image_overrides="",
            api_key="key", model="gemini-3.1-pro-preview", target_language="English",
            target_role="translation", process_all=True,
        )
    assert sent and all("blank page" not in message for message in sent)
    assert any(
        line.startswith("Image 002: the transcription says this image has nothing to transcribe (blank page)")
        for line in result["exception_log"]
    )


def test_translate_preflight_names_the_image():
    import transcript_translation

    plan = transcript_translation.build_plan(TEXT.replace("\n\nEnglish Translation: I", ""), "", ["English"])
    assert any(
        "reg_002.jpg: the transcription says this image has nothing to transcribe (blank page)" in warning
        for warning in plan.warnings
    )
