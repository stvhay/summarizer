# Summarizer

Turn videos, podcasts, conference sessions, multi-source dossiers, cooking recipes, and textbook chapters into structured, self-contained Markdown notes published to an Obsidian vault (or optionally GitHub Gist).

Designed as a clean separation between **deterministic mechanics** (the installable `summarizer` CLI) and **editorial judgment** (any modern coding/multimodal agent following [`AGENTS.md`](AGENTS.md) and [`profiles/`](profiles/)).

## Installation

### 1. System tools

Choose **Nix** (recommended) or **Homebrew** (macOS):

- **Nix + direnv:**
  ```bash
  git clone https://github.com/stvhay/summarizer.git
  cd summarizer
  direnv allow    # loads python3, uv, nodejs, yt-dlp, ffmpeg, imagemagick, mkvtoolnix, whisper-cpp, poppler-utils
  ```
- **Homebrew (macOS):**
  ```bash
  brew install uv node yt-dlp ffmpeg imagemagick mkvtoolnix poppler whisper-cpp gh
  ```

### 2. Install the `summarizer` CLI

Core requires Python **3.11+** and **zero mandatory PyPI runtime dependencies**:

```bash
uv tool install --editable .
```

For optional in-process local speaker diarization (`sherpa-onnx`):

```bash
uv tool install --editable ".[diarize]"
```

*(Even without installing the `[diarize]` extra globally, `summarizer` can invoke `sherpa-onnx` via `uv run --with sherpa-onnx` when diarization models are present.)*

### 3. Optional local ASR & diarization models

- **Whisper (`whisper-cli`):** place GGML models under `local/models/` (default `ggml-large-v3-turbo.bin` from [ggerganov/whisper.cpp](https://huggingface.co/ggerganov/whisper.cpp); `mlx_whisper` on Apple Silicon is also supported automatically if installed).
- **Speaker diarization (`sherpa-onnx`):** download Pyannote Segmentation 3.0 + 3D-Speaker ONNX models into `local/models/diarize/`:
  ```bash
  summarizer models status
  summarizer models fetch diarize
  ```

## Configuration & Workspace

Inspect or persist defaults in `~/.config/summarizer/config.toml` (`SUMMARIZER_CONFIG` overrides path):

```bash
summarizer config show
summarizer config set vault /path/to/obsidian/vault
summarizer config set workspace /path/to/workspace
```

When run inside a clone containing `./local` or `pyproject.toml`, `workspace` defaults to `./local` (otherwise `~/.local/share/summarizer`):

```text
local/
├── inbox/                 # unnamed local inputs
├── summaries/<slug>/      # durable archives (.mkv/.mka), provenance, images/, notes
├── transcripts/           # scratch intermediates (WAVs, candidate frames, montages)
├── models/                # Whisper GGML & diarize/ ONNX models
└── vault/                 # default dedicated Obsidian vault (Videos/, Podcasts/, Conferences/, Dossiers/, Recipes/, Textbooks/, Attachments/, Bases/)
```

## Workflows

Read [`AGENTS.md`](AGENTS.md) and the matching profile under [`profiles/`](profiles/) for editorial standards.

### Videos & lectures

```bash
summarizer prepare 'https://www.youtube.com/watch?v=VIDEO_ID' --slug four-to-six-word-slug
summarizer prepare /abs/path/talk.mkv --slug four-to-six-word-slug --subtitles /abs/path/subs.srt

summarizer frames montage local/summaries/four-to-six-word-slug --interval 120
summarizer frames scenes local/summaries/four-to-six-word-slug
summarizer capture local/summaries/four-to-six-word-slug --at 120 245.5
summarizer frames optimize local/transcripts/ID.prep/scenes/scene-0001.jpg \
  --out local/summaries/four-to-six-word-slug/images --names slide-01-overview.jpg
```

- Online `yt-dlp` calls run through an isolated `uv` nightly launcher (`scripts/yt-dlp.sh` / `media.py`) with Node.js enabled and a 24-hour refresh TTL (`SUMMARIZER_YTDLP_TTL_HOURS=0` forces immediate refresh).
- Archives keep one verified `.mkv` with embedded SRT subtitles (no permanent duplicate `.pre-subs.mkv` copy unless `--keep-pre-subs` is passed) and group short auto-captions into readable timestamped paragraphs with rolling-caption deduplication.

### Podcasts & diarization

```bash
summarizer podcast list 'https://example.com/feed.xml'
summarizer podcast prepare 'https://example.com/feed.xml' --slug host-guest-topic-episode --episode 0
summarizer podcast label local/summaries/host-guest-topic-episode SPEAKER_00="Alice" SPEAKER_01="Bob"
```

- Archives audio-only Matroska (`.mka`) without re-encoding, preserves `<podcast:chapters>` and native `<podcast:transcript>` (Podcasting 2.0 JSON / VTT / SRT) when available, detects whether transcripts are already diarized, and runs local speaker diarization (`sherpa-onnx` or Whisper `-tdrz`) when needed.
- Re-run ASR or diarization on any workspace with `summarizer transcribe <dir> [--diarize auto|sherpa-onnx|tinydiarize|off] [--num-speakers N]`.

### Conference sessions

```bash
summarizer conference init 'https://example.com/session' --slug vss-2026-session --event "VSS 2026" --date 2026-05-19
# Inspect frames/montage-*.jpg to lock talk boundaries, then register talks & write MKV chapters:
summarizer conference set-talks local/summaries/vss-2026-session --schedule schedule.json
summarizer conference transcribe local/summaries/vss-2026-session --talk 1 2
summarizer conference frames local/summaries/vss-2026-session --talk 1 --mode scenes
summarizer conference index local/summaries/vss-2026-session
```

### Multi-source dossiers

```bash
summarizer dossier init --slug agent-incident-synthesis --title "Agent Incident Synthesis"
summarizer dossier add local/summaries/agent-incident-synthesis 'https://example.com/report' --label "Independent Report"
summarizer dossier add local/summaries/agent-incident-synthesis /abs/path/postmortem.pdf
summarizer dossier add local/summaries/agent-incident-synthesis 'https://www.youtube.com/watch?v=VIDEO_ID'
summarizer dossier status local/summaries/agent-incident-synthesis
summarizer dossier scaffold local/summaries/agent-incident-synthesis
```

### Cooking recipes (websites, videos, books)

```bash
summarizer recipe prepare 'https://example.com/chili-noodles' --slug crispy-chili-noodles
summarizer recipe prepare 'https://www.youtube.com/watch?v=VIDEO_ID' --from video --slug non-alcoholic-hazy-pale
summarizer recipe prepare /abs/path/cookbook.pdf --from book --pages 42-44 --slug roast-chicken --book "Salt Fat Acid Heat"
summarizer recipe prepare /abs/path/page1.jpg /abs/path/page2.jpg --from book --slug tart-crust --book "Tartine" --page 88
```

### Textbook chapters (PDF, EPUB, scanned pages)

```bash
summarizer textbook toc /abs/path/textbook.pdf
summarizer textbook prepare /abs/path/textbook.pdf --slug linear-algebra-ch1 --chapter 1 --book "Linear Algebra Done Right"
summarizer textbook crop local/summaries/linear-algebra-ch1 --page 12 --box 120,240,800,450 --name fig-1-2-projection
summarizer textbook prepare /abs/path/book.epub --slug neuro-ch2 --chapter "Information"
```

## Verification, Cleanup & Publishing

```bash
# Verify archive streams, manifest hashes (--deep checks streaming packet fidelity), markdown links, anchors, & timestamps:
summarizer check local/summaries/my-slug [--deep]

# Dry-run or delete disposable scratch files (.wav, candidate bursts, duplicate transcript copies):
summarizer clean local/summaries/my-slug [--apply]

# Publish to Obsidian vault (dedicated local/vault/ by default, or configured vault):
summarizer publish obsidian local/summaries/my-slug [--vault /path/to/vault]
summarizer publish obsidian --all
summarizer check --vault local/vault

# Optional sharing target — GitHub Gist (requires explicit authorization & authenticated `gh`; see docs/PUBLISHING_GIST.md):
summarizer publish gist local/summaries/my-slug [--public] [--update GIST_ID] [--dry-run]
```

## Tests

All offline tests use synthetic media, local loopback HTTP servers, and fake tool stubs (`uv`, `whisper-cli`, `gh`, diarizer) with zero internet access or model downloads required:

```bash
direnv exec . bash tests/check-workflow.sh
direnv exec . env PYTHONPATH=src python3 -m unittest discover -s tests -v
```

## License

[MIT](LICENSE)
