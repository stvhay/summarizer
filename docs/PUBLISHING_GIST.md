# Publishing to GitHub Gist

GitHub Gist is an optional sharing target alongside the primary Obsidian vault publisher. Before publishing, ensure `gh` is installed and authenticated (`gh auth status`), and confirm explicit user authorization—finishing a local summary does not authorize publishing.

Publish only the adapted Markdown summary and selected images. Never publish `.mkv`/`.mka` archives, `.meta.json` (which can contain signed URLs), `.summarizer.json`, transcripts, or subtitle sidecars.

## CLI Usage

Dry-run first to inspect the adapted `<br>` metadata header and image list:

```bash
summarizer publish gist local/summaries/<slug> --dry-run
```

Create a secret gist (default) or public gist, or update an existing gist:

```bash
summarizer publish gist local/summaries/<slug>
summarizer publish gist local/summaries/<slug> --public
summarizer publish gist local/summaries/<slug> --update <gist-id-or-url>
```

## What `summarizer publish gist` Automates

1. **Filename (`<slug>.md`):** uses the human-readable directory slug rather than the source ID so GitHub renders a clean page title.
2. **Description:** defaults by content type (`"Video Summary"`, `"Podcast Summary"`, `"Conference Summary"`, `"Research Dossier"`, `"Recipe"`, `"Textbook Chapter Notes"`), overrideable with `--description`.
3. **Front Matter Adaptation:** converts YAML front matter into a Gist-compatible metadata block with `<br>` line breaks and linked author/channel from `<id>.meta.json` (`uploader_url` / `channel_url`), avoiding blockquotes.
4. **Flat Image Handling:** Gist repositories reject subdirectories. When local images are referenced, `summarizer publish gist` creates the gist, clones it into a temporary directory, copies referenced images flat to the gist root, rewrites image paths to `https://gist.githubusercontent.com/<user>/<gist-id>/raw/<filename>`, commits, pushes, and removes temporary files.
