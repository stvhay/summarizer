"""Optional GitHub Gist publishing: frontmatter adaptation, flat images, and raw URL rewriting."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

from .core import atomic_write_text, require, run_cmd, safe_path
from .frontmatter import extract_title, parse_markdown
from .obsidian import ASSET_EXTS, _format_duration, _format_upload_date

GIST_DESCRIPTIONS = {
    "video": "Video Summary",
    "podcast": "Podcast Summary",
    "conference": "Conference Summary",
    "dossier": "Research Dossier",
    "recipe": "Recipe",
    "textbook": "Textbook Chapter Notes",
    "textbook-chapter": "Textbook Chapter Notes",
}


def _select_primary_markdown(source_dir: Path, md_file: Path | None = None) -> Path:
    if md_file is not None:
        p = safe_path(md_file)
        require(p.is_file(), f"Markdown file not found: {p}")
        return p
    candidates = [
        p
        for p in sorted(source_dir.glob("*.md"))
        if p.name != "smoke-test.md" and not p.name.endswith(".review.md") and not p.name.endswith(".draft.md")
    ]
    require(candidates, f"No publishable markdown file found in {source_dir}")
    for preferred in ("source-synthesis.md", "README.md"):
        for c in candidates:
            if c.name == preferred:
                return c
    return candidates[0]


def _load_meta_for_gist(source_dir: Path) -> dict:
    meta_files = sorted(source_dir.glob("*.meta.json"))
    if not meta_files:
        return {}
    try:
        return json.loads(meta_files[0].read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def adapt_for_gist(md_path: Path, source_dir: Path) -> tuple[str, list[Path], str]:
    """Convert YAML/legacy note to Gist-formatted markdown and return (text, image_paths, default_desc)."""
    raw_text = md_path.read_text(encoding="utf-8-sig")
    props, body = parse_markdown(raw_text)
    meta = _load_meta_for_gist(source_dir)
    title = extract_title(props, body, source_dir.name)
    content_type = str(props.get("type") or "video").lower()
    desc = GIST_DESCRIPTIONS.get(content_type, "Video Summary")

    source_url = props.get("source") or meta.get("webpage_url") or meta.get("source_url")
    source_title = props.get("source_title") or meta.get("title") or source_url
    author_name = (
        props.get("speaker")
        or (", ".join(map(str, props["speakers"])) if isinstance(props.get("speakers"), list) else None)
        or props.get("author")
        or meta.get("uploader")
    )
    channel = props.get("channel") or props.get("show") or meta.get("channel") or meta.get("uploader")
    author_url = meta.get("uploader_url") or meta.get("channel_url")
    date_val = _format_upload_date(props.get("date") or meta.get("upload_date"))
    duration_val = _format_duration(props.get("duration") or meta.get("duration"))

    # Avoid duplicating leading H1 if body already starts with it.
    body_clean = body.lstrip("\n")
    if body_clean.startswith("# "):
        _, _, rest = body_clean.partition("\n")
        body_clean = rest.lstrip("\n")

    # Build clean Gist metadata header when source_url or author exists and input wasn't already Gist-adapted.
    header_lines: list[str] = [f"# {title}", ""]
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
            header_lines.extend(meta_block)
            header_lines.extend(["", "---", ""])
    rendered = "\n".join(header_lines) + body_clean

    # Collect referenced local images & normalize paths relative to md_path.parent.
    images: list[Path] = []
    seen_names: set[str] = set()
    img_re = re.compile(r"(!?\[[^\]]*\]\()([^)\n]+)(\))")
    for m in img_re.finditer(rendered):
        target = m.group(2).strip().split()[0]
        if target.startswith(("http://", "https://", "#")):
            continue
        p = (md_path.parent / target).resolve()
        if p.is_file() and p.suffix.lower() in ASSET_EXTS:
            require(p.name not in seen_names or any(existing == p for existing in images), f"Duplicate image filename for flat Gist root: {p.name}")
            if p not in images:
                images.append(p)
                seen_names.add(p.name)

    return rendered, images, desc


def _rewrite_images_to_raw(markdown: str, md_dir: Path, user: str, gist_id: str, images: list[Path]) -> str:
    by_resolved = {p.resolve(): p.name for p in images}

    def repl(match: re.Match[str]) -> str:
        prefix, raw_target, suffix = match.group(1), match.group(2), match.group(3)
        target = raw_target.strip().split()[0]
        if target.startswith(("http://", "https://", "#")):
            return match.group(0)
        resolved = (md_dir / target).resolve()
        name = by_resolved.get(resolved)
        if not name:
            return match.group(0)
        raw_url = f"https://gist.githubusercontent.com/{user}/{gist_id}/raw/{name}"
        return f"{prefix}{raw_url}{suffix}"

    return re.sub(r"(!?\[[^\]]*\]\()([^)\n]+)(\))", repl, markdown)


def publish_gist(
    source_dir: Path,
    *,
    md_file: Path | None = None,
    public: bool = False,
    update_gist_id: str | None = None,
    description: str | None = None,
    dry_run: bool = False,
) -> dict:
    """Publish a summary directory to GitHub Gist, optionally handling flat image uploads."""
    src_dir = safe_path(source_dir)
    require(src_dir.is_dir(), f"Summary directory not found: {src_dir}")
    md_path = _select_primary_markdown(src_dir, md_file=md_file)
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

    require(shutil.which("gh"), "gh CLI unavailable; install GitHub CLI and authenticate with `gh auth login`")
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
            final_md = _rewrite_images_to_raw(adapted, md_path.parent, user, gist_id, images)
            atomic_write_text(clone_dir / slug_filename, final_md)
            for img in images:
                shutil.copy2(img, clone_dir / img.name)
            run_cmd(["git", "-C", str(clone_dir), "add", "-A"])
            # Only commit/push when changes exist so re-updates are clean.
            diff_check = subprocess.run(["git", "-C", str(clone_dir), "diff", "--cached", "--quiet"])
            if diff_check.returncode != 0:
                run_cmd(["git", "-C", str(clone_dir), "commit", "-m", "Update summary and images"])
                run_cmd(["git", "-C", str(clone_dir), "push"])

        return {
            "status": "ok",
            "gist_id": gist_id,
            "gist_url": gist_url,
            "filename": slug_filename,
            "description": desc,
            "public": public,
            "images": [img.name for img in images],
        }
