# Summarizer Agent Workflow

Turn videos, podcasts, conference sessions, multi-source dossiers, cooking recipes, and textbook chapters into structured, self-contained Markdown notes published to an Obsidian vault (or optionally GitHub Gist).

## Architecture: CLI Owns Mechanics, Agent Owns Judgment

- **CLI (`summarizer`)** handles downloads, audio/video archiving, subtitles, local Whisper ASR, speaker diarization, frame/montage/scene extraction, PDF/EPUB/recipe parsing, checksums, cleanup, and publishing. Do not hand-roll raw `yt-dlp`, `ffmpeg`, or `gh gist` recipes when a `summarizer` subcommand exists.
- **Agent** owns source discovery, profile selection, full-transcript/source comprehension, primary-source fact checking, visual slide/figure judgment, editorial synthesis, and copy-editing.

## Workspace Layout

Default workspace is `./local` inside this repository (or configured `workspace` globally):

- `local/inbox/` — unnamed local input material; check here when no path/URL is given.
- `local/summaries/<slug>/` — durable source provenance, archive (`.mkv`/`.mka`), transcripts, selected `images/`, and summary `.md`.
- `local/transcripts/` — scratch intermediates (WAVs, candidate bursts, contact sheets).
- `local/models/` — local Whisper (`ggml-large-v3-turbo.bin`) and `sherpa-onnx` diarization models (`diarize/`).
- `local/vault/` — default dedicated Obsidian vault (`Videos/`, `Podcasts/`, `Conferences/`, `Dossiers/`, `Recipes/`, `Textbooks/`, `Attachments/`, `Bases/`).

## Core Workflow

1. **Choose the domain workflow & profile** under `profiles/`:
   - Interviews / news / commentary videos → [`profiles/video-interview.md`](profiles/video-interview.md)
   - Academic lectures / technical talks → [`profiles/video-academic.md`](profiles/video-academic.md)
   - Podcasts / audio-only discussions → [`profiles/podcast.md`](profiles/podcast.md)
   - Multi-talk conference recordings → [`profiles/conference-session.md`](profiles/conference-session.md)
   - Cross-source investigations / reports → [`profiles/dossier.md`](profiles/dossier.md)
   - Cooking recipes (web, video, book) → [`profiles/recipe.md`](profiles/recipe.md)
   - Textbook chapters (PDF, EPUB, pages) → [`profiles/textbook-chapter.md`](profiles/textbook-chapter.md)
2. **Prepare mechanically** with `summarizer`:
   - Video: `summarizer prepare <url-or-file> --slug <4-6-word-slug>`
   - Podcast: `summarizer podcast prepare <rss-or-audio> --slug <slug>` (plus `podcast label` to map speaker IDs)
   - Conference: `summarizer conference init` → inspect montage → `conference set-talks` → `conference transcribe` / `conference frames` → `conference index`
   - Dossier: `summarizer dossier init` → `dossier add` (videos, podcasts, URLs, PDFs, notes) → `dossier scaffold`
   - Recipe: `summarizer recipe prepare <url-video-pdf-epub-or-images> --slug <slug>`
   - Textbook: `summarizer textbook toc <file>` → `textbook prepare` → `textbook crop`
3. **Read the full prepared source** (`transcript.txt`, `chapter.txt`, `recipe.draft.md`, or dossier sources). Never summarize from titles, abstracts, or partial slices alone.
4. **Extract and review visuals when informative** (slides, charts, equations, recipe steps, textbook diagrams):
   - Use `summarizer frames --montage` or `--scenes`, review contact sheets in one vision pass, refine with `--at` bursts if needed, and optimize selected images into `images/` via `summarizer frames optimize`.
   - For textbook/book pages, inspect rendered `pages/page-*.png` and crop diagrams/equations with `summarizer textbook crop`.
5. **Verify primary sources before polishing prose:**
   - Academic talks/textbooks: cross-check definitions, theorems, experimental numbers, and garbled ASR terms against referenced papers (`arXiv`, published proceedings) and slides.
   - Multi-source dossiers: separate primary evidence from secondary commentary and preserve explicit discrepancies.
6. **Parallelize large jobs with subagents** when independent units exist (e.g., one worker per conference talk after boundaries are set, or parallel tracks for slide verification, primary-source checking, and drafting).
7. **Draft & edit once:** follow the chosen profile, verify every blockquote verbatim against the source, and run one late clarity/conciseness pass without altering verified facts, quotes, or timestamps.
8. **Verify & clean:**
   - Run `summarizer check <dir>` (checks archive streams, markdown links, anchors, and chronological timestamps).
   - Optionally dry-run/apply disposable cleanup: `summarizer clean <dir> [--apply]`.
9. **Publish** (only when requested or configured for the target):
   - Obsidian vault (default primary target): `summarizer publish obsidian <dir> [--vault <path>]` and `summarizer check --vault <path>`
   - GitHub Gist (optional sharing target; requires explicit user authorization and authenticated `gh`): `summarizer publish gist <dir> [--public]`

## Non-Negotiable Guardrails

- Never fabricate metadata, quotes, timestamps, citations, or verification results; mark unknown fields `null` or note missing sources explicitly.
- Never bypass access controls or paywalls; ask the user for local downloads on login-walled sites.
- Never publish private `.meta.json`, `.summarizer.json`, or signed URLs to GitHub Gist or public repos.
- On blocked runs, preserve partial work and report the exact blocker.
