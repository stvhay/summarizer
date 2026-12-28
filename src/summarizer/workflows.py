"""High-level domain workflows: detect, inspect, ingest, add, scaffold, talks, and visuals."""

from __future__ import annotations

from contextlib import nullcontext
import csv
from datetime import date as dt_date, datetime, timezone
import json
from pathlib import Path
import re
import shutil
from urllib.parse import urlparse

from .asr import align_speakers, diarize_audio, extract_wav, transcribe_audio
from .config import Config
from .core import (
    AUDIO_EXTS,
    IMAGE_EXTS,
    TEXT_EXTS,
    VIDEO_EXTS,
    atomic_write_json,
    atomic_write_text,
    download_url,
    fetch_url,
    format_date,
    format_hms,
    host_matches,
    is_http_url,
    parse_timestamp,
    require,
    safe_path,
    sanitize_public_url,
    sha256_file,
    sha256_text,
    slugify,
    sniff_url,
    validate_id,
    validate_slug,
)
from .docs import (
    extract_epub_chapter,
    extract_html,
    extract_recipe_html,
    looks_like_feed,
    parse_feed,
    parse_page_range,
    pdf_detect_toc,
    pdf_extract_text,
    pdf_info,
    pdf_render_pages,
    pick_episode,
    read_epub,
)
from .frontmatter import dump_frontmatter, extract_title, parse_markdown
from .manifest import MANIFEST_FILE, Item
from .media import acquire_media, canonical_source_digest, embed_chapters, ffprobe_info, run_ytdlp, source_matches_identity
from .subtitles import detect_diarization, format_transcript, parse_srt, render_srt, slice_cues
from .visuals import build_montage, crop_region, extract_burst, extract_overview, extract_scenes, optimize_images


def _is_feed_url_or_path(source: str) -> bool:
    if is_http_url(source):
        path = urlparse(source).path.lower()
        return path.endswith((".xml", ".rss", ".atom")) or "rss" in path or "feed" in path
    p = Path(source)
    return p.is_file() and p.suffix.lower() in (".xml", ".rss", ".atom")


def _parse_feed_source(source: str) -> dict | None:
    """Parse RSS/Atom feed URL or local XML without requiring any episode to have an enclosure."""
    if _is_feed_url_or_path(source):
        raw = fetch_url(source)[0] if is_http_url(source) else safe_path(source).read_bytes()
        return parse_feed(raw, source_url=source)
    if is_http_url(source) and not urlparse(source).path.lower().endswith(tuple(AUDIO_EXTS | VIDEO_EXTS)) and not host_matches(source):
        head, ctype = sniff_url(source)
        if "xml" in ctype.lower() or "rss" in ctype.lower() or looks_like_feed(head):
            return parse_feed(fetch_url(source)[0], source_url=source)
    return None


def _resolve_podcast_source(source: str, episode: str) -> tuple[dict | None, dict | None]:
    """Resolve RSS/Atom feed URL or local XML into `(feed_info, feed_episode)` when applicable."""
    feed_info = _parse_feed_source(source)
    if feed_info is None:
        return None, None
    feed_ep = pick_episode(feed_info["episodes"], episode)
    require(feed_ep["audio_url"], f"Episode '{feed_ep['title']}' lacks an audio enclosure URL")
    return feed_info, feed_ep


def _materialize_document(
    source: str,
    item: Item,
    *,
    default_name: str,
    copy_source: bool,
    dest_dir: Path | None = None,
) -> tuple[Path, bool, str]:
    """Return `(local_path, copied_into_item, sha256)` for local or remote PDF/EPUB sources."""
    target_dir = dest_dir if dest_dir is not None else (item.directory / "sources")
    if is_http_url(source):
        name = Path(urlparse(source).path).name or default_name
        dest = (target_dir / name) if copy_source else (item.ensure_work_dir() / name)
        download_url(source, dest)
        if copy_source:
            item.record(dest)
        return dest, copy_source, sha256_file(dest)
    local = safe_path(source)
    require(local.is_file(), f"Document file not found: {local}")
    digest = sha256_file(local)
    if copy_source:
        target_dir.mkdir(parents=True, exist_ok=True)
        dest = target_dir / local.name
        shutil.copy2(local, dest)
        item.record(dest)
        return dest, True, digest
    return local, False, digest


def detect_kind(sources: list[str], *, explicit: str = "auto") -> str:
    """Infer item kind for `ingest` using bounded sniffing for ambiguous HTTP URLs."""
    if explicit != "auto":
        return explicit
    require(sources, "Provide at least one source or pass --kind dossier")
    first = sources[0]
    if is_http_url(first):
        path = urlparse(first).path.lower()
        if host_matches(first) or path.endswith(tuple(VIDEO_EXTS)):
            return "video"
        if _is_feed_url_or_path(first) or path.endswith(tuple(AUDIO_EXTS)):
            return "podcast"
        if path.endswith((".pdf", ".epub")):
            return "textbook"
        head, ctype = sniff_url(first)
        ctype_l = ctype.lower()
        if "xml" in ctype_l or "rss" in ctype_l or "atom" in ctype_l or looks_like_feed(head):
            return "podcast"
        if "application/pdf" in ctype_l or head.startswith(b"%PDF"):
            return "textbook"
        return "recipe"
    p = Path(first)
    ext = p.suffix.lower()
    if ext in (".xml", ".rss", ".atom") or ext in AUDIO_EXTS:
        return "podcast"
    if ext in VIDEO_EXTS:
        return "video"
    if ext in (".pdf", ".epub"):
        return "textbook"
    if ext in (".html", ".htm"):
        return "recipe"
    if ext in IMAGE_EXTS or p.is_dir():
        return "textbook"
    require(False, f"Cannot infer kind for '{first}'; pass --kind explicitly")
    raise AssertionError("unreachable")


def inspect_source(source: str, config: Config, *, limit: int = 15) -> dict:
    """Read-only inspection of RSS/Atom feeds, PDFs, EPUBs, or media files/URLs."""
    feed_info = _parse_feed_source(source) if (_is_feed_url_or_path(source) or (is_http_url(source) and not host_matches(source) and not urlparse(source).path.lower().endswith(tuple(AUDIO_EXTS | VIDEO_EXTS)))) else None
    if feed_info is not None:
        return {
            "status": "ok",
            "kind": "podcast",
            "show": feed_info["show"],
            "author": feed_info["author"],
            "total_episodes": len(feed_info["episodes"]),
            "episodes": [
                {
                    "index": ep["index"],
                    "title": ep["title"],
                    "date": ep["date"],
                    "duration": ep["duration"],
                    "has_transcript": bool(ep["transcripts"]),
                    "has_chapters": bool(ep["chapters_url"]),
                    "audio_url": ep["audio_url"],
                }
                for ep in feed_info["episodes"][:limit]
            ],
        }

    if is_http_url(source):
        meta = json.loads(run_ytdlp(config, ["--ignore-config", "--no-playlist", "--dump-json", "--no-download", "--", source], log=None))
        return {
            "status": "ok",
            "kind": "video",
            "id": meta.get("id"),
            "title": meta.get("title"),
            "uploader": meta.get("uploader"),
            "duration": meta.get("duration"),
            "date": format_date(meta.get("upload_date")),
            "webpage_url": sanitize_public_url(meta.get("webpage_url") or source),
        }

    p = safe_path(source)
    require(p.is_file(), f"Source not found: {p}")
    ext = p.suffix.lower()
    if ext == ".epub":
        info = read_epub(p)
        return {"status": "ok", "kind": "textbook", "format": "epub", "book": info["title"], "authors": info["authors"], "isbn": info["isbn"], "chapters": info["toc"]}
    if ext == ".pdf":
        info = pdf_info(p)
        return {"status": "ok", "kind": "textbook", "format": "pdf", "book": info["title"], "authors": [info["author"]] if info["author"] else [], "total_pages": info["pages"], "chapters": pdf_detect_toc(p)}
    probe = ffprobe_info(p)
    streams = [{"index": s["index"], "codec_type": s.get("codec_type"), "codec_name": s.get("codec_name"), "lang": s.get("tags", {}).get("language")} for s in probe.get("streams", [])]
    return {"status": "ok", "kind": "media", "file": str(p), "duration": float(probe["format"]["duration"]), "streams": streams}


def _render_recipe_draft(meta: dict, data: dict, hero_rel: str | None = None) -> str:
    props = {
        "title": meta["title"],
        "type": "recipe",
        "source_type": meta["source_type"],
        "source": sanitize_public_url(meta.get("source")),
        "author": meta.get("author"),
        "book": meta.get("book"),
        "isbn": meta.get("isbn"),
        "edition": meta.get("edition"),
        "page": meta.get("page"),
        "cuisine": data.get("cuisine"),
        "course": data.get("course"),
        "servings": data.get("servings"),
        "prep_time": data.get("prep_time"),
        "cook_time": data.get("cook_time"),
        "total_time": data.get("total_time"),
        "tags": ["recipe", *data.get("tags", [])],
    }
    lines = [dump_frontmatter(props), f"# {meta['title']}", ""]
    if hero_rel:
        lines.extend([f"![{meta['title']}]({hero_rel})", ""])
    if data.get("description"):
        lines.extend([data["description"], ""])
    glance = [
        ("Yield", data.get("servings")),
        ("Prep", data.get("prep_time")),
        ("Cook", data.get("cook_time")),
        ("Total", data.get("total_time")),
        ("Cuisine", data.get("cuisine")),
        ("Course", data.get("course")),
    ]
    if any(v for _, v in glance):
        lines.extend(["## Recipe at a Glance", "", "| | |", "|---|---|"])
        lines.extend(f"| {k} | {v} |" for k, v in glance if v)
        lines.append("")
    if data.get("ingredients"):
        lines.extend(["## Ingredients", "", *[f"- {ing}" for ing in data["ingredients"]], ""])
    if data.get("instructions"):
        lines.extend(["## Method", ""])
        for sec in data["instructions"]:
            if sec.get("section"):
                lines.extend([f"### {sec['section']}", ""])
            lines.extend(f"{i}. {step}" for i, step in enumerate(sec["steps"], 1))
            lines.append("")
    elif data.get("raw_text"):
        lines.extend(["## Extracted Source Text", "", data["raw_text"], ""])
    else:
        lines.extend(["## Notes", "", "*Extract full ingredients and numbered steps from the prepared source.*", ""])
    return "\n".join(lines).rstrip() + "\n"


def _detect_recipe_mode(sources: list[str], explicit_from: str) -> str:
    if explicit_from != "auto":
        return explicit_from
    first = sources[0]
    if is_http_url(first):
        path = urlparse(first).path.lower()
        if host_matches(first) or path.endswith(tuple(VIDEO_EXTS)):
            return "video"
        if path.endswith((".pdf", ".epub")):
            return "book"
        return "web"
    p = Path(first)
    ext = p.suffix.lower()
    if ext in (".pdf", ".epub") or ext in IMAGE_EXTS or p.is_dir():
        return "book"
    if ext in VIDEO_EXTS:
        return "video"
    if ext in (".html", ".htm"):
        return "web"
    require(False, f"Cannot infer recipe source mode for '{first}'; pass --from web|video|book")
    raise AssertionError("unreachable")


def _ingest_recipe(
    item: Item,
    config: Config,
    *,
    sources: list[str],
    source_from: str = "auto",
    title: str | None = None,
    author: str | None = None,
    book: str | None = None,
    isbn: str | None = None,
    edition: str | None = None,
    page: str | None = None,
    pages: str | None = None,
    chapter: str | None = None,
    subtitles: str | None = None,
    copy_source: bool = False,
) -> dict:
    mode = _detect_recipe_mode(sources, source_from)
    d = item.directory
    (d / "images").mkdir(exist_ok=True)
    draft = d / "recipe.draft.md"

    if mode == "video":
        src_entry = acquire_media(item, config, source=sources[0], title=title, author=author, subtitles=subtitles)
        archive = item.resolve(src_entry["archive"])
        scenes = extract_scenes(archive, item.ensure_work_dir() / "scenes", threshold=0.25, log=item.log)
        meta = {"source_type": "video", "title": title or src_entry["title"], "author": author, "source": sanitize_public_url(sources[0])}
        item.data["metadata"] = meta
        item.data["title"] = meta["title"]
        if not draft.exists():
            atomic_write_text(draft, _render_recipe_draft(meta, {"tags": []}))
        item.register_note(draft)
        item.save()
        return {"status": "ok", "kind": "recipe", "source_type": "video", "directory": str(d), "draft": str(draft), "scenes": scenes, "source": src_entry}

    if mode == "web":
        src = sources[0]
        raw_bytes = fetch_url(src)[0] if is_http_url(src) else safe_path(src).read_bytes()
        raw_html = d / "sources" / "page.html"
        raw_html.parent.mkdir(parents=True, exist_ok=True)
        raw_html.write_bytes(raw_bytes)
        item.record(raw_html)
        parsed = extract_recipe_html(raw_bytes.decode("utf-8", errors="replace"), url=src if is_http_url(src) else "")
        hero_rel: str | None = None
        if parsed.get("image_url") and is_http_url(parsed["image_url"]):
            try:
                ext = Path(urlparse(parsed["image_url"]).path).suffix.lower()
                if ext not in IMAGE_EXTS:
                    ext = ".jpg"
                hero_file = d / "images" / f"hero{ext}"
                download_url(parsed["image_url"], hero_file, timeout=20, max_bytes=20 * 1024 * 1024)
                item.record(hero_file)
                hero_rel = f"images/{hero_file.name}"
            except Exception as exc:
                item.add_warning(f"Hero image skipped: {exc}")
        public_src = sanitize_public_url(src)
        meta = {"source_type": "web", "title": title or parsed["title"], "author": author or parsed.get("author"), "source": public_src, "extraction": parsed["extraction"]}
        item.data["metadata"] = meta
        item.data["title"] = meta["title"]
        item.upsert_source({"id": "web-recipe", "kind": "web", "source": public_src or src, "title": meta["title"], "content": item.rel(raw_html), "sha256": sha256_file(raw_html), "ready": True})
        if not draft.exists():
            atomic_write_text(draft, _render_recipe_draft(meta, parsed, hero_rel=hero_rel))
        item.register_note(draft)
        item.data["ready"] = True
        item.save()
        return {"status": "ok", "kind": "recipe", "source_type": "web", "extraction": parsed["extraction"], "directory": str(d), "draft": str(draft)}

    first = sources[0]
    ext = Path(urlparse(first).path if is_http_url(first) else first).suffix.lower()
    raw_text = ""
    rendered_pages: list[Path] = []
    src_entry: dict = {"id": "book-source", "kind": "book", "source": sanitize_public_url(first) or first, "ready": True}
    if ext == ".pdf":
        doc_path, copied, digest = _materialize_document(first, item, default_name="recipe.pdf", copy_source=copy_source)
        info = pdf_info(doc_path)
        start_pg, end_pg = parse_page_range(pages or page or f"1-{min(info['pages'], 5)}", info["pages"])
        raw_text = pdf_extract_text(doc_path, start_page=start_pg, end_page=end_pg)
        text_path = d / "sources" / "pages.txt"
        atomic_write_text(text_path, raw_text)
        item.record(text_path)
        rendered_pages = pdf_render_pages(doc_path, d / "pages", start_page=start_pg, end_page=end_pg, dpi=200)
        for rp in rendered_pages:
            item.record(rp)
        src_entry.update(source_sha256=digest, source_copied=copied, content=item.rel(text_path))
        if copied:
            src_entry["copied_path"] = item.rel(doc_path)
        page_label = page or (f"{start_pg}-{end_pg}" if start_pg != end_pg else str(start_pg))
        book_title, book_author = book or info["title"], author or info["author"]
    elif ext == ".epub":
        doc_path, copied, digest = _materialize_document(first, item, default_name="recipe.epub", copy_source=copy_source)
        ep = extract_epub_chapter(doc_path, chapter=chapter or 1, out_images_dir=d / "images")
        raw_text = ep["text"]
        text_path = d / "sources" / "chapter.txt"
        atomic_write_text(text_path, raw_text)
        item.record(text_path)
        for img in ep["images"]:
            item.record(img)
        src_entry.update(source_sha256=digest, source_copied=copied, content=item.rel(text_path))
        if copied:
            src_entry["copied_path"] = item.rel(doc_path)
        page_label = page or str(ep["chapter_title"])
        book_title = book or ep["book"]
        book_author = author or (", ".join(ep["authors"]) or None)
    else:
        img_inputs: list[Path] = []
        for s in sources:
            sp = safe_path(s)
            if sp.is_dir():
                img_inputs.extend(sorted(p for p in sp.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTS))
            else:
                require(sp.is_file() and sp.suffix.lower() in IMAGE_EXTS, f"Expected image file: {sp}")
                img_inputs.append(sp)
        require(img_inputs, "No cookbook page images found")
        names = [f"page-{i:03d}.jpg" for i in range(1, len(img_inputs) + 1)]
        rendered_pages = optimize_images(img_inputs, d / "pages", names=names, max_width=1800, quality=90, log=item.log)
        for rp in rendered_pages:
            item.record(rp)
        page_label, book_title, book_author = page, book, author

    meta = {"source_type": "book", "title": title or item.slug.replace("-", " ").title(), "author": book_author, "book": book_title, "isbn": isbn, "edition": edition, "page": page_label, "pages_rendered": [item.rel(p) for p in rendered_pages]}
    item.data["metadata"] = meta
    item.data["title"] = meta["title"]
    item.upsert_source(src_entry)
    if not draft.exists():
        atomic_write_text(draft, _render_recipe_draft(meta, {"raw_text": raw_text, "tags": []}))
    item.register_note(draft)
    item.data["ready"] = True
    item.save()
    return {"status": "ok", "kind": "recipe", "source_type": "book", "directory": str(d), "pages": meta["pages_rendered"], "draft": str(draft)}


def _match_pdf_chapter(chapters: list[dict], selector: str) -> dict | None:
    if re.fullmatch(r"\d+", selector.strip()):
        return next((c for c in chapters if c["index"] == int(selector.strip())), None)
    needle = selector.strip().lower()
    return next((c for c in chapters if needle in c["title"].lower()), None)


def _ingest_textbook(
    item: Item,
    *,
    sources: list[str],
    chapter: str | None = None,
    pages: str | None = None,
    book: str | None = None,
    authors: list[str] | None = None,
    edition: str | None = None,
    isbn: str | None = None,
    title: str | None = None,
    render_pages: bool = True,
    dpi: int = 150,
    copy_source: bool = False,
) -> dict:
    d = item.directory
    (d / "images").mkdir(exist_ok=True)
    first = sources[0]
    ext = Path(urlparse(first).path if is_http_url(first) else first).suffix.lower()
    rendered_paths: list[Path] = []
    extracted_images: list[Path] = []
    chapter_num: int | str | None = chapter
    chapter_title = title
    pages_label = pages
    src_entry: dict = {"id": "textbook-source", "source": sanitize_public_url(first) or first, "ready": True}

    if ext == ".pdf" or (is_http_url(first) and ext != ".epub"):
        doc_path, copied, digest = _materialize_document(first, item, default_name="textbook.pdf", copy_source=copy_source)
        info = pdf_info(doc_path)
        toc = pdf_detect_toc(doc_path)
        if pages:
            start_pg, end_pg = parse_page_range(pages, info["pages"])
            if chapter and not chapter_title:
                matched = _match_pdf_chapter(toc, chapter)
                if matched:
                    chapter_title, chapter_num = matched["title"], matched["index"]
        elif chapter:
            matched = _match_pdf_chapter(toc, chapter)
            require(matched is not None, f"Could not resolve chapter '{chapter}' in PDF TOC; pass --pages START-END")
            assert matched is not None
            start_pg, end_pg = matched["start_page"], matched["end_page"]
            chapter_num = matched["index"]
            chapter_title = chapter_title or matched["title"]
        else:
            require(info["pages"] <= 30, f"PDF has {info['pages']} pages; specify --chapter or --pages START-END")
            start_pg, end_pg = 1, info["pages"]

        pages_label = f"{start_pg}-{end_pg}" if start_pg != end_pg else str(start_pg)
        text = pdf_extract_text(doc_path, start_page=start_pg, end_page=end_pg)
        if render_pages:
            rendered_paths = pdf_render_pages(doc_path, d / "pages", start_page=start_pg, end_page=end_pg, dpi=dpi)
            for rp in rendered_paths:
                item.record(rp)
        src_entry.update(kind="pdf", source_sha256=digest, source_copied=copied)
        if copied:
            src_entry["copied_path"] = item.rel(doc_path)
        book_title = book or info["title"]
        book_authors = authors or ([info["author"]] if info.get("author") else [])
        book_isbn, fmt = isbn, "pdf"
    elif ext == ".epub":
        doc_path, copied, digest = _materialize_document(first, item, default_name="textbook.epub", copy_source=copy_source)
        ep = extract_epub_chapter(doc_path, chapter=chapter or 1, out_images_dir=d / "images")
        text = ep["text"]
        extracted_images = ep["images"]
        for img in extracted_images:
            item.record(img)
        chapter_num = ep["chapter_index"]
        chapter_title = chapter_title or ep["chapter_title"]
        book_title = book or ep["book"]
        book_authors = authors or ep["authors"]
        book_isbn, fmt = isbn or ep["isbn"], "epub"
        src_entry.update(kind="epub", source_sha256=digest, source_copied=copied)
        if copied:
            src_entry["copied_path"] = item.rel(doc_path)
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
        names = [f"page-{i:03d}.png" for i in range(1, len(img_inputs) + 1)]
        rendered_paths = optimize_images(img_inputs, d / "pages", names=names, max_width=2000, quality=92, log=item.log)
        for rp in rendered_paths:
            item.record(rp)
        text = "# Scanned Textbook Pages\n\nInspect rendered PNGs under `pages/` and crop diagrams via `summarizer visuals crop`.\n"
        book_title, book_authors, book_isbn, fmt = book or item.slug.replace("-", " ").title(), authors or [], isbn, "images"
        src_entry.update(kind="images")

    if not chapter_title:
        chapter_title = f"Chapter {chapter_num}" if chapter_num is not None else item.slug.replace("-", " ").title()
    if isinstance(chapter_num, str) and chapter_num.isdigit():
        chapter_num = int(chapter_num)

    chap_txt = d / "chapter.txt"
    atomic_write_text(chap_txt, text)
    item.record(chap_txt)
    src_entry["content"] = item.rel(chap_txt)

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
        draft_lines.extend(["## Extracted Figures", "", *[f"![{img.stem}](images/{img.name})" for img in extracted_images], ""])
    draft_lines.extend(["## Prerequisites & Notation", "", "| Symbol | Meaning | Domain / Units |", "|---|---|---|", "| | | |", "", "## Core Definitions, Theorems & Derivations", "", "*Read `chapter.txt` alongside `pages/*.png` before writing definitions and LaTeX derivations.*", ""])
    draft = d / "chapter.draft.md"
    if not draft.exists():
        atomic_write_text(draft, "\n".join(draft_lines))
    item.register_note(draft)

    item.data["title"] = chapter_title
    item.data["metadata"] = {
        "format": fmt, "book": book_title, "authors": book_authors, "edition": edition,
        "isbn": book_isbn, "chapter": chapter_num, "pages": pages_label,
        "pages_rendered": [item.rel(p) for p in rendered_paths],
        "images": [item.rel(p) for p in extracted_images], "cropped_figures": [],
    }
    item.upsert_source(src_entry)
    item.data["ready"] = True
    item.save()
    return {"status": "ok", "kind": "textbook", "directory": str(d), "draft": str(draft), **item.data["metadata"]}


def ingest(
    config: Config,
    *,
    sources: list[str],
    slug: str,
    kind: str = "auto",
    source_id: str | None = None,
    title: str | None = None,
    author: str | None = None,
    show: str | None = None,
    event: str | None = None,
    date: str | None = None,
    episode: str = "0",
    subtitles: str | Path | None = None,
    subtitle_stream: int | None = None,
    language: str | None = None,
    model: str | Path | None = None,
    diarize: str | None = None,
    num_speakers: int | None = None,
    source_subtitles_checked: bool = False,
    group_transcript: bool = True,
    montage_interval: float = 240.0,
    source_from: str = "auto",
    book: str | None = None,
    authors: list[str] | None = None,
    edition: str | None = None,
    isbn: str | None = None,
    page: str | None = None,
    pages: str | None = None,
    chapter: str | None = None,
    render_pages: bool = True,
    dpi: int = 150,
    copy_source: bool = False,
) -> dict:
    """Unified ingestion entry point across all 6 item kinds."""
    validate_slug(slug)
    resolved_kind = detect_kind(sources, explicit=kind)
    item_dir = safe_path(config.workspace / "summaries" / slug)

    with Item.create(item_dir, kind=resolved_kind, slug=slug, title=title) as item:
        if resolved_kind == "dossier":
            (item.directory / "sources").mkdir(exist_ok=True)
            (item.directory / "images").mkdir(exist_ok=True)
            item.data["ready"] = True
            if title:
                item.data["title"] = title
            item.save()
            return {"status": "ok", "kind": "dossier", "directory": str(item.directory), "title": item.data["title"]}

        require(sources, f"Provide a source for --kind {resolved_kind}")

        if resolved_kind == "video":
            src = acquire_media(
                item, config, source=sources[0], source_id=source_id, title=title, author=author, date=date,
                subtitles=subtitles, subtitle_stream=subtitle_stream, language=language, model=model,
                diarize=diarize, num_speakers=num_speakers, source_subtitles_checked=source_subtitles_checked,
                group_transcript=group_transcript,
            )
            return {"status": "ok", "kind": "video", "directory": str(item.directory), "manifest": str(item.manifest_path), "warnings": item.data["warnings"], **src}

        if resolved_kind == "podcast":
            feed_info, feed_ep = _resolve_podcast_source(sources[0], episode)
            src = acquire_media(
                item, config, source=sources[0], source_id=source_id, title=title, author=author, show=show, date=date,
                audio_only=True, subtitles=subtitles, language=language, model=model, diarize=diarize,
                num_speakers=num_speakers, feed_episode=feed_ep, feed_info=feed_info,
            )
            return {"status": "ok", "kind": "podcast", "directory": str(item.directory), "manifest": str(item.manifest_path), "warnings": item.data["warnings"], **src}

        if resolved_kind == "conference":
            src = acquire_media(
                item, config, source=sources[0], source_id=source_id, title=title, date=date,
                subtitles=subtitles, skip_transcript=True,
            )
            archive = item.resolve(src["archive"])
            montages = build_montage(archive, item.ensure_work_dir() / "montage", interval=montage_interval, log=item.log)
            if event:
                item.data["metadata"]["event"] = event
            if date:
                item.data["metadata"]["date"] = format_date(date)
            item.save()
            return {"status": "ok", "kind": "conference", "directory": str(item.directory), "manifest": str(item.manifest_path), "archive": str(archive), "montages": [str(m) for m in montages], "duration": src["duration"]}

        if resolved_kind == "recipe":
            return _ingest_recipe(
                item, config, sources=sources, source_from=source_from, title=title, author=author,
                book=book, isbn=isbn, edition=edition, page=page, pages=pages, chapter=chapter,
                subtitles=str(subtitles) if subtitles else None, copy_source=copy_source,
            )

        if resolved_kind == "textbook":
            return _ingest_textbook(
                item, sources=sources, chapter=chapter, pages=pages, book=book, authors=authors,
                edition=edition, isbn=isbn, title=title, render_pages=render_pages, dpi=dpi,
                copy_source=copy_source,
            )

    require(False, f"Unsupported kind: {resolved_kind}")
    raise AssertionError("unreachable")


def _detect_add_kind(source: str, explicit: str) -> str:
    if explicit != "auto":
        return explicit
    if is_http_url(source):
        path = urlparse(source).path.lower()
        if path.endswith(".pdf"):
            return "pdf"
        if path.endswith(".epub"):
            return "epub"
        if path.endswith((".xml", ".rss", ".atom")) or "rss" in path or path.endswith(tuple(AUDIO_EXTS)):
            return "podcast"
        if host_matches(source) or path.endswith(tuple(VIDEO_EXTS)):
            return "video"
        head, ctype = sniff_url(source)
        if "pdf" in ctype.lower() or head.startswith(b"%PDF"):
            return "pdf"
        if "xml" in ctype.lower() or "rss" in ctype.lower() or looks_like_feed(head):
            return "podcast"
        return "web"
    ext = Path(source).suffix.lower()
    if ext == ".pdf":
        return "pdf"
    if ext == ".epub":
        return "epub"
    if ext in TEXT_EXTS:
        return "markdown"
    if ext in (".xml", ".rss", ".atom") or ext in AUDIO_EXTS:
        return "podcast"
    if ext in VIDEO_EXTS:
        return "video"
    if ext in (".html", ".htm"):
        return "web"
    require(False, f"Cannot infer source kind for '{source}'; pass --kind explicitly")
    raise AssertionError("unreachable")


def add_source(
    directory: Path,
    config: Config,
    source: str,
    *,
    kind: str = "auto",
    source_id: str | None = None,
    label: str | None = None,
    subtitles: str | Path | None = None,
    language: str | None = None,
    chapter: str | None = None,
    episode: str = "0",
    copy_source: bool = False,
) -> dict:
    """Add a heterogeneous source (web, pdf, epub, markdown, video, podcast/RSS) to an existing item."""
    resolved_kind = _detect_add_kind(source, kind)
    remote = is_http_url(source)
    feed_info = feed_ep = None
    episode_guid: str | None = None
    src_sha256: str | None = None
    source_digest = canonical_source_digest(source)
    feed_digest: str | None = None
    if resolved_kind == "podcast":
        feed_info, feed_ep = _resolve_podcast_source(source, episode)
        if feed_ep is not None:
            feed_digest = source_digest
            raw_guid = str(feed_ep.get("guid") or "")
            audio_url = feed_ep["audio_url"]
            if raw_guid and raw_guid != audio_url and not is_http_url(raw_guid):
                episode_guid = raw_guid
            else:
                episode_guid = "sha256:" + sha256_text(raw_guid or audio_url, 32)
    if not remote and feed_ep is None:
        local_p = safe_path(source)
        require(local_p.is_file(), f"Source file not found: {local_p}")
        src_sha256 = sha256_file(local_p)

    with Item.open(directory, readonly=False) as item:
        resume_id: str | None = None
        for prev in item.data.get("sources", []):
            same = source_matches_identity(
                prev,
                source=source,
                source_digest=source_digest,
                feed_digest=feed_digest,
                episode_guid=episode_guid,
                src_sha256=src_sha256,
            )
            if same and (source_id is None or prev.get("id") == source_id):
                if prev.get("ready") is not False:
                    return {"status": "ok", "resumed": True, "directory": str(item.directory), "source": prev}
                resume_id = prev["id"]
                break

        idx = len(item.data.get("sources", [])) + 1
        stem = feed_ep["title"] if feed_ep is not None else Path(urlparse(source).path or source).stem
        src_id = validate_id(source_id or resume_id or f"src-{idx:02d}-{slugify(label or stem, max_words=3)}")
        owner = item.find_source(source_id=src_id)
        if owner is not None:
            same_owner = source_matches_identity(
                owner,
                source=source,
                source_digest=source_digest,
                feed_digest=feed_digest,
                episode_guid=episode_guid,
                src_sha256=src_sha256,
            )
            require(same_owner, f"Source ID '{src_id}' already belongs to a different source")
            if owner.get("ready") is not False:
                return {"status": "ok", "resumed": True, "directory": str(item.directory), "source": owner}

        subdir = f"sources/{src_id}"
        src_dir = item.resolve(subdir)
        src_dir.mkdir(parents=True, exist_ok=True)

        if resolved_kind in ("video", "podcast"):
            entry = acquire_media(
                item, config, source=source, source_id=src_id, title=label,
                audio_only=(resolved_kind == "podcast"), subtitles=subtitles,
                language=language, feed_episode=feed_ep, feed_info=feed_info, subdir=subdir,
            )
            return {"status": "ok", "directory": str(item.directory), "source": entry}

        public_source = sanitize_public_url(source) if remote else source
        if resolved_kind == "web":
            raw_bytes = fetch_url(source)[0] if remote else safe_path(source).read_bytes()
            raw_html = src_dir / "raw.html"
            raw_html.write_bytes(raw_bytes)
            parsed = extract_html(raw_bytes.decode("utf-8", errors="replace"))
            src_title = label or parsed["title"] or src_id
            content_md = src_dir / "content.md"
            atomic_write_text(content_md, f"# {src_title}\n\n{parsed['text']}\n")
            meta = {"id": src_id, "kind": "web", "url": public_source, "title": src_title, "author": parsed["author"], "date": parsed["date"], "sha256": sha256_file(raw_html), "fetched_at": datetime.now(timezone.utc).isoformat()}
            atomic_write_json(src_dir / "meta.json", meta)
            item.record(raw_html)
            item.record(content_md)
            entry = {"id": src_id, "kind": "web", "source": public_source, "source_digest": source_digest, "title": src_title, "author": parsed["author"], "date": parsed["date"], "content": item.rel(content_md), "sha256": meta["sha256"], "word_count": len(parsed["text"].split()), "ready": True}
        elif resolved_kind == "pdf":
            pdf_path, copied, digest = _materialize_document(source, item, default_name=f"{src_id}.pdf", copy_source=True if remote else copy_source, dest_dir=src_dir)
            info = pdf_info(pdf_path)
            text = pdf_extract_text(pdf_path)
            content_txt = src_dir / "content.txt"
            atomic_write_text(content_txt, text)
            item.record(content_txt)
            entry = {"id": src_id, "kind": "pdf", "source": public_source if remote else Path(source).name, "source_digest": source_digest if remote else None, "source_sha256": digest, "title": label or info["title"] or pdf_path.stem, "author": info["author"], "pages": info["pages"], "content": item.rel(content_txt), "sha256": digest, "source_copied": copied, "copied_path": item.rel(pdf_path) if copied else None, "word_count": len(text.split()), "ready": True}
        elif resolved_kind == "epub":
            ep_path, copied, digest = _materialize_document(source, item, default_name=f"{src_id}.epub", copy_source=True if remote else copy_source, dest_dir=src_dir)
            ep = extract_epub_chapter(ep_path, chapter=chapter or 1, out_images_dir=src_dir / "images")
            content_txt = src_dir / "content.txt"
            atomic_write_text(content_txt, ep["text"])
            item.record(content_txt)
            for img in ep["images"]:
                item.record(img)
            entry = {"id": src_id, "kind": "epub", "source": public_source if remote else Path(source).name, "source_digest": source_digest if remote else None, "source_sha256": digest, "title": label or ep["chapter_title"], "book": ep["book"], "content": item.rel(content_txt), "sha256": digest, "source_copied": copied, "copied_path": item.rel(ep_path) if copied else None, "word_count": len(ep["text"].split()), "ready": True}
        elif resolved_kind == "markdown":
            src_p = safe_path(source)
            require(src_p.is_file(), f"Text file not found: {src_p}")
            dest = src_dir / src_p.name
            shutil.copy2(src_p, dest)
            item.record(dest)
            props, body = parse_markdown(dest.read_text(encoding="utf-8-sig"))
            digest = sha256_file(dest)
            entry = {"id": src_id, "kind": "markdown", "source": src_p.name, "source_sha256": digest, "title": label or extract_title(props, body, src_p.stem), "author": props.get("author") or props.get("speaker"), "date": props.get("date"), "content": item.rel(dest), "sha256": digest, "word_count": len(body.split()), "ready": True}
        else:
            require(False, f"Unsupported source kind: {resolved_kind}")

        item.upsert_source(entry)
        item.save()
        return {"status": "ok", "directory": str(item.directory), "source": entry}


def scaffold_item(directory: Path) -> dict:
    """Generate editable `synthesis.md` (dossier) or `README.md` (conference)."""
    with Item.open(directory, readonly=False) as item:
        if item.kind == "conference":
            item.close()
            return build_conference_index(directory)
        synth = item.directory / "synthesis.md"
        if synth.exists():
            return {"status": "ok", "already_exists": True, "path": str(synth)}
        sources = item.data.get("sources", [])
        props = {
            "title": item.data["title"],
            "type": "dossier",
            "compiled": dt_date.today().isoformat(),
            "sources": [s.get("title") or s["id"] for s in sources],
            "tags": ["dossier"],
        }
        lines = [
            dump_frontmatter(props).rstrip("\n"),
            "",
            f"# {item.data['title']}",
            "",
            "> **Scope note:** Separate verified consensus facts from commentary, speculation, and unresolved discrepancies.",
            "",
            "## Sources Overview",
            "",
            "| ID | Kind | Title | Words |",
            "|---|---|---|---|",
            *[f"| `{s['id']}` | {s['kind']} | {s.get('title') or s['id']} | {s.get('word_count', 0)} |" for s in sources],
            "",
            "## Top-Level Synthesis",
            "",
            "*Synthesize verified consensus timeline, claims, and quantitative discrepancies across sources.*",
            "",
        ]
        for s in sources:
            lines.extend([f"## {s.get('title') or s['id']}", "", f"Source file: `{s.get('content') or s.get('transcript', '')}`", ""])
        refs = []
        for s in sources:
            raw_ref = str(s.get("source") or "")
            display_ref = sanitize_public_url(raw_ref) if is_http_url(raw_ref) else (s.get("content") or Path(raw_ref).name)
            refs.append(f"- **{s.get('title') or s['id']}** ({s['kind']}): {display_ref}")
        lines.extend(["## References", *refs, ""])
        atomic_write_text(synth, "\n".join(lines))
        # Editable scaffold note: tracked under `notes`, NOT hashed in `files`.
        item.register_note(synth)
        item.save()
        return {"status": "ok", "already_exists": False, "path": str(synth)}


def _parse_talk_specs(schedule: str | Path | None, talk_specs: list[str] | None) -> list[dict]:
    items: list[dict] = []
    if schedule:
        p = safe_path(schedule)
        require(p.is_file(), f"Schedule file not found: {p}")
        if p.suffix.lower() == ".json":
            raw = json.loads(p.read_text(encoding="utf-8"))
            items = list(raw if isinstance(raw, list) else raw["talks"])
        elif p.suffix.lower() == ".csv":
            with p.open("r", encoding="utf-8-sig", newline="") as handle:
                items = list(csv.DictReader(handle))
        else:
            require(False, "Schedule file must be .json or .csv")
    for spec in talk_specs or []:
        parts = [pt.strip() for pt in spec.split("|")]
        require(len(parts) >= 3, f"Invalid --talk '{spec}'; expected START|END|TITLE[|SPEAKER]")
        items.append({"start": parts[0], "end": parts[1], "title": parts[2], "speaker": parts[3] if len(parts) > 3 else None})
    require(items, "Provide --schedule FILE or at least one --talk START|END|TITLE[|SPEAKER]")
    return items


def set_talks(
    directory: Path,
    *,
    schedule: str | Path | None = None,
    talks: list[str] | None = None,
    write_chapters: bool = True,
) -> dict:
    """Register conference talk boundaries, create talk dirs, and write MKV chapters."""
    with Item.open(directory, readonly=False) as item:
        src = item.primary_media_source()
        require(src is not None and src.get("archive"), "Conference item lacks media archive")
        assert src is not None
        archive = item.resolve(src["archive"])
        duration = float(src.get("duration") or ffprobe_info(archive)["format"]["duration"])
        raw_items = _parse_talk_specs(schedule, talks)

        parsed: list[dict] = []
        prev_end = 0.0
        for idx, raw in enumerate(raw_items, 1):
            start_s = parse_timestamp(str(raw["start"]))
            end_s = parse_timestamp(str(raw["end"]))
            require(0.0 <= start_s < end_s <= duration + 1.0, f"Talk {idx} out of bounds: {start_s}..{end_s} (duration {duration:.2f}s)")
            require(start_s + 0.01 >= prev_end, f"Talk {idx} overlaps previous talk")
            prev_end = end_s
            talk_title = str(raw.get("title") or f"Talk {idx}").strip()
            folder = f"{idx:02d}-{slugify(talk_title, max_words=5)}"
            (item.directory / folder / "images").mkdir(parents=True, exist_ok=True)
            talk_id = validate_id(str(raw.get("abstract") or raw.get("id") or f"talk-{idx:02d}").strip())
            parsed.append({
                "number": idx, "id": talk_id, "title": talk_title,
                "speaker": raw.get("speaker") or None, "affiliation": raw.get("affiliation") or None,
                "start_sec": round(start_s, 3), "end_sec": round(end_s, 3),
                "start_hms": format_hms(start_s), "end_hms": format_hms(end_s),
                "folder": folder, "summary_file": f"{folder}/{talk_id}.md",
            })

        backend = None
        if write_chapters:
            ch_list = [
                {"title": f"{t['number']:02d}. {t['title']}" + (f" — {t['speaker']}" if t.get("speaker") else ""), "start_sec": t["start_sec"], "end_sec": t["end_sec"]}
                for t in parsed
            ]
            backend = embed_chapters(archive, ch_list, log=item.log)
            item.record(archive)

        item.data["talks"] = parsed
        item.save()
        return {"status": "ok", "directory": str(item.directory), "talks": parsed, "chapter_backend": backend}


def transcribe_talks(
    directory: Path,
    config: Config,
    *,
    talk_numbers: list[int] | None = None,
    language: str | None = None,
    model: str | Path | None = None,
    diarize: str | None = None,
    num_speakers: int | None = None,
) -> dict:
    """Slice session subtitles or run per-talk ASR/diarization without transcribing intermissions."""
    with Item.open(directory, readonly=False) as item:
        talks = item.data.get("talks", [])
        require(talks, "No talks registered; run `summarizer talks set` first")
        src = item.primary_media_source()
        require(src is not None and src.get("archive"), "Conference item lacks archive")
        assert src is not None
        archive = item.resolve(src["archive"])
        sess_srt = item.resolve(src["session_subtitles"]) if src.get("session_subtitles") else None
        sess_cues = parse_srt(sess_srt.read_text(encoding="utf-8-sig")) if (sess_srt and sess_srt.is_file()) else None
        lang = language or config.language
        diarize_mode = diarize or config.diarize_backend

        targets = talks if not talk_numbers else [t for t in talks if t["number"] in set(talk_numbers)]
        require(targets, f"No talks matched {talk_numbers}")

        completed: list[dict] = []
        for talk in targets:
            talk_dir = item.resolve(talk["folder"])
            talk_dir.mkdir(parents=True, exist_ok=True)
            out_srt = talk_dir / "subtitles.srt"
            out_txt = talk_dir / "transcript.txt"
            start_s, end_s = float(talk["start_sec"]), float(talk["end_sec"])

            if sess_cues is not None:
                cues = slice_cues(sess_cues, int(round(start_s * 1000)), int(round(end_s * 1000)))
                require(cues, f"No session subtitle cues fell inside talk {talk['number']}")
                atomic_write_text(out_srt, render_srt(cues))
            else:
                tmp_wav = item.ensure_work_dir() / f"talk-{talk['number']:02d}.wav"
                try:
                    extract_wav(archive, tmp_wav, start=start_s, duration=end_s - start_s, log=item.log)
                    cues, _ = transcribe_audio(
                        tmp_wav, out_srt, config, language=lang,
                        model_path=Path(model) if model else config.whisper_model,
                        tinydiarize=(diarize_mode == "tinydiarize"), log=item.log,
                    )
                    if not detect_diarization(cues)[0] and diarize_mode not in ("off", "tinydiarize"):
                        segs = diarize_audio(tmp_wav, config, backend=diarize_mode, num_speakers=num_speakers, log=item.log)
                        if segs:
                            cues = align_speakers(cues, segs)
                    atomic_write_text(out_srt, render_srt(cues))
                finally:
                    tmp_wav.unlink(missing_ok=True)

            header = f"# {talk['title']}\n# Session window: {talk['start_hms']} - {talk['end_hms']} (relative timestamps)\n\n"
            atomic_write_text(out_txt, header + format_transcript(cues, group_paragraphs=True))
            item.record(out_srt)
            item.record(out_txt)
            completed.append({"number": talk["number"], "folder": talk["folder"], "transcript": str(out_txt), "subtitles": str(out_srt), "cue_count": len(cues)})
        item.save()
        return {"status": "ok", "directory": str(item.directory), "transcribed": completed}


def build_conference_index(directory: Path) -> dict:
    """Write or refresh editable conference `README.md` Map of Content."""
    with Item.open(directory, readonly=False) as item:
        talks = item.data.get("talks", [])
        require(talks, "No talks registered; run `summarizer talks set` first")
        meta = item.data.get("metadata", {})
        src = item.primary_media_source() or {}
        props = {
            "title": item.data["title"],
            "type": "conference",
            "event": meta.get("event"),
            "date": meta.get("date"),
            "source": sanitize_public_url(src.get("source")),
            "duration": format_hms(float(meta.get("duration") or src.get("duration"))) if (meta.get("duration") or src.get("duration")) else None,
            "talks": len(talks),
            "tags": ["conference"],
        }
        lines = [
            dump_frontmatter(props).rstrip("\n"),
            "",
            f"# {item.data['title']}",
            "",
            "| # | Window | Talk | Speaker |",
            "|---|---|---|---|",
            *[f"| {t['number']} | `{t['start_hms']}–{t['end_hms']}` | [{t['title']}]({t['summary_file']}) | {t.get('speaker') or '—'} |" for t in talks],
            "",
        ]
        readme = item.directory / "README.md"
        atomic_write_text(readme, "\n".join(lines))
        item.register_note(readme)
        item.save()
        return {"status": "ok", "directory": str(item.directory), "index": str(readme), "talks": len(talks)}


def _resolve_media_target(directory: Path, talk: int | None) -> tuple[Path, Path, float | None, float | None, Path | None]:
    d = safe_path(directory)
    if (d / MANIFEST_FILE).is_file():
        with Item.open(d, readonly=True) as item:
            src = item.primary_media_source()
            require(src is not None and src.get("archive"), f"No media archive found in {d}")
            assert src is not None
            archive = item.resolve(src["archive"])
            if talk is not None:
                t = next((x for x in item.data.get("talks", []) if x["number"] == talk), None)
                require(t is not None, f"Talk #{talk} not found")
                assert t is not None
                # Store talk visual candidates inside `.work/talks/<folder>` so `clean --apply` sweeps them.
                return archive, item.work_dir / "talks" / t["folder"], float(t["start_sec"]), float(t["end_sec"]), item.work_dir / "commands.log"
            return archive, item.work_dir, None, None, item.work_dir / "commands.log"
    mkvs = sorted(d.glob("*.mkv"))
    require(mkvs, f"No video archive found in {d}")
    return mkvs[0], d / "frames", None, None, None


def run_visuals(
    directory: Path | None,
    action: str,
    *,
    images: list[str] | None = None,
    out: str | None = None,
    names: list[str] | None = None,
    max_width: int = 1280,
    quality: int = 85,
    talk: int | None = None,
    at: list[float] | None = None,
    threshold: float = 0.25,
    min_interval: float = 2.0,
    interval: float = 240.0,
    cols: int = 4,
    rows: int = 4,
    start: str | None = None,
    end: str | None = None,
    max_frames: int = 48,
    page: int | None = None,
    box: str | None = None,
    name: str | None = None,
) -> dict:
    """Unified visual extraction dispatcher (`overview`, `burst`, `scenes`, `montage`, `crop`, `optimize`)."""
    if action == "optimize":
        require(images, "Provide input image path(s)")
        out_dir = Path(out) if out else (safe_path(directory) / "images" if directory else Path("images"))
        outs = optimize_images([Path(p) for p in images or []], out_dir, names=names, max_width=max_width, quality=quality)
        return {"status": "ok", "images": [str(p) for p in outs]}

    require(directory is not None, f"Provide item directory for `visuals {action}`")
    assert directory is not None
    d = safe_path(directory)

    # Hold exclusive lock for the full visual extraction (including crop) so concurrent `clean --apply` cannot race.
    ctx = Item.open(d, readonly=False) if (d / MANIFEST_FILE).is_file() else nullcontext(None)
    with ctx as item:
        if action == "crop":
            require(page is not None and box and name, "Provide --page, --box x,y,w,h, and --name")
            assert page is not None and box is not None and name is not None
            require(bool(re.fullmatch(r"[A-Za-z0-9._-]+", name)), "Invalid figure name")
            pages_dir = d / "pages"
            src_img = next((pages_dir / pat for pat in (f"page-{page:03d}.png", f"page-{page:02d}.png", f"page-{page:03d}.jpg") if (pages_dir / pat).is_file()), None)
            require(src_img is not None, f"Rendered page image for page {page} not found under {pages_dir}")
            assert src_img is not None
            out_name = name if Path(name).suffix.lower() in (".png", ".jpg", ".jpeg", ".webp") else f"{name}.png"
            dest = d / "images" / out_name
            crop_region(src_img, dest, box=box, max_width=max_width)
            if item is not None:
                rel = item.record(dest)
                figs = item.data.setdefault("metadata", {}).setdefault("cropped_figures", [])
                if rel not in figs:
                    figs.append(rel)
                item.save()
            return {"status": "ok", "image": str(dest), "markdown": f"![{Path(out_name).stem}](images/{out_name})", "sha256": sha256_file(dest)}

        if item is not None:
            src = item.primary_media_source()
            require(src is not None and src.get("archive"), f"No media archive found in {d}")
            assert src is not None
            archive = item.resolve(src["archive"])
            work_dir = item.ensure_work_dir()
            if talk is not None:
                t = next((x for x in item.data.get("talks", []) if x["number"] == talk), None)
                require(t is not None, f"Talk #{talk} not found")
                assert t is not None
                base_out = work_dir / "talks" / t["folder"]
                talk_start, talk_end = float(t["start_sec"]), float(t["end_sec"])
            else:
                base_out = work_dir
                talk_start = talk_end = None
            log = item.log
        else:
            archive, base_out, talk_start, talk_end, log = _resolve_media_target(d, talk)
        t_start = parse_timestamp(start) if start else talk_start
        t_end = parse_timestamp(end) if end else talk_end

        if action == "overview":
            paths, times = extract_overview(archive, base_out / "overview", count=12, start=t_start, end=t_end, log=log)
            return {"status": "ok", "archive": str(archive), "frames": [str(p) for p in paths], "timestamps": times}
        if action == "burst":
            require(at, "Provide --at timestamp(s) in seconds")
            assert at is not None
            if talk_start is not None and talk_end is not None:
                require(all(talk_start <= t < talk_end for t in at), f"Timestamps must fall inside talk window {talk_start}..{talk_end}")
            paths = extract_burst(archive, base_out / "burst", at, burst_size=5, log=log)
            return {"status": "ok", "archive": str(archive), "frames": [str(p) for p in paths]}
        if action == "scenes":
            items = extract_scenes(archive, base_out / "scenes", threshold=threshold, min_interval=min_interval, start=t_start, end=t_end, max_frames=max_frames, log=log)
            return {"status": "ok", "archive": str(archive), "frames": items}
        if action == "montage":
            sheets = build_montage(archive, base_out / "montage", interval=interval, cols=cols, rows=rows, start=t_start, end=t_end, log=log)
            return {"status": "ok", "archive": str(archive), "montages": [str(p) for p in sheets]}

    require(False, f"Unsupported visuals action: {action}")
    raise AssertionError("unreachable")
