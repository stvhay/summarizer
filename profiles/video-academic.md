# Profile: Academic Lectures & Technical Presentations

Prioritize precision, notation fidelity, and explanatory completeness over inverted-pyramid brevity.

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

1. **Dependency-led organization**: follow the logical build-up of definitions, assumptions, methods, theorems, experiments, and limitations rather than forcing a generic `Bottom line` header when later concepts depend on earlier formalism. A brief 2–3 sentence orientation may open the note.
2. **Status discipline**: explicitly separate proved results, experimental findings, conjectures, open problems, and speaker speculation.
3. **Primary-source factual review (before copy-editing)**:
   - Identify referenced papers/theorems from transcript and slides.
   - Fetch abstracts/papers (`arXiv`, proceedings, Semantic Scholar) and cross-check formulas, theorem conditions, baseline comparisons, and experimental metrics.
   - Repair ASR garbles of technical terms/names (e.g., *Kaylee table* → *Cayley table*; *cautious rush* → *Cauchy–Schwarz*). Preserve original ASR files untouched; put corrections in the summary.
   - Record real discrepancies between the delivered talk and published abstract/paper rather than silently smoothing them over.
4. **Visuals & math**: capture legible equations, architecture diagrams, plots, and result tables (`summarizer frames --scenes` / `--at` + `frames optimize`). Render equations in LaTeX (`$...$`, `$$...$$`) so prose stays self-contained.
5. **References section**: close with `## References` listing the speaker's paper(s) and key cited works (authors, year, title, arXiv/DOI, one-line role).
