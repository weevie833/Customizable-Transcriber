"""Church Morti's Date, Age (as written), Age, Age Unit and Est. Birth Year."""

import base64
import io

import openpyxl
import pytest

from index_compare.reader import resolve_index_file
from index_compare.scoring import score_candidate
from xls_conversion import ai_parser
from xls_conversion.ai_parser import RECORD_TYPES, apply_merge_invariants, exports_for, fill_death_columns, normalize_rows
from xls_conversion.death_age import age_and_unit, age_problems, estimated_birth_year, iso_date, split_combined_age
from xls_conversion.spreadsheet_export import rows_to_xlsx

MORTI = RECORD_TYPES["morti"]


def make_row(**record):
    base = {"death_year": "1735", "death_month": "February", "death_day": "13", "individual_given_name": "Anna"}
    rows = normalize_rows(MORTI, [{**base, **record}], "1")
    fill_death_columns(rows)
    return rows[0]


@pytest.mark.parametrize(
    "parts, expected",
    [
        (("60", "", "", ""), ("60", "years")),
        (("", "5", "", ""), ("5", "months")),
        (("1", "6", "", ""), ("18", "months")),
        (("", "", "3", ""), ("21", "days")),
        (("", "", "", "12"), ("12", "days")),
        (("", "", "", ""), ("", "")),
        (("[damaged]", None, "", "0"), ("", "")),
    ],
)
def test_age_is_one_number_and_one_unit(parts, expected):
    assert age_and_unit(*parts) == expected


@pytest.mark.parametrize(
    "when, written, age, unit, expected",
    [
        (("1680", "September", "20"), "annorum sexaginta circiter", "60", "years", "1620"),
        # From the researcher's own index:
        (("1735", "February", "13"), "", "5", "months", "1734"),
        (("1733", "October", "10"), "", "14", "months", "1732"),
        (("1733", "October", "16"), "", "10", "months", "1732"),
        (("1736", "January", "1"), "", "6", "months", "1735"),
        (("1734", "April", "23"), "", "20", "days", "1734"),
        (("1734", "January", "5"), "", "20", "days", "1733"),
        (("1734", "", ""), "infans", "", "", "1734"),
        (("1734", "May", "1"), "Infans abortivus", "", "", "1734"),
        (("1734", "May", "1"), "infans annorum [illegible]", "", "", ""),
        (("1734", "May", "1"), "[damaged]", "", "", ""),
        (("1734", "May", "1"), "", "", "", ""),
        (("1734", "", ""), "", "11", "days", ""),
        (("", "May", "1"), "infans", "", "", ""),
    ],
)
def test_estimated_birth_year(when, written, age, unit, expected):
    assert estimated_birth_year(*when, written, age, unit) == expected


def test_iso_date_needs_a_whole_real_date():
    assert iso_date("1733", "July", "4") == "1733-07-04"
    assert iso_date("1733", "July", "") == ""
    assert iso_date("1686", "September", "31") == ""


def test_infans_moves_from_occupation_to_age():
    row = make_row(occupation="infans")
    assert (row["age_as_written"], row["occupation"], row["est_birth_year"]) == ("infans", "", "1735")
    row = make_row(occupation="Infans expositus in Hospitali", age_as_written="infans", age_days="5")
    assert row["occupation"] == "Infans expositus in Hospitali"


def test_values_the_ai_computes_itself_are_ignored():
    row = make_row(age="99", est_birth_year="1600", death_date="x", age_as_written="unius mensis", age_months="1")
    assert (row["age"], row["age_unit"], row["est_birth_year"], row["death_date"]) == ("1", "months", "1735", "1735-02-13")


def test_workbook_has_live_formula_with_stored_result():
    export = exports_for(MORTI, [make_row(age_as_written="mensium quinque", age_months="5")])
    data = base64.b64decode(export["xlsx_base64"])
    sheet = openpyxl.load_workbook(io.BytesIO(data)).active
    headers = [cell.value for cell in sheet[2]]
    assert headers[6] == "Date" and headers[10:14] == ["Age (as written)", "Age", "Age Unit", "Est. Birth Year"]
    assert sheet["G3"].value == "1735-02-13"
    assert [sheet[f"{c}3"].value for c in "KLM"] == ["mensium quinque", 5, "months"]
    assert sheet["N3"].value.startswith("=IF(") and "D3" in sheet["N3"].value
    assert openpyxl.load_workbook(io.BytesIO(data), data_only=True).active["N3"].value == 1734
    assert "1734" in export["csv"] and "=IF" not in export["csv"]


def test_layout_lengths_and_formula_column_agree():
    assert len(MORTI.fields) == len(MORTI.column_headers) == len(MORTI.group_headers) == len(MORTI.column_widths) == 24
    assert MORTI.fields[13] == "est_birth_year" and list(MORTI.formula_columns) == [14]


def test_merge_never_mixes_one_age_with_another_unit():
    previous = make_row(age_as_written="mensium quinque", age_months="5")
    merged, conflicts = apply_merge_invariants(MORTI, previous, make_row(age_years="5"))
    assert (merged["age"], merged["age_unit"]) == ("5", "months")
    assert any("5 months" in line for line in conflicts)


def test_age_problems_name_unfound_wording_and_missing_numbers():
    text = {"1": "Latin Transcription: Anna infans dierum / quinque filia Joannis"}
    ok = make_row(age_as_written="infans dierum quinque", age_days="5")
    assert age_problems([ok], text) == []
    assert "not found" in age_problems([make_row(age_as_written="5 days", age_days="5")], text)[0]
    assert "no age number" in age_problems([make_row(age_as_written="dierum")], text)[0]


def test_translation_runs_still_ask_for_the_original_age_wording(monkeypatch):
    seen = []

    def fake(api_key, model, system_prompt, build, image, context, block, *rest):
        seen.append(build(image, context, block))
        return [{"death_year": "1735", "age_as_written": "infans"}]

    monkeypatch.setattr(ai_parser, "call_ai_splitting_on_truncation", fake)
    text = "--- START OF RECORD: Image (1).jpg ---\n\nPage 1:\n\nLatin Transcription: Anna infans\n\nEnglish Translation: Anna, infant"
    result = ai_parser.parse_records_with_ai("morti", text, "1", "", "AIza-x", "gemini-3.1-pro-preview", "English", "translation")
    assert "exception is age_as_written" in seen[0]
    assert result["rows"][0]["est_birth_year"] == "1735"


def test_index_compare_reads_new_and_older_layouts():
    new = base64.b64decode(exports_for(MORTI, [make_row(age_as_written="annorum sexaginta", age_years="60")])["xlsx_base64"])
    config, new_rows, _ = resolve_index_file(new)
    assert config is MORTI and new_rows[0]["age_unit"] == "years"

    fields = ai_parser.MORTI_LEGACY_FIELDS
    old = rows_to_xlsx(
        ai_parser.MORTI_LEGACY_GROUP_HEADERS, ai_parser.MORTI_LEGACY_COLUMN_HEADERS, fields,
        [{"death_year": "1735", "individual_given_name": "Anna", "age_as_written": "60 years", "est_birth_year": "1675"}],
        "Morti", numeric_columns=frozenset({1, 3, 4, 6, 10, 11}),
    )
    config, old_rows, _ = resolve_index_file(old)
    assert config is MORTI
    assert (old_rows[0]["age"], old_rows[0]["age_unit"], old_rows[0]["est_birth_year"]) == ("60", "years", "1675")
    result = score_candidate(new_rows, old_rows, MORTI)
    assert "death_date" not in str(result)


def test_combined_age_split():
    assert split_combined_age("60") == ("60", "years")
    assert split_combined_age("about 5 months") == ("5", "months")
    assert split_combined_age("infans") == ("", "")
