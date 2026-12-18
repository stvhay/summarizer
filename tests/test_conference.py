"""Offline tests for multi-talk conference sessions: montage, MKV chapters, talk slicing, and Obsidian MOC."""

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


class ConferenceSessionTest(unittest.TestCase):
    def test_conference_workflow_chapters_slicing_and_obsidian_moc(self) -> None:
        with tempfile.TemporaryDirectory(prefix="summarizer-conf-") as raw_tmp:
            tmp = Path(raw_tmp).resolve()
            # Build 10-second synthetic session video: 0-5s blue, 5-10s red.
            session_src = tmp / "session.mkv"
            run_tool(
                "ffmpeg", "-v", "error", "-nostdin",
                "-f", "lavfi", "-i", "color=c=blue:size=160x120:rate=5:d=5",
                "-f", "lavfi", "-i", "color=c=red:size=160x120:rate=5:d=5",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000:d=10",
                "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]",
                "-map", "[v]", "-map", "2:a",
                "-c:v", "ffv1", "-c:a", "pcm_s16le", session_src,
            )

            tools = tmp / "tools"
            tools.mkdir()
            wav_durations: list[float] = []
            whisper_log = tmp / "whisper-dur.json"
            whisper = tools / "whisper-cli"
            whisper.write_text(
                f"#!{sys.executable}\n"
                + f"""import json, pathlib, subprocess, sys
from pathlib import Path
args = sys.argv[1:]
wav = args[args.index('-f') + 1]
info = json.loads(subprocess.check_output(['ffprobe', '-v', 'error', '-show_format', '-of', 'json', wav]))
durs = json.loads(Path({str(whisper_log)!r}).read_text()) if Path({str(whisper_log)!r}).exists() else []
durs.append(float(info['format']['duration']))
Path({str(whisper_log)!r}).write_text(json.dumps(durs))
Path(args[args.index('-of') + 1] + '.srt').write_text('1\\n00:00:00,200 --> 00:00:02,000\\nTalk transcript snippet.\\n')
"""
            )
            whisper.chmod(0o755)
            model = tmp / "model.bin"
            model.write_bytes(b"fixture")
            ws = tmp / "local"
            vault = tmp / "vault"
            env = {
                **os.environ,
                "PATH": str(tools) + os.pathsep + os.environ["PATH"],
                "SUMMARIZER_CONFIG": str(tmp / "none.toml"),
                "SUMMARIZER_WHISPER_MODEL": str(model),
            }

            init_res = cli(
                "conference", "init", session_src,
                "--workspace", ws, "--slug", "conf-2026-test-session",
                "--title", "Test Conference Session", "--event", "Conf 2026", "--date", "2026-06-01",
                "--montage-interval", "2.0", env=env,
            )
            conf_dir = Path(init_res["directory"])
            self.assertTrue((conf_dir / init_res["montages"][0]).is_file())

            schedule = tmp / "schedule.json"
            schedule.write_text(
                json.dumps([
                    {"start": "00:00:00", "end": "00:00:05", "title": "Opening Blue Talk", "speaker": "Alice"},
                    {"start": "00:00:05", "end": "00:00:10", "title": "Closing Red Talk", "speaker": "Bob"},
                ])
            )
            talks_res = cli("conference", "set-talks", conf_dir, "--schedule", schedule, env=env)
            self.assertEqual(len(talks_res["talks"]), 2)

            # Verify MKV chapters were written cleanly into shared archive.
            ch_info = json.loads(run_tool("ffprobe", "-v", "error", "-show_chapters", "-of", "json", conf_dir / init_res["archive"]))
            self.assertEqual(len(ch_info["chapters"]), 2)
            self.assertIn("Opening Blue Talk", ch_info["chapters"][0]["tags"]["title"])

            # Transcribe ONLY Talk 2 and check sliced WAV duration is ~5s, not 10s!
            tr_res = cli("conference", "transcribe", conf_dir, "--talk", "2", "--diarize", "off", env=env)
            self.assertEqual(len(tr_res["transcribed"]), 1)
            durs = json.loads(whisper_log.read_text())
            self.assertEqual(len(durs), 1)
            self.assertLess(durs[0], 5.5)
            self.assertGreater(durs[0], 4.5)
            self.assertIn("Talk transcript snippet.", Path(tr_res["transcribed"][0]["transcript"]).read_text())

            # Extract frames strictly for Talk 2 and optimize one into images/.
            fr_res = cli("conference", "frames", conf_dir, "--talk", "2", "--mode", "scenes", env=env)
            self.assertGreaterEqual(len(fr_res["frames"]), 1)
            self.assertGreaterEqual(fr_res["frames"][0]["timestamp"], 5.0)
            t2_folder = conf_dir / talks_res["talks"][1]["folder"]
            cli("frames", "optimize", fr_res["frames"][0]["path"], "--out", t2_folder / "images", "--names", "01-title.jpg", env=env)

            # Write both talk notes, build index MOC, and publish to Obsidian.
            for talk in talks_res["talks"]:
                note_path = conf_dir / talk["summary_file"]
                img_ref = "\n![Slide](images/01-title.jpg)\n" if talk["number"] == 2 else ""
                note_path.write_text(
                    f"---\ntitle: \"{talk['title']}\"\nspeaker: \"{talk['speaker']}\"\ndate: 2026-06-01\n---\n\n"
                    f"# {talk['title']}\n{img_ref}\nSummary body.\n"
                )
            idx_res = cli("conference", "index", conf_dir, env=env)
            self.assertTrue(Path(idx_res["index"]).is_file())

            pub = cli("publish", "obsidian", conf_dir, "--vault", vault, env=env)
            self.assertEqual(pub["type"], "conference")
            self.assertTrue((vault / "Conferences/conf-2026-test-session/Test Conference Session.md").is_file())
            self.assertTrue((vault / "Conferences/conf-2026-test-session/Closing Red Talk.md").is_file())
            cli("check", "--vault", vault, env=env)


if __name__ == "__main__":
    unittest.main()
