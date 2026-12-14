"""Re-reading images the year/page checks flag (customizable_transcriber/recheck.py,
reviews/HARNESS_REVIEW_UNHOBBLING.md finding 3)."""

from __future__ import annotations

from customizable_transcriber import core, recheck

YEARS = {1: 1799, 2: 1799, 3: 1779, 4: 1800, 5: 1800}


def page(year: int, entries: int = 1) -> str:
    return "\n\n".join(
        f"Page 10 - Entry {n}:\n\nDate: 3 Martii {year} [3 March {year}]\n\n"
        f"Latin Transcription: Ego baptizavi {n}\n\nEnglish Translation: On the 3rd day of March {year}."
        for n in range(1, entries + 1)
    )


def _run(tmp_path, monkeypatch, second_reading, recheck_on=True):
    folder = tmp_path / "images"
    folder.mkdir()
    for number in YEARS:
        (folder / f"img_00{number}.jpg").write_bytes(b"\xff\xd8\xff\xe0placeholder")
    calls: list[tuple[str, str]] = []

    def fake_transcribe(*args, image_path, extra_instruction="", **kwargs):
        number = int(image_path.stem[-1])
        calls.append((image_path.name, extra_instruction))
        if extra_instruction:
            return second_reading()
        return page(YEARS[number])

    monkeypatch.setattr(core, "make_client", lambda *a, **k: core.LLMClient(provider="gemini"))
    monkeypatch.setattr(core, "create_gemini_prompt_cache", lambda *a, **k: None)
    monkeypatch.setattr(core, "transcribe_image_with_retry", fake_transcribe)
    logged: list[str] = []
    config = core.TranscriptionConfig(
        image_folder=folder, output_file=tmp_path / "out.md", prompt_file=tmp_path / "unused",
        model="gemini-3.1-pro-preview", delay_seconds=0, system_prompt="sys", recheck_flagged=recheck_on,
    )
    core.run_batch(config, tmp_path, progress=logged.append)
    return (tmp_path / "out.md").read_text(encoding="utf-8"), calls, logged


def test_a_second_reading_that_fits_replaces_the_first(tmp_path, monkeypatch):
    text, calls, logged = _run(tmp_path, monkeypatch, lambda: page(1799))
    rereads = [call for call in calls if call[1]]
    assert [name for name, _ in rereads] == ["img_003.jpg"]
    assert "was read as 1779" in rereads[0][1] and ("about 1799" in rereads[0][1] or "about 1800" in rereads[0][1])
    assert "[3 March 1779]" not in text and "RE-READ" in text
    assert "YEAR CHECK" not in text
    assert any("replaces the first" in line for line in logged)


def test_a_second_reading_that_agrees_keeps_the_first_and_its_flag(tmp_path, monkeypatch):
    text, _calls, logged = _run(tmp_path, monkeypatch, lambda: page(1779))
    assert "[3 March 1779]" in text and "YEAR CHECK" in text and "RE-READ" not in text
    assert any("keeping the first reading" in line for line in logged)


def test_a_second_reading_with_another_entry_count_is_not_kept(tmp_path, monkeypatch):
    text, _calls, _logged = _run(tmp_path, monkeypatch, lambda: page(1799, entries=2))
    assert "[3 March 1779]" in text and "RE-READ" not in text


def test_a_failed_reread_keeps_the_first(tmp_path, monkeypatch):
    def boom():
        raise RuntimeError("provider down")

    text, _calls, logged = _run(tmp_path, monkeypatch, boom)
    assert "[3 March 1779]" in text and "YEAR CHECK" in text
    assert any("re-read failed" in line for line in logged)


def test_off_by_default(tmp_path, monkeypatch):
    text, calls, _logged = _run(tmp_path, monkeypatch, lambda: page(1799), recheck_on=False)
    assert not any(instruction for _name, instruction in calls)
    assert "YEAR CHECK" in text


def test_no_more_than_the_cap_are_reread(tmp_path, monkeypatch):
    names = [f"img_{n:03}.jpg" for n in range(1, 31)]
    body = ""
    for n, name in enumerate(names, start=1):
        year = 1779 if n % 2 == 0 and 2 < n < 29 else 1799
        body += f"\n\n--- START OF RECORD: {name} ---\n\n{page(year)}\n"
    out = tmp_path / "out.md"
    out.write_text("# Transcription Output\n" + body, encoding="utf-8")
    seen: list[str] = []

    def transcribe(name, path, instruction):
        seen.append(name)
        raise RuntimeError("not needed")

    recheck.reread_flagged_images(
        out, names, [tmp_path / n for n in names], False, transcribe, lambda i, t: t, lambda m: None
    )
    assert len(seen) == recheck.MAX_RECHECK_IMAGES


def test_extra_instruction_reaches_the_claude_request(monkeypatch):
    sent: list[dict] = []

    class FakeStream:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get_final_message(self):
            from types import SimpleNamespace

            return SimpleNamespace(
                content=[SimpleNamespace(type="text", text="ok")], stop_reason="end_turn",
                usage=SimpleNamespace(input_tokens=1, output_tokens=1, cache_read_input_tokens=0,
                                      cache_creation_input_tokens=0),
            )

    class FakeMessages:
        def stream(self, **kwargs):
            sent.append(kwargs)
            return FakeStream()

    class FakeClaude:
        messages = FakeMessages()

    core._transcribe_image_claude(FakeClaude(), b"x", "image/png", "sys", "claude-opus-5-5", False, " PLEASE RE-READ")
    assert sent[0]["messages"][0]["content"][1]["text"].endswith(" PLEASE RE-READ")
