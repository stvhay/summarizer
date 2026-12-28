# Contributing

[`AGENTS.md`](AGENTS.md) defines the editorial workflow. `src/summarizer/` implements the 13-verb CLI with zero mandatory PyPI runtime dependencies.

## Setup

```bash
git clone https://github.com/stvhay/summarizer.git
cd summarizer
direnv allow
uv tool install --editable .
```

## Development & Verification

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
git diff --check
```

## Architecture Rules

- Keep module imports strictly acyclic (Layer 0 `core` / `config` / `frontmatter` → Layer 1 `manifest` / `subtitles` / `docs` / `visuals` → Layer 2 `asr` / `media` → Layer 3 `workflows` / `check` / `obsidian` / `gist` → Layer 4 `cli`).
- Keep all `manifest.json` paths strictly relative so item directories remain portable.
- Never let read-only operations (`check`, `inspect`, `clean` dry-run) create `.work/` or mutate item state.
- Update `tests/test_cli_docs_sync.py` targets whenever CLI flags change so docs never drift.
- Preserve user data under `local/`. Never publish to Gist or push branches without authorization.

## License

[MIT](LICENSE)
