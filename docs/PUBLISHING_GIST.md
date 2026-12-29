# Publishing to GitHub Gist

GitHub Gist is an optional sharing target alongside the primary Obsidian vault publisher. Confirm `gh` is authenticated (`gh auth status`) and obtain explicit user authorization before publishing.

Only the adapted Markdown summary and referenced local images are uploaded. Never publish `.mkv`/`.mka` archives, `manifest.json`, `.meta.json`, transcripts, or subtitle sidecars.

## Usage

```bash
summarizer publish gist local/summaries/<slug> --dry-run
summarizer publish gist local/summaries/<slug>
summarizer publish gist local/summaries/<slug> --public
summarizer publish gist local/summaries/<slug> --update <gist-id-or-url>
```

## Behavior

1. **Filename (`<slug>.md`):** uses the human-readable directory slug rather than a raw video ID.
2. **Description:** defaults by content type (`Video Summary`, `Podcast Summary`, `Conference Summary`, `Research Dossier`, `Recipe`, `Textbook Chapter Notes`), overrideable with `--description`.
3. **Header adaptation:** converts YAML front matter into a Gist-friendly `<br>` metadata block with linked author/channel when available.
4. **Flat images:** rejects duplicate basenames, copies referenced images to the gist root, rewrites links to `https://gist.githubusercontent.com/<user>/<gist-id>/raw/<filename>`, commits, pushes, and cleans up temp files.
