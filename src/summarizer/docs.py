"""Document parsers: HTML, schema.org recipes, RSS/Atom feeds, PDF (Poppler), and EPUB."""

from __future__ import annotations

import email.utils
import html as html_lib
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import posixpath
import re
import shutil
from urllib.parse import unquote, urljoin, urlparse
import xml.etree.ElementTree as ET
import zipfile

from .core import contained_path, format_date, require, run_cmd, safe_path

PODCAST_NS = "https://podcastindex.org/namespace/1.0"
ITUNES_NS = "http://www.itunes.com/dtds/podcast-1.0.dtd"
ATOM_NS = "http://www.w3.org/2005/Atom"
_IGNORED_HTML_TAGS = {"script", "style", "noscript", "svg", "template"}


def _strip_ns(tag: str) -> str:
    return tag.split("}", 1)[-1]


def _clean_text(raw: object) -> str:
    return re.sub(r"\s+", " ", html_lib.unescape(str(raw))).strip() if raw is not None else ""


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
        amap = {k.lower(): (v or "") for k, v in attrs}
        if t in _IGNORED_HTML_TAGS:
            self.skip_depth += 1
            return
        if self.skip_depth > 0:
            return
        if t == "title":
            self.in_title = True
        elif t == "meta":
            key = (amap.get("name") or amap.get("property") or "").strip().lower()
            val = amap.get("content", "").strip()
            if key and val and key not in self.meta:
                self.meta[key] = val
        elif t in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self.chunks.append(f"\n\n{'#' * int(t[1])} ")
        elif t in ("p", "div", "section", "article", "header"):
            self.chunks.append("\n\n")
        elif t == "br":
            self.chunks.append("\n")
        elif t == "li":
            self.chunks.append(f"\n{'  ' * max(0, self.list_depth - 1)}- ")
        elif t in ("ul", "ol"):
            self.list_depth += 1
            self.chunks.append("\n")
        elif t == "blockquote":
            self.chunks.append("\n\n> ")
        elif t == "pre":
            self.chunks.append("\n\n```\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _IGNORED_HTML_TAGS:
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


def extract_html(html_text: str) -> dict:
    """Extract title, author, date, description, and readable Markdown text from HTML."""
    parser = _HTMLTextParser()
    parser.feed(html_text)
    parser.close()
    lines = [re.sub(r" +", " ", ln).strip() for ln in "".join(parser.chunks).splitlines()]
    collapsed = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    title = (
        parser.meta.get("og:title")
        or "".join(parser.title_parts).strip()
        or parser.meta.get("twitter:title")
        or ""
    ).strip()
    raw_date = parser.meta.get("article:published_time") or parser.meta.get("date") or parser.meta.get("pubdate")
    return {
        "title": title,
        "author": parser.meta.get("author") or parser.meta.get("article:author") or None,
        "date": format_date(raw_date),
        "description": parser.meta.get("description") or parser.meta.get("og:description"),
        "text": collapsed,
        "meta": parser.meta,
    }


def parse_iso_duration(raw: object) -> str | None:
    """Convert ISO-8601 duration (e.g. PT1H30M) into concise human text."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    match = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", text, flags=re.IGNORECASE)
    if not match:
        return text
    days, hours, mins, secs = (int(g or 0) for g in match.groups())
    total_hours = days * 24 + hours
    parts = []
    if total_hours:
        parts.append(f"{total_hours}h")
    if mins:
        parts.append(f"{mins}m")
    if secs and not total_hours:
        parts.append(f"{secs}s")
    return " ".join(parts) or None


def _find_recipe_jsonld(node: object) -> dict | None:
    if isinstance(node, list):
        for item in node:
            found = _find_recipe_jsonld(item)
            if found:
                return found
        return None
    if isinstance(node, dict):
        rtype = node.get("@type")
        types = [rtype] if isinstance(rtype, str) else (list(rtype) if isinstance(rtype, list) else [])
        if any(str(t).lower().endswith("recipe") for t in types):
            return node
        if "@graph" in node:
            found = _find_recipe_jsonld(node["@graph"])
            if found:
                return found
        for val in node.values():
            if isinstance(val, (dict, list)):
                found = _find_recipe_jsonld(val)
                if found:
                    return found
    return None


def _extract_author(raw: object) -> str | None:
    if isinstance(raw, str):
        return _clean_text(raw) or None
    if isinstance(raw, dict):
        return _clean_text(raw.get("name")) or None
    if isinstance(raw, list):
        names = [n for n in (_extract_author(x) for x in raw) if n]
        return ", ".join(names) or None
    return None


def _extract_image_url(raw: object) -> str | None:
    if isinstance(raw, str):
        return raw.strip() or None
    if isinstance(raw, dict):
        val = raw.get("url") or raw.get("contentUrl")
        return str(val).strip() if val else None
    if isinstance(raw, list) and raw:
        return _extract_image_url(raw[0])
    return None


def _extract_instructions(raw: object) -> list[dict]:
    if not raw:
        return []
    if isinstance(raw, str):
        lines = [_clean_text(ln) for ln in raw.splitlines() if _clean_text(ln)]
        return [{"section": None, "steps": lines}] if lines else []
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    sections: list[dict] = []
    default_steps: list[str] = []

    def flush() -> None:
        nonlocal default_steps
        if default_steps:
            sections.append({"section": None, "steps": default_steps})
            default_steps = []

    for item in raw:
        if isinstance(item, str):
            text = _clean_text(item)
            if text:
                default_steps.append(text)
        elif isinstance(item, dict):
            itype = str(item.get("@type") or "").lower()
            if "howtosection" in itype or "itemListElement" in item:
                flush()
                sec_name = _clean_text(item.get("name")) or "Method"
                sub_steps = [
                    _clean_text(sub if isinstance(sub, str) else (sub.get("text") or sub.get("name") if isinstance(sub, dict) else ""))
                    for sub in (item.get("itemListElement") or [])
                ]
                sub_steps = [s for s in sub_steps if s]
                if sub_steps:
                    sections.append({"section": sec_name, "steps": sub_steps})
            else:
                text = _clean_text(item.get("text") or item.get("name"))
                if text:
                    default_steps.append(text)
    flush()
    return sections


class _MicrodataRecipeParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.recipe_depth = 0
        self.depth = 0
        self.prop_stack: list[tuple[int, str, list[str]]] = []
        self.props: dict[str, list[str]] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.depth += 1
        amap = {k.lower(): (v or "") for k, v in attrs}
        if "schema.org/recipe" in amap.get("itemtype", "").lower() and self.recipe_depth == 0:
            self.recipe_depth = self.depth
        if self.recipe_depth > 0 and amap.get("itemprop"):
            prop = amap["itemprop"].strip()
            content = (amap.get("content") or amap.get("datetime") or amap.get("src") or "").strip()
            if tag.lower() in ("meta", "img", "time", "link") and content:
                self.props.setdefault(prop, []).append(content)
            else:
                self.prop_stack.append((self.depth, prop, [content] if content and tag.lower() == "time" else []))

    def handle_endtag(self, _tag: str) -> None:
        while self.prop_stack and self.prop_stack[-1][0] >= self.depth:
            _, prop, parts = self.prop_stack.pop()
            text = _clean_text(" ".join(parts))
            if text:
                self.props.setdefault(prop, []).append(text)
        if self.recipe_depth == self.depth:
            self.recipe_depth = 0
        self.depth -= 1

    def handle_data(self, data: str) -> None:
        if self.prop_stack:
            self.prop_stack[-1][2].append(data)


class _JsonLdScriptParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self._in_jsonld = False
        self._buf: list[str] = []
        self.blocks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "script":
            amap = {k.lower(): (v or "") for k, v in attrs}
            if "application/ld+json" in amap.get("type", "").lower():
                self._in_jsonld = True
                self._buf = []

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "script" and self._in_jsonld:
            self.blocks.append("".join(self._buf).strip())
            self._in_jsonld = False
            self._buf = []

    def handle_data(self, data: str) -> None:
        if self._in_jsonld:
            self._buf.append(data)


class _ImgSrcParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.srcs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "img":
            for k, v in attrs:
                if k.lower() == "src" and v:
                    self.srcs.append(v)
                    break


def extract_recipe_html(html_str: str, url: str = "") -> dict:
    """Extract recipe data via JSON-LD, Microdata, or readable HTML fallback (linear-time parsers)."""
    jp = _JsonLdScriptParser()
    jp.feed(html_str)
    jp.close()
    for raw_json in jp.blocks:
        if not raw_json:
            continue
        try:
            parsed = json.loads(raw_json)
        except json.JSONDecodeError:
            continue
        rec = _find_recipe_jsonld(parsed)
        if rec:
            raw_ing = rec.get("recipeIngredient") or rec.get("ingredients") or []
            if isinstance(raw_ing, str):
                raw_ing = [raw_ing]
            elif not isinstance(raw_ing, list):
                raw_ing = []
            ingredients = [_clean_text(i) for i in raw_ing if _clean_text(i)]
            img_url = _extract_image_url(rec.get("image"))
            if img_url and url:
                img_url = urljoin(url, img_url)
            keywords = rec.get("keywords")
            tags = (
                [t.strip() for t in keywords.split(",") if t.strip()]
                if isinstance(keywords, str)
                else ([_clean_text(t) for t in keywords if _clean_text(t)] if isinstance(keywords, list) else [])
            )
            cat = rec.get("recipeCategory")
            cui = rec.get("recipeCuisine")
            yld = rec.get("recipeYield")
            return {
                "extraction": "json-ld",
                "title": _clean_text(rec.get("name")) or "Untitled Recipe",
                "author": _extract_author(rec.get("author")),
                "description": _clean_text(rec.get("description")) or None,
                "servings": _clean_text(yld[0] if isinstance(yld, list) and yld else yld) or None,
                "prep_time": parse_iso_duration(rec.get("prepTime")),
                "cook_time": parse_iso_duration(rec.get("cookTime")),
                "total_time": parse_iso_duration(rec.get("totalTime")),
                "course": (", ".join(_clean_text(x) for x in cat) if isinstance(cat, list) else _clean_text(cat)) or None,
                "cuisine": (", ".join(_clean_text(x) for x in cui) if isinstance(cui, list) else _clean_text(cui)) or None,
                "ingredients": ingredients,
                "instructions": _extract_instructions(rec.get("recipeInstructions")),
                "image_url": img_url,
                "tags": tags,
            }

    mp = _MicrodataRecipeParser()
    mp.feed(html_str)
    mp.close()
    if mp.props:
        p = mp.props
        steps = [_clean_text(s) for s in p.get("recipeInstructions", []) if _clean_text(s)]
        img_url = p.get("image", [None])[0]
        if img_url and url:
            img_url = urljoin(url, img_url)
        return {
            "extraction": "microdata",
            "title": (p.get("name") or ["Untitled Recipe"])[0],
            "author": (p.get("author") or [None])[0],
            "description": (p.get("description") or [None])[0],
            "servings": (p.get("recipeYield") or [None])[0],
            "prep_time": parse_iso_duration((p.get("prepTime") or [None])[0]),
            "cook_time": parse_iso_duration((p.get("cookTime") or [None])[0]),
            "total_time": parse_iso_duration((p.get("totalTime") or [None])[0]),
            "course": (p.get("recipeCategory") or [None])[0],
            "cuisine": (p.get("recipeCuisine") or [None])[0],
            "ingredients": [_clean_text(i) for i in (p.get("recipeIngredient") or p.get("ingredients") or []) if _clean_text(i)],
            "instructions": [{"section": None, "steps": steps}] if steps else [],
            "image_url": img_url,
            "tags": [],
        }

    fallback = extract_html(html_str)
    return {
        "extraction": "html-fallback",
        "title": fallback["title"] or "Untitled Recipe",
        "author": fallback["author"],
        "description": fallback["description"],
        "servings": None,
        "prep_time": None,
        "cook_time": None,
        "total_time": None,
        "course": None,
        "cuisine": None,
        "ingredients": [],
        "instructions": [],
        "raw_text": fallback["text"],
        "image_url": None,
        "tags": [],
    }


def _parse_pub_date(raw: str | None) -> str | None:
    if not raw:
        return None
    text = raw.strip()
    if re.match(r"^\d{4}-\d{2}-\d{2}", text):
        return text[:10]
    try:
        return email.utils.parsedate_to_datetime(text).date().isoformat()
    except (TypeError, ValueError):
        return text


def looks_like_feed(data: bytes) -> bool:
    """Return True if leading bytes look like RSS or Atom XML."""
    head = data.lstrip()[:256].decode("utf-8", errors="ignore").lower()
    return head.startswith("<?xml") or "<rss" in head or "<feed" in head


def parse_feed(xml_bytes: bytes, *, source_url: str = "") -> dict:
    """Parse RSS 2.0 or Atom podcast feed XML into show metadata and episodes."""
    root = ET.fromstring(xml_bytes)
    root_name = _strip_ns(root.tag).lower()
    episodes: list[dict] = []

    if root_name == "rss" or root.find("channel") is not None:
        channel = root.find("channel")
        require(channel is not None, "Invalid RSS feed: missing <channel>")
        assert channel is not None
        show_title = (channel.findtext("title") or "").strip()
        show_link = (channel.findtext("link") or source_url).strip()
        show_author = (channel.findtext(f"{{{ITUNES_NS}}}author") or channel.findtext("managingEditor") or "").strip()
        for idx, item in enumerate(channel.findall("item")):
            enclosure = item.find("enclosure")
            audio_url = enclosure.attrib.get("url", "").strip() if enclosure is not None else ""
            audio_type = enclosure.attrib.get("type", "").strip() if enclosure is not None else ""
            transcripts = [
                {"url": tr.attrib["url"].strip(), "type": tr.attrib.get("type", "").strip()}
                for tr in item.findall(f"{{{PODCAST_NS}}}transcript")
                if tr.attrib.get("url", "").strip()
            ]
            ch_el = item.find(f"{{{PODCAST_NS}}}chapters")
            episodes.append({
                "index": idx,
                "title": (item.findtext("title") or f"Episode {idx + 1}").strip(),
                "guid": (item.findtext("guid") or audio_url or f"ep-{idx}").strip(),
                "link": (item.findtext("link") or "").strip(),
                "date": _parse_pub_date(item.findtext("pubDate")),
                "duration": (item.findtext(f"{{{ITUNES_NS}}}duration") or "").strip() or None,
                "audio_url": audio_url,
                "audio_type": audio_type,
                "transcripts": transcripts,
                "chapters_url": ch_el.attrib.get("url", "").strip() if ch_el is not None else None,
                "description": (item.findtext("description") or "").strip(),
            })
    elif root_name == "feed":
        show_title = (root.findtext(f"{{{ATOM_NS}}}title") or root.findtext("title") or "").strip()
        show_author = (root.findtext(f"{{{ATOM_NS}}}author/{{{ATOM_NS}}}name") or "").strip()
        show_link = source_url
        for idx, entry in enumerate(root.findall(f"{{{ATOM_NS}}}entry") or root.findall("entry")):
            audio_url = audio_type = ""
            for link in entry.findall(f"{{{ATOM_NS}}}link") or entry.findall("link"):
                if link.attrib.get("rel") == "enclosure":
                    audio_url = link.attrib.get("href", "").strip()
                    audio_type = link.attrib.get("type", "").strip()
                    break
            episodes.append({
                "index": idx,
                "title": (entry.findtext(f"{{{ATOM_NS}}}title") or entry.findtext("title") or f"Episode {idx + 1}").strip(),
                "guid": (entry.findtext(f"{{{ATOM_NS}}}id") or entry.findtext("id") or f"ep-{idx}").strip(),
                "link": "",
                "date": _parse_pub_date(entry.findtext(f"{{{ATOM_NS}}}published") or entry.findtext("published")),
                "duration": None,
                "audio_url": audio_url,
                "audio_type": audio_type,
                "transcripts": [],
                "chapters_url": None,
                "description": "",
            })
    else:
        require(False, f"Unsupported feed root tag: {root.tag}")

    return {"show": show_title, "author": show_author or None, "link": show_link or None, "episodes": episodes}


def pick_episode(episodes: list[dict], selector: str) -> dict:
    """Select an episode by 0-based index or title/GUID substring."""
    require(episodes, "Feed contains no episodes")
    if re.fullmatch(r"\d+", selector.strip()):
        idx = int(selector.strip())
        require(0 <= idx < len(episodes), f"Episode index {idx} out of range (0..{len(episodes) - 1})")
        return episodes[idx]
    needle = selector.strip().lower()
    matches = [ep for ep in episodes if needle in ep["title"].lower() or needle in ep["guid"].lower()]
    require(matches, f"No episode matched '{selector}'")
    return matches[0]


def pick_feed_transcript(transcripts: list[dict]) -> dict | None:
    """Choose best native Podcasting 2.0 transcript entry (JSON > SRT > VTT)."""
    if not transcripts:
        return None
    for mime in ("application/json", "application/srt", "application/x-subrip", "text/vtt", "text/srt"):
        for tr in transcripts:
            if mime in tr.get("type", "").lower():
                return tr
    for ext in (".json", ".srt", ".vtt"):
        for tr in transcripts:
            if urlparse(tr["url"]).path.lower().endswith(ext):
                return tr
    return transcripts[0]


def transcript_ext(tr: dict) -> str:
    """Infer file extension for a feed transcript entry."""
    ctype = tr.get("type", "").lower()
    path = urlparse(tr["url"]).path.lower()
    if "json" in ctype or path.endswith(".json"):
        return ".json"
    if "vtt" in ctype or path.endswith(".vtt"):
        return ".vtt"
    return ".srt"


def pdf_info(pdf_path: Path) -> dict:
    """Extract PDF page count and metadata via Poppler pdfinfo."""
    p = safe_path(pdf_path)
    require(p.is_file(), f"PDF file not found: {p}")
    require(shutil.which("pdfinfo"), "pdfinfo unavailable; install poppler-utils")
    out = run_cmd(["pdfinfo", str(p)]).decode("utf-8", errors="replace")
    meta = {}
    for line in out.splitlines():
        if ":" in line:
            k, _, v = line.partition(":")
            meta[k.strip().lower()] = v.strip()
    return {
        "title": meta.get("title") or p.stem,
        "author": meta.get("author") or None,
        "pages": int(meta.get("pages", "0") or 0),
        "raw": meta,
    }


def parse_page_range(spec: str, max_pages: int) -> tuple[int, int]:
    """Parse '12' or '12-34' into inclusive 1-based page bounds."""
    text = spec.strip()
    if re.fullmatch(r"\d+", text):
        start = end = int(text)
    else:
        match = re.fullmatch(r"(\d+)\s*[-–:]\s*(\d+)", text)
        require(match is not None, f"Invalid page range '{spec}'; expected N or START-END")
        assert match is not None
        start, end = int(match.group(1)), int(match.group(2))
    require(1 <= start <= end <= max_pages, f"Page range {start}-{end} outside PDF bounds (1..{max_pages})")
    return start, end


def pdf_extract_text(pdf_path: Path, *, start_page: int = 1, end_page: int | None = None, layout: bool = False) -> str:
    """Extract PDF text page-by-page with explicit page markers."""
    p = safe_path(pdf_path)
    require(shutil.which("pdftotext"), "pdftotext unavailable; install poppler-utils")
    info = pdf_info(p)
    last = end_page or info["pages"]
    require(1 <= start_page <= last <= info["pages"], f"Page range {start_page}-{last} out of bounds (1..{info['pages']})")
    sections = []
    for page_num in range(start_page, last + 1):
        cmd = ["pdftotext", "-f", str(page_num), "-l", str(page_num)]
        if layout:
            cmd.append("-layout")
        cmd.extend([str(p), "-"])
        page_text = run_cmd(cmd).decode("utf-8", errors="replace").strip()
        sections.append(f"--- Page {page_num} ---\n\n{page_text}")
    return "\n\n".join(sections).strip() + "\n"


def pdf_render_pages(
    pdf_path: Path,
    out_dir: Path,
    *,
    start_page: int = 1,
    end_page: int | None = None,
    dpi: int = 150,
) -> list[Path]:
    """Render PDF pages to normalized `page-NNN.png` files via pdftoppm."""
    p = safe_path(pdf_path)
    require(shutil.which("pdftoppm"), "pdftoppm unavailable; install poppler-utils")
    info = pdf_info(p)
    last = end_page or info["pages"]
    require(1 <= start_page <= last <= info["pages"], f"Page range {start_page}-{last} out of bounds (1..{info['pages']})")
    out_dir.mkdir(parents=True, exist_ok=True)
    run_cmd(["pdftoppm", "-png", "-r", str(dpi), "-f", str(start_page), "-l", str(last), str(p), str(out_dir / "page")])
    rendered: list[Path] = []
    for page_num in range(start_page, last + 1):
        matches = [f for f in out_dir.glob("page-*.png") if re.fullmatch(rf"page-0*{page_num}", f.stem)]
        require(matches, f"Missing rendered PNG for page {page_num}")
        target = out_dir / f"page-{page_num:03d}.png"
        if matches[0] != target:
            os.replace(matches[0], target)
        rendered.append(target)
    return rendered


def pdf_detect_toc(pdf_path: Path, *, scan_pages: int = 25) -> list[dict]:
    """Detect chapter boundaries via mutool outline (if installed), TOC text, or heading scan."""
    p = safe_path(pdf_path)
    total = pdf_info(p)["pages"]
    chapters: list[dict] = []

    if shutil.which("mutool"):
        try:
            outline = run_cmd(["mutool", "show", str(p), "outline"]).decode("utf-8", errors="replace")
            for line in outline.splitlines():
                if line.startswith(("\t", " ")):
                    continue
                match = re.match(r'^"([^"]+)"\s+#(\d+)', line.strip())
                if match:
                    pg = int(match.group(2))
                    if 1 <= pg <= total:
                        chapters.append({"index": len(chapters) + 1, "title": match.group(1).strip(), "start_page": pg})
        except Exception:
            chapters = []

    if not chapters:
        toc_text = pdf_extract_text(p, start_page=1, end_page=min(total, 15))
        seen_nums: set[int] = set()
        for line in toc_text.splitlines():
            # Reject dotted subsections like `1.1 Background ... 2` so only top-level chapters match.
            match = re.match(r"^\s*(?:Chapter\s+)?(\d+)(?!\.\d)[:.\s]+(.+?)\s*[.\s·]{2,}\s*(\d+)\s*$", line, re.IGNORECASE)
            if match:
                num, title, pg = int(match.group(1)), match.group(2).strip(" .·"), int(match.group(3))
                if 1 <= pg <= total and title and num not in seen_nums:
                    seen_nums.add(num)
                    chapters.append({"index": num, "title": title, "start_page": pg})

    if not chapters:
        for page_num in range(1, min(total, scan_pages) + 1):
            text = run_cmd(["pdftotext", "-f", str(page_num), "-l", str(page_num), str(p), "-"]).decode("utf-8", errors="replace")
            head = [ln.strip() for ln in text.splitlines() if ln.strip()][:5]
            match = re.match(r"^(?:Chapter|CHAPTER)\s+(\d+)\b[:.\s-]*(.*)$", head[0]) if head else None
            if match:
                ch_num = int(match.group(1))
                ch_title = match.group(2).strip() or (head[1] if len(head) > 1 else f"Chapter {ch_num}")
                if not any(c["index"] == ch_num for c in chapters):
                    chapters.append({"index": ch_num, "title": ch_title, "start_page": page_num})

    chapters.sort(key=lambda c: c["start_page"])
    for idx, ch in enumerate(chapters):
        next_start = chapters[idx + 1]["start_page"] if idx + 1 < len(chapters) else total + 1
        ch["end_page"] = max(ch["start_page"], next_start - 1)
    return chapters


_EPUB_MEMBER_MAX_BYTES = 20 * 1024 * 1024
_EPUB_TOTAL_MAX_BYTES = 100 * 1024 * 1024


def _read_zip_member(zf: zipfile.ZipFile, name: str, *, budget: list[int], max_bytes: int = _EPUB_MEMBER_MAX_BYTES) -> bytes:
    """Stream one zip member enforcing per-file and total decompression budgets."""
    chunks: list[bytes] = []
    size = 0
    with zf.open(name, "r") as stream:
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            size += len(chunk)
            budget[0] += len(chunk)
            require(size <= max_bytes, f"EPUB entry '{name}' exceeded {max_bytes} byte limit")
            require(budget[0] <= _EPUB_TOTAL_MAX_BYTES, f"EPUB exceeded {_EPUB_TOTAL_MAX_BYTES} byte extraction limit")
            chunks.append(chunk)
    return b"".join(chunks)


def _epub_split_href(href: str) -> tuple[str, str | None]:
    path_part, sep, frag = href.partition("#")
    return path_part, (unquote(frag) if sep and frag else None)


class _AnchorOffsetParser(HTMLParser):
    def __init__(self, html_str: str, targets: set[str]) -> None:
        super().__init__(convert_charrefs=False)
        self.targets = targets
        self.offsets: dict[str, int] = {}
        self._line_starts = [0]
        pos = 0
        while True:
            idx = html_str.find("\n", pos)
            if idx == -1:
                break
            pos = idx + 1
            self._line_starts.append(pos)

    def handle_starttag(self, _tag: str, attrs: list[tuple[str, str | None]]) -> None:
        for k, v in attrs:
            if k.lower() in ("id", "name") and v and v in self.targets and v not in self.offsets:
                lineno, col = self.getpos()
                if 1 <= lineno <= len(self._line_starts):
                    self.offsets[v] = self._line_starts[lineno - 1] + col


def _slice_xhtml_fragment(
    html_str: str,
    start_frag: str | None,
    end_frag: str | None,
    *,
    end_candidates: list[str] | None = None,
) -> str:
    """Slice XHTML between anchor id/name markers in linear time via HTMLParser."""
    if start_frag and end_frag == start_frag:
        end_frag = None
    targets = {f for f in [start_frag, end_frag, *(end_candidates or [])] if f}
    if not targets:
        return html_str
    parser = _AnchorOffsetParser(html_str, targets)
    parser.feed(html_str)
    parser.close()
    start_pos = parser.offsets.get(start_frag, 0) if start_frag else 0
    if end_candidates is not None:
        end_pos = len(html_str)
        for cand in end_candidates:
            pos = parser.offsets.get(cand)
            if pos is not None and pos > start_pos:
                end_pos = pos
                break
    else:
        end_pos = parser.offsets.get(end_frag, len(html_str)) if end_frag else len(html_str)
        if end_pos < start_pos:
            end_pos = len(html_str)
    return html_str[start_pos:end_pos]


def _epub_resolve(base_dir: str, href: str) -> str:
    clean_href = unquote(href.split("#", 1)[0])
    if not base_dir or base_dir == ".":
        return posixpath.normpath(clean_href)
    return posixpath.normpath(posixpath.join(base_dir, clean_href))


def _safe_archive_basename(member_path: str) -> str | None:
    """Return sanitized flat filename from an archive member path, rejecting traversal."""
    cleaned = member_path.replace("\\", "/")
    if cleaned.startswith("/") or ".." in posixpath.normpath(cleaned).split("/"):
        return None
    name = posixpath.basename(cleaned).strip()
    if not name or name in (".", "..") or "\x00" in name:
        return None
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)


def read_epub(epub_path: Path) -> dict:
    """Parse EPUB metadata, spine, and TOC (EPUB3 nav, EPUB2 ncx, or spine fallback)."""
    p = safe_path(epub_path)
    require(p.is_file(), f"EPUB file not found: {p}")
    budget = [0]
    with zipfile.ZipFile(p, "r") as zf:
        container_xml = ET.fromstring(_read_zip_member(zf, "META-INF/container.xml", budget=budget))
        rootfile = next(
            (el.attrib["full-path"] for el in container_xml.iter() if _strip_ns(el.tag) == "rootfile" and el.attrib.get("full-path")),
            None,
        )
        require(rootfile is not None, "Invalid EPUB: missing rootfile in container.xml")
        assert rootfile is not None
        opf_dir = posixpath.dirname(rootfile)
        opf_root = ET.fromstring(_read_zip_member(zf, rootfile, budget=budget))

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
        nav_path = ncx_path = None
        for elem in opf_root.iter():
            if _strip_ns(elem.tag) == "item":
                resolved = _epub_resolve(opf_dir, elem.attrib.get("href", ""))
                props = elem.attrib.get("properties", "")
                mtype = elem.attrib.get("media-type", "")
                manifest[elem.attrib.get("id", "")] = {"href": resolved, "media_type": mtype, "properties": props}
                if "nav" in props.split():
                    nav_path = resolved
                if mtype == "application/x-dtbncx+xml" or resolved.lower().endswith(".ncx"):
                    ncx_path = resolved

        spine = [manifest[el.attrib["idref"]]["href"] for el in opf_root.iter() if _strip_ns(el.tag) == "itemref" and el.attrib.get("idref", "") in manifest]

        toc: list[dict] = []
        if nav_path and nav_path in zf.namelist():
            nav_dir = posixpath.dirname(nav_path)
            nav_root = ET.fromstring(_read_zip_member(zf, nav_path, budget=budget))
            for nav_el in nav_root.iter():
                if _strip_ns(nav_el.tag) == "nav":
                    nav_type = next((v for k, v in nav_el.attrib.items() if k.endswith("type") or k == "type"), "toc")
                    if "toc" in nav_type or not toc:
                        for a_el in nav_el.iter():
                            if _strip_ns(a_el.tag) == "a" and a_el.attrib.get("href"):
                                label = "".join(a_el.itertext()).strip()
                                raw_href, frag = _epub_split_href(a_el.attrib["href"])
                                href_res = _epub_resolve(nav_dir, raw_href)
                                if label and href_res in spine:
                                    toc.append({"index": len(toc) + 1, "title": label, "href": href_res, "fragment": frag, "spine_index": spine.index(href_res)})
                        if toc:
                            break
        elif ncx_path and ncx_path in zf.namelist():
            ncx_dir = posixpath.dirname(ncx_path)
            ncx_root = ET.fromstring(_read_zip_member(zf, ncx_path, budget=budget))
            for np_el in ncx_root.iter():
                if _strip_ns(np_el.tag) == "navPoint":
                    label_el = next((c for c in np_el.iter() if _strip_ns(c.tag) == "text"), None)
                    content_el = next((c for c in np_el.iter() if _strip_ns(c.tag) == "content"), None)
                    if label_el is not None and content_el is not None:
                        label = (label_el.text or "").strip()
                        raw_src, frag = _epub_split_href(content_el.attrib.get("src", ""))
                        src = _epub_resolve(ncx_dir, raw_src)
                        if label and src in spine:
                            toc.append({"index": len(toc) + 1, "title": label, "href": src, "fragment": frag, "spine_index": spine.index(src)})

        if not toc:
            toc = [{"index": i, "title": Path(sp).stem, "href": sp, "fragment": None, "spine_index": i - 1} for i, sp in enumerate(spine, 1)]

    return {"title": title, "authors": creators, "isbn": isbn, "spine": spine, "toc": toc}


def extract_epub_chapter(
    epub_path: Path,
    *,
    chapter: str | int = 1,
    out_images_dir: Path | None = None,
) -> dict:
    """Extract one EPUB chapter respecting `#fragment` boundaries, size limits, and zip-slip guards."""
    info = read_epub(epub_path)
    toc = info["toc"]
    require(toc, "EPUB contains no readable chapters")

    if isinstance(chapter, int) or re.fullmatch(r"\d+", str(chapter).strip()):
        idx = int(str(chapter).strip())
        require(1 <= idx <= len(toc), f"Chapter {idx} out of range (1..{len(toc)})")
        selected_idx = idx - 1
    else:
        needle = str(chapter).strip().lower()
        selected_idx = next(
            (i for i, e in enumerate(toc) if needle in e["title"].lower() or needle in e["href"].lower()),
            -1,
        )
        require(selected_idx >= 0, f"No EPUB chapter matched '{chapter}'")

    entry = toc[selected_idx]
    start_sp = entry["spine_index"]
    text_blocks: list[str] = []
    copied_images: list[Path] = []
    seen_imgs: set[str] = set()
    budget = [0]
    with zipfile.ZipFile(safe_path(epub_path), "r") as zf:
        names = set(zf.namelist())
        same_spine_candidates = [
            later["fragment"]
            for later in toc[selected_idx + 1 :]
            if later["spine_index"] == start_sp and later.get("fragment") and later["fragment"] != entry.get("fragment")
        ]
        end_candidates: list[str] | None = None
        same_file_next = False
        cached_start_html: str | None = None
        if same_spine_candidates and info["spine"][start_sp] in names:
            cached_start_html = _read_zip_member(zf, info["spine"][start_sp], budget=budget).decode("utf-8", errors="replace")
            anchor_targets = {f for f in [entry.get("fragment"), *same_spine_candidates] if f}
            ap = _AnchorOffsetParser(cached_start_html, anchor_targets)
            ap.feed(cached_start_html)
            ap.close()
            start_pos = ap.offsets.get(entry.get("fragment"), 0) if entry.get("fragment") else 0
            later_same_spine = [f for f in same_spine_candidates if (ap.offsets.get(f) is not None and ap.offsets[f] > start_pos)]
            if later_same_spine:
                same_file_next = True
                end_candidates = later_same_spine
        if same_file_next:
            spine_slice = info["spine"][start_sp : start_sp + 1]
            tail_frag = end_candidates[0] if end_candidates else None
        else:
            next_sp_entry = next((later for later in toc[selected_idx + 1 :] if later["spine_index"] > start_sp), None)
            end_sp = next_sp_entry["spine_index"] if next_sp_entry else len(info["spine"])
            include_tail = next_sp_entry is not None and bool(next_sp_entry.get("fragment"))
            spine_slice = info["spine"][start_sp : end_sp + (1 if include_tail else 0)]
            tail_frag = next_sp_entry.get("fragment") if include_tail else None

        for sp_idx, sp_href in enumerate(spine_slice):
            if sp_href not in names:
                continue
            if sp_idx == 0 and cached_start_html is not None:
                html_str = cached_start_html
            else:
                html_str = _read_zip_member(zf, sp_href, budget=budget).decode("utf-8", errors="replace")
            start_frag = entry.get("fragment") if sp_idx == 0 else None
            end_frag = tail_frag if (tail_frag and sp_idx == len(spine_slice) - 1) else None
            if start_frag or end_frag or (end_candidates and sp_idx == len(spine_slice) - 1):
                html_str = _slice_xhtml_fragment(
                    html_str,
                    start_frag,
                    end_frag,
                    end_candidates=end_candidates if sp_idx == len(spine_slice) - 1 else None,
                )
            parsed = extract_html(html_str)
            if parsed["text"]:
                text_blocks.append(parsed["text"])
            if out_images_dir is not None:
                base_dir = posixpath.dirname(sp_href)
                img_parser = _ImgSrcParser()
                img_parser.feed(html_str)
                img_parser.close()
                for src_attr in img_parser.srcs:
                    if src_attr.strip().startswith(("http://", "https://", "data:")):
                        continue
                    img_zip_path = _epub_resolve(base_dir, src_attr)
                    if img_zip_path in seen_imgs:
                        continue
                    safe_name = _safe_archive_basename(img_zip_path)
                    if not safe_name or img_zip_path not in names:
                        continue
                    seen_imgs.add(img_zip_path)
                    out_images_dir.mkdir(parents=True, exist_ok=True)
                    dest = contained_path(out_images_dir, safe_name)
                    dest.write_bytes(_read_zip_member(zf, img_zip_path, budget=budget))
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
