# Profile: Podcasts & Audio-Only Discussions

Audio-only conversations rely on accurate speaker attribution and structured argument synthesis.

## Mechanical Pipeline

1. Inspect RSS episodes: `summarizer inspect <rss-url>`
2. Acquire audio archive (`.mka`), subtitles/ASR, and diarization:
   `summarizer ingest <rss-url-or-file> --kind podcast --slug <slug> --episode 0`
3. Map generic labels (`SPEAKER_00`, `SPEAKER_01`) once verified against intro/show notes:
   `summarizer speakers local/summaries/<slug> SPEAKER_00="Host" SPEAKER_01="Guest"`
4. If `manifest.json` reports `diarized: false` and models are missing, note speaker ambiguity or run `summarizer models fetch diarize` (with user consent) followed by `summarizer transcribe local/summaries/<slug>`.

## Front Matter (YAML)

```yaml
---
title: "Episode Title"
type: podcast
show: "Podcast Name"
source: "https://..."
hosts:
  - Host Name
guests:
  - Guest Name
date: YYYY-MM-DD
duration: "HH:MM:SS"
diarized: true
tags:
  - podcast
---
```

## Editorial Standards

- Lead with `## Bottom line` (4–6 bold thesis bullets) and organize the body by substantive topics, debates, and concrete examples.
- Attribute every argument, disagreement, and prediction to the speaker who made it.
- Include timestamp links or chapter markers (`HH:MM:SS`) in major headings and verify verbatim quotes.
- Skip visual extraction unless companion show-note figures were supplied.
