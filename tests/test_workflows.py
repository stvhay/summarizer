"""Offline end-to-end tests for podcasts, conference sessions, and multi-source dossiers."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from helpers import LocalServer, make_audio, make_minimal_pdf, make_scene_video, make_video, run_cli


class WorkflowsTest(unittest.TestCase):
    def test_podcast_rss_chapters_and_diarized_transcript(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            ws = tmp / "local"
            site = tmp / "feed"
            site.mkdir()
            make_audio(site / "ep1.mp3", duration=4.0)
            (site / "chapters.json").write_text(json.dumps({"version": "1.2.0", "chapters": [{"startTime": 0, "title": "Intro"}, {"startTime": 2, "title": "Main"}]}))
            (site / "ep1.json").write_text(json.dumps({
                "segments": [
                    {"startTime": 0.0, "endTime": 1.5, "speaker": "Host", "body": "Welcome."},
                    {"startTime": 1.8, "endTime": 3.5, "speaker": "Guest", "body": "Glad to be here."},
                ]
            }))
            with LocalServer(site) as srv:
                (site / "rss.xml").write_text(
                    '<?xml version="1.0"?><rss version="2.0" xmlns:podcast="https://podcastindex.org/namespace/1.0">'
                    "<channel><title>Test Pod</title><item><title>Ep 1</title><guid>ep-1</guid>"
                    f'<enclosure url="{srv.url}/ep1.mp3" type="audio/mpeg"/>'
                    f'<podcast:transcript url="{srv.url}/ep1.json" type="application/json"/>'
                    f'<podcast:chapters url="{srv.url}/chapters.json" type="application/json+chapters"/>'
                    "</item></channel></rss>"
                )
                env = {"SUMMARIZER_CONFIG": str(tmp / "cfg.toml"), "SUMMARIZER_ALLOW_PRIVATE_NET": "1"}
                ins = run_cli("inspect", f"{srv.url}/rss.xml", env=env)
                self.assertEqual(ins["total_episodes"], 1)
                self.assertTrue(ins["episodes"][0]["has_transcript"])
                res = run_cli("ingest", f"{srv.url}/rss.xml", "--workspace", ws, "--slug", "test-pod-ep-one", env=env)
                self.assertTrue(res["diarized"])
                self.assertEqual(res["speakers"], ["Host", "Guest"])
                item_dir = Path(res["directory"])
                self.assertTrue(item_dir.joinpath(res["archive"]).name.endswith(".mka"))
                self.assertEqual(run_cli("check", item_dir, "--deep", env=env)["status"], "ok")

    def test_conference_session_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            ws = tmp / "local"
            vault = tmp / "vault"
            env = {"SUMMARIZER_CONFIG": str(tmp / "cfg.toml")}
            session_vid = make_scene_video(tmp / "session.mp4")
            srt = tmp / "session.srt"
            srt.write_text(
                "1\n00:00:00,000 --> 00:00:01,500\nOpening talk content.\n\n"
                "2\n00:00:02,000 --> 00:00:04,000\nSecond talk content.\n"
            )
            init = run_cli("ingest", session_vid, "--workspace", ws, "--kind", "conference", "--slug", "conf-2026", "--event", "TestConf", "--subtitles", srt, "--montage-interval", "1.5", env=env)
            cdir = Path(init["directory"])
            self.assertGreaterEqual(len(init["montages"]), 1)

            sched = tmp / "schedule.json"
            sched.write_text(json.dumps([
                {"start": "0", "end": "1.8", "title": "Opening Talk", "speaker": "Alice"},
                {"start": "1.8", "end": "4.4", "title": "Closing Talk", "speaker": "Bob"},
            ]))
            st = run_cli("talks", "set", cdir, "--schedule", sched, env=env)
            self.assertEqual(len(st["talks"]), 2)
            tr = run_cli("talks", "transcribe", cdir, "--talk", "1", "2", env=env)
            self.assertEqual(len(tr["transcribed"]), 2)
            sc = run_cli("visuals", "scenes", cdir, "--talk", "1", "--threshold", "0.2", env=env)
            self.assertGreaterEqual(len(sc["frames"]), 1)
            self.assertIn(".work/talks/", sc["frames"][0]["path"])
            idx = run_cli("talks", "index", cdir, env=env)
            self.assertTrue(Path(idx["index"]).is_file())
            run_cli("clean", cdir, "--apply", env=env)
            self.assertFalse((cdir / ".work").exists())

            # Write dummy talk notes and publish to Obsidian.
            for talk in st["talks"]:
                note = cdir / talk["summary_file"]
                note.write_text(f"---\ntitle: \"{talk['title']}\"\ntype: conference-talk\nspeaker: \"{talk['speaker']}\"\n---\n\n# {talk['title']}\n\nBody.\n")
            pub = run_cli("publish", "obsidian", cdir, "--vault", vault, env=env)
            self.assertEqual(len(pub["notes"]), 3)
            self.assertEqual(run_cli("check", "--vault", vault, env=env)["status"], "ok")

    def test_dossier_all_source_kinds_and_scaffold(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            ws = tmp / "local"
            vault = tmp / "vault"
            env = {"SUMMARIZER_CONFIG": str(tmp / "cfg.toml"), "SUMMARIZER_ALLOW_PRIVATE_NET": "1"}
            site = tmp / "web"
            site.mkdir()
            (site / "report.html").write_text("<html><head><title>Web Report</title></head><body><p>Report body text.</p></body></html>")
            pdf = make_minimal_pdf(tmp / "paper.pdf", ["PDF evidence paragraph"])
            md = tmp / "notes.md"
            md.write_text("---\ntitle: Field Notes\n---\n\n# Field Notes\n\nObserved behavior.\n")
            vid = make_video(tmp / "clip.mkv", duration=2.0)
            srt = tmp / "clip.srt"
            srt.write_text("1\n00:00:00,000 --> 00:00:01,500\nVideo testimony.\n")
            aud = make_audio(tmp / "pod.mp3", duration=2.0)
            psrt = tmp / "pod.srt"
            psrt.write_text("1\n00:00:00,000 --> 00:00:01,500\nAlice: Audio comment.\n")

            dos = run_cli("ingest", "--workspace", ws, "--kind", "dossier", "--slug", "incident-dossier", "--title", "Incident Dossier", env=env)
            ddir = Path(dos["directory"])
            with LocalServer(site) as srv:
                run_cli("add", ddir, f"{srv.url}/report.html", "--label", "Independent Report", env=env)
            run_cli("add", ddir, pdf, "--label", "Technical PDF", env=env)
            run_cli("add", ddir, md, "--label", "Field Notes", env=env)
            run_cli("add", ddir, vid, "--subtitles", srt, "--label", "Video Clip", env=env)
            run_cli("add", ddir, aud, "--subtitles", psrt, "--label", "Podcast Clip", env=env)

            scf = run_cli("scaffold", ddir, env=env)
            self.assertTrue(Path(scf["path"]).is_file())
            self.assertEqual(run_cli("check", ddir, env=env)["status"], "ok")
            run_cli("clean", ddir, "--apply", env=env)
            self.assertFalse((ddir / ".work").exists())
            pub = run_cli("publish", "obsidian", ddir, "--vault", vault, env=env)
            self.assertEqual(pub["type"], "dossier")
            self.assertEqual(run_cli("check", "--vault", vault, env=env)["status"], "ok")
