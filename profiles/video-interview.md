# Profile: Interviews, News, Commentary & Informative Videos

Optimize for rapid comprehension and scannability rather than a chronological blow-by-blow retelling.

## Front Matter (YAML)

```yaml
---
title: "Human-Readable Title"
type: video
source: "https://..."
speakers:
  - Speaker One
  - Speaker Two
channel: "Channel or Show"
date: YYYY-MM-DD
duration: "HH:MM:SS"
tags:
  - relevant-topic
---
```

## Structure & Standards

1. **Lead with `## Bottom line`** — 4–6 standalone bold thesis bullets, each followed by a short explanation. Do not duplicate this synthesis in a separate recap.
2. **Organize by main claims, frameworks, and tensions**, not minute-by-minute timestamps.
3. **Selective timestamps in major headings**: e.g. `## Autonomous agents cross a line · [13:05](https://...)`.
4. **Preserve attribution & disagreement**: distinguish established fact from claims, speculation, and disclosures.
5. **Quote sparingly & verbatim**: verify every blockquote against `*.transcript.txt`.
6. **Visuals only when additive**: capture charts, slides, diagrams, or dense tables with `summarizer visuals scenes <dir>` / `summarizer visuals burst <dir> --at 10` + `summarizer visuals optimize <img...> --out <dir>/images`. Omit talking heads and B-roll.
