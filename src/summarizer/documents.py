"""Shared HTML, PDF (Poppler), and EPUB (stdlib zipfile/XML) extraction helpers."""

from html.parser import HTMLParser
import os
from pathlib import Path
import posixpath
import re
import shutil
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile

from .core import atomic_write_text, require, run_cmd, safe_path

_IGNORED_TAGS = {"script", "style", "noscript", "svg", "template"}


class _HTMLTextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.skip_depth = 0
        self.in_title = False
        self.title_parts: list[str] = []
        self.meta: dict[str, str] = {}
        self.chunks: list[str] = []
        self.list_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if t in _IGNORED_TAGS:
            self.skip_depth += 1
            return
        if self.skip_depth > 0:
            return
        if t == "title":
            self.in_title = True
        elif t == "meta":
            key = (attr_map.get("name") or attr_map.get("property") or "").strip().lower()
            val = attr_map.get("content", "").strip()
            if key and val and key not in self.meta:
                self.meta[key] = val
        elif t in ("h1", "h2", "h3", "h4", "h5", "h6"):
            level = int(t[1])
            self.chunks.append(f"\n\n{'#' * level} ")
        elif t in ("p", "div", "section", "article", "header"):
            self.chunks.append("\n\n")
        elif t == "br":
            self.chunks.append("\n")
        elif t == "li":
            indent = "  " * max(0, self.list_depth - 1)
            self.chunks.append(f"\n{indent}- ")
        elif t in ("ul", "ol"):
            self.list_depth += 1
            self.chunks.append("\n")
        elif t == "blockquote":
            self.chunks.append("\n\n> ")
        elif t == "pre":
            self.chunks.append("\n\n```\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _IGNORED_TAGS:
            self.skip_depth = max(0, self.skip_depth - 1)
            return
        if self.skip_depth > 0:
            return
        if t == "title":
            self.in_title = False
        elif t in ("h1", "h2", "h3", "h4", "h5", "h6", "p", "blockquote"):
            self.chunks.append("\n\n")
        elif t in ("ul", "ol"):
            self.list_depth = max(0, self.list_depth - 1)
            self.chunks.append("\n")
        elif t == "pre":
            self.chunks.append("\n```\n\n")

    def handle_data(self, data: str) -> None:
        if self.skip_depth > 0:
            return
        if self.in_title:
            self.title_parts.append(data)
        text = re.sub(r"[ \t\r\n]+", " ", data)
        if text:
            self.chunks.append(text)


def fetch_url(url: str, *, timeout: int = 60) -> tuple[bytes, str]:
    """Fetch HTTP(S) URL and return (bytes, content_type)."""
    req = urllib.request.Request(url, headers={"User-Agent": "summarizer/0.2 (+https://github.com/stvhay/summarizer)"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        ctype = resp.headers.get("Content-Type", "")
        return resp.read(), ctype


def extract_html(html_text: str) -> dict:
    """Extract title, metadata, and clean Markdown-formatted readable text from HTML."""
    parser = _HTMLTextParser()
    parser.feed(html_text)
    parser.close()
    raw_body = "".join(parser.chunks)
    lines = [re.sub(r" +", " ", ln).strip() for ln in raw_body.splitlines()]
    collapsed = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    title = (
        parser.meta.get("og:title")
        or "".join(parser.title_parts).strip()
        or parser.meta.get("twitter:title")
        or ""
    ).strip()
    author = parser.meta.get("author") or parser.meta.get("article:author") or None
    date = parser.meta.get("article:published_time") or parser.meta.get("date") or parser.meta.get("pubdate") or None
    if date and len(date) >= 10 and re.match(r"^\d{4}-\d{2}-\d{2}", date):
        date = date[:10]
    return {
        "title": title,
        "author": author,
        "date": date,
        "description": parser.meta.get("description") or parser.meta.get("og:description"),
        "text": collapsed,
        "meta": parser.meta,
    }


def pdf_info(pdf_path: Path) -> dict:
    """Extract PDF page count and document metadata via Poppler pdfinfo."""
    p = safe_path(pdf_path)
    require(p.is_file(), f"PDF file not found: {p}")
    require(shutil.which("pdfinfo"), "pdfinfo unavailable; install poppler-utils")
    out = run_cmd(["pdfinfo", str(p)]).decode("utf-8", errors="replace")
    meta: dict[str, str] = {}
    for line in out.splitlines():
        if ":" in line:
            k, _, v = line.partition(":")
            meta[k.strip().lower()] = v.strip()
    pages = int(meta.get("pages", "0") or 0)
    return {
        "title": meta.get("title") or p.stem,
        "author": meta.get("author") or None,
        "pages": pages,
        "raw": meta,
    }


def parse_page_range(spec: str, max_pages: int) -> tuple[int, int]:
    """Parse '12' or '12-34' into inclusive (start, end) 1-based page numbers."""
    text = spec.strip()
    if re.fullmatch(r"\d+", text):
        start = end = int(text)
    else:
        m = re.fullmatch(r"(\d+)\s*[-–:]\s*(\d+)", text)
        require(m is not None, f"Invalid page range '{spec}'; expected N or START-END")
        assert m is not None
        start, end = int(m.group(1)), int(m.group(2))
    require(1 <= start <= end <= max_pages, f"Page range {start}-{end} outside PDF bounds (1..{max_pages})")
    return start, end


def pdf_extract_text(pdf_path: Path, *, start_page: int = 1, end_page: int | None = None, layout: bool = False) -> str:
    """Extract PDF text page-by-page with explicit `--- Page N ---` boundaries."""
    p = safe_path(pdf_path)
    require(shutil.which("pdftotext"), "pdftotext unavailable; install poppler-utils")
    info = pdf_info(p)
    last = end_page or info["pages"]
    require(1 <= start_page <= last <= info["pages"], f"Page range {start_page}-{last} out of bounds (1..{info['pages']})")

    sections: list[str] = []
    for page_num in range(start_page, last + 1):
        cmd = ["pdftotext", "-f", str(page_num), "-l", str(page_num)]
        if layout:
            cmd.append("-layout")
        cmd.extend([str(p), "-"])
        page_text = run_cmd(cmd).decode("utf-8", errors="replace").strip()
        sections.append(f"--- Page {page_num} ---\n\n{page_text}")
    return "\n\n".join(sections).strip() + "\n"


def pdf_render_pages(pdf_path: Path, out_dir: Path, *, start_page: int = 1, end_page: int | None = None, dpi: int = 150) -> list[Path]:
    """Render PDF pages as PNGs via pdftoppm for visual equation/figure inspection and cropping."""
    p = safe_path(pdf_path)
    require(shutil.which("pdftoppm"), "pdftoppm unavailable; install poppler-utils")
    info = pdf_info(p)
    last = end_page or info["pages"]
    require(1 <= start_page <= last <= info["pages"], f"Page range {start_page}-{last} out of bounds (1..{info['pages']})")
    out_dir.mkdir(parents=True, exist_ok=True)
    prefix = out_dir / "page"
    run_cmd(["pdftoppm", "-png", "-r", str(dpi), "-f", str(start_page), "-l", str(last), str(p), str(prefix)])

    # Normalize pdftoppm page numbering (e.g. page-1.png or page-01.png) to page-NNN.png.
    rendered: list[Path] = []
    for page_num in range(start_page, last + 1):
        matches = [
            f
            for f in out_dir.glob("page-*.png")
            if re.fullmatch(rf"page-0*{page_num}", f.stem)
        ]
        require(matches, f"Missing rendered PNG for page {page_num}")
        target = out_dir / f"page-{page_num:03d}.png"
        if matches[0] != target:
            os.replace(matches[0], target)
        rendered.append(target)
    return rendered


def pdf_detect_toc(pdf_path: Path, *, scan_pages: int = 25) -> list[dict]:
    """Detect chapter boundaries from early TOC lines or chapter headings in a PDF."""
    p = safe_path(pdf_path)
    info = pdf_info(p)
    total = info["pages"]
    chapters: list[dict] = []

    # First check early pages for Table of Contents entries (e.g. "Chapter 1 Title ... 15").
    toc_limit = min(total, 15)
    toc_text = pdf_extract_text(p, start_page=1, end_page=toc_limit)
    for line in toc_text.splitlines():
        m = re.match(r"^\s*(?:Chapter\s+)?(\d+)[:.\s]+(.+?)\s*[.\s·]{2,}\s*(\d+)\s*$", line, re.IGNORECASE)
        if m:
            num, title, pg = int(m.group(1)), m.group(2).strip(" .·"), int(m.group(3))
            if 1 <= pg <= total and title:
                chapters.append({"index": num, "title": title, "start_page": pg})

    if not chapters:
        # Fallback: scan page openings for "Chapter N" / "Part N" headings.
        limit = min(total, scan_pages)
        for page_num in range(1, limit + 1):
            text = run_cmd(["pdftotext", "-f", str(page_num), "-l", str(page_num), str(p), "-"]).decode("utf-8", errors="replace")
            head_lines = [ln.strip() for ln in text.splitlines() if ln.strip()][:5]
            joined = " ".join(head_lines)
            m = re.match(r"^(?:Chapter|CHAPTER)\s+(\d+)\b[:.\s-]*(.*)$", head_lines[0]) if head_lines else None
            if m:
                ch_num = int(m.group(1))
                ch_title = m.group(2).strip() or (head_lines[1] if len(head_lines) > 1 else f"Chapter {ch_num}")
                if not any(c["index"] == ch_num for c in chapters):
                    chapters.append({"index": ch_num, "title": ch_title, "start_page": page_num})
            elif not chapters and page_num == 1 and head_lines:
                # Avoid empty TOC when heuristic finds none.
                _ = joined

    # Compute inferred end_page bounds.
    chapters.sort(key=lambda c: c["start_page"])
    for idx, ch in enumerate(chapters):
        next_start = chapters[idx + 1]["start_page"] if idx + 1 < len(chapters) else total + 1
        ch["end_page"] = max(ch["start_page"], next_start - 1)
    return chapters


def _strip_ns(tag: str) -> str:
    return tag.split("}", 1)[-1]


def _epub_resolve(base_dir: str, href: str) -> str:
    clean_href = urllib.parse.unquote(href.split("#", 1)[0])
    if not base_dir or base_dir == ".":
        return posixpath.normpath(clean_href)
    return posixpath.normpath(posixpath.join(base_dir, clean_href))


def read_epub(epub_path: Path) -> dict:
    """Parse EPUB metadata, spine order, and TOC entries using stdlib zipfile + XML."""
    p = safe_path(epub_path)
    require(p.is_file(), f"EPUB file not found: {p}")
    with zipfile.ZipFile(p, "r") as zf:
        container_xml = ET.fromstring(zf.read("META-INF/container.xml"))
        rootfile = None
        for elem in container_xml.iter():
            if _strip_ns(elem.tag) == "rootfile" and elem.attrib.get("full-path"):
                rootfile = elem.attrib["full-path"]
                break
        require(rootfile is not None, "Invalid EPUB: missing rootfile in container.xml")
        assert rootfile is not None
        opf_dir = posixpath.dirname(rootfile)
        opf_root = ET.fromstring(zf.read(rootfile))

        title = p.stem
        creators: list[str] = []
        isbn: str | None = None
        for elem in opf_root.iter():
            local = _strip_ns(elem.tag).lower()
            txt = (elem.text or "").strip()
            if local == "title" and txt and title == p.stem:
                title = txt
            elif local == "creator" and txt:
                creators.append(txt)
            elif local == "identifier" and txt and ("isbn" in str(elem.attrib).lower() or re.fullmatch(r"[0-9X-]{10,17}", txt)):
                isbn = txt

        manifest: dict[str, dict] = {}
        nav_path: str | None = None
        ncx_path: str | None = None
        for elem in opf_root.iter():
            if _strip_ns(elem.tag) == "item":
                item_id = elem.attrib.get("id", "")
                href = elem.attrib.get("href", "")
                mtype = elem.attrib.get("media-type", "")
                props = elem.attrib.get("properties", "")
                resolved = _epub_resolve(opf_dir, href)
                manifest[item_id] = {"href": resolved, "media_type": mtype, "properties": props}
                if "nav" in props.split():
                    nav_path = resolved
                if mtype == "application/x-dtbncx+xml" or resolved.lower().endswith(".ncx"):
                    ncx_path = resolved

        spine: list[str] = []
        for elem in opf_root.iter():
            if _strip_ns(elem.tag) == "itemref":
                idref = elem.attrib.get("idref", "")
                if idref in manifest:
                    spine.append(manifest[idref]["href"])

        toc: list[dict] = []
        if nav_path and nav_path in zf.namelist():
            nav_dir = posixpath.dirname(nav_path)
            nav_root = ET.fromstring(zf.read(nav_path))
            for nav_el in nav_root.iter():
                if _strip_ns(nav_el.tag) == "nav":
                    nav_type = next((v for k, v in nav_el.attrib.items() if k.endswith("type") or k == "type"), "toc")
                    if "toc" in nav_type or not toc:
                        for a_el in nav_el.iter():
                            if _strip_ns(a_el.tag) == "a" and a_el.attrib.get("href"):
                                label = "".join(a_el.itertext()).strip()
                                href_res = _epub_resolve(nav_dir, a_el.attrib["href"])
                                if label and href_res in spine:
                                    toc.append({
                                        "index": len(toc) + 1,
                                        "title": label,
                                        "href": href_res,
                                        "spine_index": spine.index(href_res),
                                    })
                        if toc:
                            break
        elif ncx_path and ncx_path in zf.namelist():
            ncx_dir = posixpath.dirname(ncx_path)
            ncx_root = ET.fromstring(zf.read(ncx_path))
            for np_el in ncx_root.iter():
                if _strip_ns(np_el.tag) == "navPoint":
                    label_el = next((c for c in np_el.iter() if _strip_ns(c.tag) == "text"), None)
                    content_el = next((c for c in np_el.iter() if _strip_ns(c.tag) == "content"), None)
                    if label_el is not None and content_el is not None:
                        label = (label_el.text or "").strip()
                        src = _epub_resolve(ncx_dir, content_el.attrib.get("src", ""))
                        if label and src in spine:
                            toc.append({
                                "index": len(toc) + 1,
                                "title": label,
                                "href": src,
                                "spine_index": spine.index(src),
                            })

        if not toc:
            for idx, sp_href in enumerate(spine, 1):
                toc.append({"index": idx, "title": Path(sp_href).stem, "href": sp_href, "spine_index": idx - 1})

    return {
        "title": title,
        "authors": creators,
        "isbn": isbn,
        "spine": spine,
        "toc": toc,
    }


def extract_epub_chapter(
    epub_path: Path,
    *,
    chapter: str | int = 1,
    out_images_dir: Path | None = None,
) -> dict:
    """Extract an EPUB chapter (by 1-based TOC index or title substring) and its embedded images."""
    info = read_epub(epub_path)
    toc = info["toc"]
    require(toc, "EPUB contains no readable chapters")

    selected_idx = -1
    if isinstance(chapter, int) or re.fullmatch(r"\d+", str(chapter).strip()):
        idx = int(str(chapter).strip())
        require(1 <= idx <= len(toc), f"Chapter {idx} out of range (1..{len(toc)})")
        selected_idx = idx - 1
    else:
        needle = str(chapter).strip().lower()
        for idx, entry in enumerate(toc):
            if needle in entry["title"].lower() or needle in entry["href"].lower():
                selected_idx = idx
                break
        require(selected_idx >= 0, f"No EPUB chapter matched '{chapter}'")

    entry = toc[selected_idx]
    start_sp = entry["spine_index"]
    # Collect spine files up to the next distinct TOC spine entry.
    next_sp = len(info["spine"])
    for later in toc[selected_idx + 1 :]:
        if later["spine_index"] > start_sp:
            next_sp = later["spine_index"]
            break
    spine_slice = info["spine"][start_sp:next_sp]

    text_blocks: list[str] = []
    copied_images: list[Path] = []
    with zipfile.ZipFile(safe_path(epub_path), "r") as zf:
        names = set(zf.namelist())
        for sp_href in spine_slice:
            if sp_href not in names:
                continue
            html_str = zf.read(sp_href).decode("utf-8", errors="replace")
            parsed = extract_html(html_str)
            if parsed["text"]:
                text_blocks.append(parsed["text"])
            if out_images_dir is not None:
                base_dir = posixpath.dirname(sp_href)
                for src_attr in re.findall(r'<img\b[^>]*\bsrc=["\']([^"\']+)["\']', html_str, flags=re.IGNORECASE):
                    img_zip_path = _epub_resolve(base_dir, src_attr)
                    if img_zip_path in names:
                        out_images_dir.mkdir(parents=True, exist_ok=True)
                        dest = out_images_dir / Path(img_zip_path).name
                        dest.write_bytes(zf.read(img_zip_path))
                        copied_images.append(dest)

    return {
        "book": info["title"],
        "authors": info["authors"],
        "isbn": info["isbn"],
        "chapter_index": entry["index"],
        "chapter_title": entry["title"],
        "text": "\n\n".join(text_blocks).strip() + "\n",
        "images": copied_images,
    }
