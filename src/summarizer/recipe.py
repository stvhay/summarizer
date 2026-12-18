"""Cooking recipe ingestion from websites (JSON-LD / Microdata / HTML), videos, and books (PDF / EPUB / photos)."""

from html.parser import HTMLParser
import html as html_lib
import json
from pathlib import Path
import re
import shutil
from urllib.parse import urljoin, urlparse

from .config import Config
from .core import atomic_write_json, atomic_write_text, require, safe_path, sha256_file
from .documents import (
    extract_epub_chapter,
    extract_html,
    fetch_url,
    parse_page_range,
    pdf_extract_text,
    pdf_info,
    pdf_render_pages,
)
from .frames import capture_scenes, optimize_images
from .frontmatter import dump_frontmatter
from .media import prepare_video

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".heic"}
VIDEO_DOMAINS = ("youtube.com", "www.youtube.com", "youtu.be", "archive.org", "www.archive.org", "vimeo.com")
VIDEO_EXTS = {".mkv", ".mp4", ".mov", ".webm", ".m4v", ".avi"}


def parse_iso_duration(raw: object) -> str | None:
    """Convert ISO-8601 duration (e.g. PT1H30M, P0DT45M) into a concise human string."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    m = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", text, flags=re.IGNORECASE)
    if not m:
        return text
    days, hours, mins, secs = (int(g or 0) for g in m.groups())
    total_hours = days * 24 + hours
    parts: list[str] = []
    if total_hours:
        parts.append(f"{total_hours}h")
    if mins:
        parts.append(f"{mins}m")
    if secs and not total_hours:
        parts.append(f"{secs}s")
    return " ".join(parts) if parts else None


def _clean_text(raw: object) -> str:
    if raw is None:
        return ""
    s = html_lib.unescape(str(raw))
    return re.sub(r"\s+", " ", s).strip()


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
        names = [_extract_author(x) for x in raw]
        clean = [n for n in names if n]
        return ", ".join(clean) if clean else None
    return None


def _extract_image_url(raw: object) -> str | None:
    if isinstance(raw, str):
        return raw.strip() or None
    if isinstance(raw, dict):
        u = raw.get("url") or raw.get("contentUrl")
        return str(u).strip() if u else None
    if isinstance(raw, list) and raw:
        return _extract_image_url(raw[0])
    return None


def _extract_instructions(raw: object) -> list[dict]:
    """Return list of {section: str|None, steps: list[str]} from schema.org recipeInstructions."""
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

    def flush_default() -> None:
        nonlocal default_steps
        if default_steps:
            sections.append({"section": None, "steps": default_steps})
            default_steps = []

    for item in raw:
        if isinstance(item, str):
            t = _clean_text(item)
            if t:
                default_steps.append(t)
        elif isinstance(item, dict):
            itype = str(item.get("@type") or "").lower()
            if "howtosection" in itype or "itemListElement" in item:
                flush_default()
                sec_name = _clean_text(item.get("name")) or "Method"
                sub_steps: list[str] = []
                for sub in item.get("itemListElement") or []:
                    if isinstance(sub, str):
                        t = _clean_text(sub)
                    elif isinstance(sub, dict):
                        t = _clean_text(sub.get("text") or sub.get("name"))
                    else:
                        t = ""
                    if t:
                        sub_steps.append(t)
                if sub_steps:
                    sections.append({"section": sec_name, "steps": sub_steps})
            else:
                t = _clean_text(item.get("text") or item.get("name"))
                if t:
                    default_steps.append(t)
    flush_default()
    return sections


class _MicrodataRecipeParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.recipe_depth = 0
        self.prop_stack: list[tuple[int, str, list[str]]] = []
        self.depth = 0
        self.props: dict[str, list[str]] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.depth += 1
        amap = {k.lower(): (v or "") for k, v in attrs}
        itemtype = amap.get("itemtype", "")
        if "schema.org/recipe" in itemtype.lower() and self.recipe_depth == 0:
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


def extract_web_recipe(html_str: str, url: str = "") -> dict:
    """Extract recipe data from HTML via schema.org JSON-LD, Microdata, or readable HTML fallback."""
    # 1. JSON-LD
    script_re = re.compile(r'<script\b[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', re.IGNORECASE | re.DOTALL)
    for match in script_re.finditer(html_str):
        raw_json = match.group(1).strip()
        if not raw_json:
            continue
        try:
            parsed = json.loads(raw_json)
        except json.JSONDecodeError:
            continue
        rec = _find_recipe_jsonld(parsed)
        if rec:
            ingredients = [_clean_text(i) for i in (rec.get("recipeIngredient") or rec.get("ingredients") or []) if _clean_text(i)]
            instructions = _extract_instructions(rec.get("recipeInstructions"))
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
            course = ", ".join(cat) if isinstance(cat, list) else _clean_text(cat)
            cui = rec.get("recipeCuisine")
            cuisine = ", ".join(cui) if isinstance(cui, list) else _clean_text(cui)
            yld = rec.get("recipeYield")
            servings = _clean_text(yld[0] if isinstance(yld, list) and yld else yld)
            return {
                "extraction": "json-ld",
                "title": _clean_text(rec.get("name")) or "Untitled Recipe",
                "author": _extract_author(rec.get("author")),
                "description": _clean_text(rec.get("description")) or None,
                "servings": servings or None,
                "prep_time": parse_iso_duration(rec.get("prepTime")),
                "cook_time": parse_iso_duration(rec.get("cookTime")),
                "total_time": parse_iso_duration(rec.get("totalTime")),
                "course": course or None,
                "cuisine": cuisine or None,
                "ingredients": ingredients,
                "instructions": instructions,
                "image_url": img_url,
                "tags": tags,
            }

    # 2. Microdata fallback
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

    # 3. Readable HTML text fallback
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


def _detect_recipe_mode(sources: list[str], explicit_from: str) -> str:
    if explicit_from != "auto":
        return explicit_from
    first = sources[0]
    parsed = urlparse(first)
    if parsed.scheme in ("http", "https"):
        host = (parsed.hostname or "").lower()
        if any(host == d or host.endswith("." + d) for d in VIDEO_DOMAINS) or parsed.path.lower().endswith(tuple(VIDEO_EXTS)):
            return "video"
        return "web"
    p = Path(first)
    ext = p.suffix.lower()
    if ext in (".pdf", ".epub") or ext in IMAGE_EXTS or p.is_dir():
        return "book"
    if ext in VIDEO_EXTS:
        return "video"
    if ext in (".html", ".htm"):
        return "web"
    require(False, f"Cannot infer recipe source type for '{first}'; pass --from web|video|book")
    raise AssertionError("unreachable")


def _render_recipe_draft(meta: dict, data: dict, hero_rel: str | None = None) -> str:
    props = {
        "title": meta["title"],
        "type": "recipe",
        "source_type": meta["source_type"],
        "source": meta.get("source"),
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
        for k, v in glance:
            if v:
                lines.append(f"| {k} | {v} |")
        lines.append("")

    if data.get("ingredients"):
        lines.extend(["## Ingredients", ""])
        for ing in data["ingredients"]:
            lines.append(f"- {ing}")
        lines.append("")

    if data.get("instructions"):
        lines.extend(["## Method", ""])
        for sec in data["instructions"]:
            if sec.get("section"):
                lines.extend([f"### {sec['section']}", ""])
            for idx, step in enumerate(sec["steps"], 1):
                lines.append(f"{idx}. {step}")
            lines.append("")
    elif data.get("raw_text"):
        lines.extend(["## Extracted Source Text", "", data["raw_text"], ""])
    else:
        lines.extend(["## Notes", "", "*Extract full ingredients and numbered steps from the prepared source material.*", ""])

    return "\n".join(lines).rstrip() + "\n"


def prepare_recipe(
    config: Config,
    *,
    sources: list[str],
    slug: str,
    source_from: str = "auto",
    title: str | None = None,
    author: str | None = None,
    book: str | None = None,
    isbn: str | None = None,
    edition: str | None = None,
    page: str | None = None,
    pages: str | None = None,
    section: str | None = None,
    subtitles: str | None = None,
) -> dict:
    """Prepare a cooking recipe workspace from a website, video, or book (PDF/EPUB/photos)."""
    require(sources, "Provide at least one recipe source")
    require(re.fullmatch(r"[a-z0-9-]+", slug), "Slug must be lowercase alphanumeric/hyphenated")
    mode = _detect_recipe_mode(sources, source_from)
    d = safe_path(config.workspace / "summaries" / slug)

    if mode == "video":
        prep_res = prepare_video(
            config,
            source=sources[0],
            slug=slug,
            title=title,
            speaker=author,
            subtitles=subtitles,
            content_type="recipe",
        )
        archive = Path(prep_res["archive"])
        scenes = capture_scenes(archive, d / "candidates", threshold=0.25)
        rec_meta = {
            "type": "recipe",
            "source_type": "video",
            "slug": slug,
            "title": title or slug.replace("-", " ").title(),
            "author": author,
            "source": sources[0],
            "transcript": prep_res["transcript"],
            "scenes": scenes,
        }
        atomic_write_json(d / "recipe.json", rec_meta)
        draft = d / "recipe.draft.md"
        if not draft.exists():
            atomic_write_text(draft, _render_recipe_draft(rec_meta, {"tags": []}))
        return {"status": "ok", "directory": str(d), "source_type": "video", "draft": str(draft), **prep_res}

    d.mkdir(parents=True, exist_ok=True)
    (d / "images").mkdir(exist_ok=True)
    (d / "sources").mkdir(exist_ok=True)

    if mode == "web":
        src = sources[0]
        if urlparse(src).scheme in ("http", "https"):
            raw_bytes, _ = fetch_url(src)
            html_str = raw_bytes.decode("utf-8", errors="replace")
        else:
            p = safe_path(src)
            require(p.is_file(), f"HTML file not found: {p}")
            raw_bytes = p.read_bytes()
            html_str = raw_bytes.decode("utf-8", errors="replace")
        raw_html = d / "sources" / "page.html"
        raw_html.write_bytes(raw_bytes)
        parsed = extract_web_recipe(html_str, url=src if urlparse(src).scheme in ("http", "https") else "")
        hero_rel: str | None = None
        if parsed.get("image_url") and urlparse(parsed["image_url"]).scheme in ("http", "https"):
            try:
                img_bytes, _ = fetch_url(parsed["image_url"], timeout=20)
                ext = Path(urlparse(parsed["image_url"]).path).suffix.lower()
                if ext not in IMAGE_EXTS:
                    ext = ".jpg"
                hero_file = d / "images" / f"hero{ext}"
                hero_file.write_bytes(img_bytes)
                hero_rel = f"images/{hero_file.name}"
            except Exception:
                pass
        meta = {
            "type": "recipe",
            "source_type": "web",
            "slug": slug,
            "title": title or parsed["title"],
            "author": author or parsed.get("author"),
            "source": src,
            "extraction": parsed["extraction"],
            "sha256": sha256_file(raw_html),
        }
        atomic_write_json(d / "recipe.json", {**meta, "data": parsed})
        draft = d / "recipe.draft.md"
        atomic_write_text(draft, _render_recipe_draft(meta, parsed, hero_rel=hero_rel))
        return {"status": "ok", "directory": str(d), "source_type": "web", "extraction": parsed["extraction"], "draft": str(draft)}

    if mode == "book":
        first = safe_path(sources[0])
        ext = first.suffix.lower()
        raw_text = ""
        rendered_pages: list[Path] = []
        if ext == ".pdf":
            require(first.is_file(), f"PDF file not found: {first}")
            pdf_copy = d / "sources" / first.name
            if not pdf_copy.exists():
                shutil.copy2(first, pdf_copy)
            info = pdf_info(first)
            start_pg, end_pg = parse_page_range(pages or page or f"1-{min(info['pages'], 5)}", info["pages"])
            raw_text = pdf_extract_text(first, start_page=start_pg, end_page=end_pg)
            atomic_write_text(d / "sources" / "pages.txt", raw_text)
            rendered_pages = pdf_render_pages(first, d / "pages", start_page=start_pg, end_page=end_pg, dpi=200)
            page_label = page or f"{start_pg}-{end_pg}" if start_pg != end_pg else str(start_pg)
            book_title = book or info["title"]
            book_author = author or info["author"]
        elif ext == ".epub":
            require(first.is_file(), f"EPUB file not found: {first}")
            epub_res = extract_epub_chapter(first, chapter=section or 1, out_images_dir=d / "images")
            raw_text = epub_res["text"]
            atomic_write_text(d / "sources" / "chapter.txt", raw_text)
            page_label = page or str(epub_res["chapter_title"])
            book_title = book or epub_res["book"]
            book_author = author or (", ".join(epub_res["authors"]) if epub_res["authors"] else None)
        else:
            # One or more photographed cookbook pages (or directory of images).
            img_inputs: list[Path] = []
            for src_item in sources:
                sp = safe_path(src_item)
                if sp.is_dir():
                    img_inputs.extend(sorted(p for p in sp.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTS))
                else:
                    require(sp.is_file() and sp.suffix.lower() in IMAGE_EXTS, f"Expected image file: {sp}")
                    img_inputs.append(sp)
            require(img_inputs, "No cookbook page images found")
            for idx, img in enumerate(img_inputs, 1):
                shutil.copy2(img, d / "sources" / f"orig-{idx:02d}{img.suffix.lower()}")
            names = [f"page-{idx:02d}.jpg" for idx in range(1, len(img_inputs) + 1)]
            rendered_pages = optimize_images(img_inputs, d / "pages", names=names, max_width=1800, quality=90)
            page_label = page
            book_title = book
            book_author = author

        meta = {
            "type": "recipe",
            "source_type": "book",
            "slug": slug,
            "title": title or slug.replace("-", " ").title(),
            "author": book_author,
            "book": book_title,
            "isbn": isbn,
            "edition": edition,
            "page": page_label,
            "pages_rendered": [str(p.relative_to(d)) for p in rendered_pages],
        }
        atomic_write_json(d / "recipe.json", meta)
        draft = d / "recipe.draft.md"
        atomic_write_text(draft, _render_recipe_draft(meta, {"raw_text": raw_text, "tags": []}))
        return {"status": "ok", "directory": str(d), "source_type": "book", "pages": meta["pages_rendered"], "draft": str(draft)}

    require(False, f"Unsupported recipe mode: {mode}")
    raise AssertionError("unreachable")
