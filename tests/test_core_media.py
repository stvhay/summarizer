"""Offline tests for core media preparation, streaming packet checks, TTL yt-dlp cache, frames, and cleanup."""

import fcntl
import functools
import http.server
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from summarizer.config import load_config
from summarizer.core import same_media, sha256_file
from summarizer.media import Work, recover_workspace
from summarizer.subtitles import parse_json3, parse_srt


def run_tool(*args: object) -> bytes:
    return subprocess.run([str(a) for a in args], check=True, capture_output=True).stdout


def tree_snapshot(path: Path) -> dict[str, tuple[str, int]]:
    return {
        str(p.relative_to(path)): (sha256_file(p), p.stat().st_mtime_ns)
        for p in path.rglob("*")
        if p.is_file()
    }


def cli(*args: object, ok: bool = True, env: dict[str, str] | None = None) -> dict:
    merged_env = {**os.environ, "PYTHONPATH": str(SRC)}
    if env:
        merged_env.update(env)
    proc = subprocess.run(
        [sys.executable, "-m", "summarizer.cli", *map(str, args)],
        capture_output=True,
        text=True,
        env=merged_env,
    )
    assert (proc.returncode == 0) == ok, (args, proc.returncode, proc.stdout, proc.stderr)
    payload = json.loads(proc.stdout)
    assert payload["status"] == ("ok" if ok else "blocked"), payload
    return payload


class CoreMediaTest(unittest.TestCase):
    def test_end_to_end_core_media_and_safety_invariants(self) -> None:
        with tempfile.TemporaryDirectory(prefix="summarizer-core-") as raw_tmp:
            tmp = Path(raw_tmp).resolve()
            tools = tmp / "tools"
            tools.mkdir()
            cache_dir = tmp / "cache"
            uv_log = tmp / "uv.jsonl"
            uv = tools / "uv"
            uv.write_text(
                f"#!{sys.executable}\n"
                + f"""import json, os, sys
from pathlib import Path
args = sys.argv[1:]
has_refresh = '--refresh' in args
idx = args.index('--from')
assert args[:3] == ['--no-config', 'tool', 'run']
assert '--isolated' in args
assert args[idx + 1] == 'yt-dlp[default] @ https://github.com/yt-dlp/yt-dlp-nightly-builds/releases/latest/download/yt-dlp.tar.gz'
assert args[idx + 2:idx + 6] == ['python', '-I', '-m', 'yt_dlp']
assert args[idx + 6:idx + 8] == ['--js-runtimes', 'node']
with Path({str(uv_log)!r}).open('a') as log:
    log.write(json.dumps({{'refresh': has_refresh, 'args': args[idx + 6:]}}) + '\\n')
if os.environ.get('TEST_UV_FAIL'):
    sys.exit(19)
if os.environ.get('TEST_DOWNLOAD_FAIL') and '--config-locations' in args:
    template = args[args.index('-o') + 1]
    Path(template.replace('%(ext)s', 'mp4.part')).write_bytes(b'partial transfer')
    sys.exit(19)
os.execv({shutil.which('yt-dlp')!r}, ['yt-dlp', *args[idx + 6:]])
"""
            )
            uv.chmod(0o755)
            base_env = {
                **os.environ,
                "PATH": str(tools) + os.pathsep + os.environ["PATH"],
                "SUMMARIZER_CACHE_DIR": str(cache_dir),
                "SUMMARIZER_CONFIG": str(tmp / "missing-config.toml"),
                "SUMMARIZER_YTDLP_TTL_HOURS": "24",
            }

            # 1. TTL cache check on scripts/yt-dlp.sh: refreshes once, caches within TTL, never falls back on failure.
            wrapper = ROOT / "scripts/yt-dlp.sh"
            fail_res = subprocess.run(
                ["bash", str(wrapper), "--version"],
                capture_output=True,
                env={**base_env, "TEST_UV_FAIL": "1"},
            )
            self.assertEqual(fail_res.returncode, 19)
            self.assertFalse((cache_dir / "yt-dlp-refresh.stamp").exists())

            ok1 = subprocess.run(["bash", str(wrapper), "--version"], capture_output=True, env=base_env)
            self.assertEqual(ok1.returncode, 0, ok1.stderr)
            self.assertTrue((cache_dir / "yt-dlp-refresh.stamp").is_file())

            ok2 = subprocess.run(["bash", str(wrapper), "--version"], capture_output=True, env=base_env)
            self.assertEqual(ok2.returncode, 0, ok2.stderr)
            records = [json.loads(line) for line in uv_log.read_text().splitlines()]
            self.assertFalse(records[0]["refresh"] is False)  # fail run had --refresh
            self.assertTrue(records[1]["refresh"])  # first success had --refresh
            self.assertFalse(records[2]["refresh"])  # cached call omitted --refresh

            # 2. Local video prep (no permanent .pre-subs.mkv by default).
            workspace = tmp / "local"
            source = tmp / "original recording.mkv"
            run_tool(
                "ffmpeg", "-v", "error", "-nostdin",
                "-f", "lavfi", "-i", "color=size=64x48:rate=10",
                "-f", "lavfi", "-i", "sine=sample_rate=16000",
                "-t", "3", "-c:v", "ffv1", "-c:a", "pcm_s16le", source,
            )
            orig_hash = sha256_file(source)
            subs = tmp / "lecture.srt"
            subs.write_text(
                "1\n00:00:00,200 --> 00:00:01,000\n  First line\nSecond line\n\n"
                "2\n00:00:01,200 --> 00:00:02,800\nLast line\n",
                encoding="utf-8",
            )
            args = (
                "prepare", source, "--workspace", workspace, "--id", "fixture",
                "--slug", "four-word-test-recording", "--subtitles", subs,
            )
            res = cli(*args, env=base_env)
            summary = workspace / "summaries/four-word-test-recording"
            archive = summary / "fixture.mkv"
            self.assertEqual(res["archive"], str(archive))
            self.assertEqual(sha256_file(source), orig_hash)
            self.assertFalse((summary / "fixture.pre-subs.mkv").exists(), "default mode should not keep 2x .mkv")
            self.assertEqual((summary / "lecture.srt").read_bytes(), subs.read_bytes())
            transcript_text = (summary / "fixture.transcript.txt").read_text()
            self.assertIn("First line Second line Last line", transcript_text)
            metadata = json.loads((summary / "fixture.meta.json").read_text())
            self.assertEqual(metadata["original_filename"], source.name)
            self.assertEqual(metadata["duration"], 3.0)
            self.assertIsNone(metadata["speaker"])
            run_tool("bash", ROOT / "scripts/verify-archive.sh", archive)

            before = tree_snapshot(workspace)
            cli("verify", summary, "--deep", env=base_env)
            self.assertEqual(tree_snapshot(workspace), before)
            cli(*args, env=base_env)
            self.assertEqual(tree_snapshot(workspace), before)

            # 3. Clean dry-run and apply removes scratch copies without touching summary/archive.
            (summary / "summary.md").write_text("# Four Word Test\n\nVerified summary.\n")
            dry_clean = cli("clean", summary, env=base_env)
            self.assertFalse(dry_clean["applied"])
            self.assertTrue(len(dry_clean["disposable"]) >= 1)
            self.assertTrue((workspace / "transcripts/fixture.meta.json").is_file())
            applied = cli("clean", summary, "--apply", env=base_env)
            self.assertTrue(applied["applied"])
            self.assertFalse((workspace / "transcripts/fixture.meta.json").exists())
            self.assertTrue(archive.is_file() and (summary / "summary.md").is_file())
            cli("check", summary, "--deep", env=base_env)

            # 4. --keep-pre-subs + explicit recover verification.
            keep_subs_dir = workspace / "summaries/keep-pre-subs-recording"
            cli(
                "prepare", source, "--workspace", workspace, "--id", "keeppre",
                "--slug", "keep-pre-subs-recording", "--subtitles", subs, "--keep-pre-subs",
                "--no-group-transcript", env=base_env,
            )
            self.assertTrue((keep_subs_dir / "keeppre.pre-subs.mkv").is_file())

            manifest_p = keep_subs_dir / ".summarizer.json"
            completed = json.loads(manifest_p.read_text())
            incomplete = {
                **completed,
                "ready": False,
                "files": {k: v for k, v in completed["files"].items() if k.endswith(".meta.json")},
            }
            for k in ("selection", "subtitle", "subtitle_index", "copies"):
                incomplete.pop(k, None)
            manifest_p.write_text(json.dumps(incomplete))
            recovery_args = (
                "recover", keep_subs_dir,
                "--source", str(source),
                "--archive-sha256", sha256_file(keep_subs_dir / "keeppre.mkv"),
                "--subtitles", workspace / "transcripts/keeppre.prep/lecture.srt",
            )
            snap_before = tree_snapshot(workspace)
            cli(*recovery_args, "--archive-sha256", "0" * 64, ok=False, env=base_env)
            self.assertEqual(tree_snapshot(workspace), snap_before)
            cli(*recovery_args, env=base_env)
            cli("verify", keep_subs_dir, env=base_env)

            # 5. Streaming packet_hash catches altered media packets.
            changed = tmp / "changed.mkv"
            run_tool("ffmpeg", "-v", "error", "-nostdin", "-i", source, "-vf", "negate", "-c:v", "ffv1", "-c:a", "copy", changed)
            with self.assertRaisesRegex(ValueError, "packet"):
                same_media(source, changed, deep=True)

            # 6. Rolling-caption JSON3 deduplication.
            rolling_json3 = json.dumps({
                "events": [
                    {"tStartMs": 100, "dDurationMs": 900, "segs": [{"utf8": "Hello"}]},
                    {"tStartMs": 500, "dDurationMs": 900, "segs": [{"utf8": "Hello world"}]},
                    {"tStartMs": 2000, "dDurationMs": 1000, "segs": [{"utf8": "Hello world\nNext line"}]},
                ]
            })
            cues = parse_json3(rolling_json3)
            self.assertEqual([c.text for c in cues], ["Hello world", "Next line"])

            # 7. Frames: overview, bursts, scenes, montage, optimize.
            cli("capture", summary, "--at", "0.5", "1.5", env=base_env)
            self.assertEqual(len(list((workspace / "transcripts/fixture.prep").glob("candidate-*.jpg"))), 10)
            cli("capture", summary, env=base_env)
            self.assertEqual(len(list((workspace / "transcripts/fixture.prep").glob("overview-*.jpg"))), 12)
            scenes = cli("frames", "scenes", summary, env=base_env)
            self.assertGreaterEqual(len(scenes["frames"]), 1)
            montages = cli("frames", "montage", summary, "--interval", "1.0", env=base_env)
            self.assertGreaterEqual(len(montages["montages"]), 1)
            self.assertTrue(Path(montages["montages"][0]).is_file())
            opt = cli("frames", "optimize", scenes["frames"][0]["path"], "--out", summary / "images", "--names", "slide-01.jpg", env=base_env)
            self.assertTrue((summary / "images/slide-01.jpg").is_file())
            self.assertEqual(len(opt["images"]), 1)

            # 8. Loopback HTTP online prep + failed download resume + VTT subtitle selection.
            online_mp4 = tmp / "online.mp4"
            run_tool("ffmpeg", "-v", "error", "-nostdin", "-i", source, "-c:v", "mpeg4", "-c:a", "aac", online_mp4)
            vtt = tmp / "source.vtt"
            vtt.write_text("WEBVTT\n\n00:00.200 --> 00:01.000\nVTT line\n")
            (tmp / "lecture.html").write_text(
                '<title>Subtitle lecture</title><video controls src="/online.mp4"><track src="/source.vtt" kind="subtitles" srclang="en"></video>'
            )

            class QuietHandler(http.server.SimpleHTTPRequestHandler):
                def log_message(self, *_args):
                    pass

            server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(QuietHandler, directory=str(tmp)))
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                url = f"http://127.0.0.1:{server.server_port}/online.mp4"
                retry_ws = tmp / "retry"
                retry_args = ("prepare", url, "--workspace", retry_ws, "--slug", "test-retry-video-recording", "--subtitles", vtt)
                cli(*retry_args, ok=False, env={**base_env, "TEST_DOWNLOAD_FAIL": "1"})
                retry_manifest = retry_ws / "summaries/test-retry-video-recording/.summarizer.json"
                self.assertEqual(len(json.loads(retry_manifest.read_text())["pending_downloads"]), 1)
                retry_ok = cli(*retry_args, env=base_env)
                cli("verify", retry_ok["directory"], env=base_env)
                self.assertFalse(json.loads(retry_manifest.read_text())["pending_downloads"])

                dl_res = cli(
                    "prepare", f"http://127.0.0.1:{server.server_port}/lecture.html",
                    "--workspace", workspace, "--slug", "test-downloaded-subtitle-recording",
                    "--model", tmp / "missing.bin", env=base_env,
                )
                self.assertIn("VTT line", Path(dl_res["transcript"]).read_text())
            finally:
                server.shutdown()
                server.server_close()
                thread.join()

            # 9. Fake whisper-cli ASR contract + missing model block/resume.
            whisper = tools / "whisper-cli"
            whisper.write_text(
                f"#!{sys.executable}\n"
                + "import pathlib, sys\n"
                + "args = sys.argv[1:]\n"
                + "assert args[args.index('-l') + 1] == 'en'\n"
                + "assert args[args.index('-t') + 1] == '8'\n"
                + "assert '-osrt' in args\n"
                + "pathlib.Path(args[args.index('-of') + 1] + '.srt').write_text('1\\n00:00:00,200 --> 00:00:01,000\\nASR fixture\\n')\n"
            )
            whisper.chmod(0o755)
            model = tmp / "model.bin"
            model.write_bytes(b"fixture")
            asr_res = cli(
                "prepare", source, "--workspace", workspace, "--id", "asr",
                "--slug", "test-asr-video-recording", "--model", model, env=base_env,
            )
            self.assertTrue((Path(asr_res["directory"]) / "asr.asr.srt").is_file())

            # 10. Symlink, lock, and bad ID safety refusals.
            with (workspace / "transcripts/asr.prep/lock").open("rb") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                cli("capture", asr_res["directory"], ok=False, env=base_env)
            linked = tmp / "linked"
            linked.symlink_to(workspace, target_is_directory=True)
            cli("prepare", source, "--workspace", linked, "--id", "sym", "--slug", "test-symlink-video-recording", "--subtitles", vtt, ok=False, env=base_env)
            cli("prepare", source, "--workspace", workspace, "--id", "../escape", "--slug", "new-four-word-summary", ok=False, env=base_env)


if __name__ == "__main__":
    unittest.main()
