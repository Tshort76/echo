# Architecture

[OVERVIEW.md](./OVERVIEW.md) already draws the library's component view. This page draws the three containers with internal structure worth a diagram: the engines, the app pipeline, and the desktop app. The CLI (`create_audio.py`, `bulk_generate.py`) is one function each with no internal structure; its flags are in [configuration.md](./configuration.md). Packaging (`packaging/`) is two scripts run by hand at build time, described at the end.

## Engines

```mermaid
%%{init: {"theme": "base", "themeVariables": {"fontSize": "14px", "lineColor": "#0B3C5D", "primaryColor": "#1F6F8B", "primaryTextColor": "#FFFFFF", "primaryBorderColor": "#0B3C5D", "clusterBkg": "transparent", "clusterBorder": "#7A8B99", "edgeLabelBackground": "transparent", "actorBkg": "#E06D14", "actorTextColor": "#1A1A1A", "actorBorder": "#A64F0E", "signalColor": "#0B3C5D", "signalTextColor": "#0B3C5D", "labelBoxBkgColor": "#1F6F8B", "labelTextColor": "#FFFFFF"}, "flowchart": {"curve": "basis", "padding": 12}} }%%
flowchart TB
  TTS["Synthesize · echo/audio/tts.py"]
  REG["Registry · echo/audio/engines/__init__.py"]
  BASE["Protocol · echo/audio/engines/base.py"]
  subgraph cloud["Over the network"]
    EDGE["edge · echo/audio/engines/edge.py"]
  end
  subgraph local["On this machine"]
    MLX["kokoro, qwen, mlx · echo/audio/engines/mlx.py"]
  end
  MS{{"Microsoft speech"}}
  HF{{"Hugging Face"}}
  TTS --> REG
  REG --> EDGE
  REG --> MLX
  EDGE -.-> BASE
  EDGE -. "websocket" .-> MS
  MLX -. "first use" .-> HF
  class TTS,REG,BASE stage
  class EDGE,MLX focus
  class MS,HF ext
  classDef entry fill:#E06D14,stroke:#A64F0E,stroke-width:2px,color:#1A1A1A
  classDef stage fill:#1F6F8B,stroke:#0B3C5D,stroke-width:2px,color:#ffffff
  classDef store fill:#387B5B,stroke:#255740,stroke-width:2px,color:#ffffff
  classDef ext   fill:#D9381E,stroke:#9E2815,stroke-width:2px,color:#ffffff
  classDef focus fill:#5C3D67,stroke:#3D2845,stroke-width:2px,color:#ffffff
```

| Engine | Writes | At once | Longest request | Applies speed itself | Needs |
|---|---|---|---|---|---|
| `edge` | `.mp3` | 4 | 8,000 characters | yes, as a rate string | nothing |
| `kokoro`, `mlx` | `.wav` | 1 | 4,000 characters | yes | Apple Silicon, Python 3.13, `[mlx]` extra |
| `qwen` | `.wav` | 1 | 1,000 characters | no, ffmpeg applies it | Apple Silicon, `[mlx]` extra |

**Engines are constructed on first use and cached for the life of the process.** `get_engine()` (`echo/audio/engines/__init__.py:96`) imports each engine's module inside a factory function, so importing the registry never loads model runtimes. Aliases (`local`, `mlx-audio`, `edge-tts`) resolve to the supported engines.

**An engine says what is wrong before any audio is made.** `check_available()` raises `EngineUnavailable` with the install command or variable to set, and the GUI shows that text beside a greyed-out choice. The optional `check_voice()` (`echo/audio/engines/base.py`) catches a bad voice, such as a voice from another model, before the first chunk instead of after every chunk's retries.

**The longest request is a real limit, not a preference.** Qwen accepts shorter chunks than Kokoro, so the library splits text to the smaller of the caller's chunk size and the engine's `max_chars`.

## The app pipeline

```mermaid
%%{init: {"theme": "base", "themeVariables": {"fontSize": "14px", "lineColor": "#0B3C5D", "primaryColor": "#1F6F8B", "primaryTextColor": "#FFFFFF", "primaryBorderColor": "#0B3C5D", "clusterBkg": "transparent", "clusterBorder": "#7A8B99", "edgeLabelBackground": "transparent", "actorBkg": "#E06D14", "actorTextColor": "#1A1A1A", "actorBorder": "#A64F0E", "signalColor": "#0B3C5D", "signalTextColor": "#0B3C5D", "labelBoxBkgColor": "#1F6F8B", "labelTextColor": "#FFFFFF"}, "flowchart": {"curve": "basis", "padding": 12}} }%%
flowchart TB
  CORE["Pipeline · echo_app/core.py"]
  CONST["Config · echo_app/constants.py"]
  subgraph extract["Extract"]
    DISP["Dispatch · echo_app/extractors/__init__.py"]
    PDF["PDF · echo_app/extractors/pdfs.py"]
    EPUB["EPUB · echo_app/extractors/misc.py"]
    TXT["Text and Markdown · echo_app/extractors/text.py"]
    MD["Markdown blocks · echo_app/extractors/markdown.py"]
    DOCL["Docling · echo_app/extractors/docling_ext.py"]
  end
  NORM["Normalize · echo_app/normalize.py"]
  LIB["Library · echo/speech.py"]
  CORE --> CONST
  CORE --> DISP
  DISP --> PDF
  DISP --> EPUB
  DISP --> TXT
  DISP -. "sparse PDF" .-> DOCL
  PDF --> MD
  TXT --> MD
  CORE --> NORM
  CORE --> LIB
  class CORE focus
  class CONST store
  class DISP,PDF,EPUB,TXT,MD,DOCL,NORM stage
  class LIB entry
  classDef entry fill:#E06D14,stroke:#A64F0E,stroke-width:2px,color:#1A1A1A
  classDef stage fill:#1F6F8B,stroke:#0B3C5D,stroke-width:2px,color:#ffffff
  classDef store fill:#387B5B,stroke:#255740,stroke-width:2px,color:#ffffff
  classDef ext   fill:#D9381E,stroke:#9E2815,stroke-width:2px,color:#ffffff
  classDef focus fill:#5C3D67,stroke:#3D2845,stroke-width:2px,color:#ffffff
```

| Module | What it does |
|---|---|
| `echo_app/core.py` | `prepare_document` extracts chapters and cleans selected text. `render_audiobook` renders the edited book and returns audio, sidecars, warnings and stage timings. `file_to_audio` remains a path-returning wrapper. |
| `echo_app/narration.py` | owns editable chapters, pronunciation rules and presets. It splits edited text to the selected engine’s limit and sets playback pauses. |
| `echo_app/extractors/__init__.py` | checks the file exists, dispatches on suffix, escalates a sparse PDF to Docling, refuses a file with no spoken text, and fills in the title from the filename |
| `echo_app/extractors/pdfs.py` | reads the page range, uses `pymupdf4llm` markdown when installed and PyMuPDF text otherwise, and runs Tesseract OCR on pages with no text layer |
| `echo_app/extractors/misc.py` | walks the EPUB spine in reading order and maps HTML tags to block kinds |
| `echo_app/extractors/text.py` | unwraps paragraphs, strips Project Gutenberg boilerplate, and detects headings in plain text by strict rules |
| `echo_app/extractors/markdown.py` | labels markdown lines as headings, paragraphs, quotes, lists, tables and code, and unwraps links to their text |
| `echo_app/normalize.py` | marks running headers and page numbers unspoken, fixes dashes, quotes and footnote markers, groups blocks into chapters, folds stub sections into neighbours, and runs an optional guarded LLM rewrite |

**Structure comes from parsers, not guesses.** Headings come from EPUB tags, from markdown, and from `pymupdf4llm`'s markdown for PDFs. Only plain text is inferred, by `_looks_like_heading()` (`echo_app/extractors/text.py:65`), which is deliberately strict.

**The app reads configuration; the library does not.** `echo_app/constants.py` calls `load_dotenv()` at import and turns `.env` into module constants, and `echo_app/core.py` passes them into library calls as arguments. That is why importing `echo` alone changes nothing in the environment.

## The desktop app

```mermaid
%%{init: {"theme": "base", "themeVariables": {"fontSize": "14px", "lineColor": "#0B3C5D", "primaryColor": "#1F6F8B", "primaryTextColor": "#FFFFFF", "primaryBorderColor": "#0B3C5D", "clusterBkg": "transparent", "clusterBorder": "#7A8B99", "edgeLabelBackground": "transparent", "actorBkg": "#E06D14", "actorTextColor": "#1A1A1A", "actorBorder": "#A64F0E", "signalColor": "#0B3C5D", "signalTextColor": "#0B3C5D", "labelBoxBkgColor": "#1F6F8B", "labelTextColor": "#FFFFFF"}, "flowchart": {"curve": "basis", "padding": 12}} }%%
flowchart TB
  MAIN["Main window · gui/app.py"]
  TAB["Convert tab · gui/app.py"]
  DLG["Source dialogs · gui/app.py"]
  SRC["Source selection · gui/sources.py"]
  QUEUE["Queue · gui/jobs.py"]
  WORK["Worker threads · gui/workers.py"]
  VOICES["Voice lists · gui/voices.py"]
  STYLE["Theme · gui/style.py"]
  CORE["Pipeline · echo_app/core.py"]
  MAIN --> TAB
  TAB --> DLG
  DLG --> SRC
  TAB --> VOICES
  MAIN --> QUEUE
  MAIN --> WORK
  MAIN --> STYLE
  WORK --> CORE
  class MAIN focus
  class TAB,DLG,SRC,QUEUE,WORK,VOICES,STYLE stage
  class CORE entry
  classDef entry fill:#E06D14,stroke:#A64F0E,stroke-width:2px,color:#1A1A1A
  classDef stage fill:#1F6F8B,stroke:#0B3C5D,stroke-width:2px,color:#ffffff
  classDef store fill:#387B5B,stroke:#255740,stroke-width:2px,color:#ffffff
  classDef ext   fill:#D9381E,stroke:#9E2815,stroke-width:2px,color:#ffffff
  classDef focus fill:#5C3D67,stroke:#3D2845,stroke-width:2px,color:#ffffff
```

| Component | Defined at |
|---|---|
| Main window: queue button, progress, log panel, preview | `MainWindow`, `gui/app.py` |
| Convert tab: source, engine, voice, speed, format, output | `ConvertTab`, `gui/app.py` |
| Source dialogs | `GutenbergDialog` `gui/app.py`, `ResearchDialog` `gui/app.py`, `QueueDialog` `gui/app.py`, `SettingsDialog` `gui/app.py` |
| Queue model | `ConversionQueue`, `gui/jobs.py` |
| Worker threads | `ConversionWorker`, `PreviewWorker`, `GutenbergSearchWorker`, `GutenbergDownloadWorker`, `ResearchWorker` in `gui/workers.py` |

**Progress and control.** Workers forward `SpeechProgress` events to Qt, including chapter, characters, elapsed time, generated duration, estimated time remaining and stage. The log feeds Activity only. `SpeechControl` checks pause and cancellation between utterances and before publishing output. Completed audio and its timings are staged together for resume. The optional persistent cache in `echo/audio/chunk_cache.py` uses engine identity, voice, synthesis speed and text as its key.

**Queue and batch.** The desktop runs one job at a time, with pending and active jobs saved locally. The review and voice dialogs live in `gui/narration.py`. The folder CLI prepares one document ahead and releases the next synthesis at the assembly event, keeping at most two conversions in flight and one synthesizing.

**The dropdowns come from the registries.** The engine and normalizer menus are built from `available_engines()` and `available_normalizers()`, so a choice that needs setup appears greyed out with the reason in its tooltip.

## Packaging

`packaging/fetch_ffmpeg.py` downloads a static ffmpeg for this platform into `vendor/ffmpeg/`, and `packaging/build_app.py` runs PyInstaller on `echo_gui.spec`. The spec bundles `echo/data/voices.csv`, the vendored ffmpeg, and whichever optional engines are installed in the build environment. Engines are imported lazily, so static analysis cannot see them, and the spec probes for each one.

## Conventions across the system

**The dependency direction is one way: `gui` and the CLI import `echo_app`, `echo_app` imports `echo`, and `echo` imports neither.** `test/test_speech.py` checks this in a subprocess, together with "importing echo reads no `.env`".

**Every choice that can be unavailable says so in the same shape.** Engines, normalizers and Deep Research each have `check_available()` that raises with a fix-it message and `is_available()` that returns `(ok, reason)` for a UI.

**Failures are loud, and a finished book is never missing content.** Synthesis attempts every chunk before raising, `speak_script` refuses to assemble when a chunk is missing, and an LLM rewrite that drifts is discarded rather than trusted.

*Generated from 8ed0ecc on 2026-09-28.*
