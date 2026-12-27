from __future__ import annotations

import csv
import io
import re
import zipfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from xml.sax.saxutils import escape, quoteattr

from docx_package import strip_xml_illegal_chars

# Battesimi's own numeric columns / zero-padded Image# column / hand-tuned
# widths -- kept as explicit defaults so its existing call site (and output
# bytes) are unaffected by the other 5 record types now passing their own.
BATTESIMI_NUMERIC_COLUMNS = frozenset({1, 3, 4, 6, 7, 9})
BATTESIMI_PADDED_COLUMN = 1
BATTESIMI_COLUMN_WIDTHS = [
    12, 12, 12, 11, 11, 11, 11, 11, 11, 19, 19,
    11, 19, 19, 32, 19, 19, 32, 34, 26, 42,
]

# Excel/OOXML forbidden sheet-name characters -- writing one of these raw into
# workbook.xml's <sheet name="..."> attribute produces a file Excel and
# openpyxl both refuse to open (reproduced: `Battesimi (Latin/Italian)` raises
# "Invalid character / found in sheet title" the moment openpyxl re-reads a
# hand-written file containing it -- combine_language_xlsx() in ai_parser.py
# builds names from an AI-detected language string, which is exactly the kind
# of value that can contain one of these unpredictably). escape() elsewhere in
# this module handles XML-escaping (`<`, `&`, `"`) but has nothing to do with
# this -- these are additional characters Excel itself treats as reserved
# regardless of XML validity.
_SHEET_NAME_FORBIDDEN = re.compile(r"[\[\]:*?/\\]")
_SHEET_NAME_MAX_LENGTH = 31


def sanitize_sheet_name(name: str, used: Iterable[str] = ()) -> str:
    """Coerce an arbitrary string (e.g. an AI-detected language name) into a
    name Excel will actually accept: forbidden characters stripped, leading/
    trailing apostrophes removed (Excel also rejects a name that starts or
    ends with one), truncated to the 31-character hard limit, and
    de-duplicated case-insensitively against `used` -- matching Excel's own
    case-insensitive sheet-name comparison -- by appending a numeric suffix
    that itself respects the 31-character limit."""
    cleaned = strip_xml_illegal_chars(str(name or ""))
    cleaned = _SHEET_NAME_FORBIDDEN.sub("", cleaned).strip().strip("'")
    cleaned = cleaned[:_SHEET_NAME_MAX_LENGTH] or "Sheet"

    used_lower = {existing.lower() for existing in used}
    if cleaned.lower() not in used_lower:
        return cleaned

    suffix = 2
    while True:
        tag = f" {suffix}"
        candidate = cleaned[: _SHEET_NAME_MAX_LENGTH - len(tag)] + tag
        if candidate.lower() not in used_lower:
            return candidate
        suffix += 1


# Column number -> function giving that column's formula (no leading "=") for a
# row number. The row's own value is stored as the formula's result, so readers
# that don't recalculate (openpyxl, previews) still see it. Formulas only ever
# come from a record type's config, never from row data.
FormulaColumns = Mapping[int, Callable[[int], str]]


@dataclass(frozen=True)
class SheetSpec:
    """One worksheet's worth of inputs for rows_to_xlsx_multi -- the same
    per-sheet fields rows_to_xlsx() already takes as separate arguments."""

    group_headers: Sequence[str]
    column_headers: Sequence[str]
    fields: Sequence[str]
    rows: Iterable[dict[str, str]]
    sheet_name: str
    numeric_columns: frozenset[int] = BATTESIMI_NUMERIC_COLUMNS
    padded_column: int | None = BATTESIMI_PADDED_COLUMN
    column_widths: Sequence[int] | None = None
    formula_columns: FormulaColumns | None = None


# Leading characters Excel/LibreOffice/Sheets treat as a formula trigger when a
# CSV cell is opened -- unlike the XLSX writer below, plain CSV carries no
# cell-type metadata, so the importer guesses type from content alone. Prefixing
# with a single quote is the standard mitigation (used the same way by GitHub,
# Splunk, and others) -- it's a no-op for any field value that doesn't already
# start with one of these, and forces the rest to be read as literal text
# instead of evaluated.
#
# Spreadsheet importers also skip leading whitespace and control characters
# before deciding a cell is a formula, so "\t=1+1" or "  =1+1" must be caught
# too (reviews/CODEX_REVIEW.md M-1). A cell that starts with a tab, CR or LF is
# prefixed whatever follows (OWASP's CSV-injection list includes tab and CR).
# The visible text itself is never changed, only prefixed.
# Full-width forms included: some importers normalize them to the ASCII trigger.
_CSV_FORMULA_TRIGGER_CHARS = ("=", "+", "-", "@", "\uff1d", "\uff0b", "\uff0d", "\uff20")
_CSV_LEADING_CONTROL_CHARS = ("\t", "\r", "\n")


def _csv_safe_cell(value: str) -> str:
    if not value:
        return value
    if value[0] in _CSV_LEADING_CONTROL_CHARS:
        return "'" + value
    first_meaningful = value.lstrip(" \t\r\n\v\f\u00a0\u3000")[:1]
    if first_meaningful and first_meaningful in _CSV_FORMULA_TRIGGER_CHARS:
        return "'" + value
    return value


def rows_to_csv(
    group_headers: Sequence[str],
    column_headers: Sequence[str],
    fields: Sequence[str],
    rows: Iterable[dict[str, str]],
) -> str:
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\r\n")
    writer.writerow(group_headers)
    writer.writerow(column_headers)
    for row in rows:
        writer.writerow([_csv_safe_cell(row.get(field, "")) for field in fields])
    return "\ufeff" + output.getvalue()


def rows_to_xlsx(
    group_headers: Sequence[str],
    column_headers: Sequence[str],
    fields: Sequence[str],
    rows: Iterable[dict[str, str]],
    sheet_name: str,
    numeric_columns: frozenset[int] = BATTESIMI_NUMERIC_COLUMNS,
    padded_column: int | None = BATTESIMI_PADDED_COLUMN,
    column_widths: Sequence[int] | None = None,
    formula_columns: FormulaColumns | None = None,
) -> bytes:
    return rows_to_xlsx_multi(
        [
            SheetSpec(
                group_headers=group_headers,
                column_headers=column_headers,
                fields=fields,
                rows=rows,
                sheet_name=sheet_name,
                numeric_columns=numeric_columns,
                padded_column=padded_column,
                column_widths=column_widths,
                formula_columns=formula_columns,
            )
        ]
    )


def rows_to_xlsx_multi(sheets: Sequence[SheetSpec]) -> bytes:
    """Same workbook shell rows_to_xlsx() always wrote, extended to carry any
    number of worksheets -- used for the "two languages, one workbook, two
    tabs" XLS Conversion output. A single-sheet call produces byte-for-byte
    the same part layout rows_to_xlsx() always has (one sheet1.xml, rId1 for
    the worksheet, rId2 for styles)."""
    if not sheets:
        raise ValueError("rows_to_xlsx_multi requires at least one sheet.")

    sheet_entries: list[tuple[int, str, str]] = []
    used_names: list[str] = []
    for index, spec in enumerate(sheets, start=1):
        name = sanitize_sheet_name(spec.sheet_name, used_names)
        used_names.append(name)
        # Materialized once: crossed_out_flags below needs a second pass over
        # the same rows, which would silently come back empty if spec.rows
        # were a one-shot generator.
        spec_rows = list(spec.rows)
        data_rows = [[row.get(field, "") for field in spec.fields] for row in spec_rows]
        all_rows = [list(spec.group_headers), list(spec.column_headers), *data_rows]
        # "crossed_out" is set by normalize_rows() (ai_parser.py) when an
        # entry's own transcription carried the "[ENTRY CROSSED OUT BY
        # SCRIBE]" marker -- never one of `spec.fields` (no visible column),
        # so it survives only in the row dict itself. Header rows are never
        # struck through.
        crossed_out_flags = [False, False] + [bool(row.get("crossed_out")) for row in spec_rows]
        widths = list(spec.column_widths) if spec.column_widths is not None else BATTESIMI_COLUMN_WIDTHS
        worksheet_xml = _worksheet_xml(
            all_rows, spec.numeric_columns, spec.padded_column, widths, crossed_out_flags, spec.formula_columns
        )
        sheet_entries.append((index, name, worksheet_xml))

    content_type_overrides = "\n".join(
        f'  <Override PartName="/xl/worksheets/sheet{index}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        for index, _name, _xml in sheet_entries
    )
    sheet_list_xml = "".join(
        # quoteattr(), not escape(): a sheet name is an attribute value, and
        # escape() leaves a double quote in place (reviews/CODEX_REVIEW_8.md M-12).
        f'<sheet name={quoteattr(name)} sheetId="{index}" r:id="rId{index}"/>'
        for index, name, _xml in sheet_entries
    )
    styles_rid = len(sheet_entries) + 1
    worksheet_rels = "\n".join(
        f'  <Relationship Id="rId{index}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{index}.xml"/>'
        for index, _name, _xml in sheet_entries
    )

    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "[Content_Types].xml",
            f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
{content_type_overrides}
  <Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>
  <Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>
  <Override PartName="/docProps/app.xml" ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>
</Types>""",
        )
        archive.writestr(
            "_rels/.rels",
            """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
  <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>
  <Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" Target="docProps/app.xml"/>
</Relationships>""",
        )
        archive.writestr(
            "docProps/app.xml",
            """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties"
 xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes">
  <Application>Customizable Transcriber</Application>
</Properties>""",
        )
        archive.writestr(
            "docProps/core.xml",
            """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties"
 xmlns:dc="http://purl.org/dc/elements/1.1/"
 xmlns:dcterms="http://purl.org/dc/terms/"
 xmlns:dcmitype="http://purl.org/dc/dcmitype/"
 xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
  <dc:creator>Customizable Transcriber</dc:creator>
</cp:coreProperties>""",
        )
        archive.writestr(
            "xl/workbook.xml",
            f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
 xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
  <sheets>{sheet_list_xml}</sheets>
</workbook>""",
        )
        archive.writestr(
            "xl/_rels/workbook.xml.rels",
            f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
{worksheet_rels}
  <Relationship Id="rId{styles_rid}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>
</Relationships>""",
        )
        archive.writestr("xl/styles.xml", _styles_xml())
        for index, _name, worksheet_xml in sheet_entries:
            archive.writestr(f"xl/worksheets/sheet{index}.xml", worksheet_xml)
    return output.getvalue()


def _worksheet_xml(
    rows: Sequence[Sequence[str]],
    numeric_columns: frozenset[int],
    padded_column: int | None,
    column_widths: Sequence[int],
    crossed_out_flags: Sequence[bool] | None = None,
    formula_columns: FormulaColumns | None = None,
) -> str:
    row_xml: list[str] = []
    for row_number, row in enumerate(rows, start=1):
        struck = bool(crossed_out_flags[row_number - 1]) if crossed_out_flags else False
        style = 1 if row_number == 1 else 2 if row_number == 2 else (5 if struck else 0)
        cells = "".join(
            _worksheet_cell(row_number, column_number, value, style, numeric_columns, padded_column, struck, formula_columns)
            for column_number, value in enumerate(row, start=1)
        )
        height = ' ht="24" customHeight="1"' if row_number <= 2 else ""
        row_xml.append(f'<row r="{row_number}"{height}>{cells}</row>')

    cols_xml = "".join(
        f'<col min="{index}" max="{index}" width="{width}" customWidth="1"/>'
        for index, width in enumerate(column_widths, start=1)
    )

    return f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <sheetViews>
    <sheetView workbookViewId="0">
      <pane ySplit="2" topLeftCell="A3" activePane="bottomLeft" state="frozen"/>
      <selection pane="bottomLeft" activeCell="A3" sqref="A3"/>
    </sheetView>
  </sheetViews>
  <sheetFormatPr defaultRowHeight="15"/>
  <cols>{cols_xml}</cols>
  <sheetData>{''.join(row_xml)}</sheetData>
</worksheet>"""


def _worksheet_cell(
    row: int,
    column: int,
    value: object,
    style: int,
    numeric_columns: frozenset[int],
    padded_column: int | None,
    struck: bool = False,
    formula_columns: FormulaColumns | None = None,
) -> str:
    reference = _cell_reference(row, column)
    if row >= 3 and formula_columns and column in formula_columns:
        return _formula_cell(reference, formula_columns[column](row), value, 7 if struck else 4)
    if row >= 3 and column in numeric_columns:
        if struck:
            numeric_style = 6 if column == padded_column else 7
        else:
            numeric_style = 3 if column == padded_column else 4
        return _numeric_cell(reference, value, numeric_style)
    return _inline_string_cell(reference, value, style)


def _numeric_cell(reference: str, value: object, style: int) -> str:
    text = str(value or "").strip()
    if not text:
        return f'<c r="{reference}" s="{style}"/>'
    if re.fullmatch(r"[+-]?\d+", text):
        return f'<c r="{reference}" s="{style}"><v>{int(text)}</v></c>'
    if re.fullmatch(r"[+-]?(?:\d+\.\d*|\.\d+)", text):
        return f'<c r="{reference}" s="{style}"><v>{text}</v></c>'
    return _inline_string_cell(reference, text, style)


def _formula_cell(reference: str, formula: str, value: object, style: int) -> str:
    text = str(value or "").strip()
    if re.fullmatch(r"\d+", text):
        return f'<c r="{reference}" s="{style}"><f>{escape(formula)}</f><v>{int(text)}</v></c>'
    return f'<c r="{reference}" t="str" s="{style}"><f>{escape(formula)}</f><v></v></c>'


def _inline_string_cell(reference: str, value: object, style: int) -> str:
    # strip_xml_illegal_chars() first: escape() below handles "<"/">"/"&"/
    # quotes, but does nothing about a raw control character (e.g. "\x00"),
    # which isn't well-formed XML at all no matter how it's escaped --
    # reproduced: openpyxl can't reopen a workbook containing one.
    text = strip_xml_illegal_chars(str(value or ""))
    preserve = ' xml:space="preserve"' if text != text.strip() else ""
    return (
        f'<c r="{reference}" t="inlineStr" s="{style}">'
        f"<is><t{preserve}>{escape(text)}</t></is></c>"
    )


def _cell_reference(row: int, column: int) -> str:
    letters = ""
    while column:
        column, remainder = divmod(column - 1, 26)
        letters = chr(65 + remainder) + letters
    return f"{letters}{row}"


def _styles_xml() -> str:
    return """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <numFmts count="1">
    <numFmt numFmtId="164" formatCode="000"/>
  </numFmts>
  <fonts count="3">
    <font><sz val="11"/><name val="Aptos"/></font>
    <font><b/><color rgb="FF000000"/><sz val="11"/><name val="Aptos"/></font>
    <font><strike/><sz val="11"/><name val="Aptos"/></font>
  </fonts>
  <fills count="2">
    <fill><patternFill patternType="none"/></fill>
    <fill><patternFill patternType="gray125"/></fill>
  </fills>
  <borders count="1">
    <border><left/><right/><top/><bottom/><diagonal/></border>
  </borders>
  <cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
  <cellXfs count="8">
    <xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>
    <xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1" applyAlignment="1">
      <alignment horizontal="center" vertical="center"/>
    </xf>
    <xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1" applyAlignment="1">
      <alignment horizontal="center" vertical="center" wrapText="1"/>
    </xf>
    <xf numFmtId="164" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>
    <xf numFmtId="1" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>
    <xf numFmtId="0" fontId="2" fillId="0" borderId="0" xfId="0" applyFont="1"/>
    <xf numFmtId="164" fontId="2" fillId="0" borderId="0" xfId="0" applyNumberFormat="1" applyFont="1"/>
    <xf numFmtId="1" fontId="2" fillId="0" borderId="0" xfId="0" applyNumberFormat="1" applyFont="1"/>
  </cellXfs>
  <cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>
</styleSheet>"""
