# Profile: Podcasts & Audio-Only Discussions

Audio-only conversations rely on accurate speaker attribution and structured argument synthesis rather than visuals.

## Mechanical Pipeline

1. Inspect RSS episodes if needed: `summarizer podcast list <rss-url>`.
2. Prepare audio archive (`.mka`) + subtitles/ASR + diarization:
   `summarizer podcast prepare <rss-url-or-file> --slug <slug> [--episode 0]`
3. Map generic labels (`SPEAKER_00`, `SPEAKER_01`) to real names once verified against intro/show notes:
   `summarizer podcast label local/summaries/<slug> SPEAKER_00="Host" SPEAKER_01="Guest"`
4. Check `podcast.json` / `transcript.txt` for diarization status; if `diarized: false` and models are missing, note speaker ambiguity or run `summarizer models fetch diarize` with user consent.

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

- Lead with `## Bottom line` (4–6 bold thesis bullets) and organize the body by substantive topics, debates, and concrete anecdotes/examples.
- Attribute every argument, disagreement, and prediction accurately to the speaker who stated it.
- Include timestamp links or chapter markers (`HH:MM:SS`) in major headings; preserve verified verbatim quotes.
- Skip visual extraction steps unless companion show-note charts/artifacts were explicitly supplied.
