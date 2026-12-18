# Contributing

`AGENTS.md` defines the canonical agent workflow; `src/summarizer/` implements all mechanical acquisition, transcription, diarization, visual extraction, verification, cleanup, and publishing commands.

## Setup

```bash
git clone https://github.com/stvhay/summarizer.git
cd summarizer
direnv allow                                # loads Nix flake (or checks Homebrew deps)
uv tool install --editable .                # installs `summarizer` on PATH
```

## Development & Verification

Run all offline checks from the repository root (`direnv exec .` ensures `yt-dlp`, `ffmpeg`, `ffprobe`, `magick`, `mkvpropedit`, `whisper-cli`, and `pdftotext`/`pdftoppm` are on `PATH`):

```bash
direnv exec . bash tests/check-workflow.sh
direnv exec . env PYTHONPATH=src python3 -m unittest discover -s tests -v
for script in scripts/yt-dlp.sh scripts/verify-archive.sh tests/check-workflow.sh .envrc .envrc.d/setup.sh; do
  bash -n "$script" || exit 1
done
git diff --check
```

## Dependencies

- Core package (`pyproject.toml`) requires Python 3.11+ with **zero mandatory PyPI runtime dependencies**; optional `[diarize]` extra installs `sherpa-onnx`.
- System tools (`flake.nix` for Nix; Homebrew documented in `README.md`): `ffmpeg`, `ffprobe`, `magick`, `mkvtoolnix`, `poppler-utils`, `uv`, `nodejs`, `yt-dlp`, and optional `whisper-cpp` / `gh`.

## Rules

- Preserve existing user data under `local/` and untracked harness files under `.claude/`.
- Keep `src/summarizer/` modules deep, testable through CLI/module interfaces, and covered by offline loopback/synthetic tests under `tests/`.
- Local implementation does not authorize pushing, opening PRs, or publishing to public GitHub Gists.

## License

[MIT](LICENSE)
