# Profile: Academic Lectures & Technical Presentations

Prioritize precision, notation fidelity, and explanatory completeness over brevity.

## Front Matter (YAML)

```yaml
---
title: "Lecture or Paper Title"
type: video
profile: academic
source: "https://..."
speaker: "Speaker Name (Affiliation)"
venue: "Seminar or Conference"
date: YYYY-MM-DD
duration: "HH:MM:SS"
tags:
  - research-topic
---
```

## Structure & Standards

1. **Dependency-led organization**: follow the logical build-up of definitions, assumptions, methods, theorems, experiments, and limitations.
2. **Status discipline**: separate proved results, experimental findings, conjectures, open problems, and speculation.
3. **Primary-source verification**: fetch referenced papers (`arXiv`, proceedings) and cross-check formulas, theorem conditions, baselines, and metrics. Repair ASR garbles in the summary while keeping raw transcript files untouched. Note real discrepancies between the talk and published paper.
4. **Visuals & math**: capture legible equations, diagrams, plots, and result tables with `summarizer visuals scenes <dir>` / `summarizer visuals burst <dir> --at 10` + `summarizer visuals optimize <img...> --out <dir>/images`. Render math in LaTeX (`$...$`, `$$...$$`).
5. **References section**: close with `## References` listing the speaker's paper(s) and key cited works.
