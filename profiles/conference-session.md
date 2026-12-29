# Profile: Multi-Talk Conference Sessions & Workshops

Archive multi-hour session recordings as one shared `.mkv` with chapter markers, per-talk slices, parallel per-talk summaries, and a session Map of Content (`README.md`).

## Mechanical Pipeline

1. **Acquire once & build contact sheets:**
   `summarizer ingest <source> --kind conference --slug <slug> --title "Session Title" --event "Event" --date YYYY-MM-DD`
2. **Lock talk boundaries visually** from `.work/montage/montage-*.jpg`, then register talks and embed MKV chapters:
   `summarizer talks set local/summaries/<slug> --schedule schedule.json`
3. **Slice or transcribe per talk:**
   `summarizer talks transcribe local/summaries/<slug> --talk 1 2`
4. **Extract talk slides & optimize:**
   `summarizer visuals scenes local/summaries/<slug> --talk 1`
   `summarizer visuals optimize <selected...> --out local/summaries/<slug>/01-.../images`
5. **Parallelize writing:** dispatch one subagent per talk following `profiles/video-academic.md` or `profiles/video-interview.md`, writing `01-<talk>/<talk-id>.md` with `type: conference-talk` front matter.
6. **Build session MOC:**
   `summarizer talks index local/summaries/<slug>`

## Editorial Standards

- Distinguish peer-reviewed publications from unreviewed author abstracts and note discrepancies between published abstracts and delivered talks.
- Keep `README.md` scannable with a chronological table (Window · Talk Link · Speaker · Takeaway).
