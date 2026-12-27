"""Church Morti: a month or year the scribe left out is taken from the row above."""

import re

import pytest

from xls_conversion import ai_parser
from xls_conversion.ai_parser import RECORD_TYPES, complete_partial_dates, normalize_rows

MORTI = RECORD_TYPES["morti"]
SEPT_10 = ("1680", "September", "10")


def rows_for(*entries, images=None):
    rows = []
    for position, (when, date_line) in enumerate(entries):
        record = dict(zip(("death_year", "death_month", "death_day"), when, strict=True), individual_given_name="Anna")
        row = normalize_rows(MORTI, [record], images[position] if images else "750")[0]
        row["_date_line"] = date_line
        rows.append(row)
    return rows


def dates(rows):
    return [(r["death_year"], r["death_month"], r["death_day"]) for r in rows]


def test_a_bare_day_takes_month_and_year_and_the_chain_continues():
    rows = rows_for((SEPT_10, "Die 10 7bris 1680"), (("", "", "21"), "Die 21"), (("", "", "25"), "Die 25"))
    log = complete_partial_dates(rows)
    assert dates(rows)[1:] == [("1680", "September", "21"), ("1680", "September", "25")]
    assert len(log) == 2 and "month and year is not stated" in log[0] and "1680-09-21" in log[0]


def test_a_new_month_without_a_year_takes_the_year():
    rows = rows_for((SEPT_10, "x"), (("", "October", "1"), "Die p.o 8bris"))
    complete_partial_dates(rows)
    assert dates(rows)[1] == ("1680", "October", "1")


@pytest.mark.parametrize(
    "when, date_line, images",
    [
        (("", "", "3"), "Die 3", None),  # earlier day: the month changed
        (("", "January", "3"), "Die 3 Jan", None),  # earlier month: the year changed
        (("1681", "", "21"), "Die 21 1681", None),  # a different year is stated
        (("", "", "21"), "Die 21 [illegible]", None),
        (("", "", "21"), "Die 21 7bris?", None),
        (("", "", "21"), "", None),  # not paired with a transcription entry
        (("", "", "21"), "Die 21", ["750", "753"]),  # images missing in between
    ],
)
def test_uncertain_dates_stay_blank_and_are_logged(when, date_line, images):
    rows = rows_for((SEPT_10, "x"), (when, date_line), images=images)
    log = complete_partial_dates(rows)
    assert dates(rows)[1] == when
    assert len(log) == 1 and "left blank" in log[0]


def test_full_and_absent_dates_are_untouched():
    rows = rows_for((SEPT_10, "x"), (("1680", "September", "11"), "Die 11"), (("", "", ""), "[illegible]"))
    assert complete_partial_dates(rows) == []
    assert dates(rows)[2] == ("", "", "")


def convert(monkeypatch, days, fail_batch=None):
    text = "--- START OF RECORD: x_image (750).jpg ---\n\n" + "\n\n".join(
        f"Page 1 - Entry {i}:\n\nDate: Die {day}{' 7bris 1680' if i == 1 else ''}\n\nLatin Transcription: N{i} infans"
        for i, day in enumerate(days, start=1)
    )
    messages = []

    def fake_call_ai(api_key, model, system_prompt, user_message, *_a, **_k):
        messages.append(user_message)
        if len(messages) == fail_batch:
            raise RuntimeError("boom")
        found = re.findall(r"Date: Die (\d+)( 7bris 1680)?", user_message)
        # The first batch sees the month; a later one only sees bare days.
        known = any(full for _, full in found)
        return [
            {"death_day": d, "death_month": "September" if known else "", "death_year": "1680" if known else "",
             "age_as_written": "infans"}
            for d, _ in found
        ]

    monkeypatch.setattr(ai_parser, "call_ai", fake_call_ai)
    monkeypatch.setattr(ai_parser, "create_gemini_prompt_cache", lambda *a, **k: None)
    result = ai_parser.parse_generic(
        config=MORTI, text=text, image_range="", image_overrides="", api_key="k", model="gemini-3.1-pro-preview",
        target_language="Latin", target_role="transcription", process_all=True,
    )
    return result, messages


def test_second_batch_of_an_image_gets_full_dates_and_birth_years(monkeypatch):
    result, messages = convert(monkeypatch, range(5, 19))
    assert len(messages) == 2
    assert [r["death_date"] for r in result["rows"]] == [f"1680-09-{d:02d}" for d in range(5, 19)]
    assert {r["est_birth_year"] for r in result["rows"]} == {"1680"}


def test_no_date_is_carried_over_a_failed_batch(monkeypatch):
    result, _ = convert(monkeypatch, range(5, 25), fail_batch=2)
    assert [r["death_date"] for r in result["rows"]][8:] == [""] * 4
