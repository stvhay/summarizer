"""Offline tests for format policy, TTL yt-dlp cache, portability, safe HTTP, visuals, and clean."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from helpers import LocalServer, make_scene_video, make_video, run_cli, run_tool

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from summarizer.config import load_config
from summarizer.core import SummarizerError, fetch_url, sniff_url
from summarizer.media import archive_conf_path, run_ytdlp


class CoreMediaTest(unittest.TestCase):
    def test_archive_conf_format_policy(self) -> None:
        conf = archive_conf_path()
        self.assertTrue(conf.is_file())
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            cases = [
                (
                    "h264-1080+audio-opus",
                    [
                        {"format_id": "av1-720", "url": "https://example.invalid/1", "ext": "mp4", "vcodec": "av01", "acodec": "none", "height": 720, "width": 1280, "fps": 30, "tbr": 3000},
                        {"format_id": "h264-1080", "url": "https://example.invalid/2", "ext": "mp4", "vcodec": "avc1", "acodec": "none", "height": 1080, "width": 1920, "fps": 30, "tbr": 6000},
                        {"format_id": "audio-opus", "url": "https://example.invalid/3", "ext": "webm", "vcodec": "none", "acodec": "opus", "abr": 128},
                    ],
                ),
                (
                    "av1+audio-opus",
                    [
                        {"format_id": "h264", "url": "https://example.invalid/1", "ext": "mp4", "vcodec": "avc1", "acodec": "none", "height": 1080, "width": 1920, "fps": 30, "tbr": 3000},
                        {"format_id": "av1", "url": "https://example.invalid/2", "ext": "mp4", "vcodec": "av01", "acodec": "none", "height": 1080, "width": 1920, "fps": 30, "tbr": 3000},
                        {"format_id": "aac", "url": "https://example.invalid/3", "ext": "m4a", "vcodec": "none", "acodec": "mp4a.40.2", "abr": 128},
                        {"format_id": "audio-opus", "url": "https://example.invalid/4", "ext": "webm", "vcodec": "none", "acodec": "opus", "abr": 128},
                    ],
                ),
            ]
            for expected, formats in cases:
                info = tmp / "info.json"
                info.write_text(json.dumps({"id": "offline", "title": "Fixture", "extractor": "generic", "webpage_url": "https://example.invalid/v", "formats": formats}))
                out = run_tool("yt-dlp", "--ignore-config", "--config-locations", conf, "--load-info-json", info, "--simulate", "--print", "format_id")
                self.assertEqual(out.decode().strip(), expected)

    def test_ytdlp_ttl_cache_and_failure_preserves_no_stamp(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            tools = tmp / "tools"
            tools.mkdir()
            cache = tmp / "cache"
            uv_log = tmp / "uv.jsonl"
            uv = tools / "uv"
            uv.write_text(
                f"#!{sys.executable}\n"
                f"import json, os, sys\n"
                f"from pathlib import Path\n"
                f"args = sys.argv[1:]\n"
                f"with Path({str(uv_log)!r}).open('a') as f:\n"
                f"    f.write(json.dumps({{'refresh': '--refresh' in args}}) + '\\n')\n"
                f"if os.environ.get('FAIL_UV'): sys.exit(19)\n"
                f"print('fake-ytdlp 1.0')\n"
            )
            uv.chmod(0o755)
            old_path = os.environ["PATH"]
            old_cache = os.environ.get("SUMMARIZER_CACHE_DIR")
            os.environ["PATH"] = str(tools) + os.pathsep + old_path
            os.environ["SUMMARIZER_CACHE_DIR"] = str(cache)
            try:
                cfg = load_config(workspace=tmp / "ws", ytdlp_ttl_hours=24, config_path=tmp / "none.toml")
                os.environ["FAIL_UV"] = "1"
                with self.assertRaises(SummarizerError):
                    run_ytdlp(cfg, ["--version"])
                self.assertFalse((cache / "yt-dlp-refresh.stamp").exists())
                os.environ.pop("FAIL_UV", None)
                self.assertIn(b"fake-ytdlp", run_ytdlp(cfg, ["--version"]))
                self.assertTrue((cache / "yt-dlp-refresh.stamp").is_file())
                self.assertIn(b"fake-ytdlp", run_ytdlp(cfg, ["--version"]))
                records = [json.loads(ln) for ln in uv_log.read_text().splitlines()]
                self.assertTrue(records[0]["refresh"])
                self.assertTrue(records[1]["refresh"])
                self.assertFalse(records[2]["refresh"])
            finally:
                os.environ["PATH"] = old_path
                os.environ.pop("FAIL_UV", None)
                if old_cache is None:
                    os.environ.pop("SUMMARIZER_CACHE_DIR", None)
                else:
                    os.environ["SUMMARIZER_CACHE_DIR"] = old_cache

    def test_safe_http_rejects_file_scheme_and_sniff_is_bounded(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            secret = tmp / "secret.txt"
            secret.write_text("top-secret")
            with self.assertRaises(SummarizerError):
                fetch_url(secret.as_uri())
            with self.assertRaises(SummarizerError):
                sniff_url(secret.as_uri())
            big = tmp / "big.bin"
            big.write_bytes(b"A" * 65536)
            with LocalServer(tmp) as srv:
                # Default-deny SSRF guard blocks loopback without explicit opt-in.
                with self.assertRaises(SummarizerError):
                    sniff_url(f"{srv.url}/big.bin", max_bytes=1024)
                os.environ["SUMMARIZER_ALLOW_PRIVATE_NET"] = "1"
                try:
                    head, _ctype = sniff_url(f"{srv.url}/big.bin", max_bytes=1024)
                    self.assertEqual(len(head), 1024)
                finally:
                    os.environ.pop("SUMMARIZER_ALLOW_PRIVATE_NET", None)

    def test_video_ingest_portability_visuals_clean_and_readonly_check(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            ws = tmp / "local"
            src_video = make_scene_video(tmp / "talk.mp4")
            srt = tmp / "talk.srt"
            srt.write_text("1\n00:00:00,000 --> 00:00:02,000\nFirst point here.\n\n2\n00:00:02,100 --> 00:00:04,000\nSecond point here.\n")
            env = {"SUMMARIZER_CONFIG": str(tmp / "no-config.toml")}

            res = run_cli("ingest", src_video, "--workspace", ws, "--slug", "clean-video-test", "--subtitles", srt, env=env)
            item_dir = Path(res["directory"])
            self.assertTrue((item_dir / "manifest.json").is_file())
            self.assertFalse(list(item_dir.glob("*.pre-subs.mkv")))

            # Visuals: overview, burst, scenes (clearing stale files), montage, optimize.
            ov = run_cli("visuals", "overview", item_dir, env=env)
            self.assertEqual(len(ov["frames"]), 12)
            bu = run_cli("visuals", "burst", item_dir, "--at", "1.0", env=env)
            self.assertEqual(len(bu["frames"]), 5)
            stale = item_dir / ".work" / "scenes" / "scene-9999.jpg"
            stale.parent.mkdir(parents=True, exist_ok=True)
            stale.write_bytes(b"stale")
            sc = run_cli("visuals", "scenes", item_dir, "--threshold", "0.2", "--min-interval", "0.5", env=env)
            self.assertFalse(stale.exists())
            self.assertGreaterEqual(len(sc["frames"]), 2)
            mon = run_cli("visuals", "montage", item_dir, "--interval", "1.5", env=env)
            self.assertEqual(len(mon["montages"]), 1)
            opt = run_cli("visuals", "optimize", sc["frames"][0]["path"], "--out", item_dir / "images", "--names", "slide-01.jpg", env=env)
            self.assertTrue(Path(opt["images"][0]).is_file())

            # Clean .work/ and verify read-only check --deep never recreates .work/.
            cln_dry = run_cli("clean", item_dir, env=env)
            self.assertFalse(cln_dry["applied"])
            self.assertIn(".work", cln_dry["disposable"])
            cln = run_cli("clean", item_dir, "--apply", env=env)
            self.assertTrue(cln["applied"])
            self.assertFalse((item_dir / ".work").exists())

            chk = run_cli("check", item_dir, "--deep", env=env)
            self.assertEqual(chk["status"], "ok")
            self.assertFalse((item_dir / ".work").exists())

            # Portability: move item directory elsewhere; check --deep still passes!
            moved = tmp / "moved-elsewhere"
            shutil.move(str(item_dir), str(moved))
            chk_moved = run_cli("check", moved, "--deep", env=env)
            self.assertEqual(chk_moved["status"], "ok")
            self.assertFalse((moved / ".work").exists())
