"""Shared run-orchestration support: the profile/model/file-type resolution
helpers, DOCX-writing functions, and background job functions
(run_job()/run_test_job()) that BOTH `handlers/transcribe_run.py` and
`handlers/test_mode_run.py` need, plus a couple (selected_profile_id()/
resolve_profile_for_run()) that `handlers/profiles.py` also needs.

Split out into its own top-level module, rather than living in either
handlers/*.py file, for the same reason app_state.py exists as its own
module (see its docstring): two-plus handler mixins need this, and having
one of them own it while the others import from it would be an arbitrary
choice with no reason behind it, whereas importing *into* a shared module
that depends on neither handlers/*.py nor app.py has no such asymmetry and
creates no circular import either way.

Everything here operates on a FormData (an already-parsed HTTP request) or
plain strings/paths -- it is not itself an HTTP handler (no `self`, no
direct socket/header access) -- but unlike profiles_store.py, it IS allowed
to depend on FormData/HTTP-shaped input, which is exactly why
selected_profile_id()/resolve_profile_for_run() live here and not in
profiles_store.py (see that module's own docstring on this exact
boundary).
"""

from __future__ import annotations

import copy
import re
import secrets
import zipfile
from pathlib import Path
from xml.etree import ElementTree

from app_state import (
    USER_OUTPUTS_DIR,
    add_log,
    add_test_log,
    load_source_folder,
    lock,
    state,
    stop_event,
    test_lock,
    test_state,
    test_stop_event,
)
from customizable_transcriber import page_zoom
from customizable_transcriber.core import (
    DEFAULT_MODEL,
    FILE_TYPE_EXTENSIONS,
    MODELS,
    TranscriptionConfig,
    count_failures,
    count_source_files_by_type,
    default_output_file,
    extensions_for_file_type,
    humanize_provider_error,
    incomplete_summary_suffix,
    provider_for_model,
    run_batch,
    source_files,
    validate_api_key_with_retry,
    validate_batch_source_file,
)
from docx_package import content_types_xml, root_rels_xml, strip_xml_illegal_chars
from http_utils import FormData, pasted_value
from profiles_store import (
    PROFILES_DIR,
    PROJECT_DIR,
    load_custom_profiles,
    load_profile_exact,
    safe_filename,
    save_custom_profile,
    update_profile,
)
from prompt_builder_content import (
    PROMPT_BUILDER_RECORD_TYPES,
    core_rules_for,
)

FILE_TYPE_LABELS = {
    "jpeg": "JPEG (.jpg, .jpeg)",
    "png": "PNG (.png)",
}


def output_stem() -> str:
    return default_output_file(PROJECT_DIR).stem


def destination_output_file(profile_id: str) -> Path:
    return USER_OUTPUTS_DIR / f"{safe_filename(profile_id)}-{output_stem()}.docx"


def test_destination_output_file(profile_id: str, run_id: str, model: str, stem: str) -> Path:
    return (
        USER_OUTPUTS_DIR
        / f"{safe_filename(profile_id)}-{stem}-{safe_filename(run_id)}-{safe_filename(model)}.docx"
    )


def selected_model(form: FormData) -> str:
    model = form.getfirst("model", DEFAULT_MODEL) or DEFAULT_MODEL
    if model not in MODELS:
        raise RuntimeError("Select a model before running transcription.")
    return model


def selected_zoom_pair(form: FormData) -> tuple[bool, bool]:
    """Test Mode's per-slot Page zoom checkboxes (see page_zoom.py)."""
    return (
        (form.getfirst("zoom_a", "") or "") == "on",
        (form.getfirst("zoom_b", "") or "") == "on",
    )


def selected_model_pair(form: FormData) -> tuple[str, str]:
    model_a = form.getfirst("model_a", DEFAULT_MODEL) or DEFAULT_MODEL
    model_b = form.getfirst("model_b", DEFAULT_MODEL) or DEFAULT_MODEL
    if model_a not in MODELS or model_b not in MODELS:
        raise RuntimeError("Select a model for both Model A and Model B before running.")
    zoom_a, zoom_b = selected_zoom_pair(form)
    # The same model twice is only a comparison when Page zoom differs.
    if model_a == model_b and zoom_a == zoom_b:
        raise RuntimeError(
            "Model A and Model B must be different models, unless Page zoom is on for only one of them."
        )
    return model_a, model_b


def new_batch_id() -> str:
    return f"batch-{secrets.token_hex(4)}"


def resolve_run_batches(form: FormData) -> list[dict[str, str]]:
    """The queued batches to run, or a single implicit batch from the current
    Model A/Model B selects if the user never used "Add to Batch"."""
    with test_lock:
        queue = [dict(batch) for batch in test_state["queue"]]
    if queue:
        return queue
    model_a, model_b = selected_model_pair(form)
    zoom_a, zoom_b = selected_zoom_pair(form)
    return [
        {
            "batch_id": new_batch_id(),
            "label": "Batch 1",
            "model_a": model_a,
            "model_b": model_b,
            "zoom_a": zoom_a,
            "zoom_b": zoom_b,
        }
    ]


def required_providers(batches: list[dict[str, str]]) -> set[str]:
    """Every provider ("gemini"/"claude") at least one queued batch's Model A
    or Model B actually needs. Test Mode's API keys are entered per-provider
    (one Gemini field, one Claude field), not per A/B slot -- a queue that
    mixes providers across batches, or even within one batch's own A/B pair,
    is satisfied by whichever of the two fields matches each run's own model,
    rather than requiring both fields to be filled in regardless of whether
    a batch actually uses both providers. See docs/DESIGN.md's "Security
    hardening history" section."""
    providers: set[str] = set()
    for batch in batches:
        providers.add(provider_for_model(batch["model_a"]))
        providers.add(provider_for_model(batch["model_b"]))
    return providers


def selected_zoom_pages(form: FormData) -> bool:
    """The Transcribe page's Page zoom checkbox (see page_zoom.py)."""
    return (form.getfirst("zoom_pages", "") or "") == "on"


def selected_recheck_flagged(form: FormData) -> bool:
    """The Transcribe page's "Re-read flagged pages" checkbox (see recheck.py)."""
    return (form.getfirst("recheck_flagged", "") or "") == "on"


# Preflight advice for the Page zoom checkbox. Fixed sentences (not assembled
# from parts) so static/i18n.js can translate each one as a DICTIONARY key.
PAGE_ZOOM_SUGGEST = (
    "These look like high-resolution photos of two facing pages. Page zoom may help the model "
    "read names more accurately, at little or no extra cost. Consider turning it on."
)
PAGE_ZOOM_CLAUDE = "Page zoom only works with Gemini models, so it will be skipped for this run."
PAGE_ZOOM_NOT_SPREADS = (
    "Page zoom is on, but these photos don't look like high-resolution photos of two facing pages, "
    "so it is unlikely to help. Photos without a clear gutter are sent whole."
)
# How many photos from the start of the run Preflight looks at.
PAGE_ZOOM_SAMPLE_SIZE = 3


def page_zoom_advice(
    source_folder: Path | None, file_type: str, model: str, zoom_on: bool, page_layout: str = ""
) -> str:
    """One Preflight sentence about Page zoom, or "" when there is nothing to
    say. Runs locally with Pillow on a few photos -- no API call, no cost."""
    gemini = provider_for_model(model) == "gemini"
    if zoom_on and not gemini:
        return PAGE_ZOOM_CLAUDE
    if not gemini or source_folder is None:
        return ""
    if not zoom_on and page_layout == "one_page":
        return ""
    try:
        sample = source_files(source_folder, extensions_for_file_type(file_type))[:PAGE_ZOOM_SAMPLE_SIZE]
        infos = []
        for path in sample:
            # The same admission checks as the batch (no symlinks, per-file
            # size cap) before Pillow opens anything (reviews/CODEX_REVIEW_8.md M-8).
            try:
                validate_batch_source_file(path, source_folder)
            except (RuntimeError, OSError):
                continue
            infos.append(page_zoom.analyze_file(path))
    except Exception:
        return ""  # informational only; the run itself reports real problems
    if not infos:
        return ""
    qualifying = sum(
        1 for info in infos if info.gutter_x is not None and info.long_edge >= page_zoom.SUGGEST_MIN_LONG_EDGE
    )
    looks_like_spreads = qualifying * 2 > len(infos)
    if zoom_on and not looks_like_spreads:
        return PAGE_ZOOM_NOT_SPREADS
    if not zoom_on and looks_like_spreads:
        return PAGE_ZOOM_SUGGEST
    return ""


def selected_file_type(form: FormData) -> str:
    file_type = form.getfirst("file_type", "jpeg") or "jpeg"
    if file_type not in FILE_TYPE_EXTENSIONS:
        raise RuntimeError("Select JPEG or PNG as the source file type.")
    return file_type


def file_type_display(file_type: str) -> str:
    return FILE_TYPE_LABELS.get(file_type, file_type.upper())


def preflight_source_file_type(source_folder: Path | None, file_type: str) -> int:
    if source_folder is None:
        raise RuntimeError("Choose a source folder before running (use the Browse… button above).")
    counts = count_source_files_by_type(source_folder)
    selected_count = counts.get(file_type, 0)
    if selected_count:
        return selected_count
    available = [
        f"{file_type_display(kind)}: {count}"
        for kind, count in counts.items()
        if count
    ]
    if available:
        detail = " Available source files: " + ", ".join(available) + "."
    else:
        detail = " No JPEG or PNG source files were found."
    raise RuntimeError(f"No {file_type_display(file_type)} files were found in the source folder.{detail}")


SHORT_FILE_TYPE_NAMES = {"jpeg": "JPEG", "png": "PNG"}


def _file_count(count: int, kind: str) -> str:
    return f"{count} {SHORT_FILE_TYPE_NAMES.get(kind, kind.upper())} file{'' if count == 1 else 's'}"


def source_file_type_check(source_folder: Path | None, file_type: str) -> dict[str, object]:
    """Preflight Check's file-type check (Transcribe and Test Mode): does the
    source folder hold files of the selected type? {"ok": False} blocks the
    run; {"ok": True, "message": ...} is a warning shown in the confirm panel
    (the folder also holds files of the other type, which will be skipped).
    Fixed sentence shapes, translated by i18n.js's DYNAMIC_LINE_PATTERNS."""
    if source_folder is None:
        return {"ok": False, "message": "Choose a source folder before running (use the Browse… button above)."}
    try:
        counts = count_source_files_by_type(source_folder)
    except OSError:
        return {"ok": False, "message": "The source folder can't be found. Choose it again with the Browse… button."}
    selected = counts.get(file_type, 0)
    others = [(kind, count) for kind, count in counts.items() if kind != file_type and count]
    name = SHORT_FILE_TYPE_NAMES.get(file_type, file_type.upper())
    if not selected:
        if not others:
            return {"ok": False, "message": "The source folder has no JPEG or PNG files."}
        kind, count = others[0]
        return {
            "ok": False,
            "message": (
                f"The source folder has no {name} files, but it has {_file_count(count, kind)}. "
                f"Change File type to {SHORT_FILE_TYPE_NAMES.get(kind, kind.upper())}."
            ),
        }
    if others:
        kind, count = others[0]
        return {
            "ok": True,
            "message": (
                f"The source folder also has {_file_count(count, kind)}. "
                f"Only the {_file_count(selected, file_type)} will be transcribed."
            ),
        }
    return {"ok": True, "message": ""}


def selected_profile_id(form: FormData) -> str:
    profile_id = form.getfirst("profile_id", "") or ""
    if not profile_id:
        raise RuntimeError("Select a prompt profile before running transcription.")
    # Exact match among profiles that actually load, not mere file existence:
    # a file the loader skips (unreadable, or legacy) must not pass here and
    # then fall back to some other profile (reviews/CODEX_REVIEW_8.md M-13).
    if any(profile["id"] == profile_id for profile in load_custom_profiles()):
        return profile_id
    raise RuntimeError("Select a valid prompt profile before running transcription.")


def approved_profile(form: FormData, profile: dict | None) -> dict:
    """A private copy of the profile the handler approved; resolve from the
    form only when a caller passed none (CODEX_REVIEW_2.md N-3)."""
    return copy.deepcopy(profile) if profile is not None else resolve_profile_for_run(form)


def resolve_profile_for_run(form: FormData) -> dict[str, str]:
    profile_id = selected_profile_id(form)
    profile_action = form.getfirst("profile_action", "use") or "use"
    new_profile_name = pasted_value(form, "new_profile_name")
    role_context = pasted_value(form, "role_context")
    reference_context = pasted_value(form, "reference_context")
    output_format = pasted_value(form, "output_format")

    if profile_action == "create" or new_profile_name:
        return save_custom_profile(
            new_profile_name,
            role_context,
            reference_context,
            output_format,
            replace_existing=form.getfirst("duplicate_profile_action", "") == "replace",
        )

    if profile_action == "update":
        return update_profile(
            profile_id,
            role_context,
            reference_context,
            output_format,
        )

    return load_profile_exact(profile_id)


def default_custom_output_format(tool: str) -> str:
    if tool == "generic":
        return (
            "Italian Transcription:\n"
            "[Continuous, source-faithful transcription.]\n\n"
            "English Translation:\n"
            "[Faithful English translation.]"
        )
    return (
        "Italian Transcription:\n"
        "[Continuous, source-faithful transcription for each record or unit.]\n\n"
        "English Translation:\n"
        "[Faithful English translation.]\n\n"
        "Extracted Fields:\n"
        "[Use only fields visible in the source or supplied by the user output format.]"
    )


def neutral_system_scaffold(tool: str, role_context: str, output_format: str) -> str:
    role = role_context or (
        "You are an expert paleographer and historian specializing in handwritten archival "
        "records. Use only the user-supplied local reference material and what is visible in "
        "the source image; do not rely on assumptions from any unrelated locality."
    )
    format_text = output_format or default_custom_output_format(tool)
    # One list for the scaffold and Prompt Builder's preview (core_rules_for()).
    core_rules = "".join(f"- {rule}\n" for rule in core_rules_for(role))

    return (
        "# ROLE AND LOCAL CONTEXT\n"
        + role
        + "\n\n"
        "# CORE TRANSCRIPTION RULES\n"
        + core_rules
        + "- If the output format defines a block that transcribes one specific location on the page separately "
        "from the entry body (for example, a marginal heading), that block must contain only what is written "
        "in that location. Never copy, infer, or supplement it with content from another block, another "
        "location on the page, or the entry formula -- even when the same information genuinely appears "
        "elsewhere in the entry. If two such blocks disagree, transcribe each exactly as it appears in its own "
        "location and flag the disagreement; do not resolve it by editing either block.\n\n"
        "# CROSSED-OUT ENTRIES\n"
        "- A whole-entry cancellation usually looks different from ordinary damage or an illegible word: one "
        "or more long diagonal or zigzag strokes drawn across the full width of the entry, continuing from "
        "its first line down through its last line -- not a short mark confined to a single word or name. "
        "Before concluding that a stroke crossing a word only makes that one word illegible or corrected, "
        "check whether the same stroke continues across the entry's other lines above and below it; if it "
        "does, the whole entry was cancelled, not just that one word.\n"
        "- If the scribe crossed out, struck through, voided, or otherwise visibly cancelled an entire "
        "entry in the source (for example marking it invalid, an error, or a duplicate) -- regardless of "
        "whether the reason is stated or knowable -- still transcribe that entry's full content exactly as "
        "you would any other entry; never skip it, summarize it, or leave it blank.\n"
        "- In addition, include the literal marker \"[ENTRY CROSSED OUT BY SCRIBE]\" once, somewhere within "
        "that entry's own transcribed content -- for example immediately after the first word or name "
        "affected, the same way you already flag an uncertain reading with [Name?] or [illegible] -- so it "
        "is unambiguously attached to this entry and not to a neighboring one.\n"
        "- Use this exact marker only when the scribe cancelled the entire entry. Do not use it for an "
        "ordinary correction, insertion, or a strikethrough affecting only a single word, name, or phrase "
        "within an otherwise-valid entry.\n\n"
        "# OUTPUT FORMAT\n"
        + format_text
    )


EDITORIAL_RULES_MARKER = "# ADDITIONAL EDITORIAL RULES"


def longest_backtick_run(text: str) -> int:
    return max((len(run) for run in re.findall(r"`+", text)), default=0)


def volume_range_sentence(volume_range: str) -> str:
    """Prompt Builder's "Volume / date range covered" sentence. Keep in step
    with buildRoleContext() in static/prompt-builder.js."""
    return (
        f"The register's cover gives its dates as {volume_range}. This is background only: registers often "
        "hold entries dated outside that range (late insertions, entries copied in, a misdated cover). Always "
        "transcribe a legible year exactly as written, even when it falls outside the range, and never change "
        "a year to fit it. Use the range only when an entry's year is truly absent or illegible: then infer it "
        "from adjacent entries on this image, write the inferred year in square brackets with a question mark "
        "(for example [1754?]) wherever it appears, and record how you inferred it in Notes. You see one image "
        "at a time, so an entry near the top of an image may have no adjacent entry to infer from: leave that "
        "year as [year?] rather than guessing."
    )


# The older wording ("This volume covers X. If an entry's year is unclear or
# absent, infer it from adjacent entries ...") is saved inside every profile
# made before 2026-11-19. It stated the range as fact, and the model pulled
# misread years toward it (Rende Morti: 1799 read as 1779). Rewritten at run
# time so existing profiles get the new wording without being re-saved.
_OLD_VOLUME_RANGE_SENTENCE = re.compile(
    r"This volume covers ([^\r\n]*?)\. If an entry's year is unclear or absent, infer it from adjacent entries[^\r\n]*"
)


def modernize_volume_range_sentence(role_context: str) -> str:
    return _OLD_VOLUME_RANGE_SENTENCE.sub(lambda m: volume_range_sentence(m.group(1)), role_context)


def build_system_prompt(tool: str, profile: dict[str, str]) -> str:
    role_context = modernize_volume_range_sentence(profile.get("role_context", ""))
    reference_context = profile.get("reference_context", "")
    output_format = profile.get("output_format", "")
    if not any((role_context, reference_context, output_format)):
        raise RuntimeError("The selected custom profile has no role, reference, or output format content.")

    sections = [neutral_system_scaffold(tool, role_context, output_format)]
    # "# ADDITIONAL EDITORIAL RULES" is appended last to reference_context by
    # Prompt Builder (static/prompt-builder.js). Those are instructions, not
    # reference data, so they must sit outside the "use only to resolve
    # readings" fence below. Keep this split in step with pbAssembleFullPrompt().
    reference_data, marker, editorial_rules = reference_context.partition(EDITORIAL_RULES_MARKER)
    if reference_data.strip():
        fence = "`" * max(3, longest_backtick_run(reference_data) + 1)
        sections.append(
            "# USER-SUPPLIED GROUND TRUTH AND REFERENCE MATERIAL\n"
            "Use the following material as the primary local knowledge base for this run. "
            ""
            "It may include JSON dictionaries, names, places, formulas, abbreviations, sample "
            "transcriptions/translations, or other ground-truth notes. Do not invent content "
            "from this reference; use it only to resolve or constrain readings visible in the source image.\n\n"
            + fence
            + "text\n"
            + reference_data.strip()
            + "\n"
            + fence
        )
    if marker and editorial_rules.strip():
        sections.append(marker + "\n\n" + editorial_rules.strip())
    return "\n\n".join(sections)


# Label lines set in bold in the transcription DOCX: the record line and a
# transcription or translation label standing alone on its line (English or
# Italian form). A label followed by text on the same line stays plain.
_BOLD_LINE_RE = re.compile(
    r"^\s*(?:[-\u2013\u2014]*\s*START OF RECORD:.*"
    r"|[A-Za-z][A-Za-z ]*?\s(?:Transcription|Translation)\s*:"
    r"|(?:Trascrizione|Traduzione)\s+in\s+[^:]+:)\s*$",
    re.IGNORECASE,
)

# Space after the last line of a group, in compact documents (twentieths of
# a point: 240 = 12 pt). http_utils.extract_docx_text() reads it back as the
# blank line it stands for, so keep the two in step.
COMPACT_SPACE_AFTER = "240"


def paragraph(text: str, bold: bool = False, space_after: str = "0") -> ElementTree.Element:
    ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    p = ElementTree.Element(f"{{{ns}}}p")
    # This document ships no word/styles.xml part, so every paragraph falls
    # back to Word's own built-in default (not this app's choice) -- which
    # includes ~8pt "space after" on top of the paragraph break itself. Since
    # write_docx() already puts each source line in its own paragraph, that
    # stacked with Word's default reads as doubled spacing. Zero it explicitly
    # so a paragraph break is the only vertical space between lines.
    p_pr = ElementTree.SubElement(p, f"{{{ns}}}pPr")
    spacing = ElementTree.SubElement(p_pr, f"{{{ns}}}spacing")
    if space_after != "0":
        spacing.set(f"{{{ns}}}before", "0")
    spacing.set(f"{{{ns}}}after", space_after)
    r = ElementTree.SubElement(p, f"{{{ns}}}r")
    if bold:
        r_pr = ElementTree.SubElement(r, f"{{{ns}}}rPr")
        ElementTree.SubElement(r_pr, f"{{{ns}}}b")
    t = ElementTree.SubElement(r, f"{{{ns}}}t")
    t.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
    # ElementTree's own serializer escapes "<"/">"/"&" but does nothing about
    # a raw control character in .text -- it isn't well-formed XML at all no
    # matter how it's escaped, and a stray one (from OCR/AI output) produces
    # a .docx Word can't open. See docx_package.strip_xml_illegal_chars().
    t.text = strip_xml_illegal_chars(text)
    return p


def header_box_element(
    native_language: str,
    translation_languages: list[str],
    record_type: str = "",
    model: str = "",
    profile_label: str = "",
) -> ElementTree.Element:
    """A bordered, shaded box stamped at the top of the transcription DOCX,
    declaring what this document contains: record type, native language, any
    translations, and (for human comparison tracking only -- the XLSX
    Conversion parser never reads these two lines) which AI model and which
    prompt profile produced this run. Written deterministically from the
    saved profile's own fields and the run's own config -- not inferred from
    the model's output -- so it's a fact the app already knows, not a guess
    made after the fact.

    The record-type/native-language/translations lines are Prompt Builder
    profiles only for now (see docs/DESIGN.md's "Profile storage" section)
    and are omitted individually when
    their value is blank -- a manual-override profile has none of them set.
    The model/profile lines have no such restriction and are shown whenever
    the caller has them, which is unconditionally for every real run; the
    whole box is only skipped when write_docx() has nothing at all to put in
    it. record_type_label comes from PROMPT_BUILDER_RECORD_TYPES -- the same
    dict XLS Conversion's own "Source material" dropdown was originally built
    from -- but that page's own <option> text and this label are no longer
    guaranteed to read identically (the dropdown's civil options were later
    renamed to "Civil Battesimi"/"Civil Matrimoni"/"Civil Morti" without a
    matching rename here). XLS Conversion's app.js matches this exact label
    text back to a record type via its own explicit
    DECLARED_LABEL_TO_VALUE table now, not by comparing against its
    dropdown's live display text -- keep that table in sync if this label
    ever changes. An unrecognized or blank key just omits the line."""
    ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    record_type_label = PROMPT_BUILDER_RECORD_TYPES.get(record_type, {}).get("label", "")
    # This box is generated once, server-side, and baked into a downloaded file --
    # there is no browser toggle to retranslate it after the fact the way i18n.js
    # retranslates the live pages, and no signal at generation time for which
    # language the transcriber prefers. So the three machine-parsed lines below
    # (Record type / Native-language transcription / Translations produced) stay
    # English-only, exactly as xls_conversion/app.js's regexes require -- but the
    # purely human-facing lines (the two instructional sentences, and the AI
    # model / prompt profile tracking lines) are bilingual, EN then IT, so an
    # Italian-speaking user gets a native-language read of this box without
    # touching anything the parser depends on.
    lines = [
        ("DO NOT EDIT OR DELETE THIS BLOCK", True),
        ("NON MODIFICARE O ELIMINARE QUESTO BLOCCO", True),
        (
            ("Native language, record type, and translations (if present) are read by the "
            "XLSX Conversion tool. AI model and prompt profile are recorded here for "
            "comparison tracking only."),
            False,
        ),
        (
            ("La lingua nativa, il tipo di registro e le traduzioni (se presenti) vengono lette "
            "dallo strumento di conversione XLSX. Il modello IA e il profilo prompt sono "
            "registrati qui solo a scopo di tracciamento e confronto."),
            False,
        ),
    ]
    if record_type_label:
        lines.append((f"Record type: {record_type_label}", False))
    if native_language.strip():
        translations_line = ", ".join(translation_languages) if translation_languages else "None"
        lines.append((f"Native-language transcription: {native_language}", False))
        lines.append((f"Translations produced: {translations_line}", False))
    if model.strip():
        lines.append((f"AI model: {model}", False))
        lines.append((f"Modello IA: {model}", False))
    if profile_label.strip():
        lines.append((f"Prompt profile: {profile_label}", False))
        lines.append((f"Profilo prompt: {profile_label}", False))

    tbl = ElementTree.Element(f"{{{ns}}}tbl")
    tbl_pr = ElementTree.SubElement(tbl, f"{{{ns}}}tblPr")
    tbl_w = ElementTree.SubElement(tbl_pr, f"{{{ns}}}tblW")
    tbl_w.set(f"{{{ns}}}w", "0")
    tbl_w.set(f"{{{ns}}}type", "auto")
    borders = ElementTree.SubElement(tbl_pr, f"{{{ns}}}tblBorders")
    for edge in ("top", "left", "bottom", "right"):
        border = ElementTree.SubElement(borders, f"{{{ns}}}{edge}")
        border.set(f"{{{ns}}}val", "single")
        border.set(f"{{{ns}}}sz", "12")
        border.set(f"{{{ns}}}space", "0")
        border.set(f"{{{ns}}}color", "A33A2B")
    grid = ElementTree.SubElement(tbl, f"{{{ns}}}tblGrid")
    ElementTree.SubElement(grid, f"{{{ns}}}gridCol")

    tr = ElementTree.SubElement(tbl, f"{{{ns}}}tr")
    tc = ElementTree.SubElement(tr, f"{{{ns}}}tc")
    tc_pr = ElementTree.SubElement(tc, f"{{{ns}}}tcPr")
    shd = ElementTree.SubElement(tc_pr, f"{{{ns}}}shd")
    shd.set(f"{{{ns}}}val", "clear")
    shd.set(f"{{{ns}}}fill", "FBEAE7")
    tc_margins = ElementTree.SubElement(tc_pr, f"{{{ns}}}tcMar")
    for side in ("top", "left", "bottom", "right"):
        margin = ElementTree.SubElement(tc_margins, f"{{{ns}}}{side}")
        margin.set(f"{{{ns}}}w", "150")
        margin.set(f"{{{ns}}}type", "dxa")

    for line_text, bold in lines:
        p = ElementTree.SubElement(tc, f"{{{ns}}}p")
        # Same "no styles.xml, so zero Word's implicit 8pt default explicitly"
        # fix as paragraph() above -- otherwise this box's own lines get the
        # same doubled-spacing look as the transcription body below it.
        p_pr = ElementTree.SubElement(p, f"{{{ns}}}pPr")
        spacing = ElementTree.SubElement(p_pr, f"{{{ns}}}spacing")
        spacing.set(f"{{{ns}}}after", "0")
        r = ElementTree.SubElement(p, f"{{{ns}}}r")
        if bold:
            r_pr = ElementTree.SubElement(r, f"{{{ns}}}rPr")
            ElementTree.SubElement(r_pr, f"{{{ns}}}b")
        t = ElementTree.SubElement(r, f"{{{ns}}}t")
        t.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
        t.text = strip_xml_illegal_chars(line_text)
    return tbl


def _body_paragraphs(text: str, compact: bool) -> list[ElementTree.Element]:
    """One paragraph per line. Compact (Catasto Onciario): blank lines become
    12 pt of space after the line before them instead of empty paragraphs, so
    a household's lines stay together and the document stays short."""
    lines = text.splitlines()
    if not compact:
        return [paragraph(line, bold=bool(_BOLD_LINE_RE.match(line))) for line in lines]
    paragraphs: list[ElementTree.Element] = []
    for index, line in enumerate(lines):
        if not line.strip():
            continue
        followed_by_blank = index + 1 < len(lines) and not lines[index + 1].strip()
        paragraphs.append(
            paragraph(
                line,
                bold=bool(_BOLD_LINE_RE.match(line)),
                space_after=COMPACT_SPACE_AFTER if followed_by_blank else "0",
            )
        )
    return paragraphs


def document_xml(text: str, header_box: ElementTree.Element | None = None, compact: bool = False) -> bytes:
    ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    ElementTree.register_namespace("w", ns)
    document = ElementTree.Element(f"{{{ns}}}document")
    body = ElementTree.SubElement(document, f"{{{ns}}}body")
    if header_box is not None:
        body.append(header_box)
        body.append(paragraph(""))
    for p in _body_paragraphs(text, compact):
        body.append(p)
    sect_pr = ElementTree.SubElement(body, f"{{{ns}}}sectPr")
    pg_sz = ElementTree.SubElement(sect_pr, f"{{{ns}}}pgSz")
    pg_sz.set(f"{{{ns}}}w", "12240")
    pg_sz.set(f"{{{ns}}}h", "15840")
    pg_mar = ElementTree.SubElement(sect_pr, f"{{{ns}}}pgMar")
    pg_mar.set(f"{{{ns}}}top", "1440")
    pg_mar.set(f"{{{ns}}}right", "1440")
    pg_mar.set(f"{{{ns}}}bottom", "1440")
    pg_mar.set(f"{{{ns}}}left", "1440")
    return ElementTree.tostring(document, encoding="utf-8", xml_declaration=True)


def write_docx(
    output_docx: Path,
    text: str,
    native_language: str = "",
    translation_languages: list[str] | None = None,
    record_type: str = "",
    model: str = "",
    profile_label: str = "",
) -> None:
    output_docx.parent.mkdir(parents=True, exist_ok=True)
    header_box = (
        header_box_element(
            native_language.strip(),
            translation_languages or [],
            record_type.strip(),
            model.strip(),
            profile_label.strip(),
        )
        if native_language.strip() or model.strip() or profile_label.strip()
        else None
    )
    with zipfile.ZipFile(output_docx, "w", zipfile.ZIP_DEFLATED) as output:
        output.writestr("[Content_Types].xml", content_types_xml())
        output.writestr("_rels/.rels", root_rels_xml())
        # The Catasto Onciario keeps the register's line structure, so its
        # groups are spaced rather than separated by empty paragraphs.
        compact = record_type.strip() == "catasto_onciario"
        output.writestr("word/document.xml", document_xml(text, header_box, compact=compact))


RESOLVED_SOURCE_FOLDER_FIELD = "_resolved_source_folder"


def bind_source_folder(form: FormData) -> Path:
    """Check the folder the submitting page showed (its hidden source_folder
    field) against the saved setting, and pin the result on the form so the
    worker uses exactly this folder. A second tab can change the shared
    setting between page load and Run; without this the run would upload the
    other tab's folder (reviews/CODEX_REVIEW_8.md H-2)."""
    current = load_source_folder()
    if current is None:
        raise RuntimeError("Choose a source folder before running.")
    submitted = (form.getfirst("source_folder", "") or "").strip()
    if not submitted or Path(submitted) != current:
        shown = submitted or "no folder"
        raise RuntimeError(
            f"The source folder changed after this page was loaded (the page showed {shown}; "
            f"the saved folder is now {current}), probably in another tab. Reload the page, "
            "check the folder, and run again."
        )
    form.setfirst(RESOLVED_SOURCE_FOLDER_FIELD, str(current))
    return current


def resolved_source_folder(form: FormData) -> Path | None:
    """The folder bind_source_folder() pinned for this run. Falls back to the
    saved setting only for callers that never went through a handler."""
    pinned = (form.getfirst(RESOLVED_SOURCE_FOLDER_FIELD, "") or "").strip()
    return Path(pinned) if pinned else load_source_folder()


def run_job(form: FormData, output_file: Path, profile: dict | None = None) -> None:
    """profile: the profile the handler validated and the user confirmed. The
    worker uses that snapshot, never the saved file again, so an edit made
    after Run can't change this run's prompt (CODEX_REVIEW_2.md N-3)."""
    # Defaulted before the try so the except block below always has some
    # value to name in a humanize_provider_error() message, even if the real
    # selected_model(form) call below is itself what raised.
    model = DEFAULT_MODEL
    try:
        model = selected_model(form)
        image_folder = resolved_source_folder(form)
        file_type = selected_file_type(form)
        markdown_file = USER_OUTPUTS_DIR / f"{output_file.stem}.md"
        delay = 2.0
        profile = approved_profile(form, profile)
        system_prompt = build_system_prompt(
            tool="generic",
            profile=profile,
        )
        if profile.get("kind") == "custom":
            add_log(f"Using custom prompt profile: {profile['label']}")
        else:
            add_log(f"Using prompt profile: {profile['label']}")

        source_count = preflight_source_file_type(image_folder, file_type)
        add_log(f"Found {source_count} {file_type_display(file_type)} source file(s) for this run.")

        add_log("Checking API key...")
        validate_api_key_with_retry(
            PROJECT_DIR,
            model,
            pasted_value(form, "gemini_api_key") or None,
            progress=add_log,
        )
        add_log("API key validated.")

        config = TranscriptionConfig(
            image_folder=image_folder,
            output_file=markdown_file,
            prompt_file=PROFILES_DIR,
            model=model,
            delay_seconds=delay,
            reverse_order=form.getfirst("order", "oldest") != "oldest",
            system_prompt=system_prompt,
            api_key_override=pasted_value(form, "gemini_api_key") or None,
            source_extensions=extensions_for_file_type(file_type),
            zoom_pages=selected_zoom_pages(form),
            recheck_flagged=selected_recheck_flagged(form),
            profile_id=str(profile.get("id", "")),
            profile_label=str(profile.get("label", "")),
        )
        results = run_batch(
            config,
            PROJECT_DIR,
            progress=add_log,
            cancel_requested=stop_event.is_set,
        )
        if markdown_file.exists():
            write_docx(
                output_file,
                markdown_file.read_text(encoding="utf-8"),
                native_language=str(profile.get("native_language", "")),
                translation_languages=list(profile.get("translation_languages") or []),
                record_type=str(profile.get("record_type", "")),
                model=config.model,
                profile_label=str(profile.get("label", "")),
            )
        else:
            add_log(f"Markdown output was not found for Word export: {markdown_file}")
        failures = count_failures(results)
        with lock:
            if stop_event.is_set():
                state["summary"] = (
                    f"Stopped after {len(results)} image(s), {failures} failure(s)"
                    f"{incomplete_summary_suffix(results)}."
                )
            else:
                state["summary"] = (
                    f"Processed {len(results)} image(s), {failures} failure(s){incomplete_summary_suffix(results)}."
                )
            state["download"] = str(output_file) if output_file.exists() else ""
    except Exception as exc:
        message = humanize_provider_error(exc, model)
        add_log(f"Fatal error: {message}")
        with lock:
            state["summary"] = f"Fatal error: {message}"
    finally:
        with lock:
            state["running"] = False


def run_test_job(
    form: FormData,
    run_specs: list[tuple[str, str, str, str, Path, Path]],
    profile: dict | None = None,
) -> None:
    """Run every queued (batch, model) pair's full image batch, one after another.

    run_specs is (run_id, label, model, api_key, markdown_file, output_file).
    Each entry already carries the right provider's key for its own model
    (see required_providers()/handlers/test_mode_run.py's run_test() above)
    so a queue that mixes Gemini and Claude pairs still sends each run to the
    right provider with the right key. Each iteration is an independent
    run_batch() call: its own TranscriptionConfig, its own markdown/docx
    output files, and its own fresh client (created inside run_batch via
    make_client). Nothing from one run -- its output text, its log, anything
    -- is read back into another run's prompt or config, so every run in the
    queue is unaffected by whatever the others produced, no matter how many
    pairs are queued.

    That independence guarantee now extends to failure handling too (see
    docs/DESIGN.md's "Security hardening history" section): each run's own
    setup/validation/batch failure is caught and recorded against that run
    alone -- it does not abort any run still queued after it. Only a failure
    *outside* any specific run (source folder missing, profile resolution
    failing before the loop even starts) is still a fatal, whole-job error,
    since there is no single run to attribute it to.
    """
    # Defaulted before the try/loop so the outer except block below always
    # has some value to name in a humanize_provider_error() message, even if
    # the failure happens before the loop ever assigns a real one.
    model = DEFAULT_MODEL
    failed_run_ids: set[str] = set()
    try:
        image_folder = resolved_source_folder(form)
        file_type = selected_file_type(form)
        profile = approved_profile(form, profile)
        system_prompt = build_system_prompt(tool="generic", profile=profile)
        if profile.get("kind") == "custom":
            add_test_log(f"Using custom prompt profile: {profile['label']}")
        else:
            add_test_log(f"Using prompt profile: {profile['label']}")

        source_count = preflight_source_file_type(image_folder, file_type)
        add_test_log(f"Found {source_count} {file_type_display(file_type)} source file(s) for this run.")

        reverse_order = form.getfirst("order", "oldest") != "oldest"

        for run_id, label, model, api_key_value, markdown_file, output_file in run_specs:
            if test_stop_event.is_set():
                add_test_log(f"Stopped before {label} started.")
                break

            with test_lock:
                test_state["current_run_id"] = run_id
                zoom_pages = bool((test_state["runs"].get(run_id) or {}).get("zoom_pages"))

            tag = f"[{label}: {model}]"
            try:
                add_test_log(f"{tag} Checking API key before starting image processing...")
                validate_api_key_with_retry(
                    PROJECT_DIR, model, api_key_value, progress=lambda msg: add_test_log(f"{tag} {msg}")  # noqa: B023 -- called before the loop moves on
                )
                add_test_log(f"{tag} API key validated. Starting run.")

                config = TranscriptionConfig(
                    image_folder=image_folder,
                    output_file=markdown_file,
                    prompt_file=PROFILES_DIR,
                    model=model,
                    delay_seconds=2.0,
                    reverse_order=reverse_order,
                    system_prompt=system_prompt,
                    api_key_override=api_key_value,
                    source_extensions=extensions_for_file_type(file_type),
                    zoom_pages=zoom_pages,
                    profile_id=str(profile.get("id", "")),
                    profile_label=str(profile.get("label", "")),
                )
                results = run_batch(
                    config,
                    PROJECT_DIR,
                    progress=lambda message, tag=tag: add_test_log(f"{tag} {message}"),
                    cancel_requested=test_stop_event.is_set,
                )
                if markdown_file.exists():
                    write_docx(
                        output_file,
                        markdown_file.read_text(encoding="utf-8"),
                        native_language=str(profile.get("native_language", "")),
                        translation_languages=list(profile.get("translation_languages") or []),
                        record_type=str(profile.get("record_type", "")),
                        model=model,
                        profile_label=str(profile.get("label", "")),
                    )
                else:
                    add_test_log(f"{tag} Markdown output was not found for Word export: {markdown_file}")
                failures = count_failures(results)
                with test_lock:
                    run_state = test_state["runs"].get(run_id)
                    if run_state is not None:
                        if test_stop_event.is_set():
                            run_state["summary"] = (
                                f"Stopped after {len(results)} image(s), {failures} failure(s)"
                                f"{incomplete_summary_suffix(results)}."
                            )
                        else:
                            run_state["summary"] = (
                                f"Processed {len(results)} image(s), {failures} failure(s)"
                                f"{incomplete_summary_suffix(results)}."
                            )
                        run_state["download"] = str(output_file) if output_file.exists() else ""
                        run_state["markdown"] = str(markdown_file) if markdown_file.exists() else ""
            except Exception as exc:
                # This run's own failure, isolated per the docstring above:
                # record it against this run only and continue with whatever
                # else is still queued, rather than aborting every remaining
                # run the way one outer try/except used to.
                failed_run_ids.add(run_id)
                message = humanize_provider_error(exc, model)
                add_test_log(f"{tag} Failed: {message}")
                with test_lock:
                    run_state = test_state["runs"].get(run_id)
                    if run_state is not None:
                        run_state["summary"] = f"Failed: {message}"

        with test_lock:
            if test_stop_event.is_set():
                test_state["summary"] = "Stopped."
            else:
                completed = sum(1 for run in test_state["runs"].values() if run["download"])
                total = len(test_state["runs"])
                if failed_run_ids:
                    test_state["summary"] = (
                        f"{completed}/{total} run(s) complete, {len(failed_run_ids)} failed."
                    )
                else:
                    test_state["summary"] = f"{completed}/{total} run(s) complete."
    except Exception as exc:
        message = humanize_provider_error(exc, model)
        add_test_log(f"Fatal error: {message}")
        with test_lock:
            test_state["summary"] = f"Fatal error: {message}"
    finally:
        with test_lock:
            test_state["running"] = False
            test_state["current_run_id"] = ""
