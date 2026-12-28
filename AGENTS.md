# Summarizer Agent Workflow

Turn videos, podcasts, conference sessions, multi-source dossiers, cooking recipes, and textbook chapters into structured, self-contained Markdown notes published to an Obsidian vault (or optionally GitHub Gist).

## Architecture: CLI Owns Mechanics, Agent Owns Judgment

- **CLI (`summarizer`)** handles acquisition, lossless Matroska archiving (`.mkv`/`.mka`), subtitle normalization, local Whisper ASR, speaker diarization, chapter tagging, visual extraction/cropping, verification, cleanup, and publishing. Do not hand-roll raw `yt-dlp`, `ffmpeg`, or `gh gist` commands when `summarizer` provides a verb.
- **Agent** owns source discovery, profile selection, full-source comprehension, primary-source fact checking, visual judgment, synthesis, and copy-editing.

## Unified Item Layout

Every prepared item lives in one portable directory under `<workspace>/summaries/<slug>/` (default `./local` inside a repo clone):

- `manifest.json` — single relative-path manifest owning sources, talks, file hashes, warnings, and metadata.
- `.work/` — disposable scratch files (WAVs, candidate downloads, contact sheets, locks, logs); removed cleanly with `summarizer clean <dir> --apply`.
- Durable archives (`.mkv`/`.mka`), transcripts (`<id>.transcript.txt`), normalized SRTs, `images/`, `pages/`, and final Markdown notes sit directly inside `<slug>/`.

## The 13-Verb CLI

1. `ingest` — acquire any video, podcast, conference, recipe, textbook, or empty dossier.
2. `add` — add a source (`web`, `pdf`, `epub`, `markdown`, `video`, `podcast`) to an existing item.
3. `inspect` — read-only discovery (RSS episodes, PDF/EPUB TOC, media probe).
4. `scaffold` — generate `synthesis.md` (dossier) or `README.md` (conference).
5. `talks` — manage conference talks (`set`, `transcribe`, `index`).
6. `transcribe` — run or re-run ASR and diarization on any media item.
7. `speakers` — relabel speaker IDs across SRT, transcript, embedded subtitles, and manifest.
8. `visuals` — `overview`, `burst`, `scenes`, `montage`, `crop`, `optimize`.
9. `check` — read-only verification of items (`--deep`) or Obsidian vaults (`--vault`).
10. `clean` — dry-run or `--apply` removal of disposable `.work/` (`--include-pages`).
11. `publish` — `obsidian` (`<dir>` or `--all`) and `gist` (`<dir>`).
12. `config` — `show` and `set <key> <value>`.
13. `models` — `status` and `fetch diarize`.

## Core Workflow

1. **Choose a profile** under `profiles/`:
   - Interviews / news / commentary → [`profiles/video-interview.md`](profiles/video-interview.md)
   - Academic lectures / technical talks → [`profiles/video-academic.md`](profiles/video-academic.md)
   - Podcasts / audio-only discussions → [`profiles/podcast.md`](profiles/podcast.md)
   - Multi-talk conference sessions → [`profiles/conference-session.md`](profiles/conference-session.md)
   - Cross-source investigations → [`profiles/dossier.md`](profiles/dossier.md)
   - Cooking recipes (web, video, book) → [`profiles/recipe.md`](profiles/recipe.md)
   - Textbook chapters (PDF, EPUB, pages) → [`profiles/textbook-chapter.md`](profiles/textbook-chapter.md)
2. **Prepare mechanically** with `summarizer ingest` (and `add`, `talks`, `speakers`, or `scaffold` as needed).
3. **Read the full prepared source** (`*.transcript.txt`, `chapter.txt`, `recipe.draft.md`, or dossier `sources/`). Never summarize from titles or partial slices alone.
4. **Extract and review visuals when informative** (`summarizer visuals montage <dir>`, `summarizer visuals scenes <dir>`, `summarizer visuals burst <dir> --at 10`, `summarizer visuals crop <dir> --page 1 --box 0,0,100,100 --name fig`, `summarizer visuals optimize <img...> --out <dir>/images`).
5. **Verify primary sources before polishing prose:** cross-check formulas, numbers, citations, and ASR garbles against slides and referenced papers; separate primary evidence from commentary in dossiers.
6. **Parallelize independent units** with subagents (e.g., one worker per conference talk after boundaries are locked).
7. **Draft & edit once:** follow the chosen profile, verify blockquotes verbatim, and run one clarity pass without altering verified facts, quotes, or timestamps.
8. **Verify & clean:** run `summarizer check <dir> --deep` and `summarizer clean <dir> --apply`.
9. **Publish** only when requested or configured: `summarizer publish obsidian <dir>` (or `publish gist <dir>` with explicit user consent).

## Non-Negotiable Guardrails

- Never fabricate metadata, quotes, timestamps, citations, or verification results.
- Never bypass access controls or paywalls; ask for local downloads on login-walled sites.
- Never publish `manifest.json`, `.meta.json`, `.mkv`/`.mka`, transcripts, or signed URLs to GitHub Gist or public repos.
- Preserve existing user data under `local/`. On blocked runs, preserve partial files and report the exact blocker.
