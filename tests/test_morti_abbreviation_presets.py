"""Church Morti's own abbreviation presets: offered checked, in their own
checklist (shown only for Morti with a Latin source, by prompt-builder.js),
and each label has an Italian translation."""

import html
import json
from pathlib import Path

from pages.prompt_builder import prompt_builder_page
from prompt_builder_content import PROMPT_BUILDER_COMMON_ABBREVIATIONS, PROMPT_BUILDER_MORTI_ABBREVIATIONS

I18N = (Path(__file__).resolve().parents[1] / "static" / "i18n.js").read_text(encoding="utf-8")


def test_morti_presets_are_offered_checked_in_their_own_hidden_list():
    page = prompt_builder_page()
    assert 'id="pb-morti-abbrev-checklist" hidden' in page
    assert len(PROMPT_BUILDER_MORTI_ABBREVIATIONS) == 4
    for written, expansion, meaning in PROMPT_BUILDER_MORTI_ABBREVIATIONS:
        assert "|" not in written + expansion + meaning
        assert f'name="mortiAbbrev" value="{written}|{expansion}|{meaning}" checked' in page


def test_morti_preset_labels_are_translated():
    for written, expansion, meaning in PROMPT_BUILDER_MORTI_ABBREVIATIONS:
        assert f'"{written} = {expansion} ({meaning})":' in I18N


def test_common_presets_are_offered_checked_and_translated():
    page = prompt_builder_page()
    written_forms = [written for written, _, _ in PROMPT_BUILDER_COMMON_ABBREVIATIONS]
    assert len(written_forms) == len(set(written_forms))
    for written, expansion, meaning in PROMPT_BUILDER_COMMON_ABBREVIATIONS:
        assert "|" not in written + expansion + meaning
        value = html.escape(f"{written}|{expansion}|{meaning}")
        assert f'name="commonAbbrev" value="{value}" checked' in page
        assert json.dumps(f"{written} = {expansion} ({meaning})", ensure_ascii=False) + ":" in I18N
