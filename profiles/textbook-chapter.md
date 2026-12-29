# Profile: Textbook Chapters & Technical Monographs

Produce rigorous, self-contained study notes from PDF chapters, EPUB chapters, or scanned book pages—preserving formal definitions, derivations, diagrams, and page citations.

## Mechanical Pipeline

1. **Inspect chapters / TOC:** `summarizer inspect book.pdf`
2. **Extract chapter text & rendered page PNGs:**
   - PDF: `summarizer ingest book.pdf --kind textbook --slug <slug> --chapter 3 --pages 55-82 --book "Book" --authors "Author"`
   - EPUB: `summarizer ingest book.epub --kind textbook --slug <slug> --chapter 3`
   *(Pass `--copy-source` only if you want the source PDF/EPUB duplicated inside `sources/`.)*
3. **Crop diagrams & equations from rendered pages:**
   `summarizer visuals crop local/summaries/<slug> --page 61 --box 120,240,900,520 --name fig-3-2-circuit`
4. **Verify math & figures:** read `chapter.txt` alongside `pages/page-*.png` to fix PDF ligature/subscript/Greek-letter garbles.

## Front Matter (YAML)

```yaml
---
title: "Chapter N: Chapter Title"
type: textbook-chapter
book: "Textbook Title"
authors:
  - Author Name
edition: "3rd ed."
isbn: "978-..."
chapter: 3
pages: "55-82"
prerequisites:
  - "[[Prior Chapter or Concept]]"
tags:
  - textbook
---
```

## Structure & Standards

1. **Prerequisites & Notation Table:** `Symbol | Meaning | Units / Domain`.
2. **Logical Core:** LaTeX math (`$...$`, `$$...$$`), `[!abstract] Theorem` / `[!note] Definition` callouts, explicit assumptions, and step-by-step derivations.
3. **Embedded Figures & Tables:** place cropped `images/fig-*.png` beside the explanation with captions and source figure numbers.
4. **Worked Examples & Intuition:** concrete numbers and boundary cases.
5. **Chapter Summary & Self-Check Questions:** concise synthesis plus 3–5 grounded checkpoints.
