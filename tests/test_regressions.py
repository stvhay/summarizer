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
from summarizer.core import SummarizerError, _is_public_ip, fetch_url, sanitize_public_url
from summarizer.docs import _slice_xhtml_fragment, extract_epub_chapter, extract_recipe_html, pdf_detect_toc
from summarizer.frontmatter import dump_frontmatter, parse_markdown
from summarizer.gist import adapt_for_gist
from summarizer.manifest import Item, clean_item
from summarizer.media import _finalize_media_transcript, embed_chapters, ffprobe_info, packet_hash
from summarizer.subtitles import Cue, dedupe_rolling_cues, detect_diarization, parse_podcast_json, parse_srt, parse_vtt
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

            # Code-span signed URL MUST still be blocked!
            m4 = sdir / "m4.md"
            m4.write_text("# T\n\nExample: `[x](https://example.com/?token=abc)`.\n")
            with self.assertRaises(SummarizerError):
                adapt_for_gist(m4, sdir)

            # Bare signed URL, autolink, fragment token, and hidden dotfile blocked
            for fname, body in (
                ("bare.md", "# T\n\nhttps://example.com/a?X-Amz-Signature=deadbeef\n"),
                ("auto.md", "# T\n\n<https://example.com/a?authkey=xyz>\n"),
                ("frag.md", "# T\n\nhttps://example.com/a#access_token=abc\n"),
            ):
                p = sdir / fname
                p.write_text(body)
                with self.assertRaises(SummarizerError):
                    adapt_for_gist(p, sdir)

            hdir = tmp / "gist-hidden"
            hdir.mkdir()
            (hdir / ".private.md").write_text("# Secret\n")
            (hdir / "clean.md").write_text("# Clean\n\nSafe body.\n")
            dry = run_cli("publish", "gist", hdir, "--dry-run")
            self.assertIn("# Clean", dry["preview_head"])

            # Code-span non-secret path example ignored safely
            m5 = sdir / "m5.md"
            m5.write_text("# T\n\nExample: `![y](../outside.png)`.\n")
            rendered, imgs, _ = adapt_for_gist(m5, sdir)
            self.assertEqual(imgs, [])
            self.assertIn("# T", rendered)

            # Public URL sanitization strips tokens, ;params, and secret fragments
            self.assertEqual(sanitize_public_url("https://user:pw@example.com/ep?auth=SECRET&page=2#access_token=x"), "https://example.com/ep?page=2")
            self.assertIsNone(sanitize_public_url("/Users/me/private.pdf"))
            self.assertFalse(_is_public_ip("fec0::1"))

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

            # Check same-file + cross-spine fragment boundaries + linear-time slicer on 40KB of '<'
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

            import time
            t0 = time.monotonic()
            _slice_xhtml_fragment("<" * 40000, "a", "b")
            self.assertLess(time.monotonic() - t0, 1.0)

            ep2 = tmp / "cross.epub"
            with zipfile.ZipFile(ep2, "w") as zf:
                zf.writestr("mimetype", "application/epub+zip")
                zf.writestr("META-INF/container.xml", '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
                zf.writestr("content.opf", '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Cross</dc:title></metadata><manifest><item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/><item id="s1" href="s1.xhtml" media-type="application/xhtml+xml"/><item id="s2" href="s2.xhtml" media-type="application/xhtml+xml"/></manifest><spine><itemref idref="s1"/><itemref idref="s2"/></spine></package>')
                zf.writestr("nav.xhtml", '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"><body><nav epub:type="toc"><ol><li><a href="s1.xhtml">Ch1</a></li><li><a href="s2.xhtml#ch2">Ch2</a></li></ol></nav></body></html>')
                zf.writestr("s1.xhtml", '<html><body><p>Start of Ch1.</p></body></html>')
                zf.writestr("s2.xhtml", '<html><body><p>Tail of Ch1.</p><h1 id="ch2">Ch2</h1><p>Start of Ch2.</p></body></html>')
            x1 = extract_epub_chapter(ep2, chapter=1)
            self.assertIn("Start of Ch1", x1["text"])
            self.assertIn("Tail of Ch1", x1["text"])
            self.assertNotIn("Start of Ch2", x1["text"])

            # Speaker regex must NOT treat prose colons as speakers!
            prose = parse_srt("1\n00:00:00,000 --> 00:00:01,000\nHere is why: We can.\n\n2\n00:00:02,000 --> 00:00:03,000\nThink about it: Why?\n")
            self.assertFalse(detect_diarization(prose)[0])

    def test_round2_obsidian_case_rename_dossier_pdfs_rss_audio_first_and_reuse(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            ws = tmp / "local"
            env = {"SUMMARIZER_CONFIG": str(tmp / "cfg.toml"), "SUMMARIZER_ALLOW_PRIVATE_NET": "1"}

            # 1. Obsidian vault under parent named 'Bases' + case-only rename safety
            vault = tmp / "Bases" / "vault"
            (vault / "Videos").mkdir(parents=True)
            hw = vault / "Videos" / "Fixture.md"
            hw.write_text("# Handwritten\n\nKeep me!\n")
            sdir = ws / "summaries" / "nasa-talk"
            sdir.mkdir(parents=True)
            note = sdir / "n.md"
            note.write_text("---\ntitle: \"Nasa\"\ntype: video\n---\n\n# Nasa\n")
            p1 = Path(run_cli("publish", "obsidian", sdir, "--vault", vault, env=env)["notes"][0])
            note.write_text("---\ntitle: \"NASA\"\ntype: video\n---\n\n# NASA\n")
            p2 = Path(run_cli("publish", "obsidian", sdir, "--vault", vault, env=env)["notes"][0])
            self.assertTrue(p2.is_file())
            self.assertTrue(hw.is_file())
            # Also confirm handwritten note wasn't overwritten by matching title
            fdir = ws / "summaries" / "fixture-new"
            fdir.mkdir(parents=True)
            (fdir / "f.md").write_text("---\ntitle: \"Fixture\"\ntype: video\n---\n\n# Fixture\n")
            run_cli("publish", "obsidian", fdir, "--vault", vault, env=env)
            self.assertIn("Keep me!", hw.read_text())

            # 2. Two distinct report.pdf files added to dossier with --copy-source keep separate copies
            d1_dir = tmp / "d1"; d1_dir.mkdir(); pdf1 = make_minimal_pdf(d1_dir / "report.pdf", ["PDF One"])
            d2_dir = tmp / "d2"; d2_dir.mkdir(); pdf2 = make_minimal_pdf(d2_dir / "report.pdf", ["PDF Two"])
            dos = Path(run_cli("ingest", "--workspace", ws, "--kind", "dossier", "--slug", "two-pdfs", env=env)["directory"])
            a1 = run_cli("add", dos, pdf1, "--copy-source", "--label", "First", env=env)["source"]
            a2 = run_cli("add", dos, pdf2, "--copy-source", "--label", "Second", env=env)["source"]
            self.assertNotEqual(a1["copied_path"], a2["copied_path"])
            self.assertIn("PDF One", (dos / a1["content"]).read_text())
            self.assertIn("PDF Two", (dos / a2["content"]).read_text())

            # 3. Inspect RSS feed whose episode 0 lacks an enclosure + add ep 1 after ep 0 + private path token never leaks
            site = tmp / "pf"; site.mkdir()
            make_audio(site / "e0.mp3", duration=2.0)
            make_audio(site / "e1.mp3", duration=2.0)
            (site / "t.srt").write_text("1\n00:00:00,000 --> 00:00:01,500\nAlice: Hi.\n\n2\n00:00:01,600 --> 00:00:01,900\nBob: Hello.\n")
            with LocalServer(site) as srv:
                (site / "feed_no_enc.xml").write_text(
                    '<?xml version="1.0"?><rss version="2.0"><channel><title>P</title>'
                    '<item><title>Notice</title><guid>n0</guid></item>'
                    f'<item><title>Ep1</title><guid>e1</guid><enclosure url="{srv.url}/e1.mp3" type="audio/mpeg"/></item>'
                    "</channel></rss>"
                )
                ins = run_cli("inspect", f"{srv.url}/feed_no_enc.xml", env=env)
                self.assertEqual(ins["total_episodes"], 2)

                secret_feed = f"{srv.url}/private/PATHSECRET.rss"
                (site / "private").mkdir()
                (site / "private" / "PATHSECRET.rss").write_text(
                    '<?xml version="1.0"?><rss version="2.0" xmlns:podcast="https://podcastindex.org/namespace/1.0"><channel><title>Priv</title>'
                    f'<item><title>E0</title><enclosure url="{srv.url}/e0.mp3?token=ENCSECRET" type="audio/mpeg"/>'
                    f'<podcast:transcript url="{srv.url}/t.srt" type="application/srt"/></item>'
                    f'<item><title>E1</title><guid>ep-one</guid><enclosure url="{srv.url}/e1.mp3" type="audio/mpeg"/>'
                    f'<podcast:transcript url="{srv.url}/t.srt" type="application/srt"/></item>'
                    "</channel></rss>"
                )
                r0 = run_cli("add", dos, secret_feed, "--episode", "0", env=env)
                r1 = run_cli("add", dos, secret_feed, "--episode", "1", env=env)
                self.assertNotEqual(r0["source"]["id"], r1["source"]["id"])
                mf_text = (dos / "manifest.json").read_text()
                self.assertNotIn("PATHSECRET", mf_text)
                self.assertNotIn("ENCSECRET", mf_text)

            # 4. Audio-first local video + reuse-transcript preserves speaker labels when diarization unavailable
            af = tmp / "audio_first.mkv"
            run_tool(
                "ffmpeg", "-v", "error", "-nostdin", "-y",
                "-f", "lavfi", "-i", "color=c=red:size=128x96:rate=10:d=2",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000:d=2",
                "-map", "1:a", "-map", "0:v", "-c:a", "pcm_s16le", "-c:v", "ffv1", af,
            )
            af_res = run_cli("ingest", af, "--workspace", ws, "--slug", "audio-first-vid", "--subtitles", site / "t.srt", env=env)
            af_dir = Path(af_res["directory"])
            self.assertEqual(run_cli("check", af_dir, "--deep", env=env)["status"], "ok")
            reused = run_cli("transcribe", af_dir, "--reuse-transcript", "--diarize", "auto", env=env)
            self.assertEqual(reused["source"]["speakers"], ["Alice", "Bob"])

            # 5. `visuals optimize` accepts spaces in auto-derived input filename without --names
            spaced = make_image(tmp / "Slide 1.png", color="green", size="20x20")
            opt = run_cli("visuals", "optimize", spaced, "--out", tmp / "opt-out", env=env)
            self.assertTrue(Path(opt["images"][0]).is_file())

            # 6. `check --deep` catches missing recorded stream index
            mf_path = af_dir / "manifest.json"
            mf = json.loads(mf_path.read_text())
            mf["sources"][0]["packet_hashes"]["99"] = "deadbeef"
            mf_path.write_text(json.dumps(mf))
            run_cli("check", af_dir, "--deep", ok=False, env=env)

            # 7. Resumed web recipe ingest preserves edited recipe.draft.md
            html_file = tmp / "r.html"
            html_file.write_text('<script type="application/ld+json">{"@type":"Recipe","name":"Soup","recipeIngredient":["water"]}</script>')
            rr = run_cli("ingest", html_file, "--workspace", ws, "--kind", "recipe", "--slug", "keep-draft", env=env)
            draft = Path(rr["draft"])
            draft.write_text(draft.read_text() + "\nCUSTOM EDIT\n")
            run_cli("ingest", html_file, "--workspace", ws, "--kind", "recipe", "--slug", "keep-draft", env=env)
            self.assertIn("CUSTOM EDIT", draft.read_text())

    def test_round3_ip_secrets_retry_feed_scope_rollback_epub_speakers_and_optimize(self) -> None:
        # 1. _is_public_ip works for IPv4, IPv4-mapped IPv6, IPv6, fec0::1, and loopback
        self.assertTrue(_is_public_ip("8.8.8.8"))
        self.assertTrue(_is_public_ip("::ffff:8.8.8.8"))
        self.assertTrue(_is_public_ip("2606:4700:4700::1111"))
        self.assertFalse(_is_public_ip("fec0::1"))
        self.assertFalse(_is_public_ip("127.0.0.1"))

        # 4. sanitize_public_url strips segment ;params & query secrets without double-encoding
        once = sanitize_public_url("https://example.com/a;token=x;v=1/ep?auth=SECRET&q=a%20b&page=2")
        self.assertEqual(once, "https://example.com/a;v=1/ep?q=a%20b&page=2")
        self.assertEqual(sanitize_public_url(once), once)

        # 10. Speaker1 / Speaker2 round-trip VTT -> SRT -> detect_diarization; prose & Step 1 rejected
        vtt_cues = parse_vtt("WEBVTT\n\n00:00:00.000 --> 00:00:01.000\n<v Speaker1>First line.\n\n00:00:01.500 --> 00:00:02.500\n<v Speaker2>Second line.\n")
        self.assertEqual([c.speaker for c in vtt_cues], ["Speaker1", "Speaker2"])
        from summarizer.subtitles import render_srt
        rt = parse_srt(render_srt(vtt_cues))
        self.assertEqual([c.speaker for c in rt], ["Speaker1", "Speaker2"])
        self.assertTrue(detect_diarization(rt)[0])
        non_speakers = parse_srt(
            "1\n00:00:00,000 --> 00:00:01,000\nHere is why: We can.\n\n"
            "2\n00:00:02,000 --> 00:00:03,000\nStep 1: Mix well.\n"
        )
        self.assertFalse(detect_diarization(non_speakers)[0])

        # 9. EPUB fragment slicing handles U+2028 line separator and same-anchor consecutive entries
        ls_html = "<html><body>\u2028<h1 id=\"a\">Prev</h1><p>Alpha</p><h1 id=\"b\">Curr</h1><p>Beta</p></body></html>"
        sliced_b = _slice_xhtml_fragment(ls_html, "b", None)
        self.assertTrue(sliced_b.startswith('<h1 id="b">'))
        self.assertNotIn("Alpha", sliced_b)
        same_anchor = _slice_xhtml_fragment(ls_html, "a", "a")
        self.assertIn("Alpha", same_anchor)

        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            ws = tmp / "local"
            env = {"SUMMARIZER_CONFIG": str(tmp / "cfg.toml"), "SUMMARIZER_ALLOW_PRIVATE_NET": "1"}

            # 2. Gist secret URL detection (encoded keys, MD escapes, segment ;params, single quotes, multiline href) + redaction
            gdir = tmp / "gist-r3"
            gdir.mkdir()
            secret_cases = [
                ("enc1.md", "deadbeef", "# T\n\n[x](https://e.com/a?to%6ben=deadbeef)\n"),
                ("enc2.md", "deadbeef", "# T\n\n[x](https://e.com/a?%73ig=deadbeef)\n"),
                ("mdesc.md", "deadbeef", "# T\n\n[x](https://e.com/a?api\\_key=deadbeef)\n"),
                ("seg.md", "deadbeef", "# T\n\n[x](https://e.com/a;token=deadbeef/b.mp3)\n"),
                ("sq.md", "deadbeef", "# T\n\nhttps://e.com/a?t='x'&token=deadbeef\n"),
                ("href.md", "deadbeef", '# T\n\n<a href="https://e.com/a?x=1&\ntoken=deadbeef">link</a>\n'),
                ("badv6s.md", "deadbeef", "# T\n\nhttps://[your-host]/x?token=deadbeef\n"),
            ]
            for fname, secret_val, body in secret_cases:
                p = gdir / fname
                p.write_text(body)
                with self.assertRaises(SummarizerError) as ctx:
                    adapt_for_gist(p, gdir)
                self.assertNotIn(secret_val, str(ctx.exception))
            cli_err = run_cli("publish", "gist", gdir, "--file", gdir / "enc1.md", "--dry-run", ok=False, env=env)
            self.assertNotIn("deadbeef", json.dumps(cli_err))

            # 3. Harmless bracketed URLs pass adapt_for_gist without ValueError
            ok_note = gdir / "harmless.md"
            ok_note.write_text("# T\n\nsee http://[::1]. and https://[your-host]/x\n")
            rendered, _, _ = adapt_for_gist(ok_note, gdir)
            self.assertIn("http://[::1]", rendered)

            # 5. Retry failed `add` (404 -> ready=false -> check fails -> restore -> retry succeeds)
            site = tmp / "retry-site"
            site.mkdir()
            (site / "ep.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nHello retry.\n")
            dos = Path(run_cli("ingest", "--workspace", ws, "--kind", "dossier", "--slug", "retry-dos", env=env)["directory"])
            with LocalServer(site) as srv:
                feed_a = site / "feed_a.xml"
                feed_a.write_text(
                    '<?xml version="1.0"?><rss version="2.0" xmlns:podcast="https://podcastindex.org/namespace/1.0">'
                    "<channel><title>FeedA</title>"
                    f'<item><title>SharedEp</title><guid>ep1</guid><enclosure url="{srv.url}/ep1.mp3" type="audio/mpeg"/>'
                    f'<podcast:transcript url="{srv.url}/ep.srt" type="application/srt"/></item>'
                    "</channel></rss>"
                )
                run_cli("add", dos, f"{srv.url}/feed_a.xml", "--episode", "0", ok=False, env=env)
                # Incomplete source inside a ready dossier must fail check
                run_cli("check", dos, env=env, ok=False)
                # Restore audio and retry -> must acquire instead of returning resumed=true with ready=false
                make_audio(site / "ep1.mp3", duration=2.0)
                retried = run_cli("add", dos, f"{srv.url}/feed_a.xml", "--episode", "0", env=env)
                self.assertFalse(retried.get("resumed", False))
                self.assertTrue(retried["source"]["ready"])
                self.assertTrue((dos / retried["source"]["archive"]).is_file())
                self.assertEqual(run_cli("check", dos, env=env)["status"], "ok")

                # 6. Two distinct feeds sharing identical <guid>ep1</guid> produce two distinct sources
                feed_b = site / "feed_b.xml"
                feed_b.write_text(
                    '<?xml version="1.0"?><rss version="2.0" xmlns:podcast="https://podcastindex.org/namespace/1.0">'
                    "<channel><title>FeedB</title>"
                    f'<item><title>SharedEpB</title><guid>ep1</guid><enclosure url="{srv.url}/ep2.mp3" type="audio/mpeg"/>'
                    f'<podcast:transcript url="{srv.url}/ep.srt" type="application/srt"/></item>'
                    "</channel></rss>"
                )
                make_audio(site / "ep2.mp3", duration=2.0)
                added_b = run_cli("add", dos, f"{srv.url}/feed_b.xml", "--episode", "0", env=env)
                self.assertFalse(added_b.get("resumed", False))
                self.assertNotEqual(retried["source"]["id"], added_b["source"]["id"])

            # 7. Legacy pre-upgrade manifest lacking source_digest still resumes identical unsigned URL
            from summarizer.media import _enforce_source_identity
            leg_dir = ws / "summaries" / "legacy-url"
            leg_dir.mkdir(parents=True)
            leg_url = "https://example.com/articles/post-1"
            (leg_dir / "manifest.json").write_text(json.dumps({
                "version": 1, "kind": "dossier", "slug": "legacy-url", "ready": True, "files": {},
                "sources": [{"id": "old-src", "kind": "web", "source": leg_url, "ready": True}],
            }))
            with Item.open(leg_dir, readonly=False) as leg_item:
                matched = _enforce_source_identity(leg_item, "old-src", source=leg_url, source_digest="different-new-digest-check-skipped")
                self.assertIsNotNone(matched)
            leg_res = run_cli("add", leg_dir, leg_url, "--kind", "web", env=env)
            self.assertTrue(leg_res.get("resumed", False))
            self.assertEqual(leg_res["source"]["id"], "old-src")

            # 8. _finalize_media_transcript rolls back archive, SRT, transcript, and manifest files on replace error
            rb_vid = make_video(tmp / "rb.mkv", duration=2.0)
            rb_srt = tmp / "rb.srt"
            rb_srt.write_text("1\n00:00:00,000 --> 00:00:01,500\nOriginal text.\n")
            rb_res = run_cli("ingest", rb_vid, "--workspace", ws, "--slug", "rollback-test", "--subtitles", rb_srt, env=env)
            rb_dir = Path(rb_res["directory"])
            orig_arch = (rb_dir / rb_res["archive"]).read_bytes()
            orig_srt = (rb_dir / rb_res["subtitles"]).read_bytes()
            orig_txt = (rb_dir / rb_res["transcript"]).read_bytes()
            real_replace = os.replace
            target_txt = rb_dir / rb_res["transcript"]

            def fail_txt_replace(src_p, dst_p):
                if Path(dst_p) == target_txt:
                    raise OSError("simulated transcript replace failure")
                return real_replace(src_p, dst_p)

            with Item.open(rb_dir, readonly=False) as rb_item:
                orig_files = dict(rb_item.data["files"])
                with patch("summarizer.media.os.replace", side_effect=fail_txt_replace):
                    with self.assertRaises(OSError):
                        _finalize_media_transcript(
                            rb_item, rb_dir / rb_res["archive"],
                            [Cue(0, 1500, "Changed text.")],
                            ident=rb_res["id"], out_dir=rb_dir,
                        )
                self.assertEqual(rb_item.data["files"], orig_files)
            self.assertEqual((rb_dir / rb_res["archive"]).read_bytes(), orig_arch)
            self.assertEqual((rb_dir / rb_res["subtitles"]).read_bytes(), orig_srt)
            self.assertEqual((rb_dir / rb_res["transcript"]).read_bytes(), orig_txt)

            # 11. visuals optimize disambiguates auto-derived collisions and rejects duplicate --names before writing
            s_space = make_image(tmp / "Slide 1.png", color="green", size="20x20")
            s_dash = make_image(tmp / "Slide-1.png", color="red", size="20x20")
            opt_pair = run_cli("visuals", "optimize", s_space, s_dash, "--out", tmp / "opt-pair", env=env)
            self.assertEqual(len({Path(p).name for p in opt_pair["images"]}), 2)
            self.assertTrue(all(Path(p).suffix == ".png" and Path(p).is_file() for p in opt_pair["images"]))

            cjk1 = make_image(tmp / "図一.png", color="blue", size="20x20")
            cjk2 = make_image(tmp / "図二.png", color="yellow", size="20x20")
            opt_cjk = run_cli("visuals", "optimize", cjk1, cjk2, "--out", tmp / "opt-cjk", env=env)
            self.assertEqual(len({Path(p).name for p in opt_cjk["images"]}), 2)
            self.assertTrue(all(Path(p).suffix == ".png" and Path(p).is_file() for p in opt_cjk["images"]))

            dup_out = tmp / "opt-dup"
            run_cli("visuals", "optimize", s_space, s_dash, "--out", dup_out, "--names", "a.png", "A.png", ok=False, env=env)
            self.assertFalse(dup_out.exists())
