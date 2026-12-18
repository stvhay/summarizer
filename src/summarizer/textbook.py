"""Textbook chapter ingestion for PDF, EPUB, and scanned book pages, plus figure cropping."""

import json
from pathlib import Path
import re
import shutil

from .config import Config
from .core import FFMPEG_FORCE, atomic_write_json, atomic_write_text, require, run_cmd, safe_path, sha256_file
from .documents import (
    extract_epub_chapter,
    parse_page_range,
    pdf_detect_toc,
    pdf_extract_text,
    pdf_info,
    pdf_render_pages,
    read_epub,
)
from .frames import optimize_images
from .frontmatter import dump_frontmatter

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff"}


def textbook_toc(source: str | Path) -> dict:
    """Inspect table of contents / chapter bounds for a PDF or EPUB textbook."""
    p = safe_path(source)
    require(p.is_file(), f"Textbook file not found: {p}")
    ext = p.suffix.lower()
    if ext == ".epub":
        info = read_epub(p)
        return {
            "status": "ok",
            "format": "epub",
            "book": info["title"],
            "authors": info["authors"],
            "isbn": info["isbn"],
            "chapters": info["toc"],
        }
    if ext == ".pdf":
        info = pdf_info(p)
        chapters = pdf_detect_toc(p)
        return {
            "status": "ok",
            "format": "pdf",
            "book": info["title"],
            "authors": [info["author"]] if info.get("author") else [],
            "total_pages": info["pages"],
            "chapters": chapters,
        }
    require(False, f"Unsupported textbook format '{ext}'; expected .pdf or .epub")
    raise AssertionError("unreachable")


def _match_pdf_chapter(chapters: list[dict], selector: str) -> dict | None:
    if re.fullmatch(r"\d+", selector.strip()):
        idx = int(selector.strip())
        return next((c for c in chapters if c["index"] == idx), None)
    needle = selector.strip().lower()
    return next((c for c in chapters if needle in c["title"].lower()), None)


def prepare_textbook(
    config: Config,
    *,
    sources: list[str],
    slug: str,
    chapter: str | None = None,
    pages: str | None = None,
    book: str | None = None,
    authors: list[str] | None = None,
    edition: str | None = None,
    isbn: str | None = None,
    title: str | None = None,
    render_pages: bool = True,
    dpi: int = 150,
) -> dict:
    """Prepare a textbook chapter workspace from PDF, EPUB, or scanned page images."""
    require(sources, "Provide a PDF, EPUB, or page images")
    require(re.fullmatch(r"[a-z0-9-]+", slug), "Slug must be lowercase alphanumeric/hyphenated")
    d = safe_path(config.workspace / "summaries" / slug)
    d.mkdir(parents=True, exist_ok=True)
    (d / "images").mkdir(exist_ok=True)
    (d / "sources").mkdir(exist_ok=True)

    first = safe_path(sources[0])
    ext = first.suffix.lower()
    rendered_paths: list[Path] = []
    extracted_images: list[Path] = []
    chapter_num: int | str | None = chapter
    chapter_title = title
    pages_label = pages

    if ext == ".pdf":
        require(first.is_file(), f"PDF not found: {first}")
        info = pdf_info(first)
        toc = pdf_detect_toc(first)
        if pages:
            start_pg, end_pg = parse_page_range(pages, info["pages"])
            if chapter and not chapter_title:
                matched = _match_pdf_chapter(toc, chapter)
                if matched:
                    chapter_title = matched["title"]
                    chapter_num = matched["index"]
        elif chapter:
            matched = _match_pdf_chapter(toc, chapter)
            require(
                matched is not None,
                f"Could not resolve chapter '{chapter}' in PDF TOC; pass --pages START-END explicitly",
            )
            assert matched is not None
            start_pg, end_pg = matched["start_page"], matched["end_page"]
            chapter_num = matched["index"]
            chapter_title = chapter_title or matched["title"]
        else:
            require(
                info["pages"] <= 30,
                f"PDF has {info['pages']} pages; specify --chapter or --pages START-END",
            )
            start_pg, end_pg = 1, info["pages"]

        pages_label = f"{start_pg}-{end_pg}" if start_pg != end_pg else str(start_pg)
        pdf_copy = d / "sources" / first.name
        if not pdf_copy.exists():
            shutil.copy2(first, pdf_copy)
        text = pdf_extract_text(first, start_page=start_pg, end_page=end_pg)
        if render_pages:
            rendered_paths = pdf_render_pages(first, d / "pages", start_page=start_pg, end_page=end_pg, dpi=dpi)
        book_title = book or info["title"]
        book_authors = authors or ([info["author"]] if info.get("author") else [])
        book_isbn = isbn
        fmt = "pdf"

    elif ext == ".epub":
        require(first.is_file(), f"EPUB not found: {first}")
        ep_copy = d / "sources" / first.name
        if not ep_copy.exists():
            shutil.copy2(first, ep_copy)
        ep = extract_epub_chapter(first, chapter=chapter or 1, out_images_dir=d / "images")
        text = ep["text"]
        extracted_images = ep["images"]
        chapter_num = ep["chapter_index"]
        chapter_title = chapter_title or ep["chapter_title"]
        book_title = book or ep["book"]
        book_authors = authors or ep["authors"]
        book_isbn = isbn or ep["isbn"]
        fmt = "epub"

    else:
        img_inputs: list[Path] = []
        for s in sources:
            sp = safe_path(s)
            if sp.is_dir():
                img_inputs.extend(sorted(p for p in sp.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTS))
            else:
                require(sp.is_file() and sp.suffix.lower() in IMAGE_EXTS, f"Expected PDF, EPUB, or image file: {sp}")
                img_inputs.append(sp)
        require(img_inputs, "No scanned textbook page images found")
        for idx, img in enumerate(img_inputs, 1):
            shutil.copy2(img, d / "sources" / f"orig-{idx:03d}{img.suffix.lower()}")
        names = [f"page-{idx:03d}.png" for idx in range(1, len(img_inputs) + 1)]
        rendered_paths = optimize_images(img_inputs, d / "pages", names=names, max_width=2000, quality=92)
        text = "# Scanned Textbook Pages\n\nInspect rendered PNGs under `pages/` and crop diagrams via `summarizer textbook crop`.\n"
        book_title = book or slug.replace("-", " ").title()
        book_authors = authors or []
        book_isbn = isbn
        fmt = "images"

    if not chapter_title:
        chapter_title = f"Chapter {chapter_num}" if chapter_num is not None else slug.replace("-", " ").title()
    if chapter_num is not None and isinstance(chapter_num, str) and chapter_num.isdigit():
        chapter_num = int(chapter_num)

    chap_txt = d / "chapter.txt"
    atomic_write_text(chap_txt, text)

    props = {
        "title": chapter_title,
        "type": "textbook-chapter",
        "book": book_title,
        "authors": book_authors or None,
        "edition": edition,
        "isbn": book_isbn,
        "chapter": chapter_num,
        "pages": pages_label,
        "prerequisites": [],
        "tags": ["textbook"],
    }
    draft_lines = [dump_frontmatter(props), f"# {chapter_title}", ""]
    if extracted_images:
        draft_lines.extend(["## Extracted Figures", ""])
        for img in extracted_images:
            draft_lines.append(f"![{img.stem}](images/{img.name})")
        draft_lines.append("")
    draft_lines.extend([
        "## Prerequisites & Notation",
        "",
        "| Symbol | Meaning | Domain / Units |",
        "|---|---|---|",
        "| | | |",
        "",
        "## Core Definitions, Theorems & Derivations",
        "",
        "*Read `chapter.txt` alongside `pages/*.png` before writing definitions and LaTeX derivations.*",
        "",
    ])
    draft = d / "chapter.draft.md"
    if not draft.exists():
        atomic_write_text(draft, "\n".join(draft_lines))

    meta = {
        "type": "textbook-chapter",
        "format": fmt,
        "slug": slug,
        "book": book_title,
        "authors": book_authors,
        "edition": edition,
        "isbn": book_isbn,
        "chapter": chapter_num,
        "chapter_title": chapter_title,
        "pages": pages_label,
        "chapter_text": "chapter.txt",
        "rendered_pages": [str(p.relative_to(d)) for p in rendered_paths],
        "images": [str(p.relative_to(d)) for p in extracted_images],
        "cropped_figures": [],
    }
    atomic_write_json(d / "textbook.json", meta)
    return {"status": "ok", "directory": str(d), "draft": str(draft), **meta}


def crop_figure(
    directory: Path,
    *,
    page: int,
    box: str,
    name: str,
    max_width: int = 1280,
) -> dict:
    """Crop a diagram/equation region (x,y,w,h pixels) from a rendered textbook page into images/."""
    d = safe_path(directory)
    tb_file = d / "textbook.json"
    require(tb_file.is_file(), f"Not a textbook workspace (missing textbook.json): {d}")
    m = re.fullmatch(r"\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*", box)
    require(m is not None, "Invalid --box; expected x,y,w,h in pixels")
    assert m is not None
    x, y, w, h = (int(g) for g in m.groups())
    require(w > 0 and h > 0, "Crop width and height must be positive")
    require(re.fullmatch(r"[A-Za-z0-9._-]+", name), "Invalid figure name")

    pages_dir = d / "pages"
    candidates = [
        pages_dir / f"page-{page:03d}.png",
        pages_dir / f"page-{page:02d}.png",
        pages_dir / f"page-{page:03d}.jpg",
    ]
    src_img = next((c for c in candidates if c.is_file()), None)
    require(src_img is not None, f"Rendered page image for page {page} not found under {pages_dir}")
    assert src_img is not None

    out_name = name if Path(name).suffix.lower() in (".png", ".jpg", ".jpeg") else f"{name}.png"
    dest = safe_path(d / "images" / out_name)
    dest.parent.mkdir(parents=True, exist_ok=True)

    if shutil.which("magick"):
        run_cmd(["magick", src_img, "-crop", f"{w}x{h}+{x}+{y}", "+repage", "-strip", "-resize", f"{max_width}x>", dest])
    else:
        run_cmd([*FFMPEG_FORCE, "-i", src_img, "-vf", f"crop={w}:{h}:{x}:{y},scale='min({max_width},iw)':-2", dest])
    require(dest.is_file() and dest.stat().st_size > 0, f"Crop failed: {dest}")

    data = json.loads(tb_file.read_text(encoding="utf-8"))
    rel = str(dest.relative_to(d))
    if rel not in data.setdefault("cropped_figures", []):
        data["cropped_figures"].append(rel)
    if rel not in data.setdefault("images", []):
        data["images"].append(rel)
    atomic_write_json(tb_file, data)

    return {
        "status": "ok",
        "image": str(dest),
        "markdown": f"![{Path(out_name).stem}](images/{out_name})",
        "sha256": sha256_file(dest),
    }
