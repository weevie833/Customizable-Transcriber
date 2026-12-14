"""Re-read the images the year and page checks flag, once each.

The year and page checks (year_check.py, page_check.py) compare each image
with its neighbours after a run and flag entries that don't fit. With the
Transcribe page's "Re-read flagged pages" option on, each flagged image is
sent again with the specific finding ("an entry's year was read as 1779, but
the images around it read about 1799"), so the model can look at the page
again knowing what to check (reviews/HARNESS_REVIEW_UNHOBBLING.md finding 3).

The second reading replaces the first only when it clears that image's flags,
keeps the same number of entries, and doesn't create a flag anywhere else.
Then every entry on it gets a RE-READ note, because the indexer should know
a check prompted the change. Otherwise the first reading stays, and the
normal checks flag it as before. Registers really can be out of order, so the
request tells the model to keep its first reading when the page shows it.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from customizable_transcriber import page_check, year_check

# At most this many images are re-read per run, so a run whose checks flag
# many images (a misbound volume, a run of sample pages) can't double its cost.
MAX_RECHECK_IMAGES = 10

_RECORD_PREFIX = "--- START OF RECORD:"


def flagged_findings(text: str, reverse_order: bool) -> dict[str, list[str]]:
    """Image name -> the year and page findings for it, in document order."""
    found: dict[str, list[str]] = {}
    year = year_check.flag_year_outliers(text, reverse_order)
    page = page_check.check_page_numbers(text, reverse_order)
    for source in (year.findings, page.findings):
        for name, sentences in source.items():
            found.setdefault(name, []).extend(sentences)
    headers = (year_check._RECORD_RE.match(line.strip()) for line in text.split("\n"))
    order = [match.group(1) for match in headers if match]
    return {name: found[name] for name in order if name in found}


def reread_instruction(findings: list[str]) -> str:
    """Appended to the normal user instruction for the second request."""
    listed = "; ".join(findings)
    return (
        "\n\nThis page has been read once already. A check that compares each page with the pages around it "
        f"found that {listed}. Read the page again from the image, looking closely at those readings. "
        "Registers are sometimes bound out of order, so if the page shows what was read the first time, keep it; "
        "change a reading only where the page shows something different. Give the whole transcription again, "
        "in the same format."
    )


def reread_note(findings: list[str]) -> str:
    return (
        "RE-READ -- the first reading of this image did not fit the surrounding images ("
        + "; ".join(findings)
        + "), so it was read a second time and this is the second reading. Check it against the manuscript."
    )


def _record_bounds(lines: list[str], name: str) -> tuple[int, int] | None:
    header = f"{_RECORD_PREFIX} {name} ---"
    for start, line in enumerate(lines):
        if line.strip() == header:
            end = next(
                (index for index in range(start + 1, len(lines)) if lines[index].strip().startswith(_RECORD_PREFIX)),
                len(lines),
            )
            return start, end
    return None


def replace_record(text: str, name: str, rendered: str) -> str | None:
    """`text` with the record for `name` replaced by `rendered` (a
    render_entry() result). None when the record isn't found."""
    lines = text.split("\n")
    bounds = _record_bounds(lines, name)
    if bounds is None:
        return None
    start, end = bounds
    block = rendered.strip("\n").split("\n") + (["", ""] if end < len(lines) else [""])
    return "\n".join(lines[:start] + block + lines[end:])


def entry_count(text: str, name: str) -> int:
    """Transcription blocks in the record for `name`."""
    lines = text.split("\n")
    bounds = _record_bounds(lines, name)
    if bounds is None:
        return 0
    return sum(1 for line in lines[bounds[0]:bounds[1]] if year_check._TRANSCRIPTION_LABEL_RE.match(line))


def mark_reread(text: str, name: str, findings: list[str]) -> str:
    """Add the RE-READ note to every entry of the record for `name`: on each
    Date line's entry, or each page locator's entry when there are no dates."""
    lines = text.split("\n")
    bounds = _record_bounds(lines, name)
    if bounds is None:
        return text
    start, end = bounds
    note = reread_note(findings)
    dates = [index for index in range(start, end) if year_check._DATE_LINE_RE.match(lines[index])]
    if dates:
        for index in reversed(dates):
            year_check._add_note(lines, index, end, note)
        return "\n".join(lines)
    locators = [index for index in range(start, end) if page_check._LOCATOR_RE.match(lines[index])]
    for index in reversed(locators):
        page_check._add_note(lines, index, end, note)
    return "\n".join(lines)


def reread_flagged_images(
    markdown_file: Path,
    names: list[str],
    files: list[Path],
    reverse_order: bool,
    transcribe: Callable[[str, Path, str], str],
    render: Callable[[int, str], str],
    log: Callable[[str], None],
    cancel_requested: Callable[[], bool] | None = None,
) -> int:
    """Re-read each flagged image once and keep the second reading where it
    passes (see the module docstring). `transcribe(name, path, instruction)`
    returns the model's text and raises on a failed or incomplete reading;
    `render(index, text)` formats it like the run did. Returns how many
    readings were replaced."""
    if not markdown_file.exists():
        return 0
    text = markdown_file.read_text(encoding="utf-8")
    findings = flagged_findings(text, reverse_order)
    if not findings:
        return 0
    selected = [name for name in findings if name in names][:MAX_RECHECK_IMAGES]
    skipped = len(findings) - len(selected)
    log(
        f"Re-reading {len(selected)} image(s) the year or page check flagged"
        + (f" (the first {MAX_RECHECK_IMAGES}; {skipped} more left as flagged)" if skipped > 0 else "")
        + "..."
    )
    replaced = 0
    for name in selected:
        if cancel_requested and cancel_requested():
            log("Stopped before the next re-read.")
            break
        index = names.index(name)
        try:
            second = transcribe(name, files[index], reread_instruction(findings[name]))
        except Exception as exc:  # noqa: BLE001 -- any failure keeps the first reading
            log(f"{name}: the re-read failed ({exc}); keeping the first reading.")
            continue
        candidate = replace_record(text, name, render(index, second))
        if candidate is None:
            continue
        after = flagged_findings(candidate, reverse_order)
        if name in after:
            log(f"{name}: the second reading still doesn't fit the surrounding images; keeping the first reading.")
            continue
        if set(after) - set(findings):
            log(f"{name}: the second reading would make another image stop fitting; keeping the first reading.")
            continue
        if entry_count(candidate, name) != entry_count(text, name):
            log(f"{name}: the second reading has a different number of entries; keeping the first reading.")
            continue
        text = mark_reread(candidate, name, findings[name])
        replaced += 1
        log(f"{name}: the second reading fits the surrounding images and replaces the first (noted on each entry).")
    if replaced:
        temp = markdown_file.with_name(markdown_file.name + ".tmp")
        temp.write_text(text, encoding="utf-8")
        temp.replace(markdown_file)
    return replaced
