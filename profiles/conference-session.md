# Profile: Multi-Talk Conference Sessions & Workshops

Handle multi-hour session recordings as one shared archival `.mkv` with chapter markers, per-talk slices, parallel per-talk summaries, and a session Map of Content (`README.md`).

## Mechanical Pipeline

1. **Acquire once & generate labeled contact sheets**:
   `summarizer conference init <source> --slug <slug> --title "..." --event "..." --date YYYY-MM-DD`
2. **Determine talk boundaries visually** using `frames/montage-*.jpg` (title slides, thank-you slides, cross-checked against published schedule times):
   `summarizer conference set-talks local/summaries/<slug> --schedule schedule.json`
   *(Writes MKV chapters into the shared `.mkv` without re-encoding and creates `01-<talk>/`, `02-<talk>/` directories.)*
3. **Slice & transcribe per talk** (avoid transcribing long intermissions or the entire raw session blindly):
   `summarizer conference transcribe local/summaries/<slug> [--talk 1 2 ...]`
4. **Extract slides per talk** and optimize selected images:
   `summarizer conference frames local/summaries/<slug> --talk 1 --scenes`
   `summarizer frames optimize <selected...> --out local/summaries/<slug>/01-.../images`
5. **Parallelize writing**: dispatch one subagent per talk (after boundaries are locked) using `profiles/video-academic.md` or `profiles/video-interview.md`, writing each talk summary (`01-<talk>/<talk-id>.md`) with a short YAML frontmatter block (`type: conference-talk`, `session`, `talk_number`, `speaker`, `start_time`, `end_time`, `source`).
6. **Build session MOC**:
   `summarizer conference index local/summaries/<slug>` (then refine overview prose & cross-talk themes in `README.md`).

## Editorial Standards

- Check whether talks represent peer-reviewed publications vs. unreviewed author abstracts, and note discrepancies between published abstracts and what the speaker actually delivered.
- Keep session-level `README.md` scannable with a chronological table (Timestamp · Talk Link · Speaker · Takeaway) and shared context.
