"""Offline tests for Obsidian vault initialization, publishing, Bases views, and vault linting."""

import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from summarizer.lint import check_vault
from summarizer.obsidian import init_vault, publish_all, publish_summary


class ObsidianPublishTest(unittest.TestCase):
    def test_publish_styles_multinote_and_idempotency(self) -> None:
        with tempfile.TemporaryDirectory(prefix="summarizer-obs-") as raw_tmp:
            tmp = Path(raw_tmp).resolve()
            summaries = tmp / "summaries"
            vault = tmp / "vault"
            summaries.mkdir()

            # 1. Legacy bold-line summary with image & backticked wikilink example.
            vid1 = summaries / "sample-legacy-video"
            (vid1 / "images").mkdir(parents=True)
            (vid1 / "images/fig1.jpg").write_bytes(b"fakejpeg")
            (vid1 / "abc123.meta.json").write_text(json.dumps({"id": "abc123", "webpage_url": "https://example.com/v1", "uploader": "Channel X"}))
            (vid1 / "abc123.md").write_text(
                "# Legacy Title: With Colon\n\n"
                "**Source**: [Original](https://example.com/v1)\n"
                "**Speaker**: Jane Doe\n"
                "**Date**: March 1, 2026\n"
                "**Duration**: 12:34\n\n"
                "Use `[[Sample Link]]` in notes.\n\n"
                "![Slide one | note](images/fig1.jpg)\n"
                "Also check [frame 1](images/fig1.jpg).\n"
            )
            (vid1 / "abc123.review.md").write_text("# Internal review\n")

            # 2. Multi-note conference session with colliding image filenames.
            conf = summaries / "vss-test-session"
            for idx, talk_dir in enumerate(("01-first-talk", "02-second-talk"), 1):
                (conf / talk_dir / "images").mkdir(parents=True)
                (conf / talk_dir / "images/01-title.jpg").write_bytes(f"img-{idx}".encode())
                (conf / talk_dir / f"1.{idx}.md").write_text(
                    f"---\ntitle: \"Talk {idx}\"\nspeaker: \"Speaker {idx}\"\ndate: 2026-05-19\n---\n\n"
                    f"![Title](images/01-title.jpg)\n"
                )
            (conf / "README.md").write_text(
                "---\ntitle: \"VSS Test Session\"\ntype: conference\ndate: 2026-05-19\n---\n\n"
                "- [1.1](01-first-talk/1.1.md)\n"
                "- [1.2](02-second-talk/1.2.md)\n"
            )

            # 3. Smoke test directory skipped.
            smoke = summaries / "me-at-the-zoo-dp9"
            smoke.mkdir()
            (smoke / "smoke-test.md").write_text("# Smoke test\n")

            init_vault(vault)
            self.assertTrue((vault / "Bases/All Summaries.base").is_file())
            self.assertTrue((vault / "Bases/Podcasts.base").is_file())
            self.assertTrue((vault / "Home.md").is_file())

            res = publish_all(summaries, vault)
            self.assertEqual(res["published_count"], 2)
            self.assertEqual(res["skipped_count"], 1)

            legacy_note = vault / "Videos/Legacy Title With Colon.md"
            self.assertTrue(legacy_note.is_file())
            legacy_text = legacy_note.read_text()
            self.assertIn("source_slug: sample-legacy-video", legacy_text)
            self.assertIn("![[Attachments/sample-legacy-video/fig1.jpg|Slide one note]]", legacy_text)
            self.assertIn("[[Attachments/sample-legacy-video/fig1.jpg|frame 1]]", legacy_text)
            self.assertFalse((vault / "Videos/Internal review.md").exists())

            conf_dir = vault / "Conferences/vss-test-session"
            self.assertTrue((conf_dir / "VSS Test Session.md").is_file())
            self.assertTrue((conf_dir / "Talk 1.md").is_file())
            self.assertTrue((conf_dir / "Talk 2.md").is_file())
            self.assertEqual((vault / "Attachments/vss-test-session/01-first-talk/01-title.jpg").read_bytes(), b"img-1")
            self.assertEqual((vault / "Attachments/vss-test-session/02-second-talk/01-title.jpg").read_bytes(), b"img-2")
            moc_text = (conf_dir / "VSS Test Session.md").read_text()
            self.assertIn("[[Conferences/vss-test-session/Talk 1|1.1]]", moc_text)

            lint_ok = check_vault(vault)
            self.assertEqual(lint_ok["errors"], [])

            # 4. Idempotent update when title changes.
            (vid1 / "abc123.md").write_text("---\ntitle: \"Renamed Legacy Video\"\n---\n\n![Slide](images/fig1.jpg)\n")
            publish_summary(vid1, vault)
            self.assertFalse(legacy_note.exists())
            self.assertTrue((vault / "Videos/Renamed Legacy Video.md").is_file())

            # 5. Vault lint catches broken embeds.
            (vault / "Videos/Broken.md").write_text("---\ntitle: Broken\n---\n\n![[Attachments/does-not-exist.jpg]]\n")
            lint_bad = check_vault(vault)
            self.assertEqual(lint_bad["status"], "blocked")
            self.assertEqual(len(lint_bad["errors"]), 1)


if __name__ == "__main__":
    unittest.main()
