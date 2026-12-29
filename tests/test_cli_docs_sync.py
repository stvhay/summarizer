"""Verify every `summarizer ...` CLI example in docs and profiles matches `cli.build_parser()`."""

from __future__ import annotations

from pathlib import Path
import re
import shlex
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from summarizer.cli import build_parser

DOC_FILES = [
    ROOT / "AGENTS.md",
    ROOT / "README.md",
    ROOT / "docs" / "PUBLISHING_GIST.md",
    *sorted((ROOT / "profiles").glob("*.md")),
]

_PLACEHOLDER_RE = re.compile(r"<[^>]+>")


def _normalize_cmd(raw_line: str) -> list[str]:
    cleaned = _PLACEHOLDER_RE.sub("placeholder", raw_line.strip())
    tokens = shlex.split(cleaned)
    assert tokens[0] == "summarizer"
    out: list[str] = []
    for tok in tokens[1:]:
        if tok == "...":
            continue
        # Handle concise synopsis notations like `montage|scenes|burst|crop|optimize`.
        if "|" in tok and not tok.startswith("-"):
            tok = tok.split("|", 1)[0]
        if tok.startswith("<") or tok == "SPEAKER_00=Host":
            tok = "placeholder"
        out.append(tok)
    return out


class CliDocsSyncTest(unittest.TestCase):
    def test_all_doc_examples_parse_cleanly(self) -> None:
        parser = build_parser()
        checked = 0
        for doc in DOC_FILES:
            text = doc.read_text(encoding="utf-8")
            # Match fenced code blocks and inline backtick commands starting with `summarizer `.
            candidates: list[str] = []
            for block in re.findall(r"```bash\n(.*?)```", text, flags=re.DOTALL):
                for line in block.splitlines():
                    s = line.strip()
                    if s.startswith("summarizer "):
                        candidates.append(s)
            for inline in re.findall(r"`(summarizer [^`\n]+)`", text):
                candidates.append(inline.strip())
            for raw in candidates:
                argv = _normalize_cmd(raw)
                # Bare single-verb prose mentions (e.g. `summarizer ingest`) aren't full invocations.
                if len(argv) < 2:
                    continue
                with self.subTest(doc=doc.name, cmd=raw):
                    parser.parse_args(argv)
                    checked += 1
        self.assertGreater(checked, 25)
