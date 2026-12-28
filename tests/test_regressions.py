"""Regression tests covering all Round-1 Correctness, Security, and Architecture review findings."""

from __future__ import annotations

import http.server
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import zipfile

from helpers import LocalServer, make_audio, make_image, make_minimal_pdf, make_video, run_cli, run_tool

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from summarizer.config import load_config, set_config_value
from summarizer.core import SummarizerError, fetch_url, sanitize_public_url
from summarizer.docs import extract_epub_chapter, extract_recipe_html, pdf_detect_toc
from summarizer.frontmatter import dump_frontmatter, parse_markdown
from summarizer.gist import adapt_for_gist
from summarizer.manifest import Item, clean_item
from summarizer.media import embed_chapters, ffprobe_info, packet_hash
from summarizer.subtitles import Cue, dedupe_rolling_cues, parse_podcast_json
from summarizer.asr import DiarizeSegment, align_speakers


class RegressionsTest(unittest.TestCase):
    def test_editable_scaffold_and_locked_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            ws = tmp / "local"
            env = {"SUMMARIZER_CONFIG": str(tmp / "cfg.toml")}
            dos = run_cli("ingest", "--workspace", ws, "--kind", "dossier", "--slug", "edit-scaffold", "--title", "Edit Test", env=env)
            ddir = Path(dos["directory"])
            scf = run_cli("scaffold", ddir, env=env)
            synth = Path(scf["path"])
            # Editing synthesis.md must NOT break check or clean!
            synth.write_text(synth.read_text() + "\n## Added Editorial Section\n\nVerified notes.\n")
            self.assertEqual(run_cli("check", ddir, env=env)["status"], "ok")
            (ddir / ".work").mkdir(exist_ok=True)
            (ddir / ".work" / "scratch.tmp").write_bytes(b"tmp")
            run_cli("clean", ddir, "--apply", env=env)
            self.assertFalse((ddir / ".work").exists())
            self.assertEqual(run_cli("check", ddir, env=env)["status"], "ok")
            # Lock lives outside .work/ so pages-only clean never recreates .work/.
            pdf = make_minimal_pdf(tmp / "r.pdf", ["Recipe\nFlour"])
            rec = run_cli("ingest", pdf, "--workspace", ws, "--kind", "recipe", "--from", "book", "--pages", "1", "--slug", "page-clean", env=env)
            rdir = Path(rec["directory"])
            run_cli("clean", rdir, "--apply", "--include-pages", env=env)
            self.assertFalse((rdir / "pages").exists())
            self.assertFalse((rdir / ".work").exists())
            manifest = json.loads((rdir / "manifest.json").read_text())
            self.assertNotIn("pages_rendered", manifest["metadata"])

    def test_obsidian_collision_safety_and_containment(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            ws = tmp / "local"
            vault = tmp / "vault"
            env = {"SUMMARIZER_CONFIG": str(tmp / "cfg.toml")}
            (vault / "Videos").mkdir(parents=True)
            handwritten = vault / "Videos" / "Fixture.md"
            handwritten.write_text("# My Handwritten Note\n\nDo not overwrite!\n")
            for slug in ("item-one", "item-two"):
                d = ws / "summaries" / slug
                d.mkdir(parents=True)
                (d / "note.md").write_text("---\ntitle: \"Fixture\"\ntype: video\n---\n\n# Fixture\n\nBody.\n")
            pub = run_cli("publish", "obsidian", "--all", "--workspace", ws, "--vault", vault, env=env)
            self.assertEqual(pub["published_count"], 2)
            self.assertIn("Do not overwrite!", handwritten.read_text())
            md_files = list((vault / "Videos").glob("*.md"))
            self.assertEqual(len(md_files), 3)

            # Image traversal outside summary dir must be refused!
            secret = tmp / "id_rsa"
            secret.write_text("SECRETKEY")
            bad_dir = ws / "summaries" / "evil-link"
            bad_dir.mkdir(parents=True)
            (bad_dir / "note.md").write_text("---\ntitle: Evil\ntype: video\n---\n\n![k](../../../id_rsa)\n")
            run_cli("publish", "obsidian", bad_dir, "--vault", vault, ok=False, env=env)

    def test_gist_blocks_private_files_traversal_and_signed_urls(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            sdir = tmp / "gist-sec"
            sdir.mkdir()
            (sdir / "manifest.json").write_text('{"secret": true}')
            (sdir / "report.pdf").write_bytes(b"%PDF")
            outside = tmp / "outside.png"
            make_image(outside, color="red", size="10x10")

            # Direct --file manifest.json blocked
            run_cli("publish", "gist", sdir, "--file", sdir / "manifest.json", "--dry-run", ok=False)

            # Outside image blocked
            m1 = sdir / "m1.md"
            m1.write_text("# T\n\n![x](../outside.png)\n")
            with self.assertRaises(SummarizerError):
                adapt_for_gist(m1, sdir)

            # Non-image PDF link blocked
            m2 = sdir / "m2.md"
            m2.write_text("# T\n\n[pdf](report.pdf)\n")
            with self.assertRaises(SummarizerError):
                adapt_for_gist(m2, sdir)

            # Signed URL in body blocked
            m3 = sdir / "m3.md"
            m3.write_text("# T\n\n[link](https://example.com/file?X-Amz-Signature=deadbeef)\n")
            with self.assertRaises(SummarizerError):
                adapt_for_gist(m3, sdir)

            # Code-span example ignored safely
            m4 = sdir / "m4.md"
            m4.write_text("# T\n\nExample: `[x](https://example.com/?token=abc)` and `![y](../outside.png)`.\n")
            rendered, imgs, _ = adapt_for_gist(m4, sdir)
            self.assertEqual(imgs, [])
            self.assertIn("# T", rendered)

            # Public URL sanitization strips tokens
            self.assertEqual(sanitize_public_url("https://user:pw@example.com/ep?auth=SECRET&page=2"), "https://example.com/ep?page=2")
            self.assertIsNone(sanitize_public_url("/Users/me/private.pdf"))

    def test_ssrf_redirect_blocked_and_config_and_yaml_and_optimize_guards(self) -> None:
        class RedirectHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1:9/secret")
                self.end_headers()
            def log_message(self, *args):
                return

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with self.assertRaises(SummarizerError):
                fetch_url(f"http://127.0.0.1:{port}/start")
        finally:
            srv.shutdown()
            srv.server_close()

        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            # config set rejects newline injection
            with self.assertRaises(SummarizerError):
                set_config_value("vault", "/a\nb", config_path=tmp / "c.toml")

            # frontmatter escapes \r and \u2028 so fields cannot be injected
            dumped = dump_frontmatter({"channel": "foo\u2028source_slug: evil\rbar", "source_slug": "real"})
            parsed, _ = parse_markdown(dumped + "\nBody\n")
            self.assertEqual(parsed["source_slug"], "real")

            # visuals optimize --names ../escape.png rejected
            img = make_image(tmp / "in.png", color="blue", size="20x20")
            out_dir = tmp / "out"
            run_cli("visuals", "optimize", img, "--out", out_dir, "--names", "../escape.png", ok=False)
            self.assertFalse((tmp / "escape.png").exists())

    def test_media_correctness_mov_text_cover_art_chapters_speakers_and_rerun(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            ws = tmp / "local"
            env = {"SUMMARIZER_CONFIG": str(tmp / "cfg.toml")}

            # 1. Local MP4 with mov_text subtitle stream ingests cleanly.
            mp4 = tmp / "with_mov_text.mp4"
            srt = tmp / "s.srt"
            srt.write_text("1\n00:00:00,000 --> 00:00:01,500\nSPEAKER_00: Hello there.\n")
            run_tool(
                "ffmpeg", "-v", "error", "-nostdin", "-y",
                "-f", "lavfi", "-i", "color=c=blue:size=128x96:rate=10:d=2",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000:d=2",
                "-i", srt,
                "-map", "0:v", "-map", "1:a", "-map", "2:0",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-c:s", "mov_text",
                "-metadata:s:s:0", "language=eng",
                mp4,
            )
            res = run_cli("ingest", mp4, "--workspace", ws, "--slug", "mov-text-test", env=env)
            idir = Path(res["directory"])
            self.assertEqual(run_cli("check", idir, "--deep", env=env)["status"], "ok")
            # Command log mode must be 0600!
            log_path = idir / ".work" / "commands.log"
            self.assertEqual(stat.S_IMODE(log_path.stat().st_mode), 0o600)

            # 2. Realistic speaker name "Dr. Lee" round-trips cleanly; invalid "Bad:Name" fails without mutating files.
            before_srt = (idir / res["subtitles"]).read_text()
            run_cli("speakers", idir, "SPEAKER_00=Bad:Name", ok=False, env=env)
            self.assertEqual((idir / res["subtitles"]).read_text(), before_srt)
            lbl = run_cli("speakers", idir, "SPEAKER_00=Dr. Lee", env=env)
            self.assertEqual(lbl["speakers"], ["Dr. Lee"])
            self.assertIn("Dr. Lee: Hello there.", (idir / res["transcript"]).read_text())

            # 3. `transcribe` reruns ASR even when SRT already exists!
            asr_log = tmp / "asr_calls.txt"
            fake_whisper = tmp / "whisper-cli"
            fake_whisper.write_text(
                f"#!{sys.executable}\n"
                f"import sys\nfrom pathlib import Path\n"
                f"Path({str(asr_log)!r}).write_text('called')\n"
                f"args = sys.argv[1:]\n"
                f"Path(args[args.index('-of') + 1] + '.srt').write_text('1\\n00:00:00,000 --> 00:00:01,500\\nRerun output.\\n')\n"
            )
            fake_whisper.chmod(0o755)
            model = tmp / "m.bin"
            model.write_bytes(b"fake")
            run_cli("transcribe", idir, "--model", model, "--diarize", "off", env={**env, "PATH": str(tmp) + os.pathsep + os.environ["PATH"]})
            self.assertTrue(asr_log.is_file())
            self.assertIn("Rerun output.", (idir / res["transcript"]).read_text())

            # 4. Local MP3 with attached cover art ingests cleanly.
            cover = make_image(tmp / "cover.jpg", color="yellow", size="64x64")
            mp3_art = tmp / "with_art.mp3"
            run_tool(
                "ffmpeg", "-v", "error", "-nostdin", "-y",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000:d=2",
                "-i", cover,
                "-map", "0:a", "-map", "1:v",
                "-c:a", "libmp3lame", "-c:v", "mjpeg",
                "-disposition:v:0", "attached_pic",
                mp3_art,
            )
            pod = run_cli("ingest", mp3_art, "--workspace", ws, "--kind", "podcast", "--slug", "art-podcast", "--subtitles", srt, env=env)
            self.assertEqual(run_cli("check", pod["directory"], "--deep", env=env)["status"], "ok")

            # 5. FFmpeg chapter fallback replaces obsolete chapters instead of keeping them.
            ch_mkv = make_video(tmp / "ch.mkv", duration=4.0)
            with patch("summarizer.media.shutil.which", return_value=None):
                self.assertEqual(embed_chapters(ch_mkv, [{"title": "Old", "start_sec": 0, "end_sec": 4}]), "ffmpeg")
                self.assertEqual(embed_chapters(ch_mkv, [{"title": "New", "start_sec": 0, "end_sec": 4}]), "ffmpeg")
            self.assertEqual([c["tags"]["title"] for c in ffprobe_info(ch_mkv)["chapters"]], ["New"])

            # 6. `packet_hash` refuses nonexistent stream index.
            with self.assertRaises(SummarizerError):
                packet_hash(ch_mkv, 99)

    def test_check_missing_and_incomplete_and_source_id_and_rss_collisions(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            ws = tmp / "local"
            env = {"SUMMARIZER_CONFIG": str(tmp / "cfg.toml"), "SUMMARIZER_ALLOW_PRIVATE_NET": "1"}

            run_cli("check", tmp / "missing-item", ok=False, env=env)
            run_cli("check", "--vault", tmp / "missing-vault", ok=False, env=env)

            inc = ws / "summaries" / "incomplete"
            inc.mkdir(parents=True)
            (inc / "manifest.json").write_text(json.dumps({"version": 1, "kind": "video", "slug": "incomplete", "ready": False, "sources": [], "files": {}}))
            run_cli("check", inc, ok=False, env=env)

            # Reuse of existing --id for a different source refused!
            dos = run_cli("ingest", "--workspace", ws, "--kind", "dossier", "--slug", "id-guard", env=env)
            ddir = Path(dos["directory"])
            a = tmp / "a.md"; a.write_text("# A\n")
            b = tmp / "b.md"; b.write_text("# B\n")
            run_cli("add", ddir, a, "--id", "same-id", env=env)
            run_cli("add", ddir, b, "--id", "same-id", ok=False, env=env)

            # Local RSS feed added to dossier + playlist .m3u8 rejected + GUID collision avoided.
            site = tmp / "feed"
            site.mkdir()
            make_audio(site / "e1.mp3", duration=2.0)
            make_audio(site / "e2.mp3", duration=2.0)
            (site / "e1.srt").write_text("1\n00:00:00,000 --> 00:00:01,500\nOne.\n")
            (site / "e2.srt").write_text("1\n00:00:00,000 --> 00:00:01,500\nTwo.\n")
            (site / "bad.m3u8").write_text("#EXTM3U\nfile:///etc/passwd\n")
            with LocalServer(site) as srv:
                prefix = "https://example.invalid/shows/very-long-shared-prefix"
                rss = site / "feed.xml"
                rss.write_text(
                    '<?xml version="1.0"?><rss version="2.0" xmlns:podcast="https://podcastindex.org/namespace/1.0">'
                    "<channel><title>Pod</title>"
                    f'<item><title>E1</title><guid>{prefix}/1</guid><enclosure url="{srv.url}/e1.mp3" type="audio/mpeg"/>'
                    f'<podcast:transcript url="{srv.url}/e1.srt" type="application/srt"/></item>'
                    f'<item><title>E2</title><guid>{prefix}/2</guid><enclosure url="{srv.url}/e2.mp3" type="audio/mpeg"/>'
                    f'<podcast:transcript url="{srv.url}/e2.srt" type="application/srt"/></item>'
                    "</channel></rss>"
                )
                r1 = run_cli("ingest", rss, "--workspace", ws, "--slug", "guid-one", "--episode", "0", env=env)
                r2 = run_cli("ingest", rss, "--workspace", ws, "--slug", "guid-two", "--episode", "1", env=env)
                self.assertNotEqual(r1["id"], r2["id"])
                added = run_cli("add", ddir, rss, "--episode", "0", env=env)
                self.assertEqual(added["source"]["kind"], "podcast")

                bad_rss = site / "bad.xml"
                bad_rss.write_text(
                    '<?xml version="1.0"?><rss version="2.0"><channel><title>Bad</title>'
                    f'<item><title>Playlist</title><guid>p1</guid><enclosure url="{srv.url}/bad.m3u8" type="audio/mpeg"/></item>'
                    "</channel></rss>"
                )
                run_cli("ingest", bad_rss, "--workspace", ws, "--slug", "bad-playlist", env=env, ok=False)

                malformed = site / "broken.xml"
                malformed.write_text("<rss><unclosed>")
                run_cli("inspect", malformed, ok=False, env=env)

    def test_parsers_edge_cases_dedupe_smoothing_toc_and_epub_fragments(self) -> None:
        # Rolling-caption dedupe preserves different speakers!
        cues = dedupe_rolling_cues([Cue(0, 1000, "yes", "A"), Cue(5000, 6000, "yes\nindeed", "B")])
        self.assertEqual(cues[1].text, "yes\nindeed")

        # Smoothing respects max_gap_ms!
        aligned = align_speakers(
            [Cue(0, 1000, "a"), Cue(10000, 11000, "mid"), Cue(20000, 21000, "b")],
            [DiarizeSegment(0, 1000, "Host"), DiarizeSegment(20000, 21000, "Host")],
            max_gap_ms=2000,
        )
        self.assertIsNone(aligned[1].speaker)

        # Scalar JSON-LD ingredient & top-level podcast JSON array
        rec = extract_recipe_html('<script type="application/ld+json">{"@type":"Recipe","name":"Egg","recipeIngredient":"1 egg"}</script>')
        self.assertEqual(rec["ingredients"], ["1 egg"])
        self.assertEqual(len(parse_podcast_json('[{"startTime":0,"endTime":1,"body":"Hi"}]')), 1)

        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            # PDF TOC ignores 1.1/1.2 subsections
            pdf = make_minimal_pdf(
                tmp / "toc.pdf",
                ["1 Introduction ... 2\n1.1 Background ... 2\n1.2 Examples ... 3\n2 Next ... 4", "Ch 1", "Sec 1.2", "Ch 2"],
            )
            toc = pdf_detect_toc(pdf)
            self.assertEqual([(c["index"], c["start_page"], c["end_page"]) for c in toc], [(1, 2, 3), (2, 4, 4)])

            # EPUB fragment boundaries slice cleanly
            ep = tmp / "frag.epub"
            with zipfile.ZipFile(ep, "w") as zf:
                zf.writestr("mimetype", "application/epub+zip")
                zf.writestr("META-INF/container.xml", '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
                zf.writestr("content.opf", '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Frag</dc:title></metadata><manifest><item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/><item id="s" href="s.xhtml" media-type="application/xhtml+xml"/></manifest><spine><itemref idref="s"/></spine></package>')
                zf.writestr("nav.xhtml", '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"><body><nav epub:type="toc"><ol><li><a href="s.xhtml#a">A</a></li><li><a href="s.xhtml#b">B</a></li></ol></nav></body></html>')
                zf.writestr("s.xhtml", '<html><body><h1 id="a">Part A</h1><p>Alpha text.</p><h1 id="b">Part B</h1><p>Beta text.</p></body></html>')
            ch1 = extract_epub_chapter(ep, chapter=1)
            ch2 = extract_epub_chapter(ep, chapter=2)
            self.assertIn("Alpha text", ch1["text"])
            self.assertNotIn("Beta text", ch1["text"])
            self.assertIn("Beta text", ch2["text"])
            self.assertNotIn("Alpha text", ch2["text"])
