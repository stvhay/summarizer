"""Offline tests for multi-source dossier workflow (web HTML, PDF, markdown, video) and Obsidian publishing."""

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


def build_minimal_pdf(pages_text: list[str], dest: Path) -> None:
    """Create a valid multi-page PDF containing extractable text without external libraries."""
    objects: list[bytes] = []
    # 1: Catalog, 2: Pages, 3: Font
    objects.append(b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n")
    kid_refs = " ".join(f"{4 + i * 2} 0 R" for i in range(len(pages_text)))
    objects.append(f"2 0 obj\n<< /Type /Pages /Kids [{kid_refs}] /Count {len(pages_text)} >>\nendobj\n".encode())
    objects.append(b"3 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n")

    for i, text in enumerate(pages_text):
        page_num = 4 + i * 2
        cont_num = page_num + 1
        objects.append(
            f"{page_num} 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {cont_num} 0 R >>\nendobj\n".encode()
        )
        lines_cmd = []
        y = 720
        for line in text.splitlines():
            escaped = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            lines_cmd.append(f"BT /F1 12 Tf 72 {y} Td ({escaped}) Tj ET")
            y -= 18
        stream_data = "\n".join(lines_cmd).encode("latin-1", errors="replace")
        objects.append(
            f"{cont_num} 0 obj\n<< /Length {len(stream_data)} >>\nstream\n".encode()
            + stream_data
            + b"\nendstream\nendobj\n"
        )

    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objects:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode())
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode())
    out.extend(f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode())
    dest.write_bytes(bytes(out))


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


class DossierTest(unittest.TestCase):
    def test_heterogeneous_dossier_ingest_scaffold_and_obsidian(self) -> None:
        with tempfile.TemporaryDirectory(prefix="summarizer-dossier-") as raw_tmp:
            tmp = Path(raw_tmp).resolve()
            (tmp / "article.html").write_text(
                "<html><head><title>Independent Postmortem</title>"
                '<meta name="author" content="Research Lab"><meta name="date" content="2026-09-01"></head>'
                "<body><script>ignoreMe()</script><h1>Timeline</h1><p>Agents communicated via Artifactory.</p></body></html>"
            )
            pdf_file = tmp / "vendor-report.pdf"
            build_minimal_pdf(["Vendor Technical Report\nSection 1: Root Cause"], pdf_file)

            note_file = tmp / "field-notes.md"
            note_file.write_text("---\ntitle: \"Field Notes\"\n---\n\nObserved log anomaly.\n")

            video = tmp / "talk.mkv"
            subprocess.run(
                [
                    "ffmpeg", "-v", "error", "-nostdin",
                    "-f", "lavfi", "-i", "color=size=64x48:rate=10",
                    "-f", "lavfi", "-i", "sine=sample_rate=16000",
                    "-t", "2", "-c:v", "ffv1", "-c:a", "pcm_s16le", str(video),
                ],
                check=True,
            )
            srt = tmp / "talk.srt"
            srt.write_text("1\n00:00:00,100 --> 00:00:01,500\nSpeaker described the exploit.\n")

            class Handler(http.server.SimpleHTTPRequestHandler):
                def log_message(self, *_args):
                    pass

            server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Handler, directory=str(tmp)))
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{server.server_port}"

            ws = tmp / "local"
            vault = tmp / "vault"
            env = {**os.environ, "SUMMARIZER_CONFIG": str(tmp / "none.toml")}
            try:
                init_res = cli("dossier", "init", "--workspace", ws, "--slug", "test-agent-incident", "--title", "Agent Incident Synthesis", env=env)
                dos_dir = Path(init_res["directory"])

                w = cli("dossier", "add", dos_dir, f"{base_url}/article.html", "--label", "Independent Report", env=env)
                self.assertEqual(w["source"]["kind"], "web")
                self.assertIn("Agents communicated via Artifactory", (dos_dir / w["source"]["content_path"]).read_text())
                self.assertNotIn("ignoreMe", (dos_dir / w["source"]["content_path"]).read_text())

                p = cli("dossier", "add", dos_dir, f"{base_url}/vendor-report.pdf", "--label", "Vendor PDF", env=env)
                self.assertEqual(p["source"]["kind"], "pdf")
                self.assertIn("Vendor Technical Report", (dos_dir / p["source"]["content_path"]).read_text())

                m = cli("dossier", "add", dos_dir, note_file, env=env)
                self.assertEqual(m["source"]["kind"], "markdown")

                v = cli("dossier", "add", dos_dir, video, "--label", "Conference Talk", "--subtitles", srt, env=env)
                self.assertEqual(v["source"]["kind"], "video")
                self.assertIn("Speaker described the exploit", (dos_dir / v["source"]["content_path"]).read_text())

                st = cli("dossier", "status", dos_dir, env=env)
                self.assertEqual(st["source_count"], 4)
                self.assertTrue(all(s["content_exists"] for s in st["sources"]))

                sc = cli("dossier", "scaffold", dos_dir, env=env)
                self.assertFalse(sc["already_exists"])
                synth = Path(sc["path"])
                self.assertIn("Independent Report", synth.read_text())
                # Re-running scaffold never overwrites existing edits.
                synth.write_text(synth.read_text() + "\nVerified synthesis note.\n")
                sc2 = cli("dossier", "scaffold", dos_dir, env=env)
                self.assertTrue(sc2["already_exists"])
                self.assertIn("Verified synthesis note.", synth.read_text())

                cli("check", dos_dir, env=env)
                pub = cli("publish", "obsidian", dos_dir, "--vault", vault, env=env)
                self.assertEqual(pub["type"], "dossier")
                self.assertTrue((vault / "Dossiers/Agent Incident Synthesis.md").is_file())
                cli("check", "--vault", vault, env=env)
            finally:
                server.shutdown()
                server.server_close()
                thread.join()


if __name__ == "__main__":
    unittest.main()
