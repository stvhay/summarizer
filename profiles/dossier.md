# Profile: Multi-Source Dossiers & Cross-Media Investigations

Synthesize heterogeneous sources (videos, podcasts, technical reports, web articles, PDFs, EPUBs, notes) into one verified, discrepancy-aware dossier.

## Mechanical Pipeline

1. **Initialize dossier:**
   `summarizer ingest --kind dossier --slug <slug> --title "Topic Synthesis"`
2. **Add each source:**
   `summarizer add local/summaries/<slug> <url-or-path> --kind auto --label "Source Label"`
3. **Scaffold synthesis note:**
   `summarizer scaffold local/summaries/<slug>`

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

1. **Scope note & Contents:** state duplicate/alias deduplication and epistemic boundaries upfront.
2. **Top-level synthesis & comparison matrix:** summarize verified consensus facts first, then compare sources across timeline, root cause, numbers, and claims.
3. **Separate primary evidence from secondary commentary:** never blend vendor disclosures, independent telemetry, and commentary into one unattributed narrative; surface contradictions explicitly.
4. **Per-source sections + References:** summarize each source faithfully, keep additive diagrams under `images/`, and link primary documents in `## References`.
