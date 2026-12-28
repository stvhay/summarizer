# Profile: Cooking Recipes (Websites, Videos & Books)

Extract exact, reproducible kitchen specifications across websites, cooking videos, and cookbooks (PDF, EPUB, photos).

## Mechanical Pipeline

- **Web URL:** `summarizer ingest <url> --kind recipe --slug <slug>`
- **Video:** `summarizer ingest <url-or-mkv> --kind recipe --from video --slug <slug>`
- **Book (PDF):** `summarizer ingest book.pdf --kind recipe --from book --pages 42-44 --slug <slug> --book "Book" --author "Author"`
- **Book (EPUB):** `summarizer ingest book.epub --kind recipe --from book --chapter "Bread" --slug <slug>`
- **Book (photos):** `summarizer ingest page1.jpg page2.jpg --kind recipe --from book --slug <slug> --book "Book" --page "42-43"`

## Front Matter (YAML)

```yaml
---
title: "Recipe Name"
type: recipe
source_type: web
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

1. **Hero image & 2–3 sentence overview** of flavor profile, technique, and why it works.
2. **Recipe at a Glance table:** Yield, Prep/Cook/Total time, key equipment, and critical targets (oven temp, internal temp, pH, hydration, salt %).
3. **Critical Safety & Failure-Mode Callouts:** use `[!warning]` for safe minimum temperatures, pH, or irreversible steps.
4. **Ingredients grouped by component:** exact weights (g/mL) alongside volume measures plus prep state.
5. **Numbered Method:** bold ingredients/quantities on first use, sensory cues, explicit timings, and temperatures.
6. **Make-Ahead, Storage & Variations:** record substitutions, scaling notes, and source discrepancies.
