"""Multi-source research dossier ingestion (video, podcast, web, PDF, markdown) and synthesis scaffolding."""

from datetime import date as dt_date, datetime, timezone
import json
from pathlib import Path
import re
import shutil
from urllib.parse import urlparse

from .config import Config
from .core import atomic_write_json, atomic_write_text, require, safe_path, sha256_file, slugify
from .documents import extract_html, fetch_url, pdf_extract_text, pdf_info
from .frontmatter import extract_title, parse_markdown
from .media import prepare_video
from .podcast import AUDIO_EXTS, prepare_podcast

VIDEO_DOMAINS = ("youtube.com", "www.youtube.com", "youtu.be", "archive.org", "www.archive.org", "vimeo.com")
VIDEO_EXTS = {".mkv", ".mp4", ".mov", ".webm", ".avi", ".m4v"}


def _load_dossier(directory: Path) -> tuple[Path, dict]:
    d = safe_path(directory)
    cfg = d / "dossier.json"
    require(cfg.is_file(), f"Not a dossier directory (missing dossier.json): {d}")
    return d, json.loads(cfg.read_text(encoding="utf-8"))


def _save_dossier(directory: Path, data: dict) -> None:
    atomic_write_json(directory / "dossier.json", data)


def init_dossier(config: Config, *, slug: str, title: str | None = None) -> dict:
    """Create a multi-source dossier workspace."""
    require(re.fullmatch(r"[a-z0-9-]+", slug), "Slug must be lowercase alphanumeric/hyphenated")
    d = safe_path(config.workspace / "summaries" / slug)
    if (d / "dossier.json").is_file():
        _, data = _load_dossier(d)
        return {"status": "ok", "resumed": True, "directory": str(d), **data}
    require(not d.exists(), f"Directory exists without dossier.json: {d}")
    (d / "sources").mkdir(parents=True)
    (d / "images").mkdir()
    data = {
        "type": "dossier",
        "slug": slug,
        "title": title or slug.replace("-", " ").title(),
        "created": dt_date.today().isoformat(),
        "sources": [],
    }
    _save_dossier(d, data)
    return {"status": "ok", "directory": str(d), **data}


def detect_source_kind(source: str) -> str:
    """Infer heterogeneous source kind from URL or file extension."""
    parsed = urlparse(source)
    if parsed.scheme in ("http", "https"):
        host = (parsed.hostname or "").lower()
        path_lower = parsed.path.lower()
        if path_lower.endswith(".pdf"):
            return "pdf"
        if path_lower.endswith((".xml", ".rss", ".atom")) or "rss" in path_lower:
            return "podcast"
        if path_lower.endswith(tuple(AUDIO_EXTS)):
            return "podcast"
        if any(host == dom or host.endswith("." + dom) for dom in VIDEO_DOMAINS):
            return "video"
        if path_lower.endswith(tuple(VIDEO_EXTS)):
            return "video"
        return "web"

    p = Path(source)
    ext = p.suffix.lower()
    if ext == ".pdf":
        return "pdf"
    if ext in (".md", ".markdown", ".txt", ".rst"):
        return "markdown"
    if ext in AUDIO_EXTS:
        return "podcast"
    if ext in VIDEO_EXTS:
        return "video"
    if ext in (".html", ".htm"):
        return "web"
    require(False, f"Cannot infer source kind for '{source}'; pass --kind explicitly")
    raise AssertionError("unreachable")


def _sub_slug(src_id: str, label: str | None) -> str:
    words = re.findall(r"[a-z0-9]+", f"{src_id} {label or 'dossier source'}".lower())
    while len(words) < 4:
        words.append("source")
    return "-".join(words[:5])


def add_source(
    directory: Path,
    config: Config,
    source: str,
    *,
    kind: str = "auto",
    ident: str | None = None,
    label: str | None = None,
    subtitles: str | Path | None = None,
    language: str | None = None,
) -> dict:
    """Ingest one source (web, pdf, markdown, video, podcast) into dossier/sources/."""
    d, data = _load_dossier(directory)
    resolved_kind = detect_source_kind(source) if kind == "auto" else kind
    existing = next((s for s in data["sources"] if s["source"] == source), None)
    if existing is not None:
        return {"status": "ok", "resumed": True, "directory": str(d), "source": existing}

    idx = len(data["sources"]) + 1
    src_id = ident or f"src-{idx:02d}-{slugify(label or Path(urlparse(source).path or source).stem, max_words=3)}"
    require(re.fullmatch(r"[A-Za-z0-9_-]+", src_id), f"Unsafe source ID: {src_id}")
    src_dir = d / "sources" / src_id
    src_dir.mkdir(parents=True, exist_ok=True)
    remote = urlparse(source).scheme in ("http", "https")

    entry: dict = {
        "id": src_id,
        "kind": resolved_kind,
        "label": label,
        "source": source,
        "ready": True,
    }

    if resolved_kind == "web":
        if remote:
            raw_bytes, _ = fetch_url(source)
            html_str = raw_bytes.decode("utf-8", errors="replace")
        else:
            p = safe_path(source)
            require(p.is_file(), f"HTML file not found: {p}")
            raw_bytes = p.read_bytes()
            html_str = raw_bytes.decode("utf-8", errors="replace")
        raw_html = src_dir / "raw.html"
        raw_html.write_bytes(raw_bytes)
        parsed = extract_html(html_str)
        title = label or parsed["title"] or src_id
        content_md = src_dir / "content.md"
        atomic_write_text(content_md, f"# {title}\n\n{parsed['text']}\n")
        meta = {
            "id": src_id,
            "kind": "web",
            "url": source,
            "title": title,
            "author": parsed["author"],
            "date": parsed["date"],
            "sha256": sha256_file(raw_html),
            "fetched_at": datetime.now(timezone.utc).isoformat(),
        }
        atomic_write_json(src_dir / "meta.json", meta)
        entry.update(
            title=title,
            author=parsed["author"],
            date=parsed["date"],
            sha256=meta["sha256"],
            content_path=str(content_md.relative_to(d)),
            word_count=len(parsed["text"].split()),
        )

    elif resolved_kind == "pdf":
        pdf_dest = src_dir / (Path(urlparse(source).path).name or f"{src_id}.pdf")
        if not pdf_dest.name.lower().endswith(".pdf"):
            pdf_dest = pdf_dest.with_suffix(".pdf")
        if remote:
            pdf_bytes, _ = fetch_url(source)
            pdf_dest.write_bytes(pdf_bytes)
        else:
            src_p = safe_path(source)
            require(src_p.is_file(), f"PDF file not found: {src_p}")
            shutil.copy2(src_p, pdf_dest)
        info = pdf_info(pdf_dest)
        text = pdf_extract_text(pdf_dest)
        content_txt = src_dir / "content.txt"
        atomic_write_text(content_txt, text)
        title = label or info["title"] or pdf_dest.stem
        meta = {
            "id": src_id,
            "kind": "pdf",
            "source": source,
            "title": title,
            "author": info["author"],
            "pages": info["pages"],
            "sha256": sha256_file(pdf_dest),
        }
        atomic_write_json(src_dir / "meta.json", meta)
        entry.update(
            title=title,
            author=info["author"],
            pages=info["pages"],
            sha256=meta["sha256"],
            content_path=str(content_txt.relative_to(d)),
            word_count=len(text.split()),
        )

    elif resolved_kind == "markdown":
        src_p = safe_path(source)
        require(src_p.is_file(), f"Text/Markdown file not found: {src_p}")
        dest = src_dir / src_p.name
        shutil.copy2(src_p, dest)
        raw_txt = dest.read_text(encoding="utf-8-sig")
        props, body = parse_markdown(raw_txt)
        title = label or extract_title(props, body, src_p.stem)
        entry.update(
            title=title,
            author=props.get("author") or props.get("speaker"),
            date=props.get("date"),
            sha256=sha256_file(dest),
            content_path=str(dest.relative_to(d)),
            word_count=len(body.split()),
        )

    elif resolved_kind == "video":
        sub_cfg = Config(
            workspace=d / "sources" / "_work",
            vault=config.vault,
            models_dir=config.models_dir,
            whisper_model=config.whisper_model,
            cache_dir=config.cache_dir,
            config_path=config.config_path,
            ytdlp_ttl_hours=config.ytdlp_ttl_hours,
            diarize_backend=config.diarize_backend,
            language=language or config.language,
        )
        res = prepare_video(
            sub_cfg,
            source=source,
            slug=_sub_slug(src_id, label),
            ident=src_id,
            title=label,
            subtitles=subtitles,
            language=language,
        )
        tx_path = Path(res["transcript"])
        entry.update(
            title=label or src_id,
            archive_path=str(Path(res["archive"]).relative_to(d)),
            content_path=str(tx_path.relative_to(d)),
            word_count=len(tx_path.read_text(encoding="utf-8").split()),
        )

    elif resolved_kind == "podcast":
        sub_cfg = Config(
            workspace=d / "sources" / "_work",
            vault=config.vault,
            models_dir=config.models_dir,
            whisper_model=config.whisper_model,
            cache_dir=config.cache_dir,
            config_path=config.config_path,
            ytdlp_ttl_hours=config.ytdlp_ttl_hours,
            diarize_backend=config.diarize_backend,
            language=language or config.language,
        )
        res = prepare_podcast(
            sub_cfg,
            source=source,
            slug=_sub_slug(src_id, label),
            ident=src_id,
            title=label,
            subtitles=subtitles,
            language=language,
        )
        tx_path = Path(res["transcript"])
        entry.update(
            title=label or src_id,
            archive_path=str(Path(res["archive"]).relative_to(d)),
            content_path=str(tx_path.relative_to(d)),
            speakers=res.get("speakers", []),
            word_count=len(tx_path.read_text(encoding="utf-8").split()),
        )

    else:
        require(False, f"Unsupported dossier source kind: {resolved_kind}")

    data["sources"].append(entry)
    _save_dossier(d, data)
    return {"status": "ok", "directory": str(d), "source": entry}


def dossier_status(directory: Path) -> dict:
    """Inspect all registered dossier sources and verify local content files exist."""
    d, data = _load_dossier(directory)
    items = []
    for src in data.get("sources", []):
        rel = src.get("content_path")
        exists = bool(rel and (d / rel).is_file())
        items.append({**src, "content_exists": exists})
    return {
        "status": "ok",
        "directory": str(d),
        "title": data["title"],
        "source_count": len(items),
        "sources": items,
    }


def scaffold_synthesis(directory: Path) -> dict:
    """Write initial source-synthesis.md scaffold if not already present."""
    d, data = _load_dossier(directory)
    synth = d / "source-synthesis.md"
    if synth.exists():
        return {"status": "ok", "already_exists": True, "path": str(synth)}

    sources = data.get("sources", [])
    lines = [
        "---",
        f'title: "{data["title"]}"',
        "type: dossier",
        f"compiled: {dt_date.today().isoformat()}",
        "sources:",
    ]
    for s in sources:
        label = (s.get("title") or s["id"]).replace('"', '\\"')
        lines.append(f'  - "{label}"')
    lines.extend([
        "tags:",
        "  - dossier",
        "---",
        "",
        f"# {data['title']}",
        "",
        "> **Scope note:** Document verified consensus facts separately from commentary, speculation, and unresolved discrepancies.",
        "",
        "## Sources Overview",
        "",
        "| ID | Kind | Title | Words |",
        "|---|---|---|---|",
    ])
    for s in sources:
        lines.append(f"| `{s['id']}` | {s['kind']} | {s.get('title') or s['id']} | {s.get('word_count', 0)} |")

    lines.extend(["", "## Top-Level Synthesis", "", "*Synthesize verified consensus timeline, claims, and quantitative discrepancies across sources.*", ""])
    for s in sources:
        lines.extend([f"## {s.get('title') or s['id']}", "", f"Source file: `{s.get('content_path', '')}`", ""])
    lines.extend(["## References", ""])
    for s in sources:
        lines.append(f"- **{s.get('title') or s['id']}** ({s['kind']}): {s['source']}")
    lines.append("")

    atomic_write_text(synth, "\n".join(lines))
    return {"status": "ok", "already_exists": False, "path": str(synth)}
