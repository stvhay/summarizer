# Profile: Cooking Recipes (Websites, Videos & Books)

Extract exact, reproducible kitchen specifications across websites, cooking videos, and cookbook pages/EPUBs/photos.

## Mechanical Pipeline

- **Web URL**: `summarizer recipe prepare <url> --slug <slug>` (extracts `schema.org/Recipe` JSON-LD / Microdata / HTML cleanly and downloads hero image when available).
- **Video**: `summarizer recipe prepare <url-or-mkv> --from video --slug <slug>` (acquires video + transcript + keyframes via `frames --scenes`).
- **Book (PDF / EPUB / photos)**:
  - PDF: `summarizer recipe prepare book.pdf --from book --pages 42-44 --slug <slug> --book "..." --author "..." --isbn "..."`
  - EPUB: `summarizer recipe prepare book.epub --from book --section "..." --slug <slug>`
  - Page photos: `summarizer recipe prepare page1.jpg page2.jpg --from book --slug <slug> --book "..." --author "..." --page "42-43"`

## Front Matter (YAML)

```yaml
---
title: "Recipe Name"
type: recipe
source_type: web # or video | book
source: "https://..."
author: "Author or Chef"
book: "Book Title (if book)"
page: "42-43"
cuisine: "Cuisine"
course: "Course"
servings: "4 servings"
prep_time: "20m"
cook_time: "45m"
total_time: "1h 5m"
tags:
  - recipe
---
```

## Structure & Standards

1. **Hero image & 2–3 sentence overview** summarizing flavor profile, core technique, and why it works.
2. **Recipe at a Glance table**: Yield, Prep/Cook/Total time, Key equipment, Critical targets (oven temp, internal temp, pH, hydration, salt %).
3. **Critical Safety & Failure-Mode Callouts**: highlight non-negotiable food-safety or irreversible steps (e.g., `[!warning]` for safe minimum temps/pH, resting, emulsion temperature).
4. **Ingredients grouped by component** (e.g., Dough, Filling, Sauce), preserving exact **weights (grams/mL) alongside volume measures** where stated, plus prep state (*finely diced*, *room temp*).
5. **Numbered Method**: actionable steps with **bolded ingredients/quantities on first use**, sensory cues (*until deeply browned, ~8 min*), and explicit timing/temperatures.
6. **Make-Ahead, Storage & Variations**: record tested substitutions, scaling notes, and source discrepancies (e.g., video narration vs. description text).
