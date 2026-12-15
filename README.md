# Customizable Transcriber

Local AI transcription app for archival records, using Google Gemini or Anthropic Claude (your choice per run). It replaces the Colab/Google Drive workflow with local folder input, saved prompt profiles, selected JPEG/PNG source processing, timestamped Markdown output, and timestamped Word document output.

## Easy install (Windows, and Macs with Apple silicon)

**Mac:** download
[Customizable-Transcriber-Mac.dmg](https://github.com/weevie833/Customizable-Transcriber/releases/latest/download/Customizable-Transcriber-Mac.dmg),
open it, and drag **Customizable Transcriber** into **Applications**. Open it
from Applications; macOS asks once whether to open an app downloaded from the
internet (click **Open**). The app is signed and notarized by Apple, so there
is no "Apple could not verify..." warning. The first start opens a Terminal
window that downloads a private copy of Python and the app's packages (a few
minutes), then opens the app in your browser. To update, download the new
disk image and drag the app in again, choosing **Replace**.

**Mac, with Terminal instead:** open Terminal (Applications → Utilities),
paste this line, and press Return:

```bash
curl -fsSL https://raw.githubusercontent.com/weevie833/Customizable-Transcriber/main/install-mac.sh | bash
```

It downloads the latest release into
`~/Library/Application Support/Customizable Transcriber/App`, sets it up, and
starts it. Paste the same line again to update. Both ways install to the same
folder, so you can switch between them.

**Windows, or the ZIP on a Mac:** download the ZIP, extract it, and
double-click **Start Customizable Transcriber (Windows)** or **Start
Customizable Transcriber (Mac)** in the extracted folder. The first run downloads a private copy of Python and the app's packages
(no admin rights, nothing installed system-wide), then opens the app in your
browser. It also adds a shortcut: on the desktop on Windows, and a
"Customizable Transcriber" app in `~/Applications` on a Mac. Step-by-step
instructions, including the one-time security prompt, updating and removing
the app, are in `Install Instructions.txt`.

The manual setup below is for Intel Macs, or for anyone who prefers a terminal.

## Setup

This is a one-time setup, requiring **Python 3.11 or newer** (developed and
tested on 3.11–3.12; 3.11 is the actual floor — Pillow, which the Page zoom
feature uses, requires it). The steps
below are written for macOS; a Windows-
specific callout with the two commands that differ follows step 4.

You'll need Terminal — it's already on your Mac, in Applications → Utilities
→ Terminal (or press `⌘ Space`, type "Terminal", press Return).

**1. Check that Python 3 is installed.** Paste this into Terminal and press
Return:

```bash
python3 --version
```

If you see `Python 3.11` or newer, you're set — skip to step 2. If you get an
error, or a prompt asking to install Command Line Tools, install Python from
[python.org/downloads](https://www.python.org/downloads/) first, then run
`python3 --version` again to confirm.

**2. Move into the project folder.** The project folder is the one that
directly contains `app.py` and `requirements.txt`. Its name depends on how you
got the app (a ZIP download unpacks as `Customizable-Transcriber-main`; a
folder from an older version may still carry an older name), so look for those
two files rather than a particular name. **Don't use the
`customizable_transcriber` folder inside it** — that's part of the app's code,
and setup fails there with "Could not open requirements file".

In Terminal, type `cd ` (with a trailing space, don't press Return yet), then
drag the project folder from Finder into the Terminal window — it fills in the
correct path for you — then press Return:

```bash
cd path/to/your-project-folder
```

To confirm you're in the right place, type `ls` and press Return: the list
should include `app.py` and `requirements.txt`.

**3. Create and activate a virtual environment.** This keeps this app's Python
packages separate from anything else on your Mac. Paste each line below
separately, pressing Return after each one:

```bash
python3 -m venv .venv
source .venv/bin/activate
```

Your Terminal prompt should now start with `(.venv)` — that confirms it
worked.

**4. Install the app's dependencies:**

```bash
pip install -r requirements.lock
```

`requirements.lock` lists the exact version of every package the app uses,
the same set the double-click installers install and the tests run against.
(`requirements.txt` lists only the app's direct dependencies; don't install
from it, because the other packages would then be whatever versions pip picks
that day.)

**Using Windows instead of macOS?** Steps 1–4 are the same idea, but two
commands differ:

- Open a terminal via Command Prompt or PowerShell (Start menu → type
  "cmd" or "PowerShell") instead of Terminal.app.
- Step 2's `cd` works the same way; there's no drag-and-drop shortcut, so
  type or paste the full path yourself, e.g. `cd C:\Users\you\Documents\
  Customizable-Transcriber-main`. Use `dir` instead of `ls` to check the
  folder contains `app.py` and `requirements.txt`.
- Step 3's activation command is different — use this instead of
  `source .venv/bin/activate`:

  ```bat
  .venv\Scripts\activate
  ```

  (PowerShell users: if this is blocked by the execution policy, run
  `.venv\Scripts\Activate.ps1` instead, or launch `cmd.exe` for this step.)
- Everywhere else in this README, `python3` and `pip` also work as plain
  `python` and `pip` on most Windows Python installs — use whichever one
  step 1 confirmed works for you.

**5. Set up your API key.** The app supports both Google Gemini and
Anthropic Claude models — pick whichever provider's model you plan to run,
and one of these two ways to supply its key (you don't need both):

- **Paste it into the browser each run (simplest).** Skip this step. The web
  app has an `API key` field you paste into before each run, matching
  whichever model you selected (a Gemini key for a Gemini model, a Claude
  key for a Claude model); it's never written to a file.
- **Save it once** as a convenience for the small, single-image tools. The
  file goes in the app's own data folder, not the app folder, so replacing
  the app folder on an update never deletes it:

  - macOS: `~/Library/Application Support/Customizable Transcriber/.env`
  - Windows: `%APPDATA%\Customizable Transcriber\.env`
  - Linux: `~/.local/share/Customizable Transcriber/.env`

  On macOS/Linux, create it readable only by you (run from the app folder):

  ```bash
  mkdir -p ~/Library/Application\ Support/Customizable\ Transcriber
  (umask 077 && cp .env.example ~/Library/Application\ Support/Customizable\ Transcriber/.env)
  ```

  On Windows, copy `.env.example` to that folder (paste `%APPDATA%` into the
  File Explorer address bar to open it) and rename the copy to `.env`. Then
  open `.env` in any text editor (TextEdit works fine) and replace
  `your_api_key_here` with your real key(s) — set whichever provider(s) you
  actually plan to use, leaving the other blank or removed is fine:

  ```bash
  GEMINI_API_KEY=your_api_key_here
  ANTHROPIC_API_KEY=your_api_key_here
  ```

  `.env` holds your API keys in plain text. On a computer other people also
  log into, prefer pasting the key into the browser each time instead of
  saving it. A `.env` in the app folder from an older setup still works: the
  app copies it to the data folder (readable only by you) the first time it
  starts, and the Mac installers do the same before an update. A key
  exported in your shell's environment takes precedence over either file.

  **This only skips the paste step for the quick, single-image tools** —
  Prompt Builder's `Preflight Test` and XLS Conversion's `Detect Languages`,
  both of which make one bounded, low-cost AI call. **The batch tools
  (Transcribe, Test Mode, and XLS Conversion's Parse/Preflight) always
  require you to paste the key into the browser, even with a `.env` file
  present.** That's deliberate, not a bug: pasting the key is this app's
  "yes, I mean it" confirmation before committing to a run that can process
  hundreds or thousands of images at real, per-image cost — a saved key you
  never have to look at again would make it too easy to kick off a large
  batch without meaning to.

## Run The Local Web App

```bash
python3 app.py
```

Leave that Terminal window open — the app keeps running there for as long as
the window stays open. Then open this address in your web browser:

```text
http://127.0.0.1:8765
```

To stop the app, click back into that Terminal window and press `Control C`.

### Running it again later

You don't need to repeat the setup above every time — that part is one-time.
Each time you come back to use the app, open Terminal and run just these three
lines:

```bash
cd path/to/your-project-folder
source .venv/bin/activate
python3 app.py
```

(`path/to/your-project-folder` is the same folder you used in step 2 — the
one containing `app.py`.)

(On Windows, use `.venv\Scripts\activate` in place of the middle line — see
the Windows callout under step 4 above.)

### Updating to a newer version

Download the latest copy of this project and replace your existing project
folder (the one containing `app.py`, whatever it's named) with it, then repeat
steps 3–4 above
(`python3 -m venv .venv` / `source .venv/bin/activate` / `pip install -r
requirements.lock`) inside the new folder — dependencies can change between
versions, so it's worth reinstalling them rather than assuming the old
`.venv` still matches.

**Your own saved profiles are not affected by this.** They live outside the
app folder (see "Saved profiles" below), so replacing the folder never
touches them — everything you've created will still be there the first time
you open the updated app.

The home-page header links to the unified XLS Conversion interface:

```text
http://127.0.0.1:8765/xls-conversion
```

XLS Conversion accepts a local DOCX transcription and produces downloadable
XLSX and CSV files. Select the source type, image range, model, and API key,
then run the preflight before conversion. The preflight checks that every
entry in the requested image range has the selected language's text, without
changing the source. For a transcript made by this app it reads the block
labels and makes no AI calls; only images whose text it can't read are sent
to the AI. Six record types are configured: Church Battesimi, Church
Matrimoni, Church Morti, Civil Nati, Civil Matrimoni, and Civil Morti.

Choose the source folder with the `Browse…` button on the Transcribe or Test Mode page (native folder dialog); it's saved locally on your machine, not in the repo, and reused until you change it. Select a saved prompt profile before running; the selected profile controls the role/local context, reference material, and output format.

Current web app behavior:

- Recursively scans source subfolders for the selected source file type.
- Supports `JPEG` (`.jpg`, `.jpeg`) and `PNG` (`.png`) from the web UI.
- Runs a preflight check before transcription to confirm the selected file type exists in the source folder.
- Sorts date folders chronologically.
- Lets you choose `Oldest-to-newest` or `Newest-to-oldest`; `Oldest-to-newest` is the default.
- Provides both Gemini (Pro tier) and Claude (Opus and Sonnet) model options.
- Requires the user to paste an API key matching the selected model's provider (a Gemini key for a Gemini model, a Claude key for a Claude model) and choose a saved prompt profile before a run can start. The dropdown starts at `Select a Profile` to prevent accidental runs with the wrong profile.
- Shows a centered audible alert if `Preflight Check` is clicked before a matching API key is pasted or before a prompt profile is selected.
- Keeps a visible `Confirm settings` box beside the run controls. Clicking `Preflight Check` fills it with process order, file type, and prompt profile, disables `Preflight Check`, and enables `Confirm and run`.
- Optional `Page zoom` (Gemini models only, off by default): each photo of two facing pages is sent together with a full-resolution crop of each page, which helps the model read small or ornate handwriting on high-resolution photos. `Preflight Check` looks at the first few photos on your own computer (no API call) and suggests turning it on when they look like high-resolution two-page photos, or warns when it is on but unlikely to help. A profile can turn it on by default (Prompt Builder, two-facing-pages layout), and Test Mode can run the same model with and without it to compare.
- Selecting a prompt profile loads its saved role/local context, reference material, and output format into plain-text editable boxes for inspection before running.
- The app saves profile edits as JSON automatically, so quotes, brackets, and commas typed into the editor boxes do not break profile-file syntax.
- If those boxes are edited before running, the app prompts to update the selected profile or save a new named version.
- The `Save Profile` button stays active when the app is not running. It saves a new named profile, or lets you replace the selected profile or save a new version when the name field is blank.
- The `Reset` button beside the Source folder restores default settings, clears the profile editor, and returns the prompt dropdown to `Select a Profile`.
- The profile-editing area below the preflight/run controls is visually separated with a divider and pale grey background, keeping run configuration decisions grouped above it.
- The app validates the pasted API key with a small preflight request before starting the image batch.
- Writes each processed image to a timestamped `.md` file as soon as the response is received.
- Creates a timestamped `.docx` Word document when the run finishes or is stopped, saved to the same per-user data location as saved profiles (see "Saved profiles" below) — not inside the app folder.
- Updates run status automatically while processing.
- Lets `Refresh Status` update only the Progress Console without reloading or resetting the rest of the app.
- Supports a `Stop` button that stops before the next image. If the model is already processing an image, stop takes effect after that request finishes.

Translating a corrected transcript:

- You can transcribe without a translation, correct the native-language text in Word, and add the translation afterwards, so you only make each correction once. Open `Translate completed transcript` on the Transcribe page (above the Progress Console) and choose the corrected DOCX.
- Choose English, Italian, or both, and the translation style: whether to expand abbreviations, whether to convert names to their English or Italian form, and which honorifics stay with a name in a role (Don and Master by default).
- The app finds the prompt profile named in the document and uses its description of the register (date conventions, abbreviations, names) as background. If that profile isn't on your computer, the translation still runs without it, or you can choose another profile.
- `Preflight Check` reads the document and checks your API key with one tiny request. It shows how many entries will be translated and a rough token count, and flags any problems before you spend anything. `Translate` stays disabled until the preflight passes.
- Your corrected text is never rewritten. The app adds each translation after its entry in the same layout as a profile that translates during transcription, so XLS Conversion reads the result the same way. Entries you joined across images are accepted as written.
- Progress shows in the Progress Console. `Download Document` gives the translated transcript and `Download Translation Report` lists what was translated, skipped, or had a problem. Running the translation again on the translated file only translates what is still missing.

Saved profiles:

- The app's own `profiles/` folder is reserved for shipped, read-only example
  profiles. It currently ships one — **Chiusa Sclafani Battesimi V4**, a
  fully-formed baptism-register profile — so you have a real, complete
  reference to explore in Prompt Builder (Load an existing profile to edit)
  or select directly on the Transcribe page, even before creating a profile
  of your own.
- **Every profile you create or edit yourself — through `Save Profile`,
  Prompt Builder, or the profile-editor boxes — is saved outside the app
  folder entirely**, in a per-user data location:
  - macOS: `~/Library/Application Support/Customizable Transcriber/profiles/`
  - Windows: `%APPDATA%\Customizable Transcriber\profiles\`
  - Linux: `$XDG_DATA_HOME/Customizable Transcriber/profiles/` (or
    `~/.local/share/Customizable Transcriber/profiles/` if that variable isn't set)

  Each profile is one `.json` file. These folders are hidden by default. On
  Windows, paste `%APPDATA%\Customizable Transcriber\profiles` into the File
  Explorer address bar (or the Win+R Run box) and press Enter; it is normally
  `C:\Users\<your name>\AppData\Roaming\Customizable Transcriber\profiles`.
  On a Mac, choose Go > Go to Folder in Finder and paste the macOS path above.
  To give a profile to someone else, use Import/Export Profiles on the
  Prompt Builder page rather than copying files from this folder.

  This is deliberate: it's what keeps your own profiles safe when you update
  the app later. Updating means downloading a fresh copy of this project and
  replacing the old project folder — since your profiles live
  outside that folder, replacing it never touches them. You'll see every
  profile you've saved again the moment you launch the updated app, with
  nothing to move or back up yourself.
- Every generated `.docx`/`.md` output (Transcribe and Test Mode alike) is
  saved to the same per-user location, in an `outputs` subfolder next to
  `profiles` above (e.g. `~/Library/Application Support/Customizable
  Transcriber/outputs/` on macOS) — for the same folder-replace-safety
  reason.
- The prompt profile dropdown always starts at `Select a Profile` when the app
  starts or reloads, even if you used one last time — this is deliberate, to
  prevent an accidental run with the wrong profile.
- To create a new profile directly, enter a name in `Save new custom profile as`, fill the three profile text boxes, and click `Save Profile`.

Prompt behavior:

- The app adds the source-relative `START OF RECORD` header automatically.
- Prompts tell the model not to add duplicate record headers or filenames.
- Source line breaks are collapsed into continuous paragraph text.
- An entry that runs across two consecutive images gets preset continuation notes: the record where it starts ends with `Notes: ENTRY CONTINUES ON THE NEXT IMAGE -- ...` (naming the next image's record), and the next record opens with `Notes: ENTRY CONTINUES FROM THE PREVIOUS IMAGE -- ...`. The model is what recognises the split (the prompt tells it to write a fixed sentence when an entry is cut off or picks up mid-record); the app then rewrites that sentence into the preset note above, adds the neighbouring record's name and moves the next-image note to the end of the record, so both notes sit at the `START OF RECORD` boundary. XLS Conversion uses them to merge the two halves into one row. **If the model misses a split, no note is written and the halves are not merged -- spot-check pages where an entry runs off the bottom.**
- Civil Nati and Civil Matrimoni can describe a separate baptism / church-wedding column on the register page; Prompt Builder then asks for that column's formula and the transcript gets its own `Baptism Record:` / `Church Wedding Record:` block.
- Year check: after a run, each entry's year (from its `Date:` line) is compared with the years on the nearest images either side. An entry whose year is ten or more years off -- typically a misread digit, such as 1799 read as 1779 -- gets `YEAR CHECK -- ...` added to its Notes line, and the Progress Console reports which images were flagged. It only flags; it never changes a year, because loose or misbound leaves really can be out of order. The first and last images of a run, and runs of non-consecutive pages, can't be judged.
- Page check: after a run, each image's page numbers (from the `Page N:` locators) are compared with the sequence the nearest images either side form, advancing one page per photo or two (facing pages). An entry whose page number doesn't fit -- such as pages 4, 9, 6 where 4, 5, 6 was expected -- gets `PAGE CHECK -- ...` with the expected page added to its Notes line; an entry whose page number is `[illegible]` gets the page the surrounding images suggest. It only flags; it never changes a page number, because missing photos or misbound leaves really do break the sequence. The first and last images of a run, and runs with gaps between photos, can't be judged.
- Prompt Builder's Example entries take an optional Date line, a Main entry, an optional Baptism / Church Wedding Record, and an optional Continuation, so the model can copy the exact `Date:` and block layout.
- Italian transcriptions preserve source abbreviations such as `Ant:o`.
- English translations expand clear abbreviations, for example `Ant:o` as `Antonio`.

## Files

- `app.py`: localhost web app — routing and the Handler class only.
- `pages/`: the five page-rendering functions (Transcribe, Test Mode, Prompt Builder, Home, Privacy), one module each.
- `app_state.py`: in-memory run state (the live Transcribe/Test Mode status) and machine-local settings (remembered source folder, output location).
- `profiles_store.py`: where prompt profiles live on disk and every load/save/update/delete/import/export operation on them.
- `prompt_builder_content.py`: static reference content (record-type formulas, vocabulary checklists) for the Prompt Builder page.
- `docx_package.py` / `test_mode/report_docx.py`: DOCX-writing helpers — generic OOXML package XML, and the Test Mode comparison-report builder specifically.
- `customizable_transcriber/core.py`: shared transcription logic, model registry, and selected source-type scanning.
- `transcript_translation.py` / `handlers/transcribe_translate.py`: the Transcribe page's "Translate completed transcript" feature (parsing a corrected DOCX, the translation prompt, inserting translations, the report).
- `profiles/worksheets/`: source (`build.js`) and generated EN/IT Prompt Builder DOCX worksheets, one per record type; `static/prompt-builder-worksheets/` holds the downloadable zips. After changing the Prompt Builder questionnaire, rebuild with `node build.js .` in that folder and re-zip.
- `profiles/`: saved JSON prompt profiles — the single source of truth the app reads. `profiles/sources/` holds source material (lexicons, corrections, build scripts) that generates specific profiles; it is not itself loaded by the app.
- `xls_conversion/`: unified DOCX-to-XLSX/CSV page and source-specific extraction helpers.
- `static/`: shared CSS/JS every page loads (`base.css`, `app-shell.css`, `app-common.js`) plus page-specific scripts (`i18n.js`, `prompt-builder.js`).
- `tests/`: pytest regression suite (see "Running the tests" below).

Generated Markdown and Word document output, and every profile you save,
live outside this folder entirely — see "Saved profiles" above and the
paragraph below it. Nothing this app writes while running lands inside the
project folder itself, so a full folder replace during an update (see
"Updating to a newer version" above) can never delete it.

See [`docs/DESIGN.md`](docs/DESIGN.md) for the design rationale behind the
codebase structure above, fixed security defects, and register-specific
parsing rules — the "why," not just the "what."

## Running the tests

Only needed for development, not for regular use of the app.

```bash
pip install -r requirements.lock -r requirements-dev.txt
python3 -m pytest tests/
```

There's a second, separate offline regression suite for `xls_conversion/`'s
non-live regex parser (see `xls_conversion/tests/run_parser_test.py` for what
it does and doesn't cover); it needs Node on `PATH` but no API key or network
access:

```bash
python3 xls_conversion/tests/run_parser_test.py
```

Both run via GitHub Actions (`.github/workflows/tests.yml`). Every push and pull
request runs them on Linux (Python 3.11 and 3.12); Windows and macOS run weekly,
on demand (Actions tab -> Tests -> Run workflow) and on `v*` tags, to stay within
the free tier's Actions minutes on a private repo. Docs-only changes skip CI.

## Data & Privacy

This app runs entirely locally — there is no hosted service and no central
server operated by its authors. The one exception: transcription and
extraction requests send source content to whichever AI provider (Google
Gemini or Anthropic Claude) you select, directly from your machine. If
you're deploying this for an institution (a parish, a diocesan archive) or
processing material that could involve living individuals, see
[`PRIVACY.md`](PRIVACY.md) for what that means for GDPR and similar
regulatory obligations, and who is responsible for what.
