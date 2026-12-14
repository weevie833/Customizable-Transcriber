# Harness review against "Unhobbling agent harnesses" (2026-12-14)

Source: Lance Martin, claude.dev/blog/unhobbling-agent-harnesses/ (2026-12-08).
Its claim: structure added to patch older models' weaknesses (verification
rituals, scripted reasoning, boosters, small budgets, intermediate reviewers)
now costs money and sometimes accuracy. Its rule: measure before and after.

Scope: every place the app calls a model, meaning transcription
(`customizable_transcriber/core.py`, prompts built by `static/prompt-builder.js`
+ `prompt_builder_content.py`), XLS Conversion (`xls_conversion/ai_parser.py`),
Translate (`transcript_translation.py`, `translation_offpeak.py`), and Preflight
Test (`handlers/profiles.py`). This app sends single calls, not agent loops, so
the article's sections on tools, sub-agents and time signals don't apply.

Nothing here is a correctness bug. Each item is a cost or quality change to
**test in Test Mode / Index Compare before adopting**, which is what the
article recommends and the app already supports.

## Findings, most worthwhile first

### 1. XLS Conversion preflight is a full extra AI pass (intermediate review step)
`preflight_generic()` (`ai_parser.py:1400`) makes one AI call per image per
language, and conversion is blocked until it passes (`app.js:657`). The page's
own estimate says so: "~N AI calls for preflight ... and again for conversion"
(`app.js:524`). That doubles the calls for each conversion.

What it checks is mostly visible without a model: whether each entry has a
`<Language> Translation:` block, missing images, and entry counts. The app
already reads these block labels without a model elsewhere (`render_entry()`,
the Translate preflight's "already translated" count). The article's example
of a per-step reviewer added ~89% cost with no accuracy gain.

Suggestion: do the presence and missing-image checks in code. Have the
extraction call report problems (an untranslated entry, a fragment), so a
separate AI preflight is only needed when the checks in code can't decide.
Measure with Index Compare on a corrected index before and after.

### 2. Verification rituals in the generated transcription prompt
- `static/prompt-builder.js:491`: "Before you output anything, count the
  distinct ... entries ... your entry count must equal that count".
- `static/prompt-builder.js:754` and `:1133`: "# FINAL CHECK BEFORE YOU
  OUTPUT" lists, which repeat format rules already stated earlier in the prompt.

The article: current models check their own work without being told, and a
"re-check" instruction raised cost ~23% with no gain. Keep the anti-fabrication
reason in that paragraph, because it says why ("a fabricated one reads exactly
like a real record"), and that is the kind of rule the article says to keep.
Candidates to remove are the scripted "count first" step and the FINAL CHECK
lists. Caveat: the entry-count line was added after a real fabricated entry
(Chiusa). Remove it only after a Test Mode A/B on the same images (entry counts
plus CER) shows no regression.

### 3. Post-run checks flag problems but never send them back
`year_check.py` and `page_check.py` are exactly the kind of check the article
endorses: run against finished work, with clear criteria. But they only append
a Notes flag. The article's next step is "send specific verification failures
back to Claude, and limit retries". Possible option: re-send a flagged image
once, with the specific failure ("entry 3's year 1779 is 20 years off its
neighbours, which read 1799"), and keep the flag if the second read agrees.
This costs extra per flagged image, so it's a product decision, not a fix.
Off by default would be the safe shape.

### 4. Claude JSON output budget may be small for always-on thinking
`CLAUDE_JSON_MAX_TOKENS = 16000` (`ai_parser.py:1108`, also used by
`translation_offpeak.py:142`), on a non-streaming `messages.create()`. The
article notes thinking is always on for Opus 5.5 and warns against budgets too
small for the task. Transcription already moved to streaming at 64000 for this
reason (`core.py:922-936`). Data isn't lost, because truncation retries in
halves, but each retry is a paid call. Option: stream the JSON calls too and
raise the cap, then compare retry counts in the usage ledger.

### 5. Effort is used correctly, but one comment misdescribes it
Using `output_config={"effort": "high"}` instead of prompt boosters is what the
article recommends. But the comments at `core.py:937` and `ai_parser.py:1224`
call "high" effort "the closest available lever" to temperature 0. Effort sets
how much the model reasons, not how repeatable its output is. Fix the comment.
Also worth one Index Compare test: XLS extraction at "medium" effort, since
field extraction from an already-corrected transcript is a simpler task than
reading handwriting.

### 6. A few leftover boosters (nit)
`handlers/profiles.py:125` "IMPORTANT: ... Completely ignore", `ai_parser.py:282/291`
"NEVER ...", `ai_parser.py:630` "ALWAYS include a note". Each already gives its
reason, so plain wording would do. Low priority. The rest of the prompts are
already almost free of boosters.

### 7. No channel for "this image is wrong" on unattended (off-peak) runs (low)
The article suggests unattended runs give the model a way to report problems
with the task itself. An off-peak transcription of a blank page, a cover, or
the wrong record type can only show up as free text in Notes. A fixed sentence
such as "IMAGE PROBLEM: <reason>", which the app looks for and logs the way it
handles continuation notes, would let these runs report it.

## Already in line with the article
- Effort and temperature are set with API parameters, not prompt text. There
  are no think tools, no `<brainstorm>`-style scaffolds, and no sub-agents.
- Most fixed rules say when they apply and why (for example the continuation
  sentences "so the downstream XLS Conversion step can recognize ...", and the
  `Entry N -` core rule).
- Deterministic post-processing (render_entry, year/page checks, merge
  invariants) handles the format work, so the prompt doesn't have to.
- Test Mode and Index Compare already measure score and cost before and after
  a change, which the article treats as a requirement.

## Related parked item
Gemini 3.x thinking use (about 63k thinking tokens per image seen in the M-5
off-peak test) is the article's "budget" topic from the other direction. It is
parked pending tester input (see memory); not reopened here.
