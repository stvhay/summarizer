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
from summarizer.core import SummarizerError, _is_public_ip, _trim_url_candidate, fetch_url, sanitize_public_url, sha256_text
from summarizer.docs import _slice_xhtml_fragment, extract_epub_chapter, extract_recipe_html, pdf_detect_toc
from summarizer.frontmatter import dump_frontmatter, parse_markdown
from summarizer.gist import adapt_for_gist
from summarizer.manifest import Item, clean_item
from summarizer.media import (
    _finalize_media_transcript,
    acquire_media,
    canonical_source_digest,
    embed_chapters,
    ffprobe_info,
    packet_hash,
    relabel_item_speakers,
    retranscribe_item,
    source_matches_identity,
)
from summarizer.subtitles import (
    Cue,
    dedupe_rolling_cues,
    detect_diarization,
    parse_podcast_json,
    parse_srt,
    parse_vtt,
    validate_speaker_name,
)
from summarizer.visuals import crop_region, optimize_images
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

    def test_round4_url_security_redaction_and_linear_trim(self) -> None:
        import time

        t0 = time.monotonic()
        trimmed = _trim_url_candidate("https://e.com/a?x=1" + ")" * 80000)
        self.assertEqual(trimmed, "https://e.com/a?x=1")
        self.assertLess(time.monotonic() - t0, 1.0)

        self.assertEqual(sanitize_public_url("https://e.com/a;v=1&token=SECRET"), "https://e.com/a;v=1")
        self.assertEqual(sanitize_public_url("https://e.com/a?x=1&copy=2"), "https://e.com/a?x=1&copy=2")
        self.assertEqual(sanitize_public_url("https://e.com/a?api-key=SECRET&ok=1"), "https://e.com/a?ok=1")
        self.assertEqual(sanitize_public_url("https://e.com/a%3Btoken=SECRET/b"), "https://e.com/a/b")
        self.assertEqual(sanitize_public_url("https://e.com/page?u=https%3A%2F%2Fe.com%2Fa%3Fsig%3DSECRET&ok=1"), "https://e.com/page?ok=1")
        self.assertEqual(sanitize_public_url("https://e.com/page#/r?sig=SECRET"), "https://e.com/page")

        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            gdir = tmp / "gist-r4"
            gdir.mkdir()
            cases = [
                ("esc_colon.md", "SECRETVAL", "[x](https\\://e.com/a?token=SECRETVAL)\n"),
                ("esc_slash.md", "SECRETVAL", "[x](https:\\/\\/e.com/a?token=SECRETVAL)\n"),
                ("angle_sp.md", "SECRETVAL", "[x](<https://e.com/a?q=a b&token=SECRETVAL>)\n"),
                ("ent_quot.md", "SECRETVAL", "<https://e.com/a?q=&quot;x&quot;&token=SECRETVAL>\n"),
                ("after_script.md", "SECRETVAL", '`<script>`\n<a href="https://e.com/a?x=1&\ntoken=SECRETVAL">x</a>\n'),
                ("after_textarea.md", "SECRETVAL", '`<textarea>`\n<a href="https://e.com/a?x=1&\ntoken=SECRETVAL">x</a>\n'),
                ("after_comment.md", "SECRETVAL", '`<!--`\n<a href="https://e.com/a?x=1&\ntoken=SECRETVAL">x</a>\n'),
                ("proto_rel_attr.md", "SECRETVAL", '<a href="//e.com/a?token=SECRETVAL">x</a>\n'),
                ("one_slash.md", "SECRETVAL", "https:/e.com/a?token=SECRETVAL\n"),
                ("bslash.md", "SECRETVAL", "https:\\\\e.com/a?token=SECRETVAL\n"),
                ("cite_nl.md", "SECRETVAL", '<q cite="https://e.com/a?x=1&\ntoken=SECRETVAL">q</q>\n'),
                ("srcset_nl.md", "SECRETVAL", '<img srcset="https://e.com/a.png?x=1&\ntoken=SECRETVAL 2x">\n'),
                ("api_dash.md", "SECRETVAL", "https://e.com/a?api-key=SECRETVAL\n"),
                ("access_key.md", "SECRETVAL", "https://e.com/a?access_key=SECRETVAL\n"),
                ("auth_key.md", "SECRETVAL", "https://e.com/a?auth_key=SECRETVAL\n"),
                ("private_key.md", "SECRETVAL", "https://e.com/a?private_key=SECRETVAL\n"),
                ("sub_key.md", "SECRETVAL", "https://e.com/a?subscription-key=SECRETVAL\n"),
                ("sess_id.md", "SECRETVAL", "https://e.com/a?session_id=SECRETVAL\n"),
                ("jsess.md", "SECRETVAL", "https://e.com/a;jsessionid=SECRETVAL\n"),
                ("pwd.md", "SECRETVAL", "https://e.com/a?pwd=SECRETVAL\n"),
                ("authz.md", "SECRETVAL", "https://e.com/a?authorization=SECRETVAL\n"),
                ("nested.md", "SECRETVAL", "https://e.com/?u=https%3A%2F%2Fe.com%2Fa%3Fsig%3DSECRETVAL\n"),
                ("frag_route.md", "SECRETVAL", "https://e.com/#/r?sig=SECRETVAL\n"),
                ("enc_semi.md", "SECRETVAL", "https://e.com/a%3Btoken=SECRETVAL/b\n"),
                ("bad_port_cred.md", "SECRETVAL", "https://u:SECRETVAL/x@e.com/a\n"),
                ("bad_port_tok.md", "SECRETVAL", "https://u:SECRETVAL/x@e.com/a?token=1\n"),
                ("path_tok.md", "SECRETVAL", "https://e.com/a/token=SECRETVAL/b?sig=1\n"),
                ("proto_local.md", "SECRETVAL", "[x](//e.com/a?token=SECRETVAL)\n"),
                ("img_esc.md", "SECRETVAL", "![x](https\\://e.com/a?token=SECRETVAL)\n"),
            ]
            for fname, secret_val, body in cases:
                note = gdir / fname
                note.write_text("# T\n\n" + body)
                with self.assertRaises((SummarizerError, ValueError), msg=fname) as ctx:
                    adapt_for_gist(note, gdir)
                self.assertNotIn(secret_val, str(ctx.exception), fname)

            ok_doc = gdir / "port_doc.md"
            ok_doc.write_text("# T\n\nSee [docs](http://localhost:PORT/docs).\n")
            rendered, _, _ = adapt_for_gist(ok_doc, gdir)
            self.assertIn("http://localhost:PORT/docs", rendered)

    def test_round4_podcast_upgrade_legacy_provenance_and_truncated_retry(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            ws = tmp / "local"
            env = {"SUMMARIZER_CONFIG": str(tmp / "cfg.toml"), "SUMMARIZER_ALLOW_PRIVATE_NET": "1"}
            cfg = load_config()

            # Legacy feed provenance: same feed matches, different feed B rejected, missing provenance rejected.
            legacy_entry = {"id": "ep1-old", "kind": "podcast", "episode_guid": "ep1", "source": "https://example.com/feed-a.xml"}
            self.assertTrue(
                source_matches_identity(legacy_entry, source="https://example.com/feed-a.xml", source_digest=canonical_source_digest("https://example.com/feed-a.xml"), feed_digest=canonical_source_digest("https://example.com/feed-a.xml"), episode_guid="ep1")
            )
            self.assertFalse(
                source_matches_identity(legacy_entry, source="https://example.com/feed-b.xml", source_digest=canonical_source_digest("https://example.com/feed-b.xml"), feed_digest=canonical_source_digest("https://example.com/feed-b.xml"), episode_guid="ep1")
            )
            no_prov = {"id": "ep1-noprov", "kind": "podcast", "episode_guid": "ep1", "source": "podcast:ep1-noprov"}
            self.assertFalse(
                source_matches_identity(no_prov, source="https://example.com/feed-a.xml", source_digest=canonical_source_digest("https://example.com/feed-a.xml"), feed_digest=canonical_source_digest("https://example.com/feed-a.xml"), episode_guid="ep1")
            )

            # Legacy unsigned URL normalized with '+' matches '%20'.
            leg_plus = {"id": "url-plus", "kind": "web", "source": "https://example.com/search?q=a+b"}
            self.assertTrue(
                source_matches_identity(leg_plus, source="https://example.com/search?q=a%20b", source_digest=canonical_source_digest("https://example.com/search?q=a%20b"))
            )

            # Upgrade from c98d0d4 manifest keeps existing podcast ID (ready & interrupted) and recovers truncated archive.
            site = tmp / "upg-site"
            site.mkdir()
            make_audio(site / "ep.mp3", duration=2.0)
            (site / "ep.srt").write_text("1\n00:00:00,000 --> 00:00:01,500\nUpgrade line.\n")
            with patch.dict(os.environ, {"SUMMARIZER_ALLOW_PRIVATE_NET": "1"}):
                with LocalServer(site) as srv:
                    feed_url = f"{srv.url}/feed.xml"
                    feed_dig = canonical_source_digest(feed_url)
                    ep = {
                        "title": "Ep One",
                        "guid": "ep1",
                        "audio_url": f"{srv.url}/ep.mp3",
                        "transcripts": [{"url": f"{srv.url}/ep.srt", "type": "application/srt"}],
                    }
                    upg_dir = ws / "summaries" / "upg-pod"
                    upg_dir.mkdir(parents=True)
                    trunc = upg_dir / "ep1-f56865fe.mka"
                    trunc.write_bytes(b"corrupt")
                    (upg_dir / "manifest.json").write_text(json.dumps({
                        "version": 1, "kind": "podcast", "slug": "upg-pod", "ready": False, "files": {},
                        "sources": [{
                            "id": "ep1-f56865fe", "kind": "podcast", "source": "podcast:ep1-f56865fe",
                            "source_digest": feed_dig, "episode_guid": "ep1",
                            "archive": "ep1-f56865fe.mka", "ready": False,
                        }],
                    }))
                    with Item.open(upg_dir, readonly=False) as upg_item:
                        res = acquire_media(upg_item, cfg, source=feed_url, audio_only=True, feed_episode=ep, feed_info={"show": "S"})
                    self.assertEqual(res["id"], "ep1-f56865fe")
                    self.assertTrue(res["ready"])
                    self.assertTrue(res["archive_verified"])
                    self.assertEqual(run_cli("check", upg_dir, env=env)["status"], "ok")

                    # Re-running ready upgraded item reuses exact same ID.
                    with Item.open(upg_dir, readonly=False) as upg_item2:
                        res2 = acquire_media(upg_item2, cfg, source=feed_url, audio_only=True, feed_episode=ep, feed_info={"show": "S"})
                    self.assertEqual(res2["id"], "ep1-f56865fe")

            # retranscribe_item completes pending (ready=False, archive_verified=True) source.
            vid = make_video(tmp / "pend.mkv", duration=2.0)
            srt = tmp / "pend.srt"
            srt.write_text("1\n00:00:00,000 --> 00:00:01,500\nPending fixed.\n")
            ing = run_cli("ingest", vid, "--workspace", ws, "--slug", "pend-fix", "--subtitles", srt, env=env)
            pdir = Path(ing["directory"])
            mf_path = pdir / "manifest.json"
            mf = json.loads(mf_path.read_text())
            mf["ready"] = False
            mf["sources"][0]["ready"] = False
            mf_path.write_text(json.dumps(mf))
            re_res = retranscribe_item(pdir, cfg, diarize="off", reuse_transcript=True)
            self.assertTrue(re_res["source"]["ready"])
            self.assertEqual(run_cli("check", pdir, env=env)["status"], "ok")

    def test_round4_rollback_through_save_and_partial_restore(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            ws = tmp / "local"
            env = {"SUMMARIZER_CONFIG": str(tmp / "cfg.toml")}
            cfg = load_config()
            vid = make_video(tmp / "r4rb.mkv", duration=2.0)
            srt = tmp / "r4rb.srt"
            srt.write_text("1\n00:00:00,000 --> 00:00:01,500\nSPEAKER_00: Original.\n")
            ing = run_cli("ingest", vid, "--workspace", ws, "--slug", "r4-rollback", "--subtitles", srt, env=env)
            rdir = Path(ing["directory"])
            orig_arch = (rdir / ing["archive"]).read_bytes()
            orig_srt = (rdir / ing["subtitles"]).read_bytes()
            orig_txt = (rdir / ing["transcript"]).read_bytes()
            orig_mf = (rdir / "manifest.json").read_text()

            # 1. item.save() failure in relabel_item_speakers rolls back all durable files and manifest.
            with patch.object(Item, "save", side_effect=OSError("save failed")):
                with self.assertRaises(OSError):
                    relabel_item_speakers(rdir, {"SPEAKER_00": "Alice"})
            self.assertEqual((rdir / ing["archive"]).read_bytes(), orig_arch)
            self.assertEqual((rdir / ing["subtitles"]).read_bytes(), orig_srt)
            self.assertEqual((rdir / ing["transcript"]).read_bytes(), orig_txt)
            self.assertEqual((rdir / "manifest.json").read_text(), orig_mf)
            self.assertEqual(run_cli("check", rdir, env=env)["status"], "ok")

            # 2. item.save() failure in retranscribe_item also rolls back cleanly.
            with patch.object(Item, "save", side_effect=OSError("save failed")):
                with self.assertRaises(OSError):
                    retranscribe_item(rdir, cfg, diarize="off", reuse_transcript=True)
            self.assertEqual((rdir / ing["archive"]).read_bytes(), orig_arch)
            self.assertEqual((rdir / "manifest.json").read_text(), orig_mf)
            self.assertEqual(run_cli("check", rdir, env=env)["status"], "ok")

            # 3. Partial restore failure keeps the un-restored backup while still restoring SRT and transcript.
            real_replace = os.replace
            target_arch = rdir / ing["archive"]
            target_txt = rdir / ing["transcript"]

            def fail_txt_and_arch_restore(src_p, dst_p):
                if Path(dst_p) == target_txt and Path(src_p).name.startswith(".tmp-"):
                    raise OSError("txt replace fail")
                if Path(dst_p) == target_arch and Path(src_p).name.startswith(".bak-"):
                    raise OSError("arch restore fail")
                return real_replace(src_p, dst_p)

            with Item.open(rdir, readonly=False) as item:
                with patch("summarizer.media.os.replace", side_effect=fail_txt_and_arch_restore):
                    with self.assertRaises(OSError):
                        _finalize_media_transcript(item, target_arch, [Cue(0, 1500, "New text.")], ident=ing["id"], out_dir=rdir)
            self.assertEqual((rdir / ing["subtitles"]).read_bytes(), orig_srt)
            self.assertEqual((rdir / ing["transcript"]).read_bytes(), orig_txt)
            retained = list(rdir.glob(f".bak-{ing['id']}-*"))
            self.assertEqual(len(retained), 1)
            self.assertTrue(retained[0].name.endswith(target_arch.suffix))
            self.assertEqual(retained[0].read_bytes(), orig_arch)

    def test_round4_epub_boundaries_speakers_and_optimize_input_guard(self) -> None:
        # 1. Offset-zero end anchor returns empty; duplicate consecutive anchors skip to next distinct anchor.
        self.assertEqual(_slice_xhtml_fragment('<h1 id="next">Next</h1><p>Body</p>', None, "next"), "")
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            ep = tmp / "dup_anchor.epub"
            with zipfile.ZipFile(ep, "w") as zf:
                zf.writestr("mimetype", "application/epub+zip")
                zf.writestr("META-INF/container.xml", '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
                zf.writestr("content.opf", '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Dup</dc:title></metadata><manifest><item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/><item id="s" href="s.xhtml" media-type="application/xhtml+xml"/></manifest><spine><itemref idref="s"/></spine></package>')
                zf.writestr("nav.xhtml", '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"><body><nav epub:type="toc"><ol><li><a href="s.xhtml#a">A1</a></li><li><a href="s.xhtml#a">A2</a></li><li><a href="s.xhtml#b">B</a></li></ol></nav></body></html>')
                zf.writestr("s.xhtml", '<html><body><h1 id="a">A</h1><p>Alpha body.</p><h1 id="b">B</h1><p>Beta body.</p></body></html>')
            ch1 = extract_epub_chapter(ep, chapter=1)
            ch2 = extract_epub_chapter(ep, chapter=2)
            self.assertIn("Alpha body", ch1["text"])
            self.assertNotIn("Beta body", ch1["text"])
            self.assertIn("Alpha body", ch2["text"])
            self.assertNotIn("Beta body", ch2["text"])

            # 2. Speaker validation and SRT parsing parity.
            for bad in ("Step 1", "Step1", "Step2", "Note 3"):
                with self.assertRaises(SummarizerError):
                    validate_speaker_name(bad)
                parsed_bad = parse_srt(f"1\n00:00:00,000 --> 00:00:01,000\n{bad}: Content.\n")
                self.assertIsNone(parsed_bad[0].speaker)
            for good in ("Speaker1", "Speaker 1", "Dr. Lee"):
                self.assertEqual(validate_speaker_name(good), good)
                parsed_good = parse_srt(f"1\n00:00:00,000 --> 00:00:01,000\n{good}: Content.\n")
                self.assertEqual(parsed_good[0].speaker, good)

            # 3. optimize_images refuses overwriting another input image.
            d_in = tmp / "i"; d_in.mkdir()
            d_out = tmp / "o"; d_out.mkdir()
            img1 = make_image(d_in / "a.png", color="green", size="16x16")
            img2 = make_image(d_out / "a.png", color="red", size="16x16")
            orig2 = img2.read_bytes()
            with self.assertRaises(SummarizerError):
                optimize_images([img1, img2], d_out)
            self.assertEqual(img2.read_bytes(), orig2)

    def test_round5_html_entities_nested_secrets_akamai_and_no_prose_false_positives(self) -> None:
        self.assertEqual(sanitize_public_url("https://e.com/a?token&equals;SECRET"), "https://e.com/a")
        self.assertEqual(sanitize_public_url("https://e.com/a%3Bb"), "https://e.com/a%3Bb")
        self.assertIsNone(sanitize_public_url("https://proxy.com/https%3A%2F%2Fe.com%2Fa%3Ftoken%3DSECRET"))
        self.assertEqual(sanitize_public_url("https://e.com/login?next=%2Fcb%3Ftoken%3DSECRET&ok=1"), "https://e.com/login?ok=1")
        self.assertEqual(sanitize_public_url("https://e.com/#/r%3Fsig%3DSECRET"), "https://e.com/")
        self.assertIsNone(sanitize_public_url("https://web.archive.org/web/1/https://u:SECRET@e.com/a"))

        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            gdir = tmp / "gist-r5"
            gdir.mkdir()
            secret_cases = [
                ("ent_colon.md", "SECRET", "https&colon;//u:SECRET@e.com/a\n"),
                ("ent_commat.md", "SECRET", "https://u&colon;SECRET&commat;e.com/a\n"),
                ("ent_nl.md", "SECRET", '<a href="https://e.com/a?to&NewLine;ken=SECRET">x</a>\n'),
                ("next_enc.md", "SECRET", "https://e.com/login?next=%2Fcb%3Ftoken%3DSECRET\n"),
                ("proxy_enc.md", "SECRET", "https://proxy.com/https%3A%2F%2Fe.com%2Fa%3Ftoken%3DSECRET\n"),
                ("wayback.md", "SECRET", "https://web.archive.org/web/1/https://u:SECRET@e.com/a\n"),
                ("frag_enc.md", "SECRET", "https://e.com/#/r%3Fsig%3DSECRET\n"),
                ("schemeless_nested.md", "SECRET", "https://e.com/?u=e.com%2Fa%3Fsig%3DSECRET\n"),
                ("hdntl_q.md", "SECRET", "https://e.com/m.m3u8?hdntl=exp=1~acl=/*~hmac=SECRET\n"),
                ("hdntl_p.md", "SECRET", "https://e.com/hdntl=exp=1~acl=/*~hmac=SECRET/m.m3u8\n"),
                ("path_only.md", "SECRET", "https://e.com/a/token=SECRET/b\n"),
                ("sessid.md", "SECRET", "https://e.com/a?sessid=SECRET\n"),
                ("session_key.md", "SECRET", "https://e.com/a?session_key=SECRET\n"),
                ("consumer_key.md", "SECRET", "https://e.com/a?consumer_key=SECRET\n"),
                ("account_key.md", "SECRET", "https://e.com/a?account_key=SECRET\n"),
                ("license_key.md", "SECRET", "https://e.com/a?license_key=SECRET\n"),
                ("auth_code.md", "SECRET", "https://e.com/a?auth_code=SECRET\n"),
                ("passphrase.md", "SECRET", "https://e.com/a?passphrase=SECRET\n"),
                ("passcode.md", "SECRET", "https://e.com/a?passcode=SECRET\n"),
                ("pw.md", "SECRET", "https://e.com/a?pw=SECRET\n"),
                ("bearer.md", "SECRET", "https://e.com/a?bearer=SECRET\n"),
                ("otp.md", "SECRET", "https://e.com/a?otp=SECRET\n"),
                ("user_pass.md", "SECRET", "https://e.com/a?user[pass]=SECRET\n"),
                ("api_space.md", "SECRET", "https://e.com/a?api%20key=SECRET\n"),
                ("triple_slash.md", "SECRET", "https:///u:SECRET@e.com/a\n"),
                ("no_slash.md", "SECRET", "https:u:SECRET@e.com/a\n"),
                ("poster_nl.md", "SECRET", '<video poster="https://e.com/a?x=1&\ntoken=SECRET"></video>\n'),
                ("enc_local1.md", "SECRET", "![x](%2F%2Fe.com%2Fa%3Ftoken%3DSECRET)\n"),
                ("enc_local2.md", "SECRET", "![x](https:e.com/a%3Ftoken%3DSECRET)\n"),
            ]
            for fname, secret_val, body in secret_cases:
                note = gdir / fname
                note.write_text("# T\n\n" + body)
                with self.assertRaises((SummarizerError, ValueError), msg=fname) as ctx:
                    adapt_for_gist(note, gdir)
                self.assertNotIn(secret_val, str(ctx.exception), fname)

            # Long numeric entity and lone surrogate must not crash or break UTF-8.
            ent_safe = gdir / "ent_safe.md"
            ent_safe.write_text("# T\n\nSafe &#" + "1" * 5000 + "; and &#xD800;\n")
            rendered_safe, _, _ = adapt_for_gist(ent_safe, gdir)
            rendered_safe.encode("utf-8")

            # Technical prose without URLs must NOT trigger false positives.
            prose_ok = gdir / "prose_ok.md"
            prose_ok.write_text("# T\n\nUse `int x;key=5`, `cmd;TOKEN=$(x)`, and a&nbsp;key=value.\n")
            rendered_prose, _, _ = adapt_for_gist(prose_ok, gdir)
            self.assertIn("int x;key=5", rendered_prose)

    def test_round5_non_destructive_retry_verified_retranscribe_and_pending_meta(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            ws = tmp / "local"
            env = {"SUMMARIZER_CONFIG": str(tmp / "cfg.toml"), "SUMMARIZER_ALLOW_PRIVATE_NET": "1"}
            cfg = load_config()

            # 1. Valid legacy pending archive survives offline failed retry untouched.
            leg_dir = ws / "summaries" / "leg-keep"
            leg_dir.mkdir(parents=True)
            valid_aud = make_audio(tmp / "valid.mka", duration=2.0)
            orig_bytes = valid_aud.read_bytes()
            kept_arch = leg_dir / "ep1-old.mka"
            kept_arch.write_bytes(orig_bytes)
            feed_url = "https://example.invalid/feed.xml"
            feed_dig = canonical_source_digest(feed_url)
            (leg_dir / "manifest.json").write_text(json.dumps({
                "version": 1, "kind": "podcast", "slug": "leg-keep", "ready": False, "files": {},
                "sources": [{
                    "id": "ep1-old", "kind": "podcast", "source": f"podcast:ep1-old",
                    "source_digest": feed_dig, "episode_guid": "ep1",
                    "archive": "ep1-old.mka", "ready": False,
                }],
            }))
            ep_offline = {"title": "Ep", "guid": "ep1", "audio_url": "http://127.0.0.1:9/missing.mp3"}
            with patch.dict(os.environ, {"SUMMARIZER_ALLOW_PRIVATE_NET": "1"}):
                with Item.open(leg_dir, readonly=False) as leg_item:
                    with self.assertRaises(Exception):
                        acquire_media(leg_item, cfg, source=feed_url, audio_only=True, feed_episode=ep_offline)
            self.assertTrue(kept_arch.is_file())
            self.assertEqual(kept_arch.read_bytes(), orig_bytes)

            # 2. Previously verified archive survives transient ffprobe failure + offline retry untouched.
            mf = json.loads((leg_dir / "manifest.json").read_text())
            mf["sources"][0]["archive_verified"] = True
            (leg_dir / "manifest.json").write_text(json.dumps(mf))
            with patch.dict(os.environ, {"SUMMARIZER_ALLOW_PRIVATE_NET": "1"}):
                with patch("summarizer.media.verify_archive", side_effect=SummarizerError("ffprobe unavailable")):
                    with Item.open(leg_dir, readonly=False) as leg_item:
                        with self.assertRaises(Exception):
                            acquire_media(leg_item, cfg, source=feed_url, audio_only=True, feed_episode=ep_offline)
            self.assertTrue(kept_arch.is_file())
            self.assertEqual(kept_arch.read_bytes(), orig_bytes)

            # 3. Unverified pending archive is refused by retranscribe_item.
            mf["sources"][0]["archive_verified"] = False
            (leg_dir / "manifest.json").write_text(json.dumps(mf))
            with self.assertRaises(SummarizerError):
                retranscribe_item(leg_dir, cfg, diarize="off")

            # 4. Real interrupted podcast ingest (missing sidecar after remux) recovers via retranscribe and passes check.
            aud = make_audio(tmp / "real_pod.mp3", duration=2.0)
            missing_srt = tmp / "does_not_exist.srt"
            run_cli("ingest", aud, "--workspace", ws, "--kind", "podcast", "--slug", "real-interrupted", "--subtitles", missing_srt, ok=False, env=env)
            idir = ws / "summaries" / "real-interrupted"
            run_cli("check", idir, ok=False, env=env)
            fake_whisper = tmp / "whisper-cli"
            fake_whisper.write_text(
                f"#!{sys.executable}\n"
                "import sys\nfrom pathlib import Path\n"
                "args = sys.argv[1:]\n"
                "Path(args[args.index('-of') + 1] + '.srt').write_text('1\\n00:00:00,000 --> 00:00:01,500\\nRecovered ASR.\\n')\n"
            )
            fake_whisper.chmod(0o755)
            model = tmp / "m.bin"
            model.write_bytes(b"fake")
            run_cli("transcribe", idir, "--model", model, "--diarize", "off", env={**env, "PATH": str(tmp) + os.pathsep + os.environ["PATH"]})
            self.assertEqual(run_cli("check", idir, env=env)["status"], "ok")

    def test_round5_diarization_rollback_backup_preservation_and_legacy_feeds(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            ws = tmp / "local"
            env = {"SUMMARIZER_CONFIG": str(tmp / "cfg.toml")}
            cfg = load_config()
            vid = make_video(tmp / "r5rb.mkv", duration=2.0)
            srt = tmp / "r5rb.srt"
            srt.write_text("1\n00:00:00,000 --> 00:00:01,500\nSPEAKER_00: Original.\n")
            ing = run_cli("ingest", vid, "--workspace", ws, "--slug", "r5-rollback", "--subtitles", srt, env=env)
            rdir = Path(ing["directory"])
            arch = rdir / ing["archive"]
            orig_arch = arch.read_bytes()
            diar_file = rdir / "diarization.json"
            diar_file.write_text('[{"start_ms": 0, "end_ms": 1500, "speaker": "OLD"}]\n')
            with Item.open(rdir, readonly=False) as item:
                item.record(diar_file)
                item.data["sources"][0]["diarization"] = "diarization.json"
                item.save()
            orig_diar = diar_file.read_bytes()

            # 1. Failed item.save() rolls back staged diarization.json cleanly.
            staged_diar = tmp / "new_diar.json"
            staged_diar.write_text('[{"start_ms": 0, "end_ms": 1500, "speaker": "NEW"}]\n')
            with patch.object(Item, "save", side_effect=OSError("disk full")):
                with Item.open(rdir, readonly=False) as item:
                    with self.assertRaises(OSError):
                        _finalize_media_transcript(
                            item, arch, [Cue(0, 1500, "Updated.", "NEW")],
                            ident=ing["id"], out_dir=rdir, staged_diar=staged_diar,
                            diar_out=diar_file,
                            on_commit=lambda *_: item.save(),
                        )
            self.assertEqual(diar_file.read_bytes(), orig_diar)
            self.assertEqual(run_cli("check", rdir, env=env)["status"], "ok")

            # 2. Two consecutive failed rollback attempts preserve the first recovery backup; KeyboardInterrupt keeps backups.
            real_replace = os.replace
            target_txt = rdir / ing["transcript"]

            def fail_txt_and_arch_restore(src_p, dst_p):
                if Path(dst_p) == target_txt and Path(src_p).name.startswith(".tmp-"):
                    raise OSError("txt fail")
                if Path(dst_p) == arch and Path(src_p).name.startswith(".bak-"):
                    raise OSError("arch restore fail")
                return real_replace(src_p, dst_p)

            with Item.open(rdir, readonly=False) as item:
                with patch("summarizer.media.os.replace", side_effect=fail_txt_and_arch_restore):
                    with self.assertRaises(OSError) as ctx1:
                        _finalize_media_transcript(item, arch, [Cue(0, 1500, "Try 1.")], ident=ing["id"], out_dir=rdir)
            first_baks = list(rdir.glob(f".bak-{ing['id']}-*{arch.suffix}"))
            self.assertEqual(len(first_baks), 1)
            self.assertEqual(first_baks[0].read_bytes(), orig_arch)
            self.assertTrue(any("Retained recovery backup" in n for n in getattr(ctx1.exception, "__notes__", [])))
            after_try1 = arch.read_bytes()

            # Second failed run reaches backup creation and MUST retain BOTH transactions' recovery backups!
            with Item.open(rdir, readonly=False) as item:
                with patch("summarizer.media.os.replace", side_effect=fail_txt_and_arch_restore):
                    with self.assertRaises(OSError):
                        _finalize_media_transcript(item, arch, [Cue(0, 1500, "Try 2.")], ident=ing["id"], out_dir=rdir)
            both_baks = list(rdir.glob(f".bak-{ing['id']}-*{arch.suffix}"))
            self.assertEqual(len(both_baks), 2)
            self.assertIn(first_baks[0], both_baks)
            self.assertEqual(first_baks[0].read_bytes(), orig_arch)
            second_bak = next(b for b in both_baks if b != first_baks[0])
            self.assertEqual(second_bak.read_bytes(), after_try1)
            for b in both_baks:
                b.unlink()

            def interrupt_restore(src_p, dst_p):
                if Path(dst_p) == target_txt and Path(src_p).name.startswith(".tmp-"):
                    raise OSError("txt fail")
                if Path(dst_p) == arch and Path(src_p).name.startswith(".bak-"):
                    raise KeyboardInterrupt("ctrl-c")
                return real_replace(src_p, dst_p)

            with Item.open(rdir, readonly=False) as item:
                with patch("summarizer.media.os.replace", side_effect=interrupt_restore):
                    with self.assertRaises(KeyboardInterrupt):
                        _finalize_media_transcript(item, arch, [Cue(0, 1500, "Try 3.")], ident=ing["id"], out_dir=rdir)
            ki_baks = list(rdir.glob(f".bak-{ing['id']}-*{arch.suffix}"))
            self.assertTrue(ki_baks)

            # 3. Digest-free unsigned legacy entry must NOT match distinct private feeds with differing query tokens.
            leg_unsigned = {"id": "p-u", "kind": "podcast", "episode_guid": "ep1", "source": "https://example.com/feed.xml"}
            self.assertFalse(
                source_matches_identity(
                    leg_unsigned,
                    source="https://example.com/feed.xml?token=A",
                    source_digest=canonical_source_digest("https://example.com/feed.xml?token=A"),
                    feed_digest=canonical_source_digest("https://example.com/feed.xml?token=A"),
                    episode_guid="ep1",
                )
            )
            # Legacy c98d0d4 relative-path local feed matches same relative feed.xml input.
            leg_rel = {
                "id": "rel-ep", "kind": "podcast", "episode_guid": "ep1",
                "source": "podcast:rel-ep", "source_digest": sha256_text("feed.xml", 32),
            }
            self.assertTrue(
                source_matches_identity(
                    leg_rel, source="feed.xml",
                    source_digest=canonical_source_digest("feed.xml"),
                    feed_digest=canonical_source_digest("feed.xml"),
                    episode_guid="ep1",
                )
            )
            self.assertFalse(
                source_matches_identity(
                    leg_rel, source="other-feed.xml",
                    source_digest=canonical_source_digest("other-feed.xml"),
                    feed_digest=canonical_source_digest("other-feed.xml"),
                    episode_guid="ep1",
                )
            )

    def test_round5_samefile_optimize_and_epub_dual_anchor(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            d_in = tmp / "i"; d_in.mkdir()
            d_out = tmp / "o"; d_out.mkdir()
            img_a = make_image(d_in / "a.png", color="green", size="16x16")
            img_b = make_image(d_out / "B.png", color="red", size="16x16")
            orig_b = img_b.read_bytes()
            # Case-alias collision on case-insensitive FS must be refused (on case-sensitive FS, b.png != B.png).
            if (d_out / "b.png").exists() and os.path.samefile(d_out / "b.png", img_b):
                with self.assertRaises(SummarizerError):
                    optimize_images([img_a, img_b], d_out, names=["b.png", "out.png"])
                self.assertEqual(img_b.read_bytes(), orig_b)

            # Hard-link collision must always be refused regardless of FS case sensitivity.
            hard = d_out / "linked.png"
            os.link(img_b, hard)
            with self.assertRaises(SummarizerError):
                optimize_images([img_a, img_b], d_out, names=["linked.png", "out.png"])
            self.assertEqual(img_b.read_bytes(), orig_b)

            # Intentional same-file in-place optimization succeeds cleanly.
            solo = make_image(d_out / "solo.png", color="blue", size="20x20")
            res = optimize_images([solo], d_out)
            self.assertEqual(len(res), 1)
            self.assertTrue(solo.is_file() and solo.stat().st_size > 0)

            # EPUB dual anchors on one element (<h1 id="a" name="b">) must not return empty chapter 1.
            ep = tmp / "dual_anchor.epub"
            with zipfile.ZipFile(ep, "w") as zf:
                zf.writestr("mimetype", "application/epub+zip")
                zf.writestr("META-INF/container.xml", '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
                zf.writestr("content.opf", '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Dual</dc:title></metadata><manifest><item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/><item id="s" href="s.xhtml" media-type="application/xhtml+xml"/></manifest><spine><itemref idref="s"/></spine></package>')
                zf.writestr("nav.xhtml", '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"><body><nav epub:type="toc"><ol><li><a href="s.xhtml#a">A</a></li><li><a href="s.xhtml#b">B</a></li><li><a href="s.xhtml#c">C</a></li></ol></nav></body></html>')
                zf.writestr("s.xhtml", '<html><body><h1 id="a" name="b">Title</h1><p>Body text.</p><h1 id="c">Next</h1><p>Later text.</p></body></html>')
            ch1 = extract_epub_chapter(ep, chapter=1)
            self.assertIn("Body text", ch1["text"])
            self.assertNotIn("Later text", ch1["text"])

    def test_round6_security_regressions_and_compound_names(self) -> None:
        import time

        # 20,000 repeated `](` must run linearly in well under 0.5s.
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            gdir = tmp / "gist-r6"
            gdir.mkdir()
            mal = gdir / "many_md.md"
            mal.write_text("# T\n\n" + "](" * 20000 + "\n")
            t0 = time.monotonic()
            adapt_for_gist(mal, gdir)
            self.assertLess(time.monotonic() - t0, 0.5)

            # Nested // and ftp:// credentials stripped by sanitize_public_url too.
            for raw_u in (
                "https://e.com/login?next=//u:SECRET@e.com/a",
                "https://e.com/login?next=%2F%2Fu%3ASECRET%40e.com%2Fa",
                "https://e.com/login?next=ftp://u:SECRET@e.com/a",
            ):
                san = sanitize_public_url(raw_u)
                self.assertNotIn("SECRET", san or "")

            cases = [
                ("empty_user_bare.md", "SECRET", "https://:SECRET@e.com/repo.git\n"),
                ("empty_user_angle.md", "SECRET", "<https://:SECRET@e.com/repo.git>\n"),
                ("empty_user_href.md", "SECRET", '<a href="https://:SECRET@e.com/repo.git">x</a>\n'),
                ("empty_user_ref.md", "SECRET", "[r]: https://:SECRET@e.com/repo.git\n"),
                ("dollar_user.md", "SECRET", "`git clone https://$oauth:SECRET@e.com/r.git`\n"),
                ("underscore_user.md", "SECRET", "https://_json_key:SECRET@gcr.io/x\n"),
                ("pct_user.md", "SECRET", "https://%40me:SECRET@e.com/x\n"),
                ("nested_proto_rel.md", "SECRET", "https://e.com/login?next=//u:SECRET@e.com/a\n"),
                ("nested_proto_enc.md", "SECRET", "https://e.com/login?next=%2F%2Fu%3ASECRET%40e.com%2Fa\n"),
                ("nested_ftp.md", "SECRET", "https://e.com/login?next=ftp://u:SECRET@e.com/a\n"),
                ("www_q.md", "SECRET", "www.e.com/a?token=SECRET\n"),
                ("rel_href.md", "SECRET", '<a href="/cb?access_token=SECRET">cb</a>\n'),
                ("rel_ref.md", "SECRET", "[a]: /cb?token=SECRET\n"),
                ("curl_schemeless.md", "SECRET", "curl e.com/a?api_key=SECRET\n"),
                ("get_rel.md", "SECRET", "`GET /v1/x?api_key=SECRET`\n"),
                ("user_pass.md", "SECRET", "https://e.com/a?user_pass=SECRET\n"),
                ("db_pwd.md", "SECRET", "https://e.com/a?db_pwd=SECRET\n"),
                ("x_auth.md", "SECRET", "https://e.com/a?x-auth=SECRET\n"),
                ("my_auth.md", "SECRET", "https://e.com/a?my_auth=SECRET\n"),
                ("private_sig.md", "SECRET", "https://e.com/a?private_sig=SECRET\n"),
                ("oauth.md", "SECRET", "https://e.com/a?oauth=SECRET\n"),
                ("ticket.md", "SECRET", "https://e.com/a?ticket=SECRET\n"),
                ("saml.md", "SECRET", "https://e.com/a?SAMLResponse=SECRET\n"),
                ("contained_leak.md", "SECRET", "![x](../cb%3Ftoken%3DSECRET)\n"),
            ]
            for fname, secret_val, body in cases:
                note = gdir / fname
                note.write_text("# T\n\n" + body)
                with self.assertRaises((SummarizerError, ValueError), msg=fname) as ctx:
                    adapt_for_gist(note, gdir)
                self.assertNotIn(secret_val, str(ctx.exception), fname)

            # Prose with `;key=5` on the same line as an ordinary link must NOT be blocked.
            mixed_ok = gdir / "mixed_ok.md"
            mixed_ok.write_text("# T\n\nUse `int x;key=5`; see https://e.com/a\n")
            rendered, _, _ = adapt_for_gist(mixed_ok, gdir)
            self.assertIn("int x;key=5", rendered)

    def test_round6_visuals_unique_temp_and_hardlink_safety(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            d_out = tmp / "out"; d_out.mkdir()
            img_a = make_image(d_out / "a.png", color="green", size="16x16")
            img_tmp = make_image(d_out / ".tmp-opt-a.png", color="red", size="16x16")
            orig_tmp = img_tmp.read_bytes()

            # 1. Forced encoder failure leaves .tmp-opt-a.png untouched.
            with patch("summarizer.visuals.run_cmd", side_effect=SummarizerError("encode failed")):
                with self.assertRaises(SummarizerError):
                    optimize_images([img_a, img_tmp], d_out, names=["a.png", "b.png"])
            self.assertTrue(img_tmp.is_file())
            self.assertEqual(img_tmp.read_bytes(), orig_tmp)

            # 2. Successful optimization preserves both outputs.
            outs = optimize_images([img_a, img_tmp], d_out, names=["a.png", "b.png"])
            self.assertEqual(len(outs), 2)
            self.assertTrue(all(p.is_file() and p.stat().st_size > 0 for p in outs))

            # 3. Output hard-linked to an outside file leaves outside file bytes untouched.
            outside = tmp / "outside.png"
            make_image(outside, color="blue", size="16x16")
            orig_outside = outside.read_bytes()
            linked_dest = d_out / "linked_out.png"
            os.link(outside, linked_dest)
            src = make_image(tmp / "src.png", color="yellow", size="20x20")
            optimize_images([src], d_out, names=["linked_out.png"])
            self.assertEqual(outside.read_bytes(), orig_outside)

            # 4. Two outputs pointing to the same existing file on disk are refused.
            dup1 = d_out / "dup1.png"
            dup2 = d_out / "dup2.png"
            make_image(dup1, color="purple", size="16x16")
            os.link(dup1, dup2)
            with self.assertRaises(SummarizerError):
                optimize_images([src, img_a], d_out, names=["dup1.png", "dup2.png"])

    def test_round6_media_duration_pending_fingerprint_meta_diarization_cli_notes_and_epub(self) -> None:
        from summarizer.cli import main as cli_main
        import io
        from contextlib import redirect_stdout

        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            ws = tmp / "local"
            env = {"SUMMARIZER_CONFIG": str(tmp / "cfg.toml"), "SUMMARIZER_ALLOW_PRIVATE_NET": "1"}
            cfg = load_config()

            # 1. Zero/missing/NaN duration on candidate replacement fails BEFORE os.replace.
            leg_dir = ws / "summaries" / "dur-guard"
            leg_dir.mkdir(parents=True)
            orig_aud = make_audio(tmp / "orig.mka", duration=2.0)
            orig_bytes = orig_aud.read_bytes()
            arch_p = leg_dir / "ep1-d.mka"
            arch_p.write_bytes(orig_bytes)
            feed_url = "https://example.invalid/dur.xml"
            feed_dig = canonical_source_digest(feed_url)
            orig_mf = json.dumps({
                "version": 1, "kind": "podcast", "slug": "dur-guard", "ready": False, "files": {},
                "sources": [{
                    "id": "ep1-d", "kind": "podcast", "source": "podcast:ep1-d",
                    "source_digest": feed_dig, "episode_guid": "ep1",
                    "archive": "ep1-d.mka", "archive_verified": False, "ready": False,
                }],
            })
            (leg_dir / "manifest.json").write_text(orig_mf)
            site = tmp / "dur-site"; site.mkdir()
            make_audio(site / "rep.mp3", duration=2.0)
            with patch.dict(os.environ, {"SUMMARIZER_ALLOW_PRIVATE_NET": "1"}):
                with LocalServer(site) as srv:
                    ep = {"title": "E", "guid": "ep1", "audio_url": f"{srv.url}/rep.mp3"}
                    for bad_fmt in ({}, {"duration": "0"}, {"duration": "nan"}):
                        fake_info = {"format": {"format_name": "matroska", **bad_fmt}, "streams": [{"codec_type": "audio"}]}
                        with patch("summarizer.media.verify_archive", return_value=fake_info):
                            with Item.open(leg_dir, readonly=False) as item:
                                with self.assertRaises(SummarizerError):
                                    acquire_media(item, cfg, source=feed_url, audio_only=True, feed_episode=ep)
                        self.assertEqual(arch_p.read_bytes(), orig_bytes)
                        self.assertEqual((leg_dir / "manifest.json").read_text(), orig_mf)

            # 2. Swapping a verified pending archive with different bytes causes retranscribe_item to reject.
            aud = make_audio(tmp / "p_swap.mp3", duration=2.0)
            run_cli("ingest", aud, "--workspace", ws, "--kind", "podcast", "--slug", "swap-guard", "--subtitles", tmp / "missing.srt", ok=False, env=env)
            sdir = ws / "summaries" / "swap-guard"
            smf = json.loads((sdir / "manifest.json").read_text())
            s_arch = sdir / smf["sources"][0]["archive"]
            s_orig = s_arch.read_bytes()
            other_aud = make_audio(tmp / "other.mka", duration=4.0)
            s_arch.write_bytes(other_aud.read_bytes())
            with self.assertRaises(SummarizerError):
                retranscribe_item(sdir, cfg, diarize="off")
            s_arch.write_bytes(s_orig)

            # 3. Offline retry after interrupted RSS ingest preserves .meta.json duration/fingerprint -> retranscribe + check --deep pass.
            meta_p = sdir / smf["sources"][0]["metadata_file"]
            meta_before = meta_p.read_bytes()
            with patch.dict(os.environ, {"SUMMARIZER_ALLOW_PRIVATE_NET": "1"}):
                with patch("summarizer.media.verify_archive", side_effect=SummarizerError("probe down")):
                    with Item.open(sdir, readonly=False) as item:
                        with self.assertRaises(Exception):
                            acquire_media(item, cfg, source=str(aud), source_id=smf["sources"][0]["id"], audio_only=True)
            self.assertEqual(meta_p.read_bytes(), meta_before)
            fake_whisper = tmp / "whisper-cli"
            fake_whisper.write_text(
                f"#!{sys.executable}\n"
                "import sys\nfrom pathlib import Path\n"
                "args = sys.argv[1:]\n"
                "Path(args[args.index('-of') + 1] + '.srt').write_text('1\\n00:00:00,000 --> 00:00:01,500\\nRecovered.\\n')\n"
            )
            fake_whisper.chmod(0o755)
            model = tmp / "m.bin"; model.write_bytes(b"fake")
            run_cli("transcribe", sdir, "--model", model, "--diarize", "off", env={**env, "PATH": str(tmp) + os.pathsep + os.environ["PATH"]})
            self.assertEqual(run_cli("check", sdir, "--deep", env=env)["status"], "ok")

            # 4. Per-source diarization artifact: two sources under one slug never overwrite each other.
            d1_dir = ws / "summaries" / "two-diar"
            d1_dir.mkdir(parents=True)
            srt_a = tmp / "a.srt"; srt_a.write_text("1\n00:00:00,000 --> 00:00:01,500\nHi A.\n")
            srt_b = tmp / "b.srt"; srt_b.write_text("1\n00:00:00,000 --> 00:00:01,500\nHi B.\n")
            (d1_dir / "manifest.json").write_text(json.dumps({"version": 1, "kind": "podcast", "slug": "two-diar", "ready": False, "sources": [], "files": {}}))
            fake_diar_a = tmp / "diar_a.json"; fake_diar_a.write_text('[{"start_ms":0,"end_ms":1500,"speaker":"Alice"}]')
            fake_diar_b = tmp / "diar_b.json"; fake_diar_b.write_text('[{"start_ms":0,"end_ms":1500,"speaker":"Bob"}]')
            from summarizer.asr import DiarizeSegment
            with patch("summarizer.media.diarize_audio", return_value=[DiarizeSegment(0, 1500, "Alice")]):
                with Item.open(d1_dir, readonly=False) as item:
                    src_a = acquire_media(item, cfg, source=str(aud), source_id="ep-a", audio_only=True, subtitles=srt_a, diarize="sherpa-onnx")
            with patch("summarizer.media.diarize_audio", return_value=[DiarizeSegment(0, 1500, "Bob")]):
                with Item.open(d1_dir, readonly=False) as item:
                    src_b = acquire_media(item, cfg, source=str(other_aud), source_id="ep-b", audio_only=True, subtitles=srt_b, diarize="sherpa-onnx")
            self.assertNotEqual(src_a["diarization"], src_b["diarization"])
            self.assertIn("Alice", (d1_dir / src_a["diarization"]).read_text())
            self.assertIn("Bob", (d1_dir / src_b["diarization"]).read_text())
            self.assertEqual(run_cli("check", d1_dir, "--deep", env=env)["status"], "ok")

            # 5. CLI blocked JSON surfaces retained recovery backup notes.
            vid = make_video(tmp / "cli_note.mkv", duration=2.0)
            srt = tmp / "cli_note.srt"; srt.write_text("1\n00:00:00,000 --> 00:00:01,500\nSPEAKER_00: Hi.\n")
            ing = run_cli("ingest", vid, "--workspace", ws, "--slug", "cli-note", "--subtitles", srt, env=env)
            cdir = Path(ing["directory"])
            c_arch = cdir / ing["archive"]
            c_txt = cdir / ing["transcript"]
            real_replace = os.replace

            def fail_cli_restore(src_p, dst_p):
                if Path(dst_p) == c_txt and Path(src_p).name.startswith(".tmp-"):
                    raise OSError("txt fail")
                if Path(dst_p) == c_arch and Path(src_p).name.startswith(".bak-"):
                    raise OSError("arch restore fail")
                return real_replace(src_p, dst_p)

            buf = io.StringIO()
            with patch("summarizer.media.os.replace", side_effect=fail_cli_restore), redirect_stdout(buf):
                rc = cli_main(["speakers", str(cdir), "SPEAKER_00=Alice"])
            self.assertEqual(rc, 1)
            payload = json.loads(buf.getvalue())
            self.assertIn("notes", payload)
            self.assertIn("Retained recovery backup", payload["error"])

            # 6. Dual-anchor heading followed by continuation in next spine file keeps full continuation for both TOC entries.
            ep_cont = tmp / "dual_cont.epub"
            with zipfile.ZipFile(ep_cont, "w") as zf:
                zf.writestr("mimetype", "application/epub+zip")
                zf.writestr("META-INF/container.xml", '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
                zf.writestr("content.opf", '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>DualCont</dc:title></metadata><manifest><item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/><item id="s1" href="s1.xhtml" media-type="application/xhtml+xml"/><item id="s2" href="s2.xhtml" media-type="application/xhtml+xml"/></manifest><spine><itemref idref="s1"/><itemref idref="s2"/></spine></package>')
                zf.writestr("nav.xhtml", '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"><body><nav epub:type="toc"><ol><li><a href="s1.xhtml#a">A</a></li><li><a href="s1.xhtml#b">B</a></li><li><a href="s2.xhtml#next">Next</a></li></ol></nav></body></html>')
                zf.writestr("s1.xhtml", '<html><body><h1 id="a" name="b">Title</h1><p>Start part.</p></body></html>')
                zf.writestr("s2.xhtml", '<html><body><p>Continued part.</p><h1 id="next">Next</h1><p>Next chapter body.</p></body></html>')
            c1 = extract_epub_chapter(ep_cont, chapter=1)
            c2 = extract_epub_chapter(ep_cont, chapter=2)
            for res in (c1, c2):
                self.assertIn("Start part", res["text"])
                self.assertIn("Continued part", res["text"])
                self.assertNotIn("Next chapter body", res["text"])

    def test_round7_security_url_lines_nested_anyscheme_perf_and_false_positives(self) -> None:
        import time

        # Performance: 40k query URL and 20k data: URI must stay linear in both Gist scan and sanitize_public_url.
        long_q = "https://e.com/a?x=" + ("a" * 40000)
        t0 = time.monotonic()
        self.assertEqual(sanitize_public_url(long_q), long_q)
        self.assertLess(time.monotonic() - t0, 0.5)

        for nested in (
            "https://e.com/l?next=https:u:SECRET@e.com/a",
            "https://e.com/l?next=https%3Au%3ASECRET%40e.com",
            "https://e.com/l/https:u:SECRET@e.com",
        ):
            san = sanitize_public_url(nested)
            self.assertNotIn("SECRET", san or "")

        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            gdir = tmp / "gist-r7"
            gdir.mkdir()

            big_note = gdir / "big_ok.md"
            big_note.write_text("# T\n\n" + long_q + '\n<img src="data:image/png;base64,' + ("A" * 20000) + '">\n')
            t1 = time.monotonic()
            adapt_for_gist(big_note, gdir)
            self.assertLess(time.monotonic() - t1, 0.5)

            secret_cases = [
                ("curl_angle.md", "SECRET", "```\ncurl https://e.com/v1/u?user=<id>&api_key=SECRET\n```\n"),
                ("curl_quote.md", "SECRET", "curl 'https://e.com/v1?q=\"a b\"&api_key=SECRET'\n"),
                ("md_space_q.md", "SECRET", "[x](https://e.com/s?q=a b&token=SECRET)\n"),
                ("amp_space.md", "SECRET", "https://e.com/a?a=1& token=SECRET\n"),
                ("append_tok.md", "SECRET", "See https://e.com/a and append `&token=SECRET`\n"),
                ("rel_amp_md.md", "SECRET", "[x](cb/a&token=SECRET)\n"),
                ("nest_https1.md", "SECRET", "https://e.com/l?next=https:u:SECRET@e.com/a\n"),
                ("nest_https2.md", "SECRET", "https://e.com/l?next=https%3Au%3ASECRET%40e.com\n"),
                ("nest_https3.md", "SECRET", "https://e.com/l/https:u:SECRET@e.com\n"),
                ("www_arr.md", "SECRET", "www.e.com/a?x[]=1&token=SECRET\n"),
                ("www_paren.md", "SECRET", "www.e.com/a?x=(1)&token=SECRET\n"),
                ("href_frag.md", "SECRET", '<a href="/cb#access_token=SECRET">cb</a>\n'),
                ("ref_frag.md", "SECRET", "[a]: /cb#access_token=SECRET\n"),
                ("www_jsess.md", "SECRET", "www.e.com/a;jsessionid=SECRET\n"),
                ("www_encq.md", "SECRET", "www.e.com/a%3Ftoken%3DSECRET\n"),
                ("pg_cred.md", "SECRET", "postgres://app:SECRET@db.e.com/x\n"),
                ("ssh_cred.md", "SECRET", "ssh://u:SECRET@e.com/a\n"),
                ("ftp_cred.md", "SECRET", "[x](ftp://u:SECRET@e.com/a)\n"),
                ("redis_cred.md", "SECRET", "redis://:SECRET@h:6379\n"),
                ("camel_pass.md", "SECRET", "https://e.com/a?userPass=SECRET\n"),
                ("camel_pwd.md", "SECRET", "https://e.com/a?dbPwd=SECRET\n"),
                ("camel_auth.md", "SECRET", "https://e.com/a?myAuth=SECRET\n"),
                ("camel_sig.md", "SECRET", "https://e.com/a?privateSig=SECRET\n"),
                ("xauth.md", "SECRET", "https://e.com/a?xauth=SECRET\n"),
                ("pass2.md", "SECRET", "https://e.com/a?user_pass2=SECRET\n"),
                ("my_sess.md", "SECRET", "https://e.com/a?my_session=SECRET\n"),
                ("my_sid.md", "SECRET", "https://e.com/a?my_sid=SECRET\n"),
                ("noslash_sym.md", "SECRET", "https:$oauth:SECRET@e.com\n"),
                ("nest_bslash.md", "SECRET", "https://e.com/a?next=\\\\u:SECRET@e.com\n"),
                ("nest_mixslash.md", "SECRET", "https://e.com/a?next=/\\u:SECRET@e.com\n"),
                ("comma_proto.md", "SECRET", "https://e.com/a?a=x,//u:SECRET@e.com\n"),
                ("code_proto.md", "SECRET", "`//u:SECRET@e.com/a`\n"),
            ]
            for fname, secret_val, body in secret_cases:
                note = gdir / fname
                note.write_text("# T\n\n" + body)
                with self.assertRaises((SummarizerError, ValueError), msg=fname) as ctx:
                    adapt_for_gist(note, gdir)
                self.assertNotIn(secret_val, str(ctx.exception), fname)

            ok_cases = [
                ("fp1.md", "Really?token=5\n"),
                ("fp2.md", "opt?.token=5\n"),
                ("fp3.md", "foo?key=val\n"),
                ("fp4.md", "https://e.com/a?tickets=5\n"),
                ("fp5.md", "https://e.com/a?boarding-pass=1\n"),
                ("fp6.md", "https://e.com/a?basic-auth=on\n"),
                ("fp7.md", "Use `int x;key=5`; see https://e.com/a\n"),
            ]
            for fname, body in ok_cases:
                note = gdir / fname
                note.write_text("# T\n\n" + body)
                adapt_for_gist(note, gdir)

    def test_round7_media_meta_collision_pending_archive_rollback_and_single_fingerprint(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            ws = tmp / "local"
            env = {"SUMMARIZER_CONFIG": str(tmp / "cfg.toml"), "SUMMARIZER_ALLOW_PRIVATE_NET": "1"}
            cfg = load_config()

            # 1. Pre-existing unrecorded .meta.json must be refused without deleting or modifying it.
            mcol_dir = ws / "summaries" / "meta-col"
            mcol_dir.mkdir(parents=True)
            (mcol_dir / "manifest.json").write_text(json.dumps({"version": 1, "kind": "podcast", "slug": "meta-col", "ready": False, "sources": [], "files": {}}))
            existing_meta = mcol_dir / "ep-col.meta.json"
            existing_meta.write_text('{"keep": true}\n')
            orig_meta = existing_meta.read_bytes()
            aud = make_audio(tmp / "mcol.mp3", duration=2.0)
            with Item.open(mcol_dir, readonly=False) as item:
                with self.assertRaises(SummarizerError):
                    acquire_media(item, cfg, source=str(aud), source_id="ep-col", audio_only=True)
            self.assertEqual(existing_meta.read_bytes(), orig_meta)

            # 2. Verified pending RSS episode with new chapters + failed item.save() rolls back archive, meta, and manifest.
            site = tmp / "rss-rb"; site.mkdir()
            make_audio(site / "ep.mp3", duration=2.0)
            (site / "ch.json").write_text(json.dumps({"version": "1.2.0", "chapters": [{"startTime": 0, "title": "Intro"}]}))
            with patch.dict(os.environ, {"SUMMARIZER_ALLOW_PRIVATE_NET": "1"}):
                with LocalServer(site) as srv:
                    rb_dir = ws / "summaries" / "rss-ch-rb"
                    rb_dir.mkdir(parents=True)
                    (rb_dir / "manifest.json").write_text(json.dumps({"version": 1, "kind": "podcast", "slug": "rss-ch-rb", "ready": False, "sources": [], "files": {}}))
                    feed_url = f"{srv.url}/feed.xml"
                    ep_no_ch = {"title": "E", "guid": "ep1", "audio_url": f"{srv.url}/ep.mp3"}
                    with Item.open(rb_dir, readonly=False) as item:
                        with self.assertRaises((SummarizerError, OSError)):
                            acquire_media(item, cfg, source=feed_url, audio_only=True, feed_episode=ep_no_ch, subtitles=tmp / "missing.srt")
                    mf_path = rb_dir / "manifest.json"
                    orig_mf = mf_path.read_text()
                    src0 = json.loads(orig_mf)["sources"][0]
                    arch_p = rb_dir / src0["archive"]
                    meta_p = rb_dir / src0["metadata_file"]
                    orig_arch = arch_p.read_bytes()
                    orig_meta_b = meta_p.read_bytes()

                    ep_with_ch = {**ep_no_ch, "chapters_url": f"{srv.url}/ch.json"}
                    with patch.object(Item, "save", side_effect=OSError("save fail")):
                        with Item.open(rb_dir, readonly=False) as item:
                            with self.assertRaises(OSError):
                                acquire_media(item, cfg, source=feed_url, audio_only=True, feed_episode=ep_with_ch, subtitles=tmp / "missing.srt")
                    self.assertEqual(arch_p.read_bytes(), orig_arch)
                    self.assertEqual(meta_p.read_bytes(), orig_meta_b)
                    self.assertEqual(mf_path.read_text(), orig_mf)

                    # Offline retry via retranscribe still passes because the previous archive fingerprint stayed intact!
                    fake_whisper = tmp / "whisper-cli"
                    fake_whisper.write_text(
                        f"#!{sys.executable}\n"
                        "import sys\nfrom pathlib import Path\n"
                        "args = sys.argv[1:]\n"
                        "Path(args[args.index('-of') + 1] + '.srt').write_text('1\\n00:00:00,000 --> 00:00:01,500\\nRecovered.\\n')\n"
                    )
                    fake_whisper.chmod(0o755)
                    model = tmp / "m.bin"; model.write_bytes(b"fake")
                    run_cli("transcribe", rb_dir, "--model", model, "--diarize", "off", env={**env, "PATH": str(tmp) + os.pathsep + os.environ["PATH"]})
                    self.assertEqual(run_cli("check", rb_dir, "--deep", env=env)["status"], "ok")

            # 3. Single authoritative archive fingerprint stays consistent across speakers and talks (no redundant archive_sha256).
            vid = make_video(tmp / "sfp.mkv", duration=3.0)
            srt = tmp / "sfp.srt"; srt.write_text("1\n00:00:00,000 --> 00:00:01,500\nSPEAKER_00: Hello.\n")
            ing = run_cli("ingest", vid, "--workspace", ws, "--slug", "single-fp", "--subtitles", srt, env=env)
            sdir = Path(ing["directory"])
            run_cli("speakers", sdir, "SPEAKER_00=Alice", env=env)
            mf_after = json.loads((sdir / "manifest.json").read_text())
            self.assertNotIn("archive_sha256", mf_after["sources"][0])
            self.assertEqual(run_cli("check", sdir, "--deep", env=env)["status"], "ok")

    def test_round7_visuals_mode_crop_hardlink_and_epub_budget(self) -> None:
        import summarizer.docs as docs_mod

        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            d_out = tmp / "out"; d_out.mkdir()
            src = make_image(tmp / "src.png", color="green", size="32x32")
            outs = optimize_images([src], d_out, names=["mode_check.png"])
            u = os.umask(0o022)
            os.umask(u)
            expected_mode = 0o666 & ~u
            self.assertEqual(stat.S_IMODE(outs[0].stat().st_mode), expected_mode)

            # crop_region to a hard-linked file must not modify the outside linked file.
            outside = tmp / "outside_crop.png"
            make_image(outside, color="red", size="32x32")
            orig_outside = outside.read_bytes()
            linked = d_out / "crop_dest.png"
            os.link(outside, linked)
            crop_region(src, linked, box="0,0,16,16")
            self.assertEqual(outside.read_bytes(), orig_outside)

            # EPUB dual-anchor chapter near byte budget succeeds without double-counting the first XHTML member.
            body_html = '<html><body><h1 id="a" name="b">Title</h1><p>' + ("x" * 700) + '</p></body></html>'
            ep = tmp / "budget.epub"
            with zipfile.ZipFile(ep, "w") as zf:
                zf.writestr("mimetype", "application/epub+zip")
                zf.writestr("META-INF/container.xml", '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
                zf.writestr("content.opf", '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Bud</dc:title></metadata><manifest><item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/><item id="s1" href="s1.xhtml" media-type="application/xhtml+xml"/><item id="s2" href="s2.xhtml" media-type="application/xhtml+xml"/></manifest><spine><itemref idref="s1"/><itemref idref="s2"/></spine></package>')
                zf.writestr("nav.xhtml", '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"><body><nav epub:type="toc"><ol><li><a href="s1.xhtml#a">A</a></li><li><a href="s1.xhtml#b">B</a></li><li><a href="s2.xhtml">S2</a></li></ol></nav></body></html>')
                zf.writestr("s1.xhtml", body_html)
                zf.writestr("s2.xhtml", "<html><body><p>Next.</p></body></html>")
            with patch.object(docs_mod, "_EPUB_TOTAL_MAX_BYTES", 1200):
                ch1 = extract_epub_chapter(ep, chapter=1)
                self.assertIn("x" * 100, ch1["text"])
            ep_big = tmp / "budget_big.epub"
            big_body_html = '<html><body><h1 id="a" name="b">Title</h1><p>' + ("x" * 1350) + '</p></body></html>'
            with zipfile.ZipFile(ep_big, "w") as zf:
                zf.writestr("mimetype", "application/epub+zip")
                zf.writestr("META-INF/container.xml", '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
                zf.writestr("content.opf", '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Bud</dc:title></metadata><manifest><item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/><item id="s1" href="s1.xhtml" media-type="application/xhtml+xml"/><item id="s2" href="s2.xhtml" media-type="application/xhtml+xml"/></manifest><spine><itemref idref="s1"/><itemref idref="s2"/></spine></package>')
                zf.writestr("nav.xhtml", '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"><body><nav epub:type="toc"><ol><li><a href="s1.xhtml#a">A</a></li><li><a href="s1.xhtml#b">B</a></li><li><a href="s2.xhtml">S2</a></li></ol></nav></body></html>')
                zf.writestr("s1.xhtml", big_body_html)
                zf.writestr("s2.xhtml", "<html><body><p>Next.</p></body></html>")
            with patch.object(docs_mod, "_EPUB_TOTAL_MAX_BYTES", 1200):
                meta_info = docs_mod.read_epub(ep_big)
                self.assertEqual(meta_info["title"], "Bud")
                with self.assertRaises(SummarizerError):
                    extract_epub_chapter(ep_big, chapter=1)

    def test_round8_chapter_failure_preserves_verified_archive(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            ws = tmp / "local"
            cfg = load_config()
            site = tmp / "ch-fail"; site.mkdir()
            make_audio(site / "ep.mp3", duration=2.0)
            (site / "ch.json").write_text(json.dumps({"version": "1.2.0", "chapters": [{"startTime": 0, "title": "Intro"}]}))
            srt = tmp / "ok.srt"; srt.write_text("1\n00:00:00,000 --> 00:00:01,500\nHello.\n")

            def corrupt_embed(path: Path, *_a, **_kw):
                path.write_bytes(b"corrupt")
                raise OSError("chapter write failed")

            with patch.dict(os.environ, {"SUMMARIZER_ALLOW_PRIVATE_NET": "1"}):
                with LocalServer(site) as srv:
                    feed_url = f"{srv.url}/feed.xml"
                    ep_ch = {"title": "E", "guid": "ep1", "audio_url": f"{srv.url}/ep.mp3", "chapters_url": f"{srv.url}/ch.json"}

                    # 1. Fresh acquisition: partial chapter write leaves pre-chapter verified archive intact.
                    d1 = ws / "summaries" / "fresh-ch-corrupt"
                    d1.mkdir(parents=True)
                    (d1 / "manifest.json").write_text(json.dumps({"version": 1, "kind": "podcast", "slug": "fresh-ch-corrupt", "ready": False, "sources": [], "files": {}}))
                    with patch("summarizer.media.embed_chapters", side_effect=corrupt_embed):
                        with Item.open(d1, readonly=False) as item:
                            src1 = acquire_media(item, cfg, source=feed_url, audio_only=True, feed_episode=ep_ch, subtitles=srt)
                    self.assertTrue(src1["ready"])
                    self.assertEqual(run_cli("check", d1, "--deep", env={"SUMMARIZER_CONFIG": str(tmp / "cfg.toml")})["status"], "ok")

                    # 2. Pending retry: post-edit verification failure leaves previous verified archive intact.
                    d2 = ws / "summaries" / "retry-ch-verify"
                    d2.mkdir(parents=True)
                    (d2 / "manifest.json").write_text(json.dumps({"version": 1, "kind": "podcast", "slug": "retry-ch-verify", "ready": False, "sources": [], "files": {}}))
                    with Item.open(d2, readonly=False) as item:
                        with self.assertRaises((SummarizerError, OSError)):
                            acquire_media(item, cfg, source=feed_url, audio_only=True, feed_episode={"title": "E", "guid": "ep1", "audio_url": f"{srv.url}/ep.mp3"}, subtitles=tmp / "missing.srt")
                    mf2 = json.loads((d2 / "manifest.json").read_text())
                    arch2 = d2 / mf2["sources"][0]["archive"]
                    orig_arch2 = arch2.read_bytes()

                    def corrupt_silently(path: Path, *_a, **_kw):
                        path.write_bytes(b"damaged")
                        return "mkvpropedit"

                    with patch("summarizer.media.embed_chapters", side_effect=corrupt_silently):
                        with Item.open(d2, readonly=False) as item:
                            src2 = acquire_media(item, cfg, source=feed_url, audio_only=True, feed_episode=ep_ch, subtitles=srt)
                    self.assertTrue(src2["ready"])
                    self.assertEqual(run_cli("check", d2, "--deep", env={"SUMMARIZER_CONFIG": str(tmp / "cfg.toml")})["status"], "ok")
                    # Confirm damaged bytes were never promoted.
                    self.assertNotEqual(arch2.read_bytes(), b"damaged")
                    self.assertGreater(len(arch2.read_bytes()), len(orig_arch2) // 2)

    def test_round8_legacy_archive_sha256_migration_and_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            ws = tmp / "local"
            env = {"SUMMARIZER_CONFIG": str(tmp / "cfg.toml")}
            cfg = load_config()
            aud = make_audio(tmp / "leg.mp3", duration=2.0)
            srt = tmp / "leg.srt"; srt.write_text("1\n00:00:00,000 --> 00:00:01,500\nLegacy line.\n")
            ing = run_cli("ingest", aud, "--workspace", ws, "--kind", "podcast", "--slug", "leg-sha", "--subtitles", srt, env=env)
            ldir = Path(ing["directory"])
            arch = ldir / ing["archive"]
            arch_sha = json.loads((ldir / "manifest.json").read_text())["files"][ing["archive"]]["sha256"]

            # 1. Matching legacy archive_sha256 without files entry recovers offline and removes legacy field.
            mf_path = ldir / "manifest.json"
            mf = json.loads(mf_path.read_text())
            mf["ready"] = False
            mf["sources"][0]["ready"] = False
            mf["sources"][0]["archive_verified"] = True
            mf["sources"][0]["archive_sha256"] = arch_sha
            mf["files"].pop(ing["archive"], None)
            mf_path.write_text(json.dumps(mf))
            res = retranscribe_item(ldir, cfg, diarize="off", reuse_transcript=True)
            self.assertTrue(res["source"]["ready"])
            mf_after = json.loads(mf_path.read_text())
            self.assertNotIn("archive_sha256", mf_after["sources"][0])
            self.assertIn(ing["archive"], mf_after["files"])

            # 2. Mismatched legacy archive_sha256 is rejected.
            mf["sources"][0]["archive_sha256"] = "0" * 64
            mf["files"].pop(ing["archive"], None)
            mf_path.write_text(json.dumps(mf))
            with self.assertRaises(SummarizerError):
                retranscribe_item(ldir, cfg, diarize="off", reuse_transcript=True)

            # 3. Conflicting canonical files entry takes precedence over matching legacy archive_sha256.
            mf["sources"][0]["archive_sha256"] = arch_sha
            mf["files"][ing["archive"]] = {"sha256": "f" * 64, "size": arch.stat().st_size, "mtime_ns": 0}
            mf_path.write_text(json.dumps(mf))
            with self.assertRaises(SummarizerError):
                retranscribe_item(ldir, cfg, diarize="off", reuse_transcript=True)

            # 4. Unverified legacy source is rejected even when archive_sha256 matches.
            mf["sources"][0]["archive_verified"] = False
            mf["sources"][0]["archive_sha256"] = arch_sha
            mf["files"].pop(ing["archive"], None)
            mf_path.write_text(json.dumps(mf))
            with self.assertRaises(SummarizerError):
                retranscribe_item(ldir, cfg, diarize="off", reuse_transcript=True)

    def test_round8_security_schemeless_fragments_ssh_tickets_and_linear_perf(self) -> None:
        import time

        # Value-aware basic_auth & ticket names in sanitize_public_url
        self.assertEqual(sanitize_public_url("https://e.com/a?basic-auth=on"), "https://e.com/a?basic-auth=on")
        for bad_q in (
            "https://e.com/a?basic_auth=SECRET",
            "https://e.com/a?casticket=SECRET",
            "https://e.com/a?serviceticket=SECRET",
            "https://e.com/a?authticket=SECRET",
            "https://e.com/a?ticketid=SECRET",
        ):
            self.assertNotIn("SECRET", sanitize_public_url(bad_q) or "")

        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            gdir = tmp / "gist-r8"
            gdir.mkdir()

            # 100k-character stress inputs must stay linear (< 0.3s each).
            for label, payload in (
                ("aaa", "A" * 100000),
                ("dots", "." * 100000),
                ("abdot", "ab." * 33333),
                ("colonslash", ":/a" * 33333),
                ("hex", "0123456789abcdef" * 6250),
            ):
                p = gdir / f"perf_{label}.md"
                p.write_text("# T\n\n" + payload + "\n")
                t0 = time.monotonic()
                adapt_for_gist(p, gdir)
                self.assertLess(time.monotonic() - t0, 0.3, label)

            secret_cases = [
                ("ip_port.md", "SECRET", "127.0.0.1:8080/a?token=SECRET\n"),
                ("lh_port.md", "SECRET", "localhost:8080/a?token=SECRET\n"),
                ("ip_no_path.md", "SECRET", "10.0.0.5:3000?token=SECRET\n"),
                ("host_port.md", "SECRET", "www.e.com:8080/a?token=SECRET\n"),
                ("dot_rel.md", "SECRET", "./cb?token=SECRET\n"),
                ("dotdot_rel.md", "SECRET", "../cb?token=SECRET\n"),
                ("api_rel.md", "SECRET", "api/v1/cb?token=SECRET\n"),
                ("root_q.md", "SECRET", "/?token=SECRET\n"),
                ("enc_path.md", "SECRET", "/a%20b/cb?token=SECRET\n"),
                ("uni_host.md", "SECRET", "é.com/cb?token=SECRET\n"),
                ("ref_rel.md", "SECRET", "[a]: cb?token=SECRET\n"),
                ("unq_attr.md", "SECRET", "<a href=/cb?token=SECRET>x</a>\n"),
                ("mp4_q.md", "SECRET", "video.mp4?token=SECRET\n"),
                ("m3u8_q.md", "SECRET", "file.m3u8?token=SECRET\n"),
                ("frag_after_tag.md", "SECRET", "https://e.com/a?x=<b>#access_token=SECRET\n"),
                ("semi_after_q.md", "SECRET", 'https://e.com/a?x="a";token=SECRET\n'),
                ("md_frag.md", "SECRET", "[x](cb#access_token=SECRET)\n"),
                ("md_semi.md", "SECRET", "[x](cb;jsessionid=SECRET)\n"),
                ("md_only_frag.md", "SECRET", "[x](#access_token=SECRET)\n"),
                ("basic_auth_s.md", "SECRET", "https://e.com/a?basic_auth=SECRET\n"),
                ("cas_t.md", "SECRET", "https://e.com/a?casticket=SECRET\n"),
                ("svc_t.md", "SECRET", "https://e.com/a?serviceticket=SECRET\n"),
                ("auth_t.md", "SECRET", "https://e.com/a?authticket=SECRET\n"),
                ("tid.md", "SECRET", "https://e.com/a?ticketid=SECRET\n"),
            ]
            for fname, secret_val, body in secret_cases:
                note = gdir / fname
                note.write_text("# T\n\n" + body)
                with self.assertRaises((SummarizerError, ValueError), msg=fname) as ctx:
                    adapt_for_gist(note, gdir)
                self.assertNotIn(secret_val, str(ctx.exception), fname)

            ok_cases = [
                ("ssh_git.md", "ssh://git@github.com/a/b.git\n"),
                ("git_ssh.md", "git+ssh://git@github.com/a/b.git\n"),
                ("sftp_anon.md", "sftp://anonymous@host/x\n"),
                ("sess_type.md", "https://e.com/talks?session_type=a\n"),
                ("basic_on.md", "https://e.com/a?basic-auth=on\n"),
                ("yaml_semi.md", "config.yaml;token=5\n"),
                ("os_semi.md", "os.environ;key=5\n"),
                ("really_q.md", "Really?token=5\n"),
                ("foo_q.md", "foo?key=val\n"),
                ("mixed_semi.md", "Use `int x;key=5`; see https://e.com/a\n"),
            ]
            for fname, body in ok_cases:
                note = gdir / fname
                note.write_text("# T\n\n" + body)
                adapt_for_gist(note, gdir)

    def test_round9_security_and_url_boundary_regressions(self) -> None:
        import time

        self.assertNotIn(
            "SECRET",
            sanitize_public_url("https://e.com/a?repo=git+https://ghp_SECRET@github.com/a") or "",
        )
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            gdir = tmp / "gist-r9"
            gdir.mkdir()

            secret_cases = [
                ("pip_git.md", "SECRET", "pip install git+https://ghp_SECRET@github.com/a/b.git\n"),
                ("sentry.md", "SECRET", "sentry+https://SECRET@h/1\n"),
                ("feed_u.md", "SECRET", "feed://SECRET@h/x\n"),
                ("rtmp_u.md", "SECRET", "rtmp://SECRET@h/live\n"),
                ("redis_u.md", "SECRET", "redis://SECRET@h/0\n"),
                ("ssh_tok.md", "SECRET", "ssh://ghp_SECRET@github.com/a\n"),
                ("www_frag.md", "EXAMPLE", "www.example.com#access_token=EXAMPLE\n"),
                ("app_frag.md", "SECRET", "app.e.com#access_token=SECRET\n"),
                ("app_hash_q.md", "SECRET", "app.e.com#/cb?token=SECRET\n"),
                ("idx_hash_q.md", "SECRET", "index.html#/cb?token=SECRET\n"),
                ("semi_jsess.md", "SECRET", "e.com;jsessionid=SECRET\n"),
                ("semi_then_q.md", "SECRET", "e.com;v=1?token=SECRET\n"),
                ("multi_sep.md", "SECRET", "foo;e.com/cb?token=SECRET\n"),
                ("cb_rel.md", "SECRET", "cb/a?token=SECRET\n"),
                ("unq_q.md", "SECRET", "<a href=cb?token=SECRET>x</a>\n"),
                ("unq_hash.md", "SECRET", "<a href=cb#access_token=SECRET>x</a>\n"),
                ("bq_ref.md", "SECRET", "> [a]: cb?token=SECRET\n"),
                ("ang_ref.md", "SECRET", "[a]: <cb x?token=SECRET>\n"),
                ("nl_ref.md", "SECRET", "[a]:\n  cb?token=SECRET\n"),
                ("proxy_t.md", "SECRET", "https://e.com/a?proxyticket=SECRET\n"),
                ("login_t.md", "SECRET", "https://e.com/a?loginticket=SECRET\n"),
                ("ba_md_sec.md", "SECRET", "[page](https://example.com/a?basic-auth=SECRET)\n"),
                ("ba_ang_sec.md", "SECRET", "<https://example.com/a?basic-auth=SECRET>\n"),
                ("ba_dot_sec.md", "SECRET", "See https://example.com/a?basic-auth=SECRET.\n"),
                ("ba_par_sec.md", "secret", "https://example.com/a?basic-auth=on(secret)\n"),
            ]
            for fname, secret_val, body in secret_cases:
                note = gdir / fname
                note.write_text("# T\n\n" + body)
                with self.assertRaises((SummarizerError, ValueError), msg=fname) as ctx:
                    adapt_for_gist(note, gdir)
                self.assertNotIn(secret_val, str(ctx.exception), fname)

            ok_cases = [
                ("rw_semi.md", "# T\n\nRead/write;key=5\n"),
                ("and_or_q.md", "# T\n\nand/or?key=5\n"),
                ("time_semi.md", "# T\n\n12:30;key=9\n"),
                ("math_semi.md", "# T\n\n$P(x/y;\\theta_{key}=5)$\n"),
                ("yaml_semi.md", "# T\n\nconfig.yaml;token=5\n"),
                ("os_semi.md", "# T\n\nos.environ;key=5\n"),
                ("jira_t.md", "# T\n\nhttps://e.com/a?jira_ticket=123\n"),
                ("ssh_git.md", "# T\n\nssh://git@github.com/a/b.git\n"),
                ("git_ssh.md", "# T\n\ngit+ssh://git@github.com/a/b.git\n"),
                ("sftp_anon.md", "# T\n\nsftp://anonymous@host/x\n"),
                ("ba_bare.md", "# T\n\nhttps://example.com/a?basic-auth=on\n"),
                ("ba_md.md", "# T\n\n[page](https://example.com/a?basic-auth=on)\n"),
                ("ba_md_same.md", "# T\n\n[https://example.com/a?basic-auth=on](https://example.com/a?basic-auth=on)\n"),
                ("ba_ang.md", "# T\n\n<https://example.com/a?basic-auth=on>\n"),
                ("ba_dot.md", "# T\n\nSee https://example.com/a?basic-auth=on.\n"),
                ("ba_fm_only.md", "---\nsource: https://example.com/a?basic-auth=on\n---\n\n# T\n\nBody.\n"),
                ("ba_fm_date.md", "---\nsource: https://example.com/a?basic-auth=on\ndate: 2026-01-01\n---\n\n# T\n\nBody.\n"),
                ("ba_fm_title.md", "---\nsource: https://example.com/a?basic-auth=on\nsource_title: Example\ndate: 2026-01-01\n---\n\n# T\n\nBody.\n"),
            ]
            for fname, content in ok_cases:
                note = gdir / fname
                note.write_text(content)
                adapt_for_gist(note, gdir)

            # Performance stress checks (< 0.3s each).
            for label, payload in (
                ("data_uri_digits", '<img src="data:image/png;base64,' + ("0" * 10000) + 'abc==">'),
                ("angle_slashes", "<http:" + ("/" * 100000)),
                ("rep_semi", "e.com;" * 20000),
                ("rep_q", "e.com?" * 20000),
            ):
                p = gdir / f"perf9_{label}.md"
                p.write_text("# T\n\n" + payload + "\n")
                t0 = time.monotonic()
                adapt_for_gist(p, gdir)
                self.assertLess(time.monotonic() - t0, 0.3, label)

    def test_round10_prefix_punctuation_semicolons_nested_urls_and_md_boundaries(self) -> None:
        import time

        self.assertNotIn(
            "SECRET",
            sanitize_public_url("https://e.com/a#ssh://ghp_SECRET@h/x") or "",
        )
        self.assertNotIn(
            "SECRET",
            sanitize_public_url("https://proxy.e.com/?https://u:SECRET@h/a") or "",
        )
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            gdir = tmp / "gist-r10"
            gdir.mkdir()

            secret_cases = [
                ("paren_hash.md", "EXAMPLE", "www.example.com/page(v2)#access_token=EXAMPLE\n"),
                ("fetch_tok.md", "SECRET", 'fetch("/cb?token=SECRET")\n'),
                ("axios_tok.md", "SECRET", 'axios.get("/api/v1/me?access_token=SECRET")\n'),
                ("json_tok.md", "SECRET", '{"url":"/cb?token=SECRET"}\n'),
                ("curl_var.md", "SECRET", 'curl "$HOST/api/v1/cb?access_token=SECRET"\n'),
                ("tpl_tok.md", "SECRET", "{{base}}/cb?token=SECRET\n"),
                ("brace_tok.md", "SECRET", "/api/users/{id}/x?token=SECRET\n"),
                ("td_tok.md", "SECRET", "<td>e.com/cb?token=SECRET</td>\n"),
                ("code_tok.md", "SECRET", "<code>e.com/cb?token=SECRET</code>\n"),
                ("div_tok.md", "SECRET", '<div data-url="/cb?token=SECRET">\n'),
                ("pipe_code.md", "SECRET", "|`e.com/cb?token=SECRET`|\n"),
                ("see_paren.md", "SECRET", "see(e.com/cb?token=SECRET)\n"),
                ("wiki_paren.md", "SECRET", "en.wikipedia.org/wiki/Foo_(bar)?token=SECRET\n"),
                ("fetch_key.md", "SECRET", 'fetch("/cb?key=SECRET")\n'),
                ("cb_jsess.md", "EXAMPLE", "cb/a;jsessionid=EXAMPLE\n"),
                ("login_jsess.md", "SECRET", "app/login;jsessionid=SECRET\n"),
                ("cart_jsess.md", "SECRET", "shop/cart;jsessionid=SECRET\n"),
                ("myhost_tok.md", "SECRET", "myhost:8080?token=SECRET\n"),
                ("db_pw_q.md", "SECRET", "db:5432?password=SECRET\n"),
                ("db_pw_semi.md", "SECRET", "db:5432;password=SECRET\n"),
                ("maps_key.md", "SECRET", "maps/api?key=SECRET\n"),
                ("v1_key.md", "SECRET", "v1/models?key=SECRET\n"),
                ("api_hash_key.md", "SECRET", "api/data#key=SECRET\n"),
                ("proxy_whole_q.md", "SECRET", "https://proxy.e.com/?https://u:SECRET@h/a\n"),
                ("proxy_git_q.md", "SECRET", "https://proxy.e.com/?https://ghp_SECRET@github.com/a\n"),
                ("frag_whole.md", "SECRET", "https://e.com/a#https://u:SECRET@h/x\n"),
                ("cap16_sep.md", "SECRET", ("foo;" * 16) + "e.com/cb?token=SECRET\n"),
                ("list_dash_ref.md", "SECRET", "- [a]: cb?token=SECRET\n"),
                ("list_num_ref.md", "SECRET", "1. [a]: cb?token=SECRET\n"),
                ("ba_q_sec.md", "SECRET", "https://e.com/a?basic-auth=on?SECRET\n"),
                ("enc_semi.md", "SECRET", "e.com%3bjsessionid=SECRET\n"),
                ("ba_bold_sec.md", "SECRET", "**[page](https://example.com/a?basic-auth=SECRET)**\n"),
                ("ba_bang_sec.md", "SECRET", "[page](https://example.com/a?basic-auth=SECRET)!\n"),
                ("ba_ang_bang_sec.md", "SECRET", "<https://example.com/a?basic-auth=SECRET>!\n"),
                ("ba_adj_sec.md", "SECRET", "[page](https://example.com/a?basic-auth=on)[next](https://example.com/b?basic-auth=SECRET)\n"),
            ]
            for fname, secret_val, body in secret_cases:
                note = gdir / fname
                note.write_text("# T\n\n" + body)
                with self.assertRaises((SummarizerError, ValueError), msg=fname) as ctx:
                    adapt_for_gist(note, gdir)
                self.assertNotIn(secret_val, str(ctx.exception), fname)

            ok_cases = [
                ("ftp_anon.md", "ftp://anonymous@h/x\n"),
                ("git_git.md", "git://git@github.com/a\n"),
                ("svn_ssh.md", "svn+ssh://svn@h/x\n"),
                ("ssh_git_rev.md", "ssh+git://git@github.com/a/b.git\n"),
                ("rw_semi.md", "Read/write;key=5\n"),
                ("and_or_q.md", "and/or?key=5\n"),
                ("time_semi.md", "12:30;key=9\n"),
                ("math_semi.md", "$P(x/y;\\theta_{key}=5)$\n"),
                ("fn_slash_q.md", "f(x/y)?key=5\n"),
                ("cpp_semi.md", "std::map<a/b>;key=5\n"),
                ("yaml_semi.md", "config.yaml;token=5\n"),
                ("os_semi.md", "os.environ;key=5\n"),
                ("ba_bold.md", "**[page](https://example.com/a?basic-auth=on)**\n"),
                ("ba_bang.md", "[page](https://example.com/a?basic-auth=on)!\n"),
                ("ba_ang_bang.md", "<https://example.com/a?basic-auth=on>!\n"),
                ("ba_ang_bold.md", "**<https://example.com/a?basic-auth=on>**\n"),
                ("ba_adj.md", "[page](https://example.com/a?basic-auth=on)[next](https://example.com)\n"),
            ]
            for fname, body in ok_cases:
                note = gdir / fname
                note.write_text("# T\n\n" + body)
                adapt_for_gist(note, gdir)

            # Linear scaling checks (< 0.3s each).
            for label, payload in (
                ("long_key", "https://e.com/a?" + ("a_" * 65000) + "=1"),
                ("md_unclosed", "](" * 30000),
                ("md_nested", "]((" * 30000),
            ):
                p = gdir / f"perf10_{label}.md"
                p.write_text("# T\n\n" + payload + "\n")
                t0 = time.monotonic()
                adapt_for_gist(p, gdir)
                self.assertLess(time.monotonic() - t0, 0.3, label)

    def test_round11_chained_q_escaped_parens_nested_perf_and_edge_cases(self) -> None:
        import time

        self.assertEqual(
            sanitize_public_url("https://e.com/a?a=1?b=2?c=3?d=4?token=SECRET"),
            "https://e.com/a",
        )
        self.assertEqual(
            sanitize_public_url("https://e.com/a#a=1?b=2?c=3?token=SECRET"),
            "https://e.com/a",
        )
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            gdir = tmp / "gist-r11"
            gdir.mkdir()

            secret_cases = [
                ("chain_q.md", "SECRET", "https://e.com/a?a=1?b=2?c=3?token=SECRET\n"),
                ("chain_u.md", "SECRET", "https://e.com/a?u=https://b.com/?x=1?y=2?token=SECRET\n"),
                ("chain_u_enc.md", "SECRET", "https://e.com/a?u=https%3A%2F%2Fb.com%2F%3Fx%3D1%3Fy%3D2%3Ftoken%3DSECRET\n"),
                ("chain_next.md", "SECRET", "https://e.com/a?next=/p?x=1?y=2?access_token=SECRET\n"),
                ("chain_frag.md", "SECRET", "https://e.com/a#a=1?b=2?c=3?token=SECRET\n"),
                ("line_chain.md", "SECRET", "see https://e.com/cb ?state=1?token=SECRET\n"),
                ("esc_rp_user.md", "SECRET", r"[a](https://u:pa\)SECRET@h/x)" + "\n"),
                ("esc_rp_tok.md", "SECRET", r"[a](https://ghp_a\)SECRET@h/x)" + "\n"),
                ("raw_rp_user.md", "SECRET", "[a](https://u:pa)SECRET@h/x)\n"),
                ("raw_rp_tok.md", "SECRET", "[a](https://ghp_a)SECRET@h/x)\n"),
                ("inline_ang_h.md", "SECRET", "e.com/cb?x=<https://ok.com>#token=SECRET\n"),
                ("inline_ang_s.md", "SECRET", "e.com/cb?x=<https://ok.com>;token=SECRET\n"),
                ("touch_link.md", "SECRET", "https://ok.com/[b](u=https://u:SECRET@h/x)\n"),
                ("nested_list.md", "SECRET", "- - [a]: cb?token=SECRET\n"),
                ("list_bq.md", "SECRET", "- > [a]: cb?token=SECRET\n"),
                ("long_num_list.md", "SECRET", "12345. [a]: cb?token=SECRET\n"),
                ("db_us.md", "SECRET", "my_db:5432?password=SECRET\n"),
                ("db_eq.md", "SECRET", "U=db:5432?password=SECRET\n"),
                ("db_at.md", "SECRET", "u@db:5432?password=SECRET\n"),
                ("db_brace.md", "SECRET", "{db:5432?password=SECRET}\n"),
                ("db_bold.md", "SECRET", "**db:5432?password=SECRET**\n"),
            ]
            for fname, secret_val, body in secret_cases:
                note = gdir / fname
                note.write_text("# T\n\n" + body)
                with self.assertRaises((SummarizerError, ValueError), msg=fname) as ctx:
                    adapt_for_gist(note, gdir)
                self.assertNotIn(secret_val, str(ctx.exception), fname)

            ok_cases = [
                ("ba_empty_bold.md", "**[page](https://example.com/a?basic-auth=)**\n"),
                ("ba_empty_adj.md", "[page](https://example.com/a?basic-auth=)[next](https://example.com)\n"),
                ("ba_ws_bold.md", "**[page]( https://example.com/a?basic-auth=on)**\n"),
                ("bold_and_or.md", "**and/or?key=5**\n"),
                ("em_and_or.md", "<em>and/or?key=5</em>\n"),
                ("math_fn_q.md", "$f(x/y)?key=5$\n"),
                ("john_semi.md", "John:16;key=5\n"),
                ("line_semi.md", "line:12;key=5\n"),
                ("and_or_semi_q.md", "and/or;x?key=5\n"),
                ("many_semi_key.md", ";".join(f"p{i}" for i in range(20)) + ";key=5\n"),
            ]
            for fname, body in ok_cases:
                note = gdir / fname
                note.write_text("# T\n\n" + body)
                adapt_for_gist(note, gdir)

            # Linear scaling checks (< 0.3s each).
            for label, payload in (
                ("md_nested_closed", "](" * 20000 + ")" * 20000),
                ("rep_q_chain", "https://e.com/a?" + ("?" * 80000) + "=1"),
            ):
                p = gdir / f"perf11_{label}.md"
                p.write_text("# T\n\n" + payload + "\n")
                t0 = time.monotonic()
                adapt_for_gist(p, gdir)
                self.assertLess(time.monotonic() - t0, 0.3, label)

    def test_round12_canonical_scanner_and_md_link_perf(self) -> None:
        import time
        from summarizer.core import safe_path
        from summarizer.frontmatter import MD_LINK_RE

        # MD_LINK_RE preserves exact 3 capture groups (bang, label, target) and runs linearly.
        self.assertEqual(
            MD_LINK_RE.findall("See [doc](https://e.com/a) and ![img](fig.png)"),
            [("", "doc", "https://e.com/a"), ("!", "img", "fig.png")],
        )
        t0 = time.monotonic()
        self.assertEqual(MD_LINK_RE.findall("[a](//x " * 15000), [])
        self.assertLess(time.monotonic() - t0, 0.05)

        # sanitize_public_url on chained basic-auth in fragment and encoded nested query.
        self.assertEqual(sanitize_public_url("https://e.com/a#x=1?basic-auth=on?SECRET"), "https://e.com/a")
        self.assertEqual(
            sanitize_public_url("https://e.com/a?u=https%3A%2F%2Fb.com%2F%3Fx%3D1%3Fbasic-auth%3Don%3FSECRET"),
            "https://e.com/a",
        )
        self.assertEqual(sanitize_public_url("https://e.com/a?a=1?basic-auth=on?SECRET"), "https://e.com/a")

        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            gdir = tmp / "gist-r12"
            gdir.mkdir()

            secret_cases = [
                ("chain_ba_q.md", "SECRET", "e.com/a?a=1?basic-auth=on?SECRET\n"),
                ("chain_ba_frag.md", "SECRET", "https://e.com/a#x=1?basic-auth=on?SECRET\n"),
                ("chain_ba_enc.md", "SECRET", "https://e.com/a?u=https%3A%2F%2Fb.com%2F%3Fx%3D1%3Fbasic-auth%3Don%3FSECRET\n"),
                ("db_semi_pwd.md", "SECRET", "db:5432;pwd=SECRET\n"),
                ("db_semi_tok.md", "SECRET", "db:5432;token=SECRET\n"),
                ("db_semi_key.md", "SECRET", "db:5432;key=SECRET\n"),
                ("lh_odbc.md", "SECRET", "localhost:1433;Database=x;Uid=sa;Pwd=SECRET\n"),
                ("mysql_odbc.md", "SECRET", "mysql:3306;user=x;pwd=SECRET\n"),
                ("comma_db.md", "SECRET", "x,db:5432?password=SECRET\n"),
                ("mid_open_hash.md", "SECRET", '[x](open\n\n[b](cb#token=SECRET "see [c](d)")\n'),
                ("mid_open_semi.md", "SECRET", '[x](open\n\n[b](cb;token=SECRET "see [c](d)")\n'),
                ("mid_open_pct.md", "SECRET", '[x](open\n\n[b](cb%3Ftoken=SECRET "see [c](d)")\n'),
                ("mid_nested.md", "SECRET", "[a](x [b](cb#token=SECRET [c](d) ) )\n"),
                ("ang_trail_cred.md", "SECRET", "x<https://ok.com>//u:SECRET@h/x\n"),
                ("ang_trail_path.md", "SECRET", "see<https://ok.com>//h/x/token=SECRET\n"),
                ("ang_ctx_hash.md", "SECRET", "e.com/cb?x=<https://ok.com>#token=SECRET\n"),
                ("ang_ctx_semi.md", "SECRET", "e.com/cb?x=<https://ok.com>;token=SECRET\n"),
                ("ref_7dig.md", "SECRET", "1234567. [a]: cb?token=SECRET\n"),
                ("ref_list_bq.md", "SECRET", "- > > > [a]: cb?token=SECRET\n"),
                ("ref_5dash.md", "SECRET", "- - - - - [a]: cb?token=SECRET\n"),
                ("esc_rp_u.md", "SECRET", r"[a](https://u:pa\)SECRET@h/x)" + "\n"),
                ("esc_rp_t.md", "SECRET", r"[a](https://ghp_a\)SECRET@h/x)" + "\n"),
                ("raw_rp_u.md", "SECRET", "[a](https://u:pa)SECRET@h/x)\n"),
                ("raw_rp_t.md", "SECRET", "[a](https://ghp_a)SECRET@h/x)\n"),
                ("srcset_comma_pw.md", "SECRET", '<img srcset="https://u:SECRET,x@h.com/a.png 1x">\n'),
                ("srcset_space_s3.md", "SECRET", '<img srcset="https://b.s3.amazonaws.com/my chart.png?X-Amz-Signature=SECRET 2x">\n'),
                ("srcset_multi_url.md", "SECRET", '<img srcset="https://e.com/a.png 1x https://e.com/b.png?token=SECRET 2x">\n'),
            ]
            for fname, secret_val, body in secret_cases:
                note = gdir / fname
                note.write_text("# T\n\n" + body)
                with self.assertRaises((SummarizerError, ValueError), msg=fname) as ctx:
                    adapt_for_gist(note, gdir)
                self.assertNotIn(secret_val, str(ctx.exception), fname)

            ok_cases = [
                ("tbl_ba_1.md", "|[page](https://e.com/a?basic-auth=on)|text|\n"),
                ("tbl_ba_2.md", "|[doc](https://example.com/a?basic-auth=on)|\n"),
                ("emdash_ba.md", "[page](https://e.com/a?basic-auth=on)—see\n"),
                ("adj_at_a.md", "[page](https://e.com/a?basic-auth=on)[@a](https://example.com)\n"),
                ("adj_at_alice.md", "[doc](https://example.com/a?basic-auth=on)[@alice](https://example.org)\n"),
                ("see_ang_ba.md", "See:<https://e.com/a?basic-auth=on>\n"),
                ("tbl_ang_ba.md", "|<https://e.com/a?basic-auth=on>|text|\n"),
                ("host_paren_mail.md", "[A](https://a.dev)(alice@a.dev)\n"),
                ("host_comma_mail.md", "[A](https://a.dev),alice@x.dev\n"),
                ("host_at_ver.md", "[d](https://ok.com)@v2\n"),
                ("tbl_host_mail.md", "|[A](https://a.dev)|alice@x.dev|\n"),
                ("john_semi.md", "John:16;key=5\n"),
                ("line_semi.md", "line:12;key=5\n"),
                ("srcset_clean.md", '<img srcset="https://e.com/a.png 1x, https://e.com/b.png 2x">\n'),
            ]
            for fname, body in ok_cases:
                note = gdir / fname
                note.write_text("# T\n\n" + body)
                adapt_for_gist(note, gdir)

            # Linear performance (< 0.3s each).
            for label, payload in (
                ("q_pairs_30k", "https://e.com/a?" + "a=1?" * 30000),
                ("md_nested_20k", "](" * 20000 + ")" * 20000),
                ("q_160k", "https://e.com/a?" + "?" * 160000 + "=1"),
                ("deep_path_link", "[x](" + ("a/" * 60000) + "b)"),
            ):
                p = gdir / f"perf12_{label}.md"
                p.write_text("# T\n\n" + payload + "\n")
                t0 = time.monotonic()
                adapt_for_gist(p, gdir)
                self.assertLess(time.monotonic() - t0, 0.3, label)

            # safe_path still refuses symlink components including non-existent children and broken links.
            target_dir = tmp / "real-dir"
            target_dir.mkdir()
            link_dir = tmp / "link-dir"
            link_dir.symlink_to(target_dir)
            with self.assertRaises(SummarizerError):
                safe_path(link_dir / "missing" / "child.txt")
            broken_link = tmp / "broken-link"
            broken_link.symlink_to(tmp / "does-not-exist")
            with self.assertRaises(SummarizerError):
                safe_path(broken_link)
            if Path("/tmp").is_symlink():
                with self.assertRaises(SummarizerError):
                    safe_path("/tmp/nonexistent-summarizer-check")
