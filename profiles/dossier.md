# Profile: Multi-Source Dossiers & Cross-Media Investigations

Synthesize multiple heterogeneous sources (videos, podcasts, technical reports, news articles, PDFs, notes) into one verified, discrepancy-aware dossier.

## Mechanical Pipeline

1. **Initialize dossier**:
   `summarizer dossier init --slug <slug> --title "Incident or Topic Synthesis"`
2. **Ingest every source** with preserved local snapshots/transcripts:
   `summarizer dossier add local/summaries/<slug> <url-or-path> [--kind auto|video|podcast|web|pdf|markdown] [--label "..."]`
3. **Inspect coverage & scaffold**:
   `summarizer dossier status local/summaries/<slug>`
   `summarizer dossier scaffold local/summaries/<slug>`

## Front Matter (YAML)

```yaml
---
title: "Topic: Cross-Source Synthesis"
type: dossier
date_range: "YYYY-MM-DD to YYYY-MM-DD"
compiled: YYYY-MM-DD
sources:
  - "Primary Investigation / Report"
  - "Vendor Postmortem"
  - "Interview / Commentary"
tags:
  - dossier
---
```

## Structure & Standards

1. **Scope note & Contents**: state duplicate/alias source deduplication and epistemic boundaries upfront; provide explicit Contents links for long syntheses.
2. **Top-level synthesis & comparison matrix**: summarize verified consensus facts first, then compare sources across timeline, root cause, numbers, and claims.
3. **Separate primary evidence from secondary commentary**: never blend vendor disclosures, independent telemetry, and commentator forecasts into one unattributed narrative. Highlight explicit contradictions and unresolved gaps.
4. **Per-source sections + References**: summarize each source faithfully, preserve relevant diagrams/slides under `images/`, and link every primary document in `## References`.
