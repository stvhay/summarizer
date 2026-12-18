"""Read-only structural, markdown, link, timestamp, and Obsidian vault lint checks."""

from pathlib import Path
import re
from urllib.parse import unquote

from .core import parse_timestamp_seconds, safe_path
from .frontmatter import extract_title, parse_markdown
from .media import Work, find_manifest, verify_archive_file, verify_work

_FENCED_CODE_RE = re.compile(r"```.*?```|~~~.*?~~~", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_WIKI_EMBED_RE = re.compile(r"!\[\[([^\]|#]+)(?:#[^\]|]+)?(?:\|[^\]]*)?\]\]")
_WIKI_LINK_RE = re.compile(r"(?<!!)\[\[([^\]|#]+)(?:#[^\]|]+)?(?:\|[^\]]*)?\]\]")
_MD_LINK_RE = re.compile(r"(!?)\[([^\]]*)\]\(([^)\n]+)\)")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$", re.MULTILINE)
_HTML_ANCHOR_RE = re.compile(r'<a\s+(?:id|name)=["\']([^"\']+)["\']', re.IGNORECASE)
_TIMESTAMP_LINK_RE = re.compile(r"\[(\d{1,2}:\d{2}(?::\d{2})?)\]\(https?://[^)]+\)")


def _strip_code(text: str) -> str:
    no_fence = _FENCED_CODE_RE.sub("", text)
    return _INLINE_CODE_RE.sub("", no_fence)


def _github_anchor(heading: str) -> str:
    # Strip markdown links inside headings before computing fragment slug.
    plain = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", heading)
    plain = re.sub(r"[*_`~]", "", plain).strip().lower()
    plain = re.sub(r"[^\w\s-]", "", plain)
    plain = re.sub(r"\s+", "-", plain)
    return plain


def _collect_anchors(body: str) -> set[str]:
    anchors = set(_HTML_ANCHOR_RE.findall(body))
    for _, heading in _HEADING_RE.findall(body):
        slug = _github_anchor(heading)
        if slug:
            anchors.add(slug)
    return anchors


def check_markdown(md_path: Path, *, vault_root: Path | None = None) -> dict:
    """Validate frontmatter/title, local links, image embeds, anchors, and chronological timestamps."""
    path = safe_path(md_path)
    text = path.read_text(encoding="utf-8-sig")
    props, body = parse_markdown(text)
    errors: list[str] = []
    warnings: list[str] = []

    title = extract_title(props, body, path.stem)
    if not title:
        errors.append(f"Missing title in {path}")

    stripped = _strip_code(body)
    anchors = _collect_anchors(stripped)

    # Validate markdown links & images.
    for bang, _label, raw_target in _MD_LINK_RE.findall(stripped):
        raw_str = raw_target.strip()
        if raw_str.startswith("<") and ">" in raw_str:
            target = raw_str[1 : raw_str.index(">")]
        else:
            target = raw_str if (path.parent / unquote(raw_str)).exists() else raw_str.split()[0]
        if target.startswith(("http://", "https://", "mailto:", "obsidian://")):
            continue
        if target.startswith("#"):
            frag = unquote(target[1:])
            if frag and frag not in anchors:
                errors.append(f"Broken heading anchor '#{frag}' in {path.name}")
            continue
        rel_part, _, frag = target.partition("#")
        resolved = (path.parent / unquote(rel_part)).resolve()
        if not resolved.exists():
            kind = "image" if bang else "link"
            errors.append(f"Broken {kind} target '{rel_part}' in {path.name}")
        elif frag and resolved.suffix.lower() == ".md":
            target_anchors = _collect_anchors(_strip_code(resolved.read_text(encoding="utf-8-sig")))
            if frag not in target_anchors:
                warnings.append(f"Unverified target anchor '{rel_part}#{frag}' in {path.name}")

    # Validate Obsidian embeds ![[...]] (and wikilinks when vault_root is known).
    if vault_root is not None:
        vault_resolved = vault_root.resolve()
        all_files = {p.name.lower(): p for p in vault_resolved.rglob("*") if p.is_file() and ".obsidian" not in p.parts}
        all_stems = {p.stem.lower(): p for p in vault_resolved.rglob("*.md") if ".obsidian" not in p.parts}
        all_rel = {str(p.relative_to(vault_resolved)).lower(): p for p in vault_resolved.rglob("*") if p.is_file()}

        for embed in _WIKI_EMBED_RE.findall(stripped):
            key = embed.strip().lower()
            if key not in all_rel and key not in all_files and (key + ".md") not in all_files and key not in all_stems:
                errors.append(f"Broken Obsidian embed '![[{embed}]]' in {path.name}")

        for link in _WIKI_LINK_RE.findall(stripped):
            key = link.strip().lower()
            if not key:
                continue
            if (
                key not in all_rel
                and (key + ".md") not in all_rel
                and key not in all_stems
                and key not in all_files
            ):
                warnings.append(f"Unresolved wikilink '[[{link}]]' in {path.name}")

    # Check chronological monotonicity of inline video timestamp links when present in body.
    if props.get("type") in ("video", "podcast", None) and props.get("source"):
        prev_sec = -1.0
        for ts_text in _TIMESTAMP_LINK_RE.findall(stripped):
            try:
                sec = parse_timestamp_seconds(ts_text)
            except Exception:
                continue
            if sec + 5.0 < prev_sec:
                warnings.append(f"Out-of-order timestamp link {ts_text} in {path.name}")
                break
            prev_sec = max(prev_sec, sec)

    return {"file": str(path), "title": title, "errors": errors, "warnings": warnings}


def check_directory(directory: Path, *, deep: bool = False) -> dict:
    """Validate media archive/manifest (if present) and all summary markdown files in directory."""
    d = safe_path(directory)
    result: dict = {"status": "ok", "directory": str(d), "errors": [], "warnings": []}
    if find_manifest(d) is not None:
        with Work(d, readonly=True, verify_hashes=True) as work:
            media_res = verify_work(work, deep=deep)
            result["media"] = media_res
            result["warnings"].extend(media_res.get("warnings", []))
    else:
        for mkv in sorted(d.glob("*.mkv")):
            verify_archive_file(mkv)
        for mka in sorted(d.glob("*.mka")):
            verify_archive_file(mka, audio_only=True)

    md_reports = []
    for md in sorted(d.rglob("*.md")):
        rel_parts = md.relative_to(d).parts
        if "images" in rel_parts or "pages" in rel_parts or md.name.endswith(".review.md") or md.name == "smoke-test.md":
            continue
        rep = check_markdown(md)
        md_reports.append(rep)
        result["errors"].extend(rep["errors"])
        result["warnings"].extend(rep["warnings"])

    result["markdown_files"] = len(md_reports)
    if result["errors"]:
        result["status"] = "blocked"
    return result


def check_vault(vault_dir: Path) -> dict:
    """Lint every markdown file and Obsidian embed/link across an entire vault."""
    vault = safe_path(vault_dir)
    notes = sorted(
        p for p in vault.rglob("*.md") if ".obsidian" not in p.parts and not p.name.startswith(".")
    )
    errors: list[str] = []
    warnings: list[str] = []
    for note in notes:
        rep = check_markdown(note, vault_root=vault)
        errors.extend(rep["errors"])
        warnings.extend(rep["warnings"])
    return {
        "status": "blocked" if errors else "ok",
        "vault": str(vault),
        "notes_checked": len(notes),
        "errors": errors,
        "warnings": warnings,
    }
