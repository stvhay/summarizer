"""Offline tests for textbook chapter ingestion (PDF TOC, page rendering, figure crop, EPUB) and Obsidian publish."""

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

from tests.test_dossier import build_minimal_pdf
from tests.test_recipe import build_minimal_epub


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


class TextbookTest(unittest.TestCase):
    def test_pdf_and_epub_textbook_chapters_crop_and_obsidian(self) -> None:
        with tempfile.TemporaryDirectory(prefix="summarizer-tb-") as raw_tmp:
            tmp = Path(raw_tmp).resolve()
            ws = tmp / "local"
            vault = tmp / "vault"
            env = {**os.environ, "SUMMARIZER_CONFIG": str(tmp / "none.toml")}

            # 1. Multi-page PDF with TOC & chapter headings
            pdf = tmp / "linear-algebra.pdf"
            build_minimal_pdf(
                [
                    "Contents\nChapter 1 Vector Spaces ... 2\nChapter 2 Eigenvalues ... 4",
                    "Chapter 1 Vector Spaces\nDefinition 1.1 A vector space V over F.",
                    "Theorem 1.2 Dimension of finite basis.",
                    "Chapter 2 Eigenvalues\nAx = lambda x.",
                ],
                pdf,
            )
            toc_pdf = cli("textbook", "toc", pdf, env=env)
            self.assertEqual(toc_pdf["format"], "pdf")
            self.assertEqual(len(toc_pdf["chapters"]), 2)
            self.assertEqual(toc_pdf["chapters"][0]["start_page"], 2)
            self.assertEqual(toc_pdf["chapters"][0]["end_page"], 3)

            prep_pdf = cli(
                "textbook", "prepare", pdf, "--workspace", ws,
                "--slug", "linear-algebra-ch1-vectors",
                "--chapter", "1", "--book", "Linear Algebra Done Right",
                "--authors", "Sheldon Axler", "--edition", "4th ed.", env=env,
            )
            tb_dir = Path(prep_pdf["directory"])
            self.assertEqual(prep_pdf["pages"], "2-3")
            chap_txt = (tb_dir / "chapter.txt").read_text()
            self.assertIn("--- Page 2 ---", chap_txt)
            self.assertIn("Definition 1.1", chap_txt)
            self.assertTrue((tb_dir / "pages/page-002.png").is_file())
            self.assertTrue((tb_dir / "pages/page-003.png").is_file())

            # Crop diagram region from rendered page 2
            crop = cli("textbook", "crop", tb_dir, "--page", "2", "--box", "50,60,300,200", "--name", "fig-1-1-basis", env=env)
            cropped_path = Path(crop["image"])
            self.assertTrue(cropped_path.is_file())
            dims = subprocess.check_output(["magick", "identify", "-format", "%wx%h", str(cropped_path)], text=True).strip()
            self.assertEqual(dims, "300x200")

            # Finalize study note and publish to Obsidian Textbooks/<book-slug>/
            (tb_dir / "chapter.md").write_text(
                Path(prep_pdf["draft"]).read_text() + f"\n{crop['markdown']}\n"
            )
            pub_pdf = cli("publish", "obsidian", tb_dir, "--vault", vault, env=env)
            self.assertEqual(pub_pdf["type"], "textbook-chapter")
            self.assertTrue((vault / "Textbooks/linear-algebra-done-right/Vector Spaces.md").is_file())

            # 2. EPUB textbook TOC + chapter + figure extraction + Obsidian publish
            fig_png = tmp / "fig.png"
            subprocess.run(["magick", "-size", "100x60", "xc:navy", str(fig_png)], check=True)
            epub = tmp / "neuro.epub"
            build_minimal_epub(
                epub,
                title="Theoretical Neuroscience",
                chapters=[
                    ("Neural Encoding", "<h1>Chapter 1: Neural Encoding</h1><p>Firing rates and tuning curves.</p>"),
                    ("Information Theory", "<h1>Chapter 2: Information Theory</h1><p>Mutual information I(R; S).</p><img src='images/fig1.png'/>"),
                ],
                image_bytes=fig_png.read_bytes(),
            )
            toc_ep = cli("textbook", "toc", epub, env=env)
            self.assertEqual(toc_ep["format"], "epub")
            self.assertEqual(len(toc_ep["chapters"]), 2)

            prep_ep = cli(
                "textbook", "prepare", epub, "--workspace", ws,
                "--slug", "neuro-ch2-info-theory", "--chapter", "Information", env=env,
            )
            ep_dir = Path(prep_ep["directory"])
            self.assertIn("Mutual information", (ep_dir / "chapter.txt").read_text())
            self.assertTrue((ep_dir / "images/fig1.png").is_file())
            (ep_dir / "chapter.md").write_text(Path(prep_ep["draft"]).read_text())
            cli("publish", "obsidian", ep_dir, "--vault", vault, env=env)
            self.assertTrue((vault / "Textbooks/theoretical-neuroscience/Information Theory.md").is_file())

            cli("check", "--vault", vault, env=env)


if __name__ == "__main__":
    unittest.main()
