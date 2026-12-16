"""Church Morti's own abbreviation presets: offered checked, in their own
checklist (shown only for Morti with a Latin source, by prompt-builder.js),
and each label has an Italian translation."""

from pathlib import Path

from pages.prompt_builder import prompt_builder_page
from prompt_builder_content import PROMPT_BUILDER_MORTI_ABBREVIATIONS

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
