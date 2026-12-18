"""Offline tests for cooking recipe ingestion across websites, videos, and books (PDF, EPUB, photos)."""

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
import zipfile

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from tests.test_dossier import build_minimal_pdf


def build_minimal_epub(dest: Path, *, title: str, chapters: list[tuple[str, str]], image_bytes: bytes | None = None) -> None:
    """Create a valid minimal EPUB 3 archive using stdlib zipfile."""
    with zipfile.ZipFile(dest, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>',
        )
        manifest_items = ['<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>']
        spine_items = []
        nav_links = []
        for idx, (ch_title, ch_body) in enumerate(chapters, 1):
            fname = f"ch{idx}.xhtml"
            manifest_items.append(f'<item id="ch{idx}" href="{fname}" media-type="application/xhtml+xml"/>')
            spine_items.append(f'<itemref idref="ch{idx}"/>')
            nav_links.append(f'<li><a href="{fname}">{ch_title}</a></li>')
            zf.writestr(
                f"OEBPS/{fname}",
                f'<?xml version="1.0" encoding="utf-8"?><html xmlns="http://www.w3.org/1999/xhtml"><body>{ch_body}</body></html>',
            )
        if image_bytes is not None:
            manifest_items.append('<item id="fig1" href="images/fig1.png" media-type="image/png"/>')
            zf.writestr("OEBPS/images/fig1.png", image_bytes)

        zf.writestr(
            "OEBPS/nav.xhtml",
            f'<?xml version="1.0" encoding="utf-8"?><html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
            f'<body><nav epub:type="toc"><ol>{"".join(nav_links)}</ol></nav></body></html>',
        )
        zf.writestr(
            "OEBPS/content.opf",
            f'<?xml version="1.0" encoding="utf-8"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
            f'<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>{title}</dc:title><dc:creator>Test Chef</dc:creator><dc:identifier>9780123456789</dc:identifier></metadata>'
            f'<manifest>{"".join(manifest_items)}</manifest><spine>{"".join(spine_items)}</spine></package>',
        )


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


class RecipeTest(unittest.TestCase):
    def test_web_jsonld_microdata_fallback_video_and_books(self) -> None:
        with tempfile.TemporaryDirectory(prefix="summarizer-recipe-") as raw_tmp:
            tmp = Path(raw_tmp).resolve()

            # Create tiny PNG bytes using magick for hero image & photo page tests.
            hero_src = tmp / "hero.png"
            subprocess.run(["magick", "-size", "120x80", "xc:orange", str(hero_src)], check=True)
            hero_bytes = hero_src.read_bytes()

            (tmp / "jsonld.html").write_text(
                f"""<html><head><script type="application/ld+json">
{{
  "@context": "https://schema.org",
  "@graph": [
    {{
      "@type": "Recipe",
      "name": "Crispy Chili Oil Noodles",
      "author": {{"@type": "Person", "name": "Kenji"}},
      "description": "Fast pantry noodles.",
      "recipeYield": "2 servings",
      "prepTime": "PT10M",
      "cookTime": "PT5M",
      "totalTime": "PT15M",
      "recipeCuisine": "Sichuan",
      "recipeCategory": "Main",
      "image": "/hero.png",
      "recipeIngredient": ["200 g wheat noodles", "30 g chili crisp"],
      "recipeInstructions": [
        {{"@type": "HowToSection", "name": "Noodles", "itemListElement": [{{"@type": "HowToStep", "text": "Boil noodles 4 min."}}]}},
        {{"@type": "HowToStep", "text": "Toss with chili crisp."}}
      ]
    }}
  ]
}}
</script></head><body></body></html>"""
            )

            (tmp / "micro.html").write_text(
                """<html><body>
<div itemscope itemtype="https://schema.org/Recipe">
  <h1 itemprop="name">Microdata Pancakes</h1>
  <span itemprop="author">Chef Pat</span>
  <meta itemprop="prepTime" content="PT15M" />
  <span itemprop="recipeIngredient">150 g flour</span>
  <span itemprop="recipeInstructions">Whisk batter and griddle.</span>
</div></body></html>"""
            )

            (tmp / "plain.html").write_text("<html><head><title>Plain Broth</title></head><body><h1>Plain Broth</h1><p>Simmer bones 2 hours.</p></body></html>")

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
                # 1. Web JSON-LD + hero download + Obsidian publish
                r_json = cli("recipe", "prepare", f"{base_url}/jsonld.html", "--workspace", ws, "--slug", "crispy-chili-oil-noodles", env=env)
                self.assertEqual(r_json["extraction"], "json-ld")
                draft_txt = Path(r_json["draft"]).read_text()
                self.assertIn("200 g wheat noodles", draft_txt)
                self.assertIn("prep_time: 10m", draft_txt)
                self.assertTrue((Path(r_json["directory"]) / "images/hero.png").is_file())
                # Finalize recipe note and publish to Obsidian Recipes/.
                final_md = Path(r_json["directory"]) / "recipe.md"
                final_md.write_text(draft_txt)
                pub = cli("publish", "obsidian", r_json["directory"], "--vault", vault, env=env)
                self.assertEqual(pub["type"], "recipe")
                self.assertTrue((vault / "Recipes/Crispy Chili Oil Noodles.md").is_file())
                cli("check", "--vault", vault, env=env)

                # 2. Microdata fallback
                r_micro = cli("recipe", "prepare", f"{base_url}/micro.html", "--workspace", ws, "--slug", "microdata-pancakes", env=env)
                self.assertEqual(r_micro["extraction"], "microdata")
                self.assertIn("150 g flour", Path(r_micro["draft"]).read_text())

                # 3. HTML text fallback
                r_plain = cli("recipe", "prepare", f"{base_url}/plain.html", "--workspace", ws, "--slug", "plain-broth", env=env)
                self.assertEqual(r_plain["extraction"], "html-fallback")
                self.assertIn("Simmer bones 2 hours", Path(r_plain["draft"]).read_text())
            finally:
                server.shutdown()
                server.server_close()
                thread.join()

            # 4. Video recipe
            vid = tmp / "cook.mkv"
            subprocess.run(
                [
                    "ffmpeg", "-v", "error", "-nostdin",
                    "-f", "lavfi", "-i", "color=size=64x48:rate=10",
                    "-f", "lavfi", "-i", "sine=sample_rate=16000",
                    "-t", "2", "-c:v", "ffv1", "-c:a", "pcm_s16le", str(vid),
                ],
                check=True,
            )
            srt = tmp / "cook.srt"
            srt.write_text("1\n00:00:00,200 --> 00:00:01,500\nAdd 10 grams salt and sear.\n")
            r_vid = cli(
                "recipe", "prepare", vid, "--workspace", ws,
                "--slug", "four-word-video-recipe", "--from", "video",
                "--title", "Seared Steak", "--subtitles", srt, env=env,
            )
            self.assertEqual(r_vid["source_type"], "video")
            self.assertIn("Add 10 grams salt", Path(r_vid["transcript"]).read_text())

            # 5. PDF cookbook pages
            pdf_book = tmp / "cookbook.pdf"
            build_minimal_pdf(["Page 1 Intro", "Roast Chicken\n1.5 kg chicken\n20 g kosher salt"], pdf_book)
            r_pdf = cli(
                "recipe", "prepare", pdf_book, "--workspace", ws,
                "--slug", "roast-chicken-book-pdf", "--from", "book",
                "--pages", "2", "--book", "Salt Fat Acid", "--author", "Samin", env=env,
            )
            self.assertEqual(r_pdf["source_type"], "book")
            self.assertTrue((Path(r_pdf["directory"]) / "pages/page-002.png").is_file())
            self.assertIn("1.5 kg chicken", Path(r_pdf["draft"]).read_text())

            # 6. EPUB cookbook section
            epub_book = tmp / "cookbook.epub"
            build_minimal_epub(
                epub_book,
                title="Everyday Baking",
                chapters=[("Sourdough", "<h1>Country Loaf</h1><p>500 g bread flour</p><img src='images/fig1.png'/>")],
                image_bytes=hero_bytes,
            )
            r_epub = cli("recipe", "prepare", epub_book, "--workspace", ws, "--slug", "country-loaf-epub", "--section", "Sourdough", env=env)
            self.assertIn("500 g bread flour", Path(r_epub["draft"]).read_text())
            self.assertTrue((Path(r_epub["directory"]) / "images/fig1.png").is_file())

            # 7. Cookbook page photos
            p1 = tmp / "page1.png"
            subprocess.run(["magick", "-size", "200x300", "xc:white", str(p1)], check=True)
            r_photo = cli(
                "recipe", "prepare", p1, "--workspace", ws,
                "--slug", "photographed-tart-recipe", "--from", "book",
                "--book", "Tartine", "--page", "88", env=env,
            )
            self.assertTrue((Path(r_photo["directory"]) / "pages/page-01.jpg").is_file())


if __name__ == "__main__":
    unittest.main()
