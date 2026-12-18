# Profile: Textbook Chapters & Technical Monographs

Produce rigorous, self-contained study notes from PDF chapters, EPUB chapters, or photographed book pages—preserving formal definitions, derivations, diagrams, and page citations.

## Mechanical Pipeline

1. **Inspect chapters / TOC**: `summarizer textbook toc <book.pdf|book.epub>`
2. **Extract text, figures, and rendered page images**:
   - PDF: `summarizer textbook prepare book.pdf --slug <slug> --chapter 3 --pages 55-82 --book "..." --authors "..." --edition "..."`
     *(Renders PNGs to `pages/page-NNN.png` by default so equations, tables, and diagrams can be inspected directly via vision—never trust raw `pdftotext` math output alone!)*
   - EPUB: `summarizer textbook prepare book.epub --slug <slug> --chapter 3`
3. **Crop diagrams, plots, and multi-line equations from rendered PDF pages**:
   `summarizer textbook crop local/summaries/<slug> --page 61 --box 120,240,900,520 --name fig-3-2-circuit`
4. **Verify math & figures**: read `chapter.txt` alongside `pages/page-*.png` to fix OCR/PDF ligature/subscript/Greek-letter garbles (`α`, `∈`, `∑`, matrix indices).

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

1. **Prerequisites & Notation Table**: map every key symbol/operator introduced or assumed in the chapter (`Symbol | Meaning | Units / Domain`).
2. **Logical Core**: organize by the chapter's conceptual progression using Obsidian/LaTeX math (`$...$` and `$$...$$`), explicit callouts (`> [!abstract] Theorem ...`, `> [!note] Definition ...`), assumptions/conditions, and step-by-step derivations where key steps explain *why* a transformation holds.
3. **Embedded Figures & Tables**: place cropped `images/fig-*.png` figures beside the explanation with clear captions and source figure numbers (`Fig. 3.2, p. 61`).
4. **Worked Examples & Intuition**: walk through canonical examples with concrete numbers/boundary cases.
5. **Chapter Summary & Self-Check Questions**: concise synthesis + 3–5 conceptual/problem checkpoints (grounded strictly in the chapter).
