"""Optional GitHub Gist publishing: strict containment, image-only uploads, and secret-URL blocking."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from urllib.parse import unquote

from .core import (
    SummarizerError,
    atomic_write_text,
    contained_path,
    find_secret_urls,
    format_date,
    format_duration,
    is_http_url,
    is_secret_url,
    redact_url,
    require,
    run_cmd,
    safe_path,
    sanitize_public_url,
)
from .frontmatter import CODE_SPAN_SPLIT_RE, MD_LINK_RE, extract_title, parse_markdown
from .manifest import MANIFEST_FILE

GIST_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".svg"}
_EXCLUDED_DIRS = {".work", "sources", "pages", "candidates", "frames", "_tiles"}
_EXCLUDED_NAMES = {MANIFEST_FILE, "smoke-test.md"}

GIST_DESCRIPTIONS = {
    "video": "Video Summary",
    "podcast": "Podcast Summary",
    "conference": "Conference Summary",
    "dossier": "Research Dossier",
    "recipe": "Recipe",
    "textbook": "Textbook Chapter Notes",
    "textbook-chapter": "Textbook Chapter Notes",
}


def _validate_note_path(source_dir: Path, md_path: Path) -> Path:
    rel = safe_path(md_path)
    require(rel.is_relative_to(source_dir), f"Markdown file must reside inside summary directory: {md_path}")
    contained = contained_path(source_dir, rel.relative_to(source_dir))
    parts = contained.relative_to(source_dir).parts
    require(not any(p in _EXCLUDED_DIRS or p.startswith(".") for p in parts), f"Refused internal/hidden file for Gist publish: {md_path}")
    require(contained.suffix.lower() == ".md", f"Only Markdown notes can be published to Gist: {contained.name}")
    require(
        contained.name not in _EXCLUDED_NAMES
        and not contained.name.endswith((".meta.json", ".review.md", ".draft.md")),
        f"Refused non-publishable file for Gist: {contained.name}",
    )
    require(contained.is_file(), f"Markdown file not found: {contained}")
    return contained


def _select_markdown(source_dir: Path, md_file: Path | None) -> Path:
    if md_file is not None:
        raw = Path(md_file)
        candidate = raw if raw.is_absolute() else (source_dir / raw)
        return _validate_note_path(source_dir, candidate)
    candidates = [
        p for p in sorted(source_dir.glob("*.md"))
        if not p.name.startswith(".") and p.name not in _EXCLUDED_NAMES and not p.name.endswith((".review.md", ".draft.md"))
    ]
    require(candidates, f"No publishable Markdown file found in {source_dir}")
    for preferred in ("synthesis.md", "source-synthesis.md", "README.md"):
        for c in candidates:
            if c.name == preferred:
                return _validate_note_path(source_dir, c)
    return _validate_note_path(source_dir, candidates[0])


def _load_public_meta(source_dir: Path) -> dict:
    meta: dict = {}
    mf = source_dir / MANIFEST_FILE
    if mf.is_file():
        try:
            meta.update(json.loads(mf.read_text(encoding="utf-8")).get("metadata") or {})
        except (OSError, json.JSONDecodeError):
            pass
    meta_files = sorted(source_dir.glob("*.meta.json"))
    if meta_files:
        try:
            disk = json.loads(meta_files[0].read_text(encoding="utf-8"))
            for k, v in disk.items():
                meta.setdefault(k, v)
        except (OSError, json.JSONDecodeError):
            pass
    return meta


def _safe_local_label(raw: str) -> str:
    variants = (raw, unquote(raw), unquote(unquote(raw)))
    for v in variants:
        if any(tok in v for tok in ("://", "//", "?", ";", "@", "\\", ":", "=")) or is_secret_url(v):
            return "<redacted-target>"
    return raw.partition("#")[0]


def _resolve_gist_target(src_dir: Path, note_rel_dir: Path, target: str) -> Path:
    unquoted = unquote(target.partition("#")[0])
    try:
        return contained_path(src_dir, os.path.normpath((note_rel_dir / unquoted).as_posix()))
    except SummarizerError:
        raise SummarizerError(f"Path escapes item directory: {_safe_local_label(target)}") from None


def adapt_for_gist(md_path: Path, source_dir: Path) -> tuple[str, list[Path], str]:
    """Validate and convert YAML/legacy note to Gist Markdown with flat images and sanitized URLs."""
    src_dir = safe_path(source_dir)
    note_path = _validate_note_path(src_dir, md_path)
    raw_text = note_path.read_text(encoding="utf-8-sig")
    props, body = parse_markdown(raw_text)
    meta = _load_public_meta(src_dir)
    title = extract_title(props, body, src_dir.name)
    desc = GIST_DESCRIPTIONS.get(str(props.get("type") or "video").lower(), "Video Summary")

    source_url = sanitize_public_url(props.get("source") or meta.get("webpage_url") or meta.get("source_url"))
    source_title = props.get("source_title") or meta.get("title") or source_url
    speakers = props.get("speakers")
    author_name = (
        props.get("speaker")
        or (", ".join(map(str, speakers)) if isinstance(speakers, list) else None)
        or props.get("author")
        or meta.get("uploader")
    )
    channel = props.get("channel") or props.get("show") or meta.get("channel") or meta.get("uploader")
    author_url = sanitize_public_url(meta.get("uploader_url") or meta.get("channel_url"))
    date_val = format_date(props.get("date") or meta.get("upload_date"))
    duration_val = format_duration(props.get("duration") or meta.get("duration"))

    body_clean = body.lstrip("\n")
    if body_clean.startswith("# "):
        body_clean = body_clean.partition("\n")[2].lstrip("\n")

    header_lines = [f"# {title}", ""]
    if raw_text.lstrip().startswith("---\n"):
        meta_block: list[str] = []
        if source_url:
            meta_block.append(f"**Source**: [{source_title}]({source_url})<br>")
        if author_name:
            if author_url and channel and channel != author_name:
                meta_block.append(f"**Author**: [{author_name}]({author_url}) ({channel})<br>")
            elif author_url:
                meta_block.append(f"**Author**: [{author_name}]({author_url})<br>")
            elif channel and channel != author_name:
                meta_block.append(f"**Author**: {author_name} ({channel})<br>")
            else:
                meta_block.append(f"**Author**: {author_name}<br>")
        if date_val:
            meta_block.append(f"**Date**: {date_val}<br>")
        if duration_val:
            meta_block.append(f"**Length**: {duration_val}")
        if meta_block:
            if meta_block[-1].endswith("<br>"):
                meta_block[-1] = meta_block[-1][:-4]
            header_lines.extend([*meta_block, "", "---", ""])
    rendered = "\n".join(header_lines) + body_clean

    # Whole-text scan catches bare URLs, autolinks, reference definitions, HTML attrs, headers, and code spans.
    leaked = find_secret_urls(rendered)
    if leaked:
        line_no = next(
            (i for i, line in enumerate(rendered.splitlines(), 1) if any(tok in line for tok in leaked) or find_secret_urls(line)),
            None,
        )
        loc = f" (line {line_no})" if line_no is not None else ""
        require(False, f"Refusing to publish signed or credentialed URL to Gist{loc}: {redact_url(leaked[0])}")

    # Validate non-code-span local links strictly against containment and image-only policy.
    images: list[Path] = []
    seen_names: set[str] = set()
    note_rel_dir = note_path.parent.relative_to(src_dir)
    for idx, chunk in enumerate(CODE_SPAN_SPLIT_RE.split(rendered)):
        if idx % 2 == 1:
            continue
        for bang, _label, raw_target in MD_LINK_RE.findall(chunk):
            target = raw_target.strip().split()[0]
            if target.startswith("#") or target.startswith("mailto:"):
                continue
            if is_http_url(target):
                if is_secret_url(target):
                    require(False, f"Refusing to publish signed or credentialed URL to Gist: {redact_url(target)}")
                continue
            unquoted = unquote(target.partition("#")[0])
            raw_rel = Path(unquoted)
            require(not raw_rel.is_absolute(), f"Refused absolute local path in Gist publish: {_safe_local_label(target)}")
            resolved = _resolve_gist_target(src_dir, note_rel_dir, target)
            if not resolved.exists():
                if bang == "!":
                    raise ValueError(f"Missing referenced image for Gist: {_safe_local_label(target)}")
                continue
            require(resolved.is_file(), f"Non-file target refused for Gist: {_safe_local_label(target)}")
            require(
                resolved.suffix.lower() in GIST_IMAGE_EXTS,
                f"Refusing to upload non-image file to Gist: {resolved.name}",
            )
            require(resolved.name not in seen_names or resolved in images, f"Duplicate image filename for flat Gist root: {resolved.name}")
            if resolved not in images:
                images.append(resolved)
                seen_names.add(resolved.name)
    return rendered, images, desc


def _rewrite_images(markdown: str, note_dir: Path, src_dir: Path, user: str, gist_id: str, images: list[Path]) -> str:
    by_path = {p: p.name for p in images}
    note_rel_dir = note_dir.relative_to(src_dir)

    def repl(match) -> str:
        bang, label, raw_target = match.group(1), match.group(2), match.group(3)
        target = raw_target.strip().split()[0]
        if target.startswith(("http://", "https://", "#", "mailto:")):
            return match.group(0)
        unquoted = unquote(target.partition("#")[0])
        resolved = _resolve_gist_target(src_dir, note_rel_dir, target)
        name = by_path.get(resolved)
        if not name:
            return match.group(0)
        return f"{bang}[{label}](https://gist.githubusercontent.com/{user}/{gist_id}/raw/{name})"

    out = []
    for idx, chunk in enumerate(CODE_SPAN_SPLIT_RE.split(markdown)):
        out.append(chunk if idx % 2 == 1 else MD_LINK_RE.sub(repl, chunk))
    return "".join(out)


def publish_gist(
    source_dir: Path,
    *,
    md_file: Path | None = None,
    public: bool = False,
    update_gist_id: str | None = None,
    description: str | None = None,
    dry_run: bool = False,
) -> dict:
    """Publish only the validated Markdown summary and referenced images to GitHub Gist."""
    src_dir = safe_path(source_dir)
    require(src_dir.is_dir(), f"Summary directory not found: {src_dir}")
    md_path = _select_markdown(src_dir, md_file)
    adapted, images, default_desc = adapt_for_gist(md_path, src_dir)
    desc = description or default_desc
    slug_filename = f"{src_dir.name}.md"

    if dry_run:
        return {
            "status": "ok",
            "dry_run": True,
            "filename": slug_filename,
            "description": desc,
            "public": public,
            "images": [str(p) for p in images],
            "preview_head": "\n".join(adapted.splitlines()[:20]),
        }

    require(shutil.which("gh"), "gh CLI unavailable; install GitHub CLI and run `gh auth login`")
    run_cmd(["gh", "auth", "status"])
    user = run_cmd(["gh", "api", "user", "-q", ".login"]).decode("utf-8").strip()
    require(user, "Unable to determine authenticated GitHub username")

    with tempfile.TemporaryDirectory(prefix="summarizer-gist-") as tmp:
        tmp_dir = Path(tmp)
        temp_md = tmp_dir / slug_filename
        atomic_write_text(temp_md, adapted)
        if update_gist_id:
            gist_id = update_gist_id.strip().rstrip("/").split("/")[-1]
            gist_url = f"https://gist.github.com/{user}/{gist_id}"
        else:
            cmd = ["gh", "gist", "create"]
            if public:
                cmd.append("--public")
            cmd.extend(["-d", desc, str(temp_md)])
            gist_url = run_cmd(cmd).decode("utf-8").strip().splitlines()[-1].strip()
            gist_id = gist_url.rstrip("/").split("/")[-1]

        if images or update_gist_id:
            clone_dir = tmp_dir / "repo"
            run_cmd(["gh", "gist", "clone", gist_id, str(clone_dir)])
            atomic_write_text(
                clone_dir / slug_filename,
                _rewrite_images(adapted, md_path.parent, src_dir, user, gist_id, images),
            )
            for img in images:
                shutil.copy2(img, clone_dir / img.name)
            run_cmd(["git", "-C", str(clone_dir), "add", "-A"])
            if subprocess.run(["git", "-C", str(clone_dir), "diff", "--cached", "--quiet"]).returncode != 0:
                run_cmd(["git", "-C", str(clone_dir), "commit", "-m", "Update summary and images"])
                run_cmd(["git", "-C", str(clone_dir), "push"])

        return {"status": "ok", "gist_id": gist_id, "gist_url": gist_url, "filename": slug_filename, "description": desc, "public": public, "images": [p.name for p in images]}
