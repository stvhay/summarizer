# Summarizer

Turn videos, podcasts, conference sessions, multi-source dossiers, cooking recipes, and textbook chapters into structured, self-contained Markdown notes published to an Obsidian vault (or optionally GitHub Gist).

One unified **item model** (`manifest.json` with strictly relative paths + disposable `.work/`), one **media engine**, and **13 orthogonal CLI verbs** with **zero mandatory PyPI runtime dependencies**.

## Installation

### 1. System tools

- **Nix + direnv (recommended):**
  ```bash
  git clone https://github.com/stvhay/summarizer.git
  cd summarizer
  direnv allow
  ```
- **Homebrew (macOS):**
  ```bash
  brew install uv node yt-dlp ffmpeg imagemagick mkvtoolnix poppler whisper-cpp gh
  ```

### 2. Install the CLI

Requires Python **3.11.4+**:

```bash
uv tool install --editable .
```

Optional in-process local speaker diarization (`sherpa-onnx`):

```bash
uv tool install --editable ".[diarize]"
```

*(Without installing the extra globally, `summarizer` runs `sherpa-onnx` via `uv run --no-project --with sherpa-onnx` when models are present.)*

### 3. Optional local ASR & diarization models

- **Whisper (`whisper-cli`):** place GGML models under `local/models/` (default `ggml-large-v3-turbo.bin`; `mlx_whisper` on Apple Silicon is also auto-detected).
- **Diarization (`sherpa-onnx`):** inspect or fetch ONNX models:
  ```bash
  summarizer models status
  summarizer models fetch diarize
  ```

## Configuration

Defaults live in `~/.config/summarizer/config.toml` (`SUMMARIZER_CONFIG` overrides path):

```bash
summarizer config show
summarizer config set vault /path/to/obsidian/vault
summarizer config set workspace /path/to/workspace
```

Inside a clone containing `./local` or `pyproject.toml`, `workspace` defaults to `./local` (otherwise `~/.local/share/summarizer`). Every item lives inside one portable directory:

```text
local/summaries/<slug>/
├── manifest.json          # relative-path source/talk/hash manifest
├── .work/                 # disposable scratch, locks, logs (removed by `clean --apply`)
├── <id>.mkv | .mka        # lossless Matroska archive with verified embedded SRT
├── <id>.transcript.txt    # grouped, timestamped transcript
├── images/                # selected optimized figures/slides
└── <note>.md              # final editorial summary
```

## CLI Workflows

Read [`AGENTS.md`](AGENTS.md) and the matching guide under [`profiles/`](profiles/) for editorial standards.

### Videos & academic lectures

```bash
summarizer ingest 'https://www.youtube.com/watch?v=VIDEO_ID' --slug four-to-six-word-slug
summarizer ingest /abs/path/talk.mkv --slug four-to-six-word-slug --subtitles /abs/path/subs.srt

summarizer visuals montage local/summaries/four-to-six-word-slug --interval 120
summarizer visuals scenes local/summaries/four-to-six-word-slug
summarizer visuals burst local/summaries/four-to-six-word-slug --at 120 245.5
summarizer visuals optimize local/summaries/four-to-six-word-slug/.work/scenes/scene-0001.jpg --out local/summaries/four-to-six-word-slug/images --names slide-01-overview.jpg
```

Online `yt-dlp` calls run through an isolated `uv` nightly launcher with Node.js enabled and a 24-hour refresh TTL (`SUMMARIZER_YTDLP_TTL_HOURS=0` forces refresh). Direct HTTP(S) fetches block loopback and private IP addresses by default; set `SUMMARIZER_ALLOW_PRIVATE_NET=1` only when intentionally ingesting from a local network server. Archives retain one verified `.mkv`/`.mka` with embedded SRT subtitles (never keeping duplicate `.pre-subs.mkv` backups).

### Podcasts & diarization

```bash
summarizer inspect 'https://example.com/feed.xml'
summarizer ingest 'https://example.com/feed.xml' --slug host-guest-topic-episode --episode 0
summarizer speakers local/summaries/host-guest-topic-episode SPEAKER_00="Alice" SPEAKER_01="Bob"
summarizer transcribe local/summaries/host-guest-topic-episode --diarize auto
```

### Conference sessions

```bash
summarizer ingest 'https://example.com/session' --kind conference --slug vss-2026-session --event "VSS 2026" --date 2026-05-19
summarizer talks set local/summaries/vss-2026-session --schedule schedule.json
summarizer talks transcribe local/summaries/vss-2026-session --talk 1 2
summarizer visuals scenes local/summaries/vss-2026-session --talk 1
summarizer talks index local/summaries/vss-2026-session
```

### Multi-source dossiers

```bash
summarizer ingest --kind dossier --slug agent-incident-synthesis --title "Agent Incident Synthesis"
summarizer add local/summaries/agent-incident-synthesis 'https://example.com/report' --label "Independent Report"
summarizer add local/summaries/agent-incident-synthesis /abs/path/postmortem.pdf
summarizer add local/summaries/agent-incident-synthesis 'https://www.youtube.com/watch?v=VIDEO_ID'
summarizer scaffold local/summaries/agent-incident-synthesis
```

### Cooking recipes (web, video, book)

```bash
summarizer ingest 'https://example.com/chili-noodles' --kind recipe --slug crispy-chili-noodles
summarizer ingest 'https://www.youtube.com/watch?v=VIDEO_ID' --kind recipe --from video --slug non-alcoholic-hazy-pale
summarizer ingest /abs/path/cookbook.pdf --kind recipe --from book --pages 42-44 --slug roast-chicken --book "Salt Fat Acid Heat"
```

### Textbook chapters (PDF, EPUB, scanned pages)

```bash
summarizer inspect /abs/path/textbook.pdf
summarizer ingest /abs/path/textbook.pdf --kind textbook --slug linear-algebra-ch1 --chapter 1 --book "Linear Algebra Done Right"
summarizer visuals crop local/summaries/linear-algebra-ch1 --page 12 --box 120,240,800,450 --name fig-1-2-projection
summarizer ingest /abs/path/book.epub --kind textbook --slug neuro-ch2 --chapter "Information"
```

*(Large PDFs/EPUBs are referenced by path + SHA-256 instead of duplicated into every chapter directory; pass `--copy-source` to archive a copy inside `sources/`. Rename finished `recipe.draft.md` / `chapter.draft.md` drafts to `<slug>.md` when ready to publish; `.draft.md` files are skipped by `check` and `publish`.)*

## Verification, Cleanup & Publishing

```bash
summarizer check local/summaries/my-slug --deep
summarizer clean local/summaries/my-slug --apply
summarizer publish obsidian local/summaries/my-slug
summarizer publish obsidian --all
summarizer check --vault local/vault
summarizer publish gist local/summaries/my-slug --dry-run
```

See [`docs/PUBLISHING_GIST.md`](docs/PUBLISHING_GIST.md) before publishing to GitHub Gist.

## Tests

All tests run offline using synthetic media, loopback HTTP servers, and fake tool hooks:

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

## License

[MIT](LICENSE)
