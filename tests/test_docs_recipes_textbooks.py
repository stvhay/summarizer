"""Offline tests for recipes (JSON-LD, Microdata, fallback, video, book) and textbooks (PDF/EPUB/crop/zip-slip)."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from helpers import LocalServer, make_epub, make_image, make_minimal_pdf, make_video, run_cli


class DocsRecipesTextbooksTest(unittest.TestCase):
    def test_recipes_web_video_and_books(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            ws = tmp / "local"
            env = {"SUMMARIZER_CONFIG": str(tmp / "cfg.toml"), "SUMMARIZER_ALLOW_PRIVATE_NET": "1"}
            site = tmp / "site"
            site.mkdir()
            make_image(site / "hero.jpg", color="orange", size="320x240")
            (site / "jsonld.html").write_text(
                '<html><head><script type="application/ld+json">'
                + json.dumps({
                    "@context": "https://schema.org",
                    "@graph": [{
                        "@type": "Recipe",
                        "name": "Crispy Chili Noodles",
                        "author": {"name": "Chef Test"},
                        "prepTime": "PT15M",
                        "cookTime": "PT10M",
                        "totalTime": "PT25M",
                        "recipeYield": "2 servings",
                        "recipeCuisine": "Sichuan",
                        "recipeIngredient": ["200 g wheat noodles", "2 tbsp chili oil"],
                        "recipeInstructions": [{"@type": "HowToSection", "name": "Boil", "itemListElement": [{"@type": "HowToStep", "text": "Cook noodles."}]}],
                        "image": "/hero.jpg",
                    }],
                })
                + "</script></head><body></body></html>"
            )
            (site / "micro.html").write_text(
                '<html><body><div itemscope itemtype="https://schema.org/Recipe">'
                '<h1 itemprop="name">Quick Toast</h1>'
                '<span itemprop="recipeIngredient">2 slices bread</span>'
                '<p itemprop="recipeInstructions">Toast bread.</p>'
                "</div></body></html>"
            )
            (site / "plain.html").write_text("<html><head><title>Grandma Soup</title></head><body><p>Simmer carrots.</p></body></html>")

            with LocalServer(site) as srv:
                r1 = run_cli("ingest", f"{srv.url}/jsonld.html", "--workspace", ws, "--slug", "chili-noodles", env=env)
                self.assertEqual(r1["extraction"], "json-ld")
                self.assertTrue((Path(r1["directory"]) / "images" / "hero.jpg").is_file())
                self.assertIn("### Boil", Path(r1["draft"]).read_text())

                r2 = run_cli("ingest", f"{srv.url}/micro.html", "--workspace", ws, "--slug", "quick-toast", env=env)
                self.assertEqual(r2["extraction"], "microdata")

                r3 = run_cli("ingest", f"{srv.url}/plain.html", "--workspace", ws, "--slug", "grandma-soup", env=env)
                self.assertEqual(r3["extraction"], "html-fallback")

            # Book PDF recipe: default no-copy vs --copy-source
            pdf = make_minimal_pdf(tmp / "cookbook.pdf", ["Roast Chicken\n1 chicken\nRoast 45m", "Tart\nFlour\nBake 30m"])
            rb1 = run_cli("ingest", pdf, "--workspace", ws, "--kind", "recipe", "--from", "book", "--pages", "1", "--slug", "roast-chicken", env=env)
            self.assertFalse((Path(rb1["directory"]) / "sources" / "cookbook.pdf").exists())
            rb2 = run_cli("ingest", pdf, "--workspace", ws, "--kind", "recipe", "--from", "book", "--pages", "1", "--copy-source", "--slug", "roast-chicken-copy", env=env)
            self.assertTrue((Path(rb2["directory"]) / "sources" / "cookbook.pdf").is_file())

            # Video recipe
            vid = make_video(tmp / "cook.mkv", duration=2.0)
            srt = tmp / "cook.srt"
            srt.write_text("1\n00:00:00,000 --> 00:00:01,500\nAdd salt and pepper.\n")
            rv = run_cli("ingest", vid, "--workspace", ws, "--kind", "recipe", "--from", "video", "--subtitles", srt, "--slug", "video-recipe", env=env)
            self.assertTrue(Path(rv["draft"]).is_file())

    def test_textbook_pdf_crop_epub_and_zip_slip(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            ws = tmp / "local"
            env = {"SUMMARIZER_CONFIG": str(tmp / "cfg.toml"), "SUMMARIZER_ALLOW_PRIVATE_NET": "1"}

            pdf = make_minimal_pdf(
                tmp / "linalg.pdf",
                ["Table of Contents\n1 Vector Spaces ... 2", "Chapter 1 Vector Spaces\nLet V be a field.", "Chapter 2 Linear Maps\nT: V -> W"],
            )
            toc = run_cli("inspect", pdf, env=env)
            self.assertGreaterEqual(len(toc["chapters"]), 1)

            tb = run_cli("ingest", pdf, "--workspace", ws, "--kind", "textbook", "--slug", "linalg-ch1", "--pages", "2-2", "--book", "Linear Algebra", env=env)
            tb_dir = Path(tb["directory"])
            self.assertFalse((tb_dir / "sources" / "linalg.pdf").exists())
            self.assertTrue((tb_dir / "pages" / "page-002.png").is_file())

            cropped = run_cli("visuals", "crop", tb_dir, "--page", "2", "--box", "10,10,200,120", "--name", "fig-1-1", env=env)
            self.assertTrue(Path(cropped["image"]).is_file())
            self.assertEqual(run_cli("check", tb_dir, env=env)["status"], "ok")

            # EPUB with zip-slip image path must NOT write outside images/
            ep = make_epub(tmp / "evil.epub", title="Safe Book", chapters=[("Intro", "Hello")], zip_slip=True)
            te = run_cli("ingest", ep, "--workspace", ws, "--kind", "textbook", "--slug", "safe-epub-ch1", "--chapter", "1", env=env)
            te_dir = Path(te["directory"])
            self.assertFalse((tmp / "evil.png").exists())
            self.assertFalse((te_dir / "evil.png").exists())
            self.assertFalse((te_dir.parent / "evil.png").exists())
            self.assertIn("Hello", (te_dir / "chapter.txt").read_text())
