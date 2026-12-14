"""XLS Conversion preflight reads the transcript's block labels in code and
calls the AI only for images it can't read (reviews/HARNESS_REVIEW_UNHOBBLING.md,
finding 1)."""

from __future__ import annotations

from unittest import mock

import pytest

from xls_conversion import ai_parser

APP_TEXT = (
    "--- START OF RECORD: reg_001.jpg ---\n\n"
    "Page 34 - Entry 1:\n\n"
    "Date: 3 Martii 1753 [3 March 1753]\n\n"
    "Latin Transcription: Ego Sac.os baptizavi infantem\n\n"
    "English Translation: On the 3rd day of March 1753. I the priest baptized\n\n"
    "Page 34 - Entry 2:\n\n"
    "Date: Eod. [3 March 1753]\n\n"
    "Latin Transcription: Ego Sac.os baptizavi alium\n\n"
    "--- START OF RECORD: reg_002.jpg ---\n\n"
    "Page 35 - Entry 1:\n\n"
    "Date: 4 Martii 1753 [4 March 1753]\n\n"
    "Latin Transcription: Ego baptizavi\n\n"
    "Traduzione in Inglese: On the 4th day of March 1753. I baptized\n"
)


def _preflight(text, language="English", role="translation", ai=None):
    with mock.patch.object(
        ai_parser, "call_ai_json", ai or mock.Mock(side_effect=AssertionError("no AI call expected"))
    ), mock.patch.object(ai_parser, "create_gemini_prompt_cache", lambda *a, **k: None):
        return ai_parser.preflight_generic(
            text=text, image_range="", api_key="key", model="gemini-3.1-pro-preview",
            target_language=language, target_role=role, process_all=True,
        )


def test_app_transcript_needs_no_ai_call_and_finds_the_missing_translation():
    result = _preflight(APP_TEXT)
    assert result["images_checked_by_labels"] == 2 and result["images_checked_by_ai"] == 0
    assert result["entries_reviewed"] == 3
    assert result["target_material_found"] == 2  # the Italian-labelled English block counts
    [issue] = result["issues"]
    assert issue["code"] == "target_material_missing"
    assert issue["image_number"] == "001" and issue["entry_identifier"] == "Page 34 - Entry 2"
    assert result["entries"][0]["evidence"].startswith("On the 3rd day of March 1753")


def test_transcription_role_needs_only_the_transcription_block():
    result = _preflight(APP_TEXT, language="Latin", role="transcription")
    assert result["ok"] and result["target_material_found"] == 3


def test_unlabelled_text_falls_back_to_the_ai():
    text = "--- START OF RECORD: reg_001.jpg ---\n\nsome prose with no labels\n"
    ai = mock.Mock(return_value={"entries": [{"entry_identifier": "1", "target_material_present": True}]})
    result = _preflight(text, ai=ai)
    assert ai.call_count == 1
    assert result["images_checked_by_ai"] == 1 and result["ok"]


def test_a_language_the_labels_never_name_goes_to_the_ai():
    ai = mock.Mock(return_value={"entries": [{"entry_identifier": "1", "target_material_present": True}]})
    result = _preflight(APP_TEXT, language="Spanish", ai=ai)
    assert ai.call_count == 2 and result["images_checked_by_labels"] == 0


def test_front_matter_is_not_an_entry():
    text = (
        "--- START OF RECORD: reg_001.jpg ---\n\n"
        "Front Matter:\n\nLatin Transcription: Liber baptizatorum\n\n"
        "Page 1 - Entry 1:\n\nDate: x\n\nLatin Transcription: Ego\n\nEnglish Translation: I\n"
    )
    result = _preflight(text)
    assert result["ok"] and result["entries_reviewed"] == 1


def test_a_failed_image_reports_no_entries_without_an_ai_call():
    text = (
        APP_TEXT
        + "\n--- START OF RECORD: reg_003.jpg ---\n\nERROR: The provider returned no text.\n"
    )
    result = _preflight(text)
    assert [i["code"] for i in result["issues"]] == ["target_material_missing", "no_entries_identified"]
    assert result["issues"][1]["image_number"] == "003"


@pytest.mark.parametrize("role", ["translation", "transcription"])
def test_labels_helper_returns_none_for_text_it_cannot_read(role):
    assert ai_parser.preflight_entries_from_labels("just words", "English", role) is None
