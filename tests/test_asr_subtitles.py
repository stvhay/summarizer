"""Offline tests for subtitles, diarization, ASR fallback, speaker relabeling, and inspect."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

from helpers import make_audio, make_epub, make_minimal_pdf, make_video, run_cli

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from summarizer.asr import DiarizeSegment, align_speakers, parse_tinydiarize_cues
from summarizer.subtitles import Cue, dedupe_rolling_cues, detect_diarization, format_transcript, parse_json3, parse_podcast_json, parse_vtt


class AsrSubtitlesTest(unittest.TestCase):
    def test_parsers_dedupe_grouping_and_alignment(self) -> None:
        raw_j3 = json.dumps({
            "events": [
                {"tStartMs": 0, "dDurationMs": 1000, "segs": [{"utf8": "Hello"}]},
                {"tStartMs": 400, "dDurationMs": 1200, "segs": [{"utf8": "Hello world"}]},
                {"tStartMs": 5000, "dDurationMs": 1000, "segs": [{"utf8": "Next paragraph."}]},
            ]
        })
        cues = parse_json3(raw_j3)
        self.assertEqual([c.text for c in cues], ["Hello world", "Next paragraph."])
        txt = format_transcript(cues, group_paragraphs=True)
        self.assertIn("[00:00:00.000] Hello world", txt)
        self.assertIn("[00:00:05.000] Next paragraph.", txt)

        vtt = "WEBVTT\n\n00:00.000 --> 00:02.000\n<v Alice>Welcome everyone.</v>\n\n00:02.500 --> 00:04.000\n<v Bob>Thanks Alice.</v>\n"
        vcues = parse_vtt(vtt)
        self.assertEqual(detect_diarization(vcues), (True, ["Alice", "Bob"]))

        pjson = json.dumps({"segments": [{"startTime": 0, "endTime": 1.5, "body": "Hi", "speaker": "Host"}, {"startTime": 2, "endTime": 3, "body": "Hey", "speaker": "Guest"}]})
        self.assertEqual(detect_diarization(parse_podcast_json(pjson)), (True, ["Host", "Guest"]))

        tdrz = parse_tinydiarize_cues([Cue(0, 1000, "First"), Cue(1000, 2000, "[SPEAKER_TURN] Second")])
        self.assertEqual([c.speaker for c in tdrz], ["SPEAKER_00", "SPEAKER_01"])

        aligned = align_speakers(
            [Cue(0, 1000, "A"), Cue(1000, 1500, "uh"), Cue(1500, 3000, "B")],
            [DiarizeSegment(0, 3000, "SPEAKER_00")],
        )
        self.assertEqual([c.speaker for c in aligned], ["SPEAKER_00", "SPEAKER_00", "SPEAKER_00"])

    def test_transcribe_diarize_relabel_and_inspect(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            ws = tmp / "local"
            audio = make_audio(tmp / "ep.mp3", duration=4.0)
            whisper_fake = tmp / "whisper-cli"
            whisper_fake.write_text(
                f"#!{sys.executable}\n"
                "import sys\nfrom pathlib import Path\n"
                "args = sys.argv[1:]\n"
                "of = Path(args[args.index('-of') + 1] + '.srt')\n"
                "of.write_text('1\\n00:00:00,000 --> 00:00:01,800\\nHello from host.\\n\\n2\\n00:00:02,000 --> 00:00:03,800\\nHello from guest.\\n')\n"
            )
            whisper_fake.chmod(0o755)
            model = tmp / "fake.bin"
            model.write_bytes(b"model")
            diar_fake = tmp / "diar.py"
            diar_fake.write_text(
                f"#!{sys.executable}\n"
                "import json\n"
                "print(json.dumps([{'start_ms': 0, 'end_ms': 1900, 'speaker': 'SPEAKER_00'}, {'start_ms': 1900, 'end_ms': 4000, 'speaker': 'SPEAKER_01'}]))\n"
            )
            diar_fake.chmod(0o755)
            env = {
                "PATH": str(tmp) + ":" + __import__("os").environ["PATH"],
                "SUMMARIZER_CONFIG": str(tmp / "cfg.toml"),
                "SUMMARIZER_DIARIZE_CMD": str(diar_fake),
            }
            res = run_cli("ingest", audio, "--workspace", ws, "--slug", "fake-podcast-asr", "--kind", "podcast", "--model", model, env=env)
            self.assertTrue(res["diarized"])
            self.assertEqual(res["speakers"], ["SPEAKER_00", "SPEAKER_01"])
            item_dir = Path(res["directory"])

            lbl = run_cli("speakers", item_dir, "SPEAKER_00=Alice", "SPEAKER_01=Bob", env=env)
            self.assertEqual(lbl["speakers"], ["Alice", "Bob"])
            self.assertIn("Alice: Hello from host.", (item_dir / res["transcript"]).read_text())
            self.assertEqual(run_cli("check", item_dir, "--deep", env=env)["status"], "ok")

            # Inspect on PDF, EPUB, RSS, and video.
            pdf = make_minimal_pdf(tmp / "book.pdf", ["Chapter 1 Intro", "Body"])
            ep = make_epub(tmp / "book.epub", chapters=[("Ch 1", "Body")])
            vid = make_video(tmp / "v.mkv", duration=1.5)
            self.assertEqual(run_cli("inspect", pdf, env=env)["format"], "pdf")
            self.assertEqual(run_cli("inspect", ep, env=env)["format"], "epub")
            self.assertEqual(run_cli("inspect", vid, env=env)["kind"], "media")
