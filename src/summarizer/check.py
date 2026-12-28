"""Read-only verification and linting for items, Markdown notes, and O(N) Obsidian vaults."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from urllib.parse import unquote

from .core import parse_timestamp, require, safe_path
from .frontmatter import MD_LINK_RE, extract_title, parse_markdown
from .manifest import MANIFEST_FILE, Item
from .media import packet_hash, verify_archive
from .subtitles import embedded_cues, parse_srt

_FENCED_CODE_RE = re.compile(r"```.*?```|~~~.*?~~~", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_WIKI_EMBED_RE = re.compile(r"!\[\[([^\]|#]+)(?:#[^\]|]+)?(?:\|[^\]]*)?\]\]")
_WIKI_LINK_RE = re.compile(r"(?<!!)\[\[([^\]|#]+)(?:#[^\]|]+)?(?:\|[^\]]*)?\]\]")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$", re.MULTILINE)
_HTML_ANCHOR_RE = re.compile(r'<a\s+(?:id|name)=["\']([^"\']+)["\']', re.IGNORECASE)
_TIMESTAMP_LINK_RE = re.compile(r"\[(\d{1,2}:\d{2}(?::\d{2})?)\]\(https?://[^)]+\)")


@dataclass(frozen=True)
class VaultIndex:
    """Single-pass O(N) index of all files inside an Obsidian vault."""

    by_rel: set[str]
    by_name: set[str]
    by_stem: set[str]

    @classmethod
    def build(cls, vault_root: Path) -> VaultIndex:
        root = vault_root.resolve()
        by_rel: set[str] = set()
        by_name: set[str] = set()
        by_stem: set[str] = set()
        for path in root.rglob("*"):
            if not path.is_file() or ".obsidian" in path.parts:
                continue
            by_rel.add(path.relative_to(root).as_posix().lower())
            by_name.add(path.name.lower())
            if path.suffix.lower() == ".md":
                by_stem.add(path.stem.lower())
        return cls(by_rel=by_rel, by_name=by_name, by_stem=by_stem)

    def has_embed(self, target: str) -> bool:
        key = target.strip().lower()
        return key in self.by_rel or key in self.by_name or (key + ".md") in self.by_name or key in self.by_stem

    def has_link(self, target: str) -> bool:
        key = target.strip().lower()
        return not key or key in self.by_rel or (key + ".md") in self.by_rel or key in self.by_stem or key in self.by_name


def _strip_code(text: str) -> str:
    return _INLINE_CODE_RE.sub("", _FENCED_CODE_RE.sub("", text))


def _github_anchor(heading: str) -> str:
    plain = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", heading)
    plain = re.sub(r"[*_`~]", "", plain).strip().lower()
    plain = re.sub(r"[^\w\s-]", "", plain)
    return re.sub(r"\s+", "-", plain)


def _collect_anchors(body: str) -> set[str]:
    anchors = set(_HTML_ANCHOR_RE.findall(body))
    for _, heading in _HEADING_RE.findall(body):
        slug = _github_anchor(heading)
        if slug:
            anchors.add(slug)
    return anchors


def check_markdown(md_path: Path, *, vault_index: VaultIndex | None = None) -> dict:
    """Lint frontmatter/title, local links, anchors, Obsidian embeds/links, and timestamp order."""
    path = safe_path(md_path)
    props, body = parse_markdown(path.read_text(encoding="utf-8-sig"))
    errors: list[str] = []
    warnings: list[str] = []
    title = extract_title(props, body, path.stem)
    if not title:
        errors.append(f"Missing title in {path}")

    stripped = _strip_code(body)
    anchors = _collect_anchors(stripped)

    for bang, _label, raw_target in MD_LINK_RE.findall(stripped):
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
            errors.append(f"Broken {'image' if bang else 'link'} target '{rel_part}' in {path.name}")
        elif frag and resolved.suffix.lower() == ".md":
            target_anchors = _collect_anchors(_strip_code(resolved.read_text(encoding="utf-8-sig")))
            if frag not in target_anchors:
                warnings.append(f"Unverified target anchor '{rel_part}#{frag}' in {path.name}")

    if vault_index is not None:
        for embed in _WIKI_EMBED_RE.findall(stripped):
            if not vault_index.has_embed(embed):
                errors.append(f"Broken Obsidian embed '![[{embed}]]' in {path.name}")
        for link in _WIKI_LINK_RE.findall(stripped):
            if not vault_index.has_link(link):
                warnings.append(f"Unresolved wikilink '[[{link}]]' in {path.name}")

    if props.get("type") in ("video", "podcast", None) and props.get("source"):
        prev_sec = -1.0
        for ts_text in _TIMESTAMP_LINK_RE.findall(stripped):
            try:
                sec = parse_timestamp(ts_text)
            except Exception:
                continue
            if sec + 5.0 < prev_sec:
                warnings.append(f"Out-of-order timestamp link {ts_text} in {path.name}")
                break
            prev_sec = max(prev_sec, sec)

    return {"file": str(path), "title": title, "errors": errors, "warnings": warnings}


def check_item(directory: Path, *, deep: bool = False) -> dict:
    """Strictly read-only check of an item (or legacy directory) without creating `.work/`."""
    d = safe_path(directory)
    require(d.is_dir(), f"Item directory not found: {d}")
    errors: list[str] = []
    warnings: list[str] = []

    if (d / MANIFEST_FILE).is_file():
        with Item.open(d, readonly=True, verify_hashes=True) as item:
            if not item.data.get("ready"):
                errors.append(f"Item preparation is incomplete (ready=false): {d}")
            warnings.extend(item.data.get("warnings", []))
            for src in item.data.get("sources", []):
                if src.get("ready") is False:
                    errors.append(f"Source '{src.get('id', '?')}' is incomplete (ready=false)")
                    continue
                if not src.get("archive"):
                    continue
                archive = item.resolve(src["archive"])
                audio_only = archive.suffix == ".mka"
                has_subs = bool(src.get("subtitles"))
                info = verify_archive(archive, no_subtitles=not has_subs, audio_only=audio_only)
                if has_subs and src.get("subtitle_index") is not None:
                    expected = parse_srt(item.resolve(src["subtitles"]).read_text(encoding="utf-8-sig"))
                    actual = embedded_cues(archive, int(src["subtitle_index"]))
                    if actual != expected:
                        errors.append(f"Embedded subtitles differ from {src['subtitles']} in {archive.name}")
                if deep:
                    recorded_hashes = src.get("packet_hashes")
                    current_hashes = {
                        str(stream["index"]): packet_hash(archive, int(stream["index"]), timing=True)
                        for stream in info.get("streams", [])
                    }
                    if recorded_hashes is not None:
                        if set(recorded_hashes.keys()) != set(current_hashes.keys()):
                            errors.append(
                                f"Stream set mismatch in {archive.name}: recorded {sorted(recorded_hashes.keys())}, found {sorted(current_hashes.keys())}"
                            )
                        else:
                            for idx_str, digest in current_hashes.items():
                                if recorded_hashes[idx_str] != digest:
                                    errors.append(f"Packet hash mismatch for stream {idx_str} in {archive.name}")
    else:
        for mkv in sorted(d.glob("*.mkv")):
            info = verify_archive(mkv)
            if deep:
                for stream in info.get("streams", []):
                    packet_hash(mkv, int(stream["index"]), timing=True)
        for mka in sorted(d.glob("*.mka")):
            info = verify_archive(mka, audio_only=True)
            if deep:
                for stream in info.get("streams", []):
                    packet_hash(mka, int(stream["index"]), timing=True)

    md_count = 0
    for md in sorted(d.rglob("*.md")):
        rel_parts = md.relative_to(d).parts
        if any(p in (".work", "images", "pages", "candidates", "frames", "_tiles", "sources") or p.startswith(".") for p in rel_parts):
            continue
        if md.name.endswith((".review.md", ".draft.md")) or md.name == "smoke-test.md":
            continue
        md_count += 1
        rep = check_markdown(md)
        errors.extend(rep["errors"])
        warnings.extend(rep["warnings"])

    return {
        "status": "blocked" if errors else "ok",
        "directory": str(d),
        "markdown_files": md_count,
        "errors": errors,
        "warnings": warnings,
    }


def check_vault(vault_dir: Path) -> dict:
    """Lint every Markdown note and Obsidian embed/link across a vault in O(N) time."""
    vault = safe_path(vault_dir)
    require(vault.is_dir(), f"Vault directory not found: {vault}")
    index = VaultIndex.build(vault)
    notes = sorted(p for p in vault.rglob("*.md") if ".obsidian" not in p.parts and not p.name.startswith("."))
    errors: list[str] = []
    warnings: list[str] = []
    for note in notes:
        rep = check_markdown(note, vault_index=index)
        errors.extend(rep["errors"])
        warnings.extend(rep["warnings"])
    return {
        "status": "blocked" if errors else "ok",
        "vault": str(vault),
        "notes_checked": len(notes),
        "errors": errors,
        "warnings": warnings,
    }
