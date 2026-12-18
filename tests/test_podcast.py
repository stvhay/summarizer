"""Offline tests for podcast RSS ingestion, audio-only archives, diarization detection, and speaker labeling."""

import functools
import http.server
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from summarizer.asr import DiarizeSegment, align_speakers
from summarizer.subtitles import Cue, detect_diarization


def run_tool(*args: object) -> bytes:
    return subprocess.run([str(a) for a in args], check=True, capture_output=True).stdout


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


class PodcastDiarizationTest(unittest.TestCase):
    def test_align_speakers_and_diarization_detection(self) -> None:
        cues = [
            Cue(0, 2000, "Welcome back."),
            Cue(2200, 4000, "Thanks for having me."),
            Cue(4100, 4600, "Right."),
            Cue(4700, 7000, "Let's dig in."),
        ]
        self.assertFalse(detect_diarization(cues)[0])
        segs = [
            DiarizeSegment(0, 2100, "SPEAKER_00"),
            DiarizeSegment(2150, 7500, "SPEAKER_01"),
        ]
        aligned = align_speakers(cues, segs)
        self.assertEqual([c.speaker for c in aligned], ["SPEAKER_00", "SPEAKER_01", "SPEAKER_01", "SPEAKER_01"])
        ok, spks = detect_diarization(aligned)
        self.assertTrue(ok)
        self.assertEqual(spks, ["SPEAKER_00", "SPEAKER_01"])

    def test_rss_diarized_and_undiarized_flow(self) -> None:
        with tempfile.TemporaryDirectory(prefix="summarizer-pod-") as raw_tmp:
            tmp = Path(raw_tmp).resolve()
            audio = tmp / "ep.m4a"
            run_tool(
                "ffmpeg", "-v", "error", "-nostdin",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000",
                "-t", "5", "-c:a", "aac", audio,
            )

            # Transcript 1: already diarized Podcasting 2.0 JSON.
            (tmp / "ep1.json").write_text(
                json.dumps({
                    "segments": [
                        {"startTime": 0.2, "endTime": 2.0, "speaker": "Alice Host", "body": "Welcome to the show."},
                        {"startTime": 2.2, "endTime": 4.5, "speaker": "Bob Guest", "body": "Glad to be here."},
                    ]
                })
            )
            (tmp / "ep1.chapters.json").write_text(
                json.dumps({
                    "version": "1.2.0",
                    "chapters": [
                        {"startTime": 0, "title": "Intro"},
                        {"startTime": 2.2, "title": "Guest Discussion"},
                    ],
                })
            )

            # Transcript 2: plain undiarized VTT.
            (tmp / "ep2.vtt").write_text(
                "WEBVTT\n\n"
                "00:00.200 --> 00:02.000\nFirst speaker turn.\n\n"
                "00:02.200 --> 00:04.500\nSecond speaker reply.\n"
            )

            # Fake diarizer executable called only when transcript is not already diarized.
            tools = tmp / "tools"
            tools.mkdir()
            diar_log = tmp / "diarize.log"
            fake_diar = tools / "fake-diarize"
            fake_diar.write_text(
                f"#!{sys.executable}\n"
                + f"import json, sys\nfrom pathlib import Path\n"
                + f"Path({str(diar_log)!r}).write_text('called\\n')\n"
                + "print(json.dumps([{'start_ms': 0, 'end_ms': 2100, 'speaker': 'SPEAKER_00'}, {'start_ms': 2100, 'end_ms': 4900, 'speaker': 'SPEAKER_01'}]))\n"
            )
            fake_diar.chmod(0o755)

            class Handler(http.server.SimpleHTTPRequestHandler):
                def log_message(self, *_args):
                    pass

            server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Handler, directory=str(tmp)))
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{server.server_port}"

            (tmp / "feed.xml").write_text(
                f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:podcast="https://podcastindex.org/namespace/1.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">
  <channel>
    <title>Test Science Pod</title>
    <link>{base_url}</link>
    <itunes:author>Host Team</itunes:author>
    <item>
      <title>Episode One Already Diarized</title>
      <guid>ep-one-diarized</guid>
      <pubDate>Mon, 02 Mar 2026 10:00:00 GMT</pubDate>
      <enclosure url="{base_url}/ep.m4a" type="audio/mp4" length="1000" />
      <podcast:transcript url="{base_url}/ep1.json" type="application/json" />
      <podcast:chapters url="{base_url}/ep1.chapters.json" type="application/json+chapters" />
    </item>
    <item>
      <title>Episode Two Needs Diarization</title>
      <guid>ep-two-raw</guid>
      <pubDate>Sun, 01 Mar 2026 10:00:00 GMT</pubDate>
      <enclosure url="{base_url}/ep.m4a" type="audio/mp4" length="1000" />
      <podcast:transcript url="{base_url}/ep2.vtt" type="text/vtt" />
    </item>
  </channel>
</rss>"""
            )

            env = {
                **os.environ,
                "SUMMARIZER_CONFIG": str(tmp / "none.toml"),
                "SUMMARIZER_DIARIZE_CMD": str(fake_diar),
            }
            ws = tmp / "local"
            vault = tmp / "vault"
            try:
                listed = cli("podcast", "list", f"{base_url}/feed.xml", env=env)
                self.assertEqual(listed["total_episodes"], 2)
                self.assertTrue(listed["episodes"][0]["has_chapters"])

                # Episode 0 is already diarized: diarizer must NOT run.
                ep1 = cli("podcast", "prepare", f"{base_url}/feed.xml", "--workspace", ws, "--slug", "episode-one-already-diarized", "--episode", "0", env=env)
                self.assertTrue(ep1["diarized"])
                self.assertEqual(ep1["diarizer"], "source")
                self.assertEqual(ep1["speakers"], ["Alice Host", "Bob Guest"])
                self.assertFalse(diar_log.exists(), "diarizer ran even though transcript was already diarized")
                self.assertTrue(Path(ep1["archive"]).suffix == ".mka")
                cli("check", ep1["directory"], env=env)

                # Verify chapters were embedded in MKA.
                ch_info = json.loads(run_tool("ffprobe", "-v", "error", "-show_chapters", "-of", "json", ep1["archive"]))
                self.assertEqual([c["tags"]["title"] for c in ch_info["chapters"]], ["Intro", "Guest Discussion"])

                # Episode 1 is undiarized VTT: diarizer MUST run, then podcast label maps names.
                ep2 = cli("podcast", "prepare", f"{base_url}/feed.xml", "--workspace", ws, "--slug", "episode-two-needs-diarization", "--episode", "Two", env=env)
                self.assertTrue(diar_log.is_file())
                self.assertTrue(ep2["diarized"])
                self.assertEqual(ep2["diarizer"], "sherpa-onnx")
                self.assertEqual(ep2["speakers"], ["SPEAKER_00", "SPEAKER_01"])
                self.assertIn("SPEAKER_00: First speaker turn.", Path(ep2["transcript"]).read_text())

                labeled = cli("podcast", "label", ep2["directory"], "SPEAKER_00=Dr. Kim", "SPEAKER_01=Prof. Lee", env=env)
                self.assertEqual(labeled["speakers"], ["Dr. Kim", "Prof. Lee"])
                self.assertIn("Dr. Kim: First speaker turn.", Path(ep2["transcript"]).read_text())
                cli("check", ep2["directory"], env=env)

                # Write summary note and publish to Obsidian Podcasts/.
                ep2_dir = Path(ep2["directory"])
                (ep2_dir / "ep-two-raw.md").write_text(
                    "---\ntitle: \"Episode Two Summary\"\ntype: podcast\nshow: \"Test Science Pod\"\n"
                    "hosts:\n  - Dr. Kim\nguests:\n  - Prof. Lee\ndate: 2026-03-01\ndiarized: true\n---\n\n"
                    "# Episode Two Summary\n\n## Bottom line\n\n- Key discussion.\n"
                )
                pub = cli("publish", "obsidian", ep2_dir, "--vault", vault, env=env)
                self.assertEqual(pub["type"], "podcast")
                self.assertTrue((vault / "Podcasts/Episode Two Summary.md").is_file())
                cli("check", "--vault", vault, env=env)
            finally:
                server.shutdown()
                server.server_close()
                thread.join()


if __name__ == "__main__":
    unittest.main()
