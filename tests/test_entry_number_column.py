"""Church index templates gained an Entry # column (Image #, Page #, Entry #).
The value comes from the transcription's "Entry N - " marginal-heading prefix;
anything the extraction model writes that the transcription does not give that
way is blanked and logged, so a page number or locator count never lands there.
"""

from __future__ import annotations

import pytest

from xls_conversion import ai_parser
from xls_conversion.ai_parser import RECORD_TYPES, check_entry_numbers, entry_numbers_in


@pytest.mark.parametrize("record_type", ["battesimi", "matrimoni", "morti"])
def test_church_types_lead_with_image_page_entry(record_type):
    config = RECORD_TYPES[record_type]
    assert config.column_headers[:3] == ["Image #", "Page #", "Entry #"]
    assert config.fields[:3] == ["image_number", "page_number", "entry_number"]
    assert config.group_headers[:3] == ["Record", "", ""]
    assert len(config.group_headers) == len(config.column_headers) == len(config.fields) == len(config.column_widths)
    assert config.padded_column == 1
    assert "entry_number" not in config.carry_forward_fields
    assert "- entry_number:" in config.system_prompt


@pytest.mark.parametrize("record_type", ["civil_birth", "civil_death", "civil_marriage"])
def test_civil_types_have_no_entry_column(record_type):
    assert "entry_number" not in RECORD_TYPES[record_type].fields


def test_entry_numbers_come_from_marginal_heading_prefix_only():
    text = "\n".join([
        "Page 34 - Entry 1:",
        "Entry 2:",
        "Marginal Heading: Entry 153 - Angela Salituro",
        "Marginal Heading: **Entry 0154** - Pasqualis Iuccio",
        "English Translation: Entry 9 was crossed out.",
    ])
    assert entry_numbers_in(text) == {"153", "154"}


def test_check_keeps_supported_numbers_and_blanks_the_rest():
    blocks = [
        {"image_number": "005", "text": "Marginal Heading: Entry 153 - Angela\nMarginal Heading: Entry 154 - Pasqualis"},
        {"image_number": "006", "text": "Marginal Heading: Entry 160 - Dianora"},
    ]
    rows = [
        {"entry_number": "153", "_source_images": ["005"]},
        {"entry_number": "Entry 154", "_source_images": ["005"]},
        {"entry_number": "160", "_source_images": ["005"]},  # belongs to image 006
        {"entry_number": "34", "_source_images": ["005"]},  # a page number
        {"entry_number": "", "_source_images": ["006"]},
        {"entry_number": "160", "_source_images": ["005", "006"]},  # merged row
    ]
    problems = check_entry_numbers(rows, blocks)
    assert [r["entry_number"] for r in rows] == ["153", "154", "", "", "", "160"]
    assert len(problems) == 2 and all("Entry # left blank" in p for p in problems)


def test_parse_generic_fills_entry_column(monkeypatch):
    text = "\n\n".join([
        "--- START OF RECORD: img_007.jpg ---",
        "Page 3:",
        "Marginal Heading: Entry 12 - Laurentius Sansone",
        "Date: 1 May 1760",
        "English Translation: On the 1st day of May 1760 ...",
        "Page 3:",
        "Date: 2 May 1760",
        "English Translation: On the 2nd day of May 1760 ...",
    ])
    monkeypatch.setattr(
        ai_parser, "call_ai",
        lambda *a, **k: [
            {"page_number": "3", "entry_number": "12", "individual_given_name": "Laurentius"},
            {"page_number": "3", "entry_number": "3"},
        ],
    )
    monkeypatch.setattr(ai_parser, "create_gemini_prompt_cache", lambda *a, **k: None)
    result = ai_parser.parse_generic(
        config=RECORD_TYPES["battesimi"], text=text, image_range="", image_overrides="",
        api_key="k", model="gemini-3.1-pro-preview", target_language="English", target_role="translation",
        process_all=True,
    )
    assert [row["entry_number"] for row in result["rows"]] == ["12", ""]
    assert [row["image_number"] for row in result["rows"]] == ["007", "007"]
    assert any('entry number "3"' in line for line in result["exception_log"])


# Rende Morti (2026-12-15): the margin holds only the scribe's number, so the
# transcription writes "Marginal Heading: 634" with no "Entry N - " prefix.
# Every one of those used to be blanked, leaving Entry # empty on all rows.
@pytest.mark.parametrize(
    "line, expected",
    [
        ("Marginal Heading: 634", {"634"}),
        ("Marginal Heading: 634.", {"634"}),
        ("Marginal Heading: [634]", {"634"}),
        ("Marginal Heading: Entry 1098", {"1098"}),
        ("Marginal Heading: Entry 1098.", {"1098"}),
        ("Marginal Heading: Entry 1098 -", {"1098"}),
        ("**Marginal Heading:** **0634**", {"634"}),
        ("Marginal Heading: 870 / fu sepellito p. l'amor di dio", {"870"}),
        ("Marginal Heading: Entry 870 - fu sepellito p. l'amor di dio", {"870"}),
        ("Marginal Heading: 634 bis", set()),
        ("Marginal Heading: 634 635", set()),
        ("Marginal Heading: [illegible]", set()),
        ("Marginal Heading: Angela Salituro 634", set()),
        ("Page 634:", set()),
        ("Notes: 634", set()),
    ],
)
def test_number_only_marginal_heading_is_the_entry_number(line, expected):
    assert entry_numbers_in(line) == expected


def test_check_keeps_number_only_heading_values():
    blocks = [{"image_number": "001", "text": "Page 122:\n\nMarginal Heading: 634\n\nDate: ...\n\nMarginal Heading: 635."}]
    rows = [
        {"entry_number": "634", "_source_images": ["001"]},
        {"entry_number": "635", "_source_images": ["001"]},
        {"entry_number": "122", "_source_images": ["001"]},  # the page number
    ]
    problems = check_entry_numbers(rows, blocks)
    assert [r["entry_number"] for r in rows] == ["634", "635", ""]
    assert len(problems) == 1 and "Marginal Heading" in problems[0]


@pytest.mark.parametrize("record_type", ["battesimi", "matrimoni", "morti"])
def test_extraction_prompt_describes_number_only_heading(record_type):
    assert '"Marginal Heading: 634"' in RECORD_TYPES[record_type].system_prompt
