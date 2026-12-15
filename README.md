# echo

Turn PDFs, EPUBs, Markdown and text files into **chaptered audiobooks**.
Kokoro is the default local narrator; choose Qwen for another local voice, or
Edge for free online synthesis.

```bash
python create_audio.py my_book.epub
# -> my_book.m4b, with chapter marks, title and author

python create_audio.py -g "Meditations" --author "Marcus Aurelius"
# searches Project Gutenberg, downloads it, and narrates it — cover art included

python create_audio.py --research "the history of the marine chronometer" --name chronometer
# researches the topic, then narrates the report it writes
```

- **Three sources.** A file you already have, one of Project Gutenberg's 75,000
  free public-domain books, or a topic researched on the spot and narrated as a
  report.
- **Structure-aware.** Headings become chapters; tables, figures, code blocks,
  footnote markers, running headers and Project Gutenberg boilerplate are left
  out of the narration.
- **Local and cloud engines behind one interface.** Switch with `--engine`; add one without
  touching the pipeline.
- **Small by default.** The base install is ~100 MB with no ML runtime and no model
  weights; local synthesis is a tier you opt into.
- **Safe to leave running.** Every chunk is retried, and an interrupted run
  resumes from the chunks already on disk instead of starting the book again.
- **A library as well as an app.** `from echo import speak_chapters` gives any
  project chaptered speech — see [Using echo as a library](#using-echo-as-a-library).
- **CLI or desktop app.** The GUI is an optional layer; the CLI never depends on
  it. Both convert books back to back: the app has a conversion queue, the CLI a
  folder-at-a-time script.

# Installation

```bash
python3.13 -m venv .venv
source .venv/bin/activate            # Windows: .\.venv\Scripts\Activate.ps1
pip install -r requirements-local-llm.txt  # Kokoro and Qwen on Apple Silicon
```

ffmpeg joins the audio and writes chapters. It comes with the install, as the
`imageio-ffmpeg` wheel's static build for macOS, Linux or Windows, so there is
nothing else to install. A system ffmpeg on `PATH` is used only if that wheel is
missing.

That's the **lite** install: ~100 MB, with **no machine-learning runtimes, no model
weights and no local LLM**. Its available voices use online services, and `--engine edge` needs no
credentials. To use only this tier, pass `--engine edge` explicitly. The default
Kokoro engine requires the local tier installed above.

## Choosing a tier

Measured `site-packages` sizes on Python 3.13:

| Install | Size | What you get |
| --- | --- | --- |
| `requirements.txt` | **100 MB** | Everything below plus `--engine edge`. No local models. |
| `requirements-api.txt` | — | + Gemini Deep Research and text normalization. No speech engines. |
| `requirements-pdf-layout.txt` | +180 MB | + real PDF heading detection (see the caveat below) |
| `requirements-local-llm.txt` | ~2 GB plus weights | + `kokoro` (default) and `qwen`: offline synthesis on Apple Silicon |

The local tier is the default narration setup. The tiers are additive, so
`pip install -r requirements-api.txt` gives you the core plus research and text normalization.

**The PDF caveat.** The lite install reads a PDF's own text layer: the book converts
fine, but chapter breaks are *inferred* from short shouted lines rather than
*detected* from real headings, so a structured PDF yields coarser chapters, and its
tables are read aloud rather than skipped. Structured extraction needs
`pymupdf4llm`, which pulls `pymupdf-layout` → `onnxruntime` — about 180 MB of ONNX
inference. That is a poor trade if you mostly convert EPUBs with cloud voices, so it
is opt-in. echo says which backend it used, and how to get the other one.

It is not a strict downgrade either. On a **scanned** PDF the layout backend currently
still leaves a few of its own picture-text sentinel markers in the narration, while the
lite path's Tesseract OCR produces clean prose — so if you have the layout extra
installed and a scanned book comes out mangled, pass `--force-ocr`.

## Other extras

| Extra | Install | What it adds |
| --- | --- | --- |
| Desktop GUI | `pip install -r requirements-gui.txt` | `python echo_gui.py` |
| Hard documents | `pip install docling` | `--docling` for PDFs the fast path mangles |
| Scanned PDFs | `brew install tesseract` | OCR for pages with no text layer |

Scanned-PDF OCR goes through PyMuPDF's built-in Tesseract support, so Poppler,
`pdf2image` and OpenCV are not needed.

## `.env` configuration

Every setting has a sensible default; this file only overrides them.

```ini
# Output
DEFAULT_OUTPUT_FOLDER="/Users/you/Audiobooks"
DEFAULT_FORMAT="m4b"            # m4b (chaptered) | mp3
M4B_BITRATE="64k"               # AAC/MP3 bitrate when re-encoding
WRITE_TRANSCRIPT="false"        # also write .srt when the engine reports timings

# Synthesis
DEFAULT_ENGINE="kokoro"         # kokoro | qwen | edge | mlx
DEFAULT_VOICE="en-GB-SoniaNeural"
DEFAULT_SPEED="1.0"             # baked into the audio; 1.0 keeps the file re-usable
DEFAULT_CHUNK_SIZE="8000"       # characters per request, capped by the engine's own limit
DEFAULT_MAX_RETRIES="3"
DEFAULT_RETRY_BACKOFF="2.0"     # seconds before the first retry, doubling after that

# Structure
CHAPTER_HEADING_LEVEL="2"       # headings at or above this level start a chapter
MIN_CHAPTER_CHARS="400"         # fold shorter sections into a neighbour; 0 keeps all

# Project Gutenberg
GUTENBERG_DIR="~/.cache/echo/gutenberg"   # where downloaded books are cached

# Gemini Deep Research
RESEARCH_AGENT="standard"        # standard | max | pro
RESEARCH_AGENT_ID=""             # override the agent id outright when previews are renamed
RESEARCH_DIR="resources/research"          # kept reports land here (gitignored)
RESEARCH_POLL_SECONDS="15"
RESEARCH_TIMEOUT_SECONDS="1800"  # give up (and cancel) after 30 minutes

# Gemini research and text normalization
GEMINI_API_KEY="..."            # for --research and --normalize gemini
                                # (GOOGLE_API_KEY works too)

# Local synthesis (Apple Silicon)
MLX_TTS_MODEL="prince-canuma/Kokoro-82M"
MLX_TTS_VOICE="af_heart"
MLX_LANG_CODE=""                # blank infers the language from the voice name


# Optional LLM text normalization
NORMALIZER="off"                # off | local | gemini
LOCAL_LLM_BASE_URL="http://localhost:1234/v1"
LOCAL_LLM_MODEL="qwen3"
LOCAL_LLM_API_KEY="not-needed"  # most local servers ignore this
GEMINI_TEXT_MODEL="gemini-2.5-flash"      # used by --normalize gemini
NORMALIZER_LENGTH_TOLERANCE="0.25"        # reject a rewrite that drifts this much in length
```

# Speech engines

```bash
python create_audio.py --list-engines     # shows which are ready, and why not
```

### `edge` — Microsoft Edge voices

Free, no account, 322 voices, nothing to install. It reaches an unofficial
endpoint, so it occasionally returns a websocket 403 — echo retries, and a
failed run resumes. It is also the only engine that reports word timings, so
`--transcript` produces an `.srt`.

### `kokoro` and `qwen` — local narration on Apple Silicon

Kokoro is the default, using Heart (`af_heart`). Qwen uses the tested 0.6B
CustomVoice 8-bit checkpoint and defaults to Ryan. Both run offline after the
first model download, with no narration charges. Choose either in the GUI's
Engine menu or with `--engine`:

```bash
pip install -r requirements-local-llm.txt  # Python 3.13
python create_audio.py book.epub                     # Kokoro / Heart
python create_audio.py book.epub -e qwen              # Qwen / Ryan
python create_audio.py book.epub -e qwen -v Aiden
python create_audio.py --list-voices -e qwen
```

Kokoro's model files are about 340 MB; Qwen's are about 2 GB. Qwen generates
more slowly and its speed control is applied by ffmpeg during assembly. Neither
engine currently supplies word timings. Switching models does not reuse audio
from another model in an unfinished conversion.

Kokoro needs the phonemizer setup in `requirements-local-llm.txt`, including its
espeak fallback; use Python 3.13. Qwen alone needs `pip install 'echo-tts[mlx]'`
and does not use Kokoro's phonemizer. If the local default is unavailable, the
app reports that setup is needed; it does not silently choose online narration.

`MLX_TTS_VOICE` and `MLX_LANG_CODE` configure Kokoro. Qwen has separate
`QWEN_TTS_VOICE` (Ryan), `QWEN_LANG_CODE` (English), and `QWEN_TTS_MODEL`
settings. A Qwen override must be a CustomVoice checkpoint or a local directory
containing one. Base and VoiceDesign checkpoints need different inputs and are
not supported by this adapter.

The legacy `mlx` engine remains available for `MLX_TTS_MODEL` configurations.
The explicit `kokoro` and `qwen` choices stay independent of that override.

# Getting a book from Project Gutenberg

Project Gutenberg hosts tens of thousands of public-domain books. echo can search
the catalogue, download one, and narrate it in a single command — no account, no
API key.

```bash
# See what matches before committing
python create_audio.py -g "art of war" --list-matches

     id   downloads  formats            title — author
    132      13,426  epub,text,html     The Art of War — Sunzi, active 6th century B.C.
  17405       7,795  epub,text,html     The Art of War — Sunzi, active 6th century B.C.
  ...                                   (download counts change, so will the order)

# Convert the best match, or pin an exact edition
python create_audio.py -g "art of war"
python create_audio.py --gutenberg-id 132 -e mlx -s 1.5
```

Results are ranked by how well the **title** matches, then by whether an EPUB
edition exists, then by popularity — so the canonical edition wins rather than an
obscure reprint that happens to have an exact title.

Three things happen automatically:

- **EPUB is preferred over plain text.** Gutenberg's EPUBs carry heading markup,
  so you get real chapter marks. The text editions are one long stream.
- **Title, author and cover art** come from the catalogue and are embedded in the
  finished file, so it looks right in a library.
- **Downloads are cached** in `~/.cache/echo/gutenberg`, so trying a second voice
  doesn't re-fetch the book.

Front matter, the licence appendix, and title-page fragments are stripped, and a
byline heading never becomes a chapter name. `Meditations` (#2680) comes out as 17
chapters — the introduction, the twelve books, and the appendices.

In the desktop app, **Project Gutenberg…** on the source button opens the same
search, and fills in the name and metadata fields for you.

# Researching a topic

Instead of a book you already have, you can have **Gemini Deep Research** investigate
a topic and narrate its report.

```bash
python create_audio.py \
  --research "the history of the marine chronometer and its effect on navigation" \
  --name chronometer --save
```

`--name` is required — Deep Research has no filename to derive the audio name from —
and it becomes the audio filename and the metadata title.

Deep Research is a **real agent, not a prompt**. It plans, runs many web searches,
reads pages and writes a cited report, so:

- **A run takes several minutes.** A measured example: a standard-agent run on a
  focused historical topic took **8.9 minutes** and produced about 1,800 narrated
  words — 14.5 minutes of audio across 4 chapters. echo reports elapsed time while it
  waits, and gives up after 30 minutes, cancelling the job rather than leaving it
  running.
- **A free-tier API key works** — verified. Quotas still apply: if you exhaust the
  allowance you get a `budget_exceeded` status, which echo reports in those words
  rather than as a generic failure.
- `--agent standard` (default), `max` (many more searches, slower) or `pro`.

With `--save`, two files are kept in `resources/research/` (gitignored):

| File | Contents |
| --- | --- |
| `<name>.md` | the narration source — citations and link furniture stripped |
| `<name>.notes.md` | the full cited report, the topic, the agent, the search count |

The citations are deliberately *not* narrated; they live in the notes file. Without
`--save`, only the narration source is written, to a temporary directory.

In the desktop app this is the **Deep Research…** entry on the source button, with
live progress and a stop button.

## Researching without an API key

If you'd rather not use a Gemini key — or you've exhausted its quota — the repo ships
a Claude Code command that does the research and writes the same kind of file:

```
/research the invention of the marine chronometer
```

It searches the web, writes `resources/research/<name>.md` in narration-ready form
plus a `.notes.md` of sources, and tells you the command to convert it. Because echo
narrates any `.md` file, nothing in the backend needs to know the report came from
here rather than from Gemini — the file *is* the interface. See
`.claude/commands/research.md`.

> **A note on the API, since it is easy to get wrong.** Deep Research is reached
> through `client.interactions.create(agent=…, background=True)` and polled — not
> through `generate_content`, and not as a tool you attach to a model. The variants
> are *agents* (`agent=`), their ids are date-stamped previews, and interaction
> statuses are lowercase. See `echo/research.py`.

# Usage

## Command line

Start with a short passage. Use `echo-audio` after an editable install, or replace
it with `python create_audio.py` from this directory.

```bash
echo-audio --doctor
echo-audio book.pdf --inspect
echo-audio book.pdf --preview --voice af_heart
echo-audio book.pdf --text-only --chapters 1,3-5
echo-audio book.pdf --preset audiobook --lexicon names.yaml
```

Inspection and text export work without a speech runtime. Inspection reports
chapter titles, skipped blocks, unreadable pages and listening time at about
150 words per minute. The Kokoro generation estimate assumes 24× playback
speed from a short Apple Silicon benchmark. Check the warnings before rendering
scanned books. The CLI logs warnings and continues with the available text.

**Presets.** Natural keeps the configured speed and engine pacing. Audiobook
uses 0.95× and adds space between paragraphs, headings and chapters. Study
uses 0.9× and longer paragraph breaks. News uses 1.1×. Technical expands common
English notation such as currency, units and percentages. An explicit `-s`
overrides the preset rate.

**Pronunciations.** Use a JSON or YAML dictionary of case-sensitive terms.
The longest matching phrase wins. Book entries override the global dictionary
at `~/.config/echo/pronunciations.json`. For example, save this as `names.yaml`:

```yaml
pronunciations:
  SQL: sequel
  API: A P I
```

**Reuse.** Interrupted conversions keep completed chunks beside the audiobook.
To reuse speech after a successful conversion or an edit, pass
`--cache-dir ~/Library/Caches/Echo`. The cache stores audio and available word
timings until you remove its `speech-v1` directory. Each reuse still assembles
and tags a new file. Omit this option for sensitive material.

```bash
# Defaults: Kokoro Heart, M4B with chapters
python create_audio.py book.epub

# Pick an engine, voice and speed
python create_audio.py book.pdf -e mlx -v bf_emma -s 1.5

# Plain MP3, with metadata and cover art
python create_audio.py book.txt -f mp3 \
  -m '{"title": "A Great Book", "author": "An Author", "image_path": "cover.jpg"}'

# A page range from a PDF, plus the narrated text and a transcript
python create_audio.py book.pdf --first-page 30 --last-page 120 --save --transcript

# Optional LLM normalization ("Dr." -> "Doctor", "§4.2" -> "section four point two")
python create_audio.py book.pdf --normalize local

# Browse voices
python create_audio.py --list-voices -e qwen
```

| Flag | Meaning |
| --- | --- |
| `-o, --output` | where to write the audio (default: beside the source) |
| `-e, --engine` | `kokoro` (default), `qwen`, `edge`, `mlx` |
| `-v, --voice` | voice id for that engine (default: the engine's own) |
| `-s, --speed` | playback multiplier, 0.5–3.0 |
| `-f, --format` | `m4b` (chapters) or `mp3` |
| `-n, --normalize` | `off`, `local`, `gemini` |
| `-m, --meta` | JSON with `title`, `author`, `image_path` |
| `--first-page`, `--last-page` | PDF page range (1-indexed, inclusive) |
| `--force-ocr`, `--docling` | override how a PDF is read |
| `--save`, `--transcript` | write `.narration.txt` and request `.srt` when complete word timings exist |
| `--inspect`, `--text-only` | inspect or export narration before synthesis |
| `--preview` | audition the opening or a sample when no document is given |
| `--chapters` | select chapter numbers or inclusive ranges in reading order |
| `--preset`, `--lexicon` | choose pacing and pronunciation overrides |
| `--doctor` | check Python, ffmpeg, engine dependencies and cached model configuration |
| `--cache-dir` | keep synthesized chunks for reuse across conversions |
| `--json` | print machine-readable results, keeping diagnostics on stderr and previews unopened |
| `--no-resume` | ignore chunks left by an interrupted run |
| `--list-engines`, `--list-voices` | inspect what's available |
| `--debug` | verbose logging |
| `-g, --gutenberg` | search Project Gutenberg for this title instead of using a file |
| `--author` | narrow the Gutenberg search |
| `--gutenberg-id` | convert an exact Gutenberg book id |
| `--language` | catalogue language to search (default: `en`) |
| `--list-matches` | show Gutenberg matches with ids, then exit |
| `--prefer` | `epub` (default, keeps chapters) or `text` |
| `-r, --research` | research this topic with Gemini Deep Research and narrate the report |
| `--name` | names the audio file and the title; **required** with `--research` |
| `--agent` | Deep Research depth: `standard` (default), `max`, `pro` |

Convert a whole folder with `python bulk_generate.py /path/to/books`.
The batch checks for conflicting names before renaming or writing, skips
`.narration.txt` exports and requires `--overwrite` to replace existing audio.
It prepares one book ahead and can synthesize while the previous book is assembled.

## Desktop app

```bash
pip install -r requirements-gui.txt
python echo_gui.py
```

Drop a file onto the form or use **Browse**. Expand **Engine and voice filters**
to change engines. Edge sends text to Microsoft. Kokoro and Qwen synthesize
locally after downloading their models.

- **Review text** appears beside Browse after you select a source. You can edit or exclude chapters, compare normalization
  changes and audition selected text. Edits apply to the conversion and leave
  the original file alone.
- **Compare voices** under **Engine and voice filters** plays the same passage with different voices and remembers
  favorites. The speaker button uses the opening of the selected book.
- **Settings** holds presets, pronunciations for this book or all books and
  optional audio reuse. Book dictionaries follow the source path.
- **Pause** and **Cancel** take effect between requests or processing stages.
  The active request can finish. Open **Activity** for diagnostic output.
- **Start queue** resumes saved work after relaunch. The app keeps pending
  jobs, including reviewed narration, in a private local file until the queue
  drains or you clear it.

- **One source button, three sources.** It is a split button: clicking it browses
  for a file, and its menu offers **Project Gutenberg…** and **Deep Research…**.
  Each opens its own dialog and fills the read-only field beside it with a
  description of what you chose — a path, a book and edition, or the topic you
  asked about.
- **Main form** — that source, then engine, voice with language/gender filters and
  a preview button, speed, output format, output path.
- **A conversion queue.** While a book converts, **Create audiobook** stays live —
  pick the next source and click again to queue it. Books convert one after
  another (deliberately: one book already uses the engine's full concurrency, so
  parallel books would add contention, not speed). The status line follows the
  current job; the **≡** button beside it counts what's waiting and opens the
  queue — what's converting now, what's next, remove or clear the rest. One
  summary appears when the queue finishes, and a failed book doesn't stop the
  ones behind it.
- **Behind the gear** — metadata and cover art; extraction options (PDF page range,
  force OCR, Docling); text normalization; save-text, transcript, resume and
  verbosity.
- **Setup checks.** Engines and normalizers that need setup are greyed out
  with the reason attached, so a missing API key or model server is reported before
  a conversion starts rather than an hour into one.
- **Light and dark themes.** A Material-inspired teal light theme and a
  [Nord](https://www.nordtheme.com)-based dark theme. The default follows your OS
  appearance live; pick **Appearance** behind the gear to pin light or dark. The
  choice persists across launches.

The GUI imports `echo`; the backend never imports the GUI, so the CLI keeps
working without PySide6 installed.

## Build a standalone app (PyInstaller)

Package the GUI into a self-contained, double-clickable app that needs **no
Python install** for end users — `Echo.app` on macOS, an `Echo/` folder with
`Echo.exe` on Windows. PyInstaller cannot cross-compile, so build on each target OS.

### Prerequisites
- Build on the OS you're targeting.
- A dedicated build virtual environment. Python **3.11–3.13** is the safest
  choice for PyInstaller + PySide6.

### Steps
```bash
# 1. Create and activate a build venv
python3.13 -m venv .venv-build
source .venv-build/bin/activate          # Windows: .venv-build\Scripts\activate

# 2. Install build dependencies, plus any optional engines you want bundled
pip install -r requirements-build.txt
pip install -r requirements-api.txt        # optional: Gemini research and normalization
pip install -r requirements-local-llm.txt  # optional: MLX voices (Apple Silicon)
python -m spacy download en_core_web_sm     # required when packaging Kokoro

# 3. Vendor a static ffmpeg into vendor/ (bundled into the app)
python packaging/fetch_ffmpeg.py

# 4. Build
python packaging/build_app.py
```

Artifacts land in `dist/`:
- **macOS:** `dist/Echo.app` — double-click to run (or `open dist/Echo.app`).
- **Windows:** `dist/Echo/` — run `Echo.exe`; distribute the whole folder (zip it).

The spec file bundles whichever optional engines are installed in the build venv
and excludes the rest, so the app ships exactly the engines you asked for. To
build manually: `pyinstaller echo_gui.spec --noconfirm --clean`.

### Verify packaged Kokoro on macOS

Run the app's conversion worker on a temporary two-chapter document. This
uses `af_heart`, then decodes the M4B with the bundled ffmpeg and checks for
audible output. The temporary files are removed when the check exits.

```bash
QT_QPA_PLATFORM=offscreen dist/Echo.app/Contents/MacOS/Echo --verify-kokoro
```

The first run may download Kokoro weights. Set `HF_HUB_OFFLINE=1` to test
against the local model cache without a download.

### Notes / runtime requirements
- **ffmpeg** is bundled and required. If `fetch_ffmpeg.py` can't download a
  static build (its source URLs can drift), install ffmpeg yourself — the app
  falls back to one on `PATH`. Bundled ffmpeg is GPL/LGPL; keep its `LICENSE.txt`.
- **Internet** is needed at runtime for the `edge` engine, Gemini research,
  and Gemini normalization. `kokoro`, `qwen`, and `mlx` work offline once their assets are cached.
- **Scanned PDFs** still need Tesseract installed separately.
- Unsigned apps trip **Gatekeeper** (macOS: right-click → Open, or
  `xattr -dr com.apple.quarantine Echo.app`) and **SmartScreen** (Windows:
  More info → Run anyway).
- Icons are optional: drop `packaging/icons/echo.icns` / `echo.ico` to brand the app.

# Using echo as a library

The `echo` package is a text-to-speech library. You give it titled chapters of
plain text and get back one audio file with chapter marks. The audiobook app
(`echo_app`, the CLI and the GUI) is built on it. Your project decides what is
said and where the chapters fall. echo decides how it is spoken and how the file
is built.

```bash
pip install "echo-tts @ git+https://github.com/Tshort76/echo@v0.3.3"            # edge voices
pip install "echo-tts[google] @ git+https://github.com/Tshort76/echo@v0.3.3"    # + Gemini / Cloud TTS
```

```python
from echo import Chapter, speak_chapters

result = speak_chapters(
    [Chapter("Opening", opening_text), Chapter("Europe", europe_text)],
    "digest.mp3",                       # .mp3 or .m4b; both get chapter marks
    title="The weekly digest",
    engine="edge",
    voice="en-GB-RyanNeural",
    on_progress=lambda done, total: print(f"{done}/{total}"),
)
result.chapters     # [ChapterMark(title='Opening', start_ms=0, end_ms=41230), ...]
for title, start_ms, end_ms in result.chapters: ...
```

- **One call.** Each chapter's text is split to the engine's size limit on its
  own, so a chunk never straddles two chapters. Every mark lands exactly on its
  boundary.
- **Chapters in MP3 too.** MP3 output gets ID3 `CHAP` frames plus a `CTOC` table
  of contents, which podcast apps and VLC read. M4B gets native chapters. The
  times you get back already account for `speed`.
- **Configured by argument.** `engine`, `voice`, `speed`, `chunk_size`, `bitrate`
  and the retry policy are all parameters. Importing `echo` reads no `.env` file
  and changes nothing in `os.environ`. Local engines read model and voice
  overrides from the environment when first constructed.
- **Check before you synthesize.** `get_engine("kokoro").check_available()` raises
  `EngineUnavailable` with what to install or set. `available_engines()` lists
  every engine with `(engine, ok, reason)`. You can also pass your own
  `SpeechEngine` instance as `engine=`.
- **Typed failures.** `EngineUnavailable`, `SynthesisError` and `AssemblyError`
  all derive from `EchoError`. A `SynthesisError` means some utterance still
  failed after its retries, so a caller can try another engine.
- **Temporary files.** Scratch goes in a private directory under `work_dir`
  (default: the system temp directory), and that directory is removed when the
  call returns or raises. Nothing is written beside the output. Pass
  `resume_dir=` to keep chunks across calls. Chunks are named by a digest of
  their text, voice, engine and speed, so a reused directory never serves stale
  audio.
- **Quiet.** Output goes through `logging` under the `echo` logger, which has
  a `NullHandler`. Nothing is printed.
- **Async.** From inside an event loop, `await aspeak_chapters(...)`.
  `speak_chapters` is the blocking form.

`__all__` in `echo/__init__.py` is the public API. Versions follow semver: a
breaking change to any name in `__all__` bumps the minor version while echo is
below 1.0. Anything under `echo.audio` is internal.

| Engine | Python | Extra |
| --- | --- | --- |
| `edge` | 3.11+, including 3.14 | none |
| `kokoro`, `mlx` (Kokoro) | **3.13 only** on Apple Silicon, since its phonemizer needs spaCy, which does not build on 3.14 yet. `check_available()` says so. | `[mlx]`, plus the setup in `requirements-local-llm.txt` |
| `qwen` | Apple Silicon; verified on Python 3.13 | `[mlx]` |

# Python API (the app)

These need the app's dependencies: `pip install -r requirements.txt`, or the
`echo-tts[app]` extra.

```python
import echo_app.core as core

# The whole pipeline
core.file_to_audio(
    "resources/your_book.pdf",          # .pdf | .epub | .txt | .md
    output_path="your_book.m4b",
    mp3_meta={"title": "A Great Book", "author": "An Author", "image_path": "cover.jpg"},
    engine="edge",
    voice="en-GB-SoniaNeural",
    speed=1.5,
    fmt="m4b",
)
# -> PosixPath('your_book.m4b')
```

## The stages, individually

```python
import echo_app.core as core

# 1. Parse into a structured Document (headings, tables, figures, page numbers)
doc = core.extract_document("resources/demo_data/america_against_america_sample.pdf")
doc.title, doc.author, doc.char_count
[(b.kind.value, b.text[:40]) for b in doc.blocks[:5]]

# 2. Group into chapters and engine-sized utterances
script = core.build_script(doc, engine_name="edge")
[c.title for c in script.chapters]
len(script.utterances())

# 3. Read the narratable text as a plain string
core.convert_to_text("resources/demo_data/critique_pure_reason-kant.epub")[:200]
```

## Choosing a voice

```python
from echo.audio.engines import all_voices, available_engines, get_engine

# Which engines can run right now, and why not if they can't
for engine, ok, reason in available_engines():
    print(engine.name, ok, reason)

# Find British English female voices on the default engine
# (filter on language too — locale "GB" also covers cy-GB Welsh)
[
    v.id
    for v in get_engine("edge").voices()
    if v.language == "en" and v.locale == "GB" and v.gender == "Female"
]
# ['en-GB-LibbyNeural', 'en-GB-MaisieNeural', 'en-GB-SoniaNeural']

# Every voice across every ready engine
len(all_voices())

# Audition one — synthesizes a short sample and opens it in your audio player.
# Writes to a temp directory, one file per voice. This is the same code path the
# GUI's preview button uses, so what you hear here is what the book will sound like.
import echo_app.core as core
core.preview_voice("en-GB-SoniaNeural", speed=1.25)
```

Refresh the bundled edge voice cache (`echo/data/voices.csv`):

```python
import asyncio
from echo.audio.voices import update_voice_cache_file

asyncio.run(update_voice_cache_file())
```

## Project Gutenberg

```python
import echo_app.gutenberg as gutenberg
import echo_app.core as core

for book in gutenberg.search("frankenstein", limit=3):
    print(book.id, book.label, book.available_formats())

# Search, download and narrate in two steps
downloaded = gutenberg.fetch("Meditations", author="Marcus Aurelius")
core.file_to_audio(downloaded.path, mp3_meta=downloaded.as_meta())

# Or pin an exact edition
gutenberg.fetch(book_id=2680, prefer="epub")
```

## Text to audio directly

```python
import echo_app.core as core

core.text_to_mp3("Hello friend, you look excellent today!", "affirmation.mp3")
# -> PosixPath('affirmation.mp3')
```

## Extracting text only

```python
from echo_app.extractors.misc import extract_epub
from echo_app.extractors.pdfs import extract_annotations, extract_pdf

# Highlights and notes from a marked-up PDF
extract_annotations("your_marked_up.pdf")
# -> [{'type': 'Highlight', 'text': '...', 'color': {...}, 'note': None, 'page': 4}]

extract_pdf("resources/demo_data/cybernetics_one_page.pdf").as_text()
extract_epub("resources/demo_data/critique_pure_reason-kant.epub").title
# -> 'The Critique of Pure Reason'
```

# Development

```bash
pip install pytest
pytest                  # works from the repo root or from inside test/
```

The suite is **tier-aware**: tests that need an optional dependency skip themselves
rather than fail, so it passes on the lite install as well as a full one (309 tests
on lite, 401 with every extra). That matters because six tests once quietly assumed
`pymupdf4llm` and `google-genai` were present — nothing had ever run them on a
minimal environment.

Planned work, known verification gaps and the decisions already settled live in
[BACKLOG.md](BACKLOG.md). The reasoning behind the current architecture is in the
[July 2026 review](https://claude.ai/code/artifact/eb774d6e-2e37-4e7e-8d6a-f16a894d467d).
