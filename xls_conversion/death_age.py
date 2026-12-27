"""Age, date and estimated-birth-year columns of the Church Morti index.

The AI only copies the scribe's age wording and reports how many years,
months, weeks and days it states. Everything derived from that -- one age
number with one unit, the sortable date, the birth year -- is worked out here,
so the same age always comes out the same way. The birth year is written to
the XLSX as a live formula (birth_year_formula()); estimated_birth_year() is
the same calculation in Python, for the CSV and the formula's stored result.
Keep the two in step.
"""

from __future__ import annotations

import re
from datetime import date, timedelta

MONTHS = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)

# Words in the as-written age that mean a newborn or infant, in the register's
# language or a translation. With no age in years or months stated, the birth
# year is the year of death.
INFANT_MARKERS = ("infan", "abort", "neonat", "recens nat", "newborn", "fetus", "foetus", "horar", "hour")
# Words showing an age in years or months WAS stated ("infans annorum
# [illegible]"). If no number could be read, the birth year stays blank.
STATED_AGE_MARKERS = ("ann", "mens", "mes", "year", "month")

_ONLY_INFANT_RE = re.compile(r"infan(?:s|t|te)(?:\s+(?:baptizat|abortiv)\w*)?\.?", re.IGNORECASE)


def _whole_number(value: object) -> int | None:
    text = str(value if value is not None else "").strip()
    return int(text) if re.fullmatch(r"[0-9]{1,4}", text) else None


def _month_number(value: object) -> int | None:
    text = str(value or "").strip().casefold()
    return next((i for i, name in enumerate(MONTHS, start=1) if name.casefold() == text), None)


def age_and_unit(years: object, months: object, weeks: object, days: object) -> tuple[str, str]:
    """One number and one unit from the stated parts. Years with months become
    months (1 year 6 months = 18 months); weeks become days. Days on top of
    years or months are dropped here (the as-written column keeps them)."""
    y, m, w, d = (_whole_number(value) or 0 for value in (years, months, weeks, days))
    if m:
        return str(y * 12 + m), "months"
    if y:
        return str(y), "years"
    if w or d:
        return str(w * 7 + d), "days"
    return "", ""


def split_infant_occupation(age_as_written: str, occupation: str) -> tuple[str, str]:
    """"Infans" is an age, not an occupation: move it to the age wording."""
    if not _ONLY_INFANT_RE.fullmatch(occupation.strip()):
        return age_as_written, occupation
    return age_as_written or occupation.strip().lower(), ""


def iso_date(year: object, month: object, day: object) -> str:
    """YYYY-MM-DD, or "" unless all three parts make a real calendar date."""
    y, m, d = _whole_number(year), _month_number(month), _whole_number(day)
    if not (y and m and d) or y < 1000:
        return ""
    try:
        return date(y, m, d).isoformat()
    except ValueError:
        return ""


def _infant_without_stated_age(age_as_written: str) -> bool:
    text = age_as_written.casefold()
    return any(word in text for word in INFANT_MARKERS) and not any(word in text for word in STATED_AGE_MARKERS)


def estimated_birth_year(
    year: object, month: object, day: object, age_as_written: str, age: object, unit: str
) -> str:
    y, m, d, n = _whole_number(year), _month_number(month), _whole_number(day), _whole_number(age)
    if not y:
        return ""
    if n is None:
        return str(y) if _infant_without_stated_age(age_as_written) else ""
    if unit == "years":
        return str(y - n)
    if unit == "months" and m:
        return str((y * 12 + m - 1 - n) // 12)
    if unit == "days" and m and d:
        return str((date(y, m, 1) + timedelta(days=d - 1 - n)).year)
    return ""


def birth_year_formula(year: str, month: str, day: str, age_as_written: str, age: str, unit: str) -> str:
    """estimated_birth_year() as a spreadsheet formula over the given cell
    references (no leading "="). Excel has no dates before 1900, so the date
    arithmetic runs 400 years later -- the calendar repeats exactly every 400
    years -- and 400 is taken off again."""

    def any_word(words: tuple[str, ...]) -> str:
        return "OR(" + ",".join(f'ISNUMBER(SEARCH("{word}",{age_as_written}))' for word in words) + ")"

    names = ",".join(f'"{name}"' for name in MONTHS)
    month_number = f"MATCH({month},{{{names}}},0)"
    from_months = f'IFERROR(YEAR(DATE({year}+400,{month_number}-{age},1))-400,"")'
    from_days = f'IF(ISNUMBER({day}),IFERROR(YEAR(DATE({year}+400,{month_number},{day})-{age})-400,""),"")'
    from_age = (
        f'IF({unit}="years",{year}-{age},IF({unit}="months",{from_months},IF({unit}="days",{from_days},"")))'
    )
    from_infant = f'IF(AND({any_word(INFANT_MARKERS)},NOT({any_word(STATED_AGE_MARKERS)})),{year},"")'
    return f'IF(NOT(ISNUMBER({year})),"",IF(ISNUMBER({age}),{from_age},{from_infant}))'


def split_combined_age(text: str) -> tuple[str, str]:
    """Number and unit from the single Age column of indexes exported before
    the age was split: "60", "60 years", "about 5 months"."""
    match = re.fullmatch(r"(?:about\s+)?([0-9]{1,3})(?:\s+(year|month|day)s?)?", text.strip(), re.IGNORECASE)
    if not match:
        return "", ""
    return match.group(1), f"{(match.group(2) or 'year').lower()}s"


def _searchable(text: str) -> str:
    # Line-break marks and hyphenation differ between a copied phrase and the page.
    return re.sub(r"[\s/\-]+", "", text).casefold()


def age_problems(rows: list[dict[str, object]], text_by_image: dict[str, str]) -> list[str]:
    """Log lines for ages an indexer should look at: wording that is not in the
    transcription, or wording that gave neither a number nor an infant."""
    problems: list[str] = []
    for row in rows:
        written = str(row.get("age_as_written") or "").strip()
        if not written:
            continue
        images = [str(image) for image in (row.get("_source_images") or [row.get("_image_number", "")])]
        name = f"{row.get('individual_given_name', '')} {row.get('individual_last_name', '')}".strip() or "unnamed"
        prefix = f"Image {images[0] or 'unknown'}, {name}:"
        source = _searchable("".join(text_by_image.get(image, "") for image in images))
        if not all(_searchable(part) in source for part in written.split("...")):
            problems.append(f'{prefix} age wording "{written}" was not found in the transcription as written -- verify.')
        if not row.get("age") and not _infant_without_stated_age(written):
            problems.append(f'{prefix} no age number could be taken from "{written}"; Age left blank.')
    return problems
