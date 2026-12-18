"""Offline tests for optional GitHub Gist publishing using a fake gh binary and bare git remote."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from summarizer.gist import publish_gist


class GistPublishTest(unittest.TestCase):
    def test_gist_dry_run_create_images_and_update(self) -> None:
        with tempfile.TemporaryDirectory(prefix="summarizer-gist-test-") as raw_tmp:
            tmp = Path(raw_tmp).resolve()
            summary = tmp / "sample-video-summary"
            (summary / "images").mkdir(parents=True)
            (summary / "images/slide-01.jpg").write_bytes(b"imgdata")
            (summary / "vid1.meta.json").write_text(
                json.dumps(
                    {
                        "id": "vid1",
                        "webpage_url": "https://example.com/watch?v=vid1",
                        "title": "Original Video",
                        "uploader": "Alice Speaker",
                        "uploader_url": "https://example.com/@alice",
                        "channel": "Tech Channel",
                        "upload_date": "20260301",
                        "duration": 125,
                    }
                )
            )
            (summary / "vid1.md").write_text(
                "---\n"
                'title: "Sample Video Summary"\n'
                "type: video\n"
                "---\n\n"
                "# Sample Video Summary\n\n"
                "Main insight.\n\n"
                "![First slide](images/slide-01.jpg)\n"
            )

            # 1. Dry-run returns adapted metadata without touching gh.
            dry = publish_gist(summary, public=True, dry_run=True)
            self.assertTrue(dry["dry_run"])
            self.assertEqual(dry["filename"], "sample-video-summary.md")
            self.assertEqual(dry["description"], "Video Summary")
            self.assertIn("**Author**: [Alice Speaker](https://example.com/@alice) (Tech Channel)<br>", dry["preview_head"])

            # 2. Prepare bare git repo + fake gh executable on PATH.
            remote_bare = tmp / "gist-remote.git"
            subprocess.run(["git", "init", "--bare", str(remote_bare)], check=True, capture_output=True)
            tools = tmp / "tools"
            tools.mkdir()
            gh_log = tmp / "gh.jsonl"
            fake_gh = tools / "gh"
            fake_gh.write_text(
                f"#!{sys.executable}\n"
                + f"""import json, os, shutil, subprocess, sys
from pathlib import Path
args = sys.argv[1:]
with Path({str(gh_log)!r}).open('a') as f:
    f.write(json.dumps(args) + '\\n')
if args[:2] == ['auth', 'status']:
    if os.environ.get('TEST_GH_NOAUTH'):
        sys.exit(1)
    sys.exit(0)
if args[:2] == ['api', 'user']:
    print('octocat')
    sys.exit(0)
if args[:2] == ['gist', 'create']:
    # Seed bare remote from created markdown file.
    seed = Path({str(tmp / 'seed')!r})
    shutil.rmtree(seed, ignore_errors=True)
    subprocess.run(['git', 'clone', {str(remote_bare)!r}, str(seed)], check=True, capture_output=True)
    src_md = Path(args[-1])
    shutil.copy2(src_md, seed / src_md.name)
    subprocess.run(['git', '-C', str(seed), 'add', '-A'], check=True, capture_output=True)
    subprocess.run(['git', '-C', str(seed), '-c', 'user.name=t', '-c', 'user.email=t@e', 'commit', '-m', 'init'], check=True, capture_output=True)
    subprocess.run(['git', '-C', str(seed), 'push', 'origin', 'HEAD'], check=True, capture_output=True)
    print('https://gist.github.com/octocat/abcdef123456')
    sys.exit(0)
if args[:2] == ['gist', 'clone']:
    dest = Path(args[3])
    subprocess.run(['git', 'clone', {str(remote_bare)!r}, str(dest)], check=True, capture_output=True)
    subprocess.run(['git', '-C', str(dest), 'config', 'user.name', 'Test'], check=True)
    subprocess.run(['git', '-C', str(dest), 'config', 'user.email', 'test@example.com'], check=True)
    sys.exit(0)
sys.exit(2)
"""
            )
            fake_gh.chmod(0o755)
            orig_path = os.environ["PATH"]
            os.environ["PATH"] = str(tools) + os.pathsep + orig_path
            try:
                # 3. Unauthenticated gh blocks cleanly.
                os.environ["TEST_GH_NOAUTH"] = "1"
                with self.assertRaises(ValueError):
                    publish_gist(summary)
                del os.environ["TEST_GH_NOAUTH"]

                # 4. Full publish with image flattening and raw URL rewrite.
                res = publish_gist(summary, public=True)
                self.assertEqual(res["gist_id"], "abcdef123456")
                self.assertEqual(res["images"], ["slide-01.jpg"])

                verify_clone = tmp / "verify"
                subprocess.run(["git", "clone", str(remote_bare), str(verify_clone)], check=True, capture_output=True)
                self.assertTrue((verify_clone / "slide-01.jpg").is_file())
                pushed_md = (verify_clone / "sample-video-summary.md").read_text()
                self.assertIn("https://gist.githubusercontent.com/octocat/abcdef123456/raw/slide-01.jpg", pushed_md)

                # 5. Update existing gist cleanly.
                upd = publish_gist(summary, update_gist_id="abcdef123456")
                self.assertEqual(upd["gist_id"], "abcdef123456")
            finally:
                os.environ["PATH"] = orig_path


if __name__ == "__main__":
    unittest.main()
