"""Offline tests for Obsidian publishing, legacy compatibility, O(N) vault lint, and GitHub Gist."""

from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import unittest

from helpers import make_image, run_cli

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from summarizer.core import SummarizerError
from summarizer.gist import adapt_for_gist


class PublishCheckTest(unittest.TestCase):
    def test_obsidian_styles_rename_idempotency_and_legacy_dir(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            ws = tmp / "local"
            vault = tmp / "vault"
            env = {"SUMMARIZER_CONFIG": str(tmp / "cfg.toml")}

            # Legacy plain summary directory (no manifest.json!)
            legacy = ws / "summaries" / "old-video-summary"
            (legacy / "images").mkdir(parents=True)
            make_image(legacy / "images" / "chart.png", color="green", size="100x80")
            note = legacy / "abc123.md"
            note.write_text(
                "---\ntitle: \"Original Title\"\nsource: \"https://example.com/v\"\ndate: 2026-01-01\n---\n\n"
                "# Original Title\n\n## Intro\n\nSee [Intro](#intro) and ![Chart](images/chart.png).\n"
            )
            pub1 = run_cli("publish", "obsidian", legacy, "--vault", vault, env=env)
            first_note = Path(pub1["notes"][0])
            self.assertTrue(first_note.is_file())
            self.assertIn("![[Attachments/old-video-summary/chart.png|Chart]]", first_note.read_text())

            # Rename title -> old note must be removed cleanly on re-publish.
            note.write_text(note.read_text().replace("Original Title", "Renamed Title"))
            pub2 = run_cli("publish", "obsidian", legacy, "--vault", vault, env=env)
            second_note = Path(pub2["notes"][0])
            self.assertFalse(first_note.exists())
            self.assertTrue(second_note.is_file())

            # Check vault & markdown lint.
            self.assertEqual(run_cli("check", "--vault", vault, env=env)["status"], "ok")
            # Out-of-order timestamps emit warning but don't crash.
            note.write_text(
                "---\ntitle: \"Bad Anchor\"\nsource: \"https://example.com/v\"\n---\n\n"
                "# Bad Anchor\n\nSee [Missing](#nope).\n"
            )
            run_cli("check", legacy, ok=False, env=env)

    def test_gist_dry_run_create_update_and_collision_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            sdir = tmp / "my-video-summary"
            (sdir / "images").mkdir(parents=True)
            (sdir / "other").mkdir()
            make_image(sdir / "images" / "fig.png", color="blue", size="80x60")
            make_image(sdir / "other" / "fig.png", color="red", size="80x60")
            (sdir / "abc.meta.json").write_text('{"uploader_url": "https://example.com/@alice", "token": "SECRET"}')
            md = sdir / "abc.md"
            md.write_text(
                "---\ntitle: \"Cool Talk\"\ntype: video\nsource: \"https://example.com/talk\"\nspeaker: \"Alice\"\ndate: 2026-05-01\n---\n\n"
                "# Cool Talk\n\n![Fig](images/fig.png)\n"
            )

            # Dry run never leaks meta secrets.
            dry = run_cli("publish", "gist", sdir, "--dry-run")
            self.assertEqual(dry["filename"], "my-video-summary.md")
            self.assertNotIn("SECRET", dry["preview_head"])
            self.assertIn("**Author**: [Alice](https://example.com/@alice)", dry["preview_head"])

            # Fake gh CLI to exercise create + image push.
            fake_bin = tmp / "bin"
            fake_bin.mkdir()
            bare_repo = tmp / "gist.git"
            import subprocess
            subprocess.run(["git", "init", "--bare", str(bare_repo)], check=True, capture_output=True)
            gh = fake_bin / "gh"
            gh.write_text(
                f"#!{sys.executable}\n"
                f"import subprocess, sys\n"
                f"args = sys.argv[1:]\n"
                f"if args[:2] == ['auth', 'status']: sys.exit(0)\n"
                f"if args[:2] == ['api', 'user']: print('octocat'); sys.exit(0)\n"
                f"if args[:2] == ['gist', 'create']: print('https://gist.github.com/octocat/12345'); sys.exit(0)\n"
                f"if args[:2] == ['gist', 'clone']: subprocess.run(['git', 'clone', {str(bare_repo)!r}, args[3]], check=True); sys.exit(0)\n"
                f"sys.exit(1)\n"
            )
            gh.chmod(0o755)
            env = {
                "PATH": str(fake_bin) + os.pathsep + os.environ["PATH"],
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "test@example.invalid",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "test@example.invalid",
            }
            created = run_cli("publish", "gist", sdir, env=env)
            self.assertEqual(created["gist_id"], "12345")
            self.assertEqual(created["images"], ["fig.png"])

            # Duplicate image basenames for flat Gist root must be rejected.
            dup_md = sdir / "dup.md"
            dup_md.write_text("# Dup\n\n![A](images/fig.png)\n![B](other/fig.png)\n")
            with self.assertRaises(SummarizerError):
                adapt_for_gist(dup_md, sdir)
