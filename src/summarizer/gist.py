"""Optional GitHub Gist publishing: frontmatter adaptation, flat images, and raw URL rewriting."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import tempfile

from .core import ASSET_EXTS, atomic_write_text, format_date, format_duration, require, run_cmd, safe_path
from .frontmatter import MD_LINK_RE, extract_title, parse_markdown
from .manifest import MANIFEST_FILE

GIST_DESCRIPTIONS = {
    "video": "Video Summary",
    "podcast": "Podcast Summary",
    "conference": "Conference Summary",
    "dossier": "Research Dossier",
    "recipe": "Recipe",
    "textbook": "Textbook Chapter Notes",
    "textbook-chapter": "Textbook Chapter Notes",
}


def _select_markdown(source_dir: Path, md_file: Path | None) -> Path:
    if md_file is not None:
        p = safe_path(md_file)
        require(p.is_file(), f"Markdown file not found: {p}")
        return p
    candidates = [
        p for p in sorted(source_dir.glob("*.md"))
        if p.name != "smoke-test.md" and not p.name.endswith((".review.md", ".draft.md"))
    ]
    require(candidates, f"No publishable Markdown file found in {source_dir}")
    for preferred in ("synthesis.md", "source-synthesis.md", "README.md"):
        for c in candidates:
            if c.name == preferred:
                return c
    return candidates[0]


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


def adapt_for_gist(md_path: Path, source_dir: Path) -> tuple[str, list[Path], str]:
    """Convert YAML/legacy note to Gist Markdown, returning (rendered, images, description)."""
    raw_text = md_path.read_text(encoding="utf-8-sig")
    props, body = parse_markdown(raw_text)
    meta = _load_public_meta(source_dir)
    title = extract_title(props, body, source_dir.name)
    desc = GIST_DESCRIPTIONS.get(str(props.get("type") or "video").lower(), "Video Summary")

    source_url = props.get("source") or meta.get("webpage_url") or meta.get("source_url")
    source_title = props.get("source_title") or meta.get("title") or source_url
    speakers = props.get("speakers")
    author_name = (
        props.get("speaker")
        or (", ".join(map(str, speakers)) if isinstance(speakers, list) else None)
        or props.get("author")
        or meta.get("uploader")
    )
    channel = props.get("channel") or props.get("show") or meta.get("channel") or meta.get("uploader")
    author_url = meta.get("uploader_url") or meta.get("channel_url")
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

    images: list[Path] = []
    seen_names: set[str] = set()
    for _bang, _label, raw_target in MD_LINK_RE.findall(rendered):
        target = raw_target.strip().split()[0]
        if target.startswith(("http://", "https://", "#")):
            continue
        p = (md_path.parent / target).resolve()
        if p.is_file() and p.suffix.lower() in ASSET_EXTS:
            require(p.name not in seen_names or p in images, f"Duplicate image filename for flat Gist root: {p.name}")
            if p not in images:
                images.append(p)
                seen_names.add(p.name)
    return rendered, images, desc


def _rewrite_images(markdown: str, md_dir: Path, user: str, gist_id: str, images: list[Path]) -> str:
    by_path = {p.resolve(): p.name for p in images}

    def repl(match) -> str:
        bang, label, raw_target = match.group(1), match.group(2), match.group(3)
        target = raw_target.strip().split()[0]
        if target.startswith(("http://", "https://", "#")):
            return match.group(0)
        name = by_path.get((md_dir / target).resolve())
        if not name:
            return match.group(0)
        return f"{bang}[{label}](https://gist.githubusercontent.com/{user}/{gist_id}/raw/{name})"

    return MD_LINK_RE.sub(repl, markdown)


def publish_gist(
    source_dir: Path,
    *,
    md_file: Path | None = None,
    public: bool = False,
    update_gist_id: str | None = None,
    description: str | None = None,
    dry_run: bool = False,
) -> dict:
    """Publish only the adapted Markdown note and referenced images to GitHub Gist."""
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
            atomic_write_text(clone_dir / slug_filename, _rewrite_images(adapted, md_path.parent, user, gist_id, images))
            for img in images:
                shutil.copy2(img, clone_dir / img.name)
            run_cmd(["git", "-C", str(clone_dir), "add", "-A"])
            if subprocess.run(["git", "-C", str(clone_dir), "diff", "--cached", "--quiet"]).returncode != 0:
                run_cmd(["git", "-C", str(clone_dir), "commit", "-m", "Update summary and images"])
                run_cmd(["git", "-C", str(clone_dir), "push"])

        return {"status": "ok", "gist_id": gist_id, "gist_url": gist_url, "filename": slug_filename, "description": desc, "public": public, "images": [p.name for p in images]}
