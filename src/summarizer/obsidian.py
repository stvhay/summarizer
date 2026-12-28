"""Obsidian vault scaffolding, Bases generation, and idempotent summary publishing."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
from urllib.parse import unquote

from .core import (
    ASSET_EXTS,
    atomic_write_text,
    format_date,
    format_duration,
    require,
    safe_filename,
    safe_path,
    sha256_file,
    slugify,
)
from .frontmatter import MD_LINK_RE, dump_frontmatter, extract_title, parse_markdown
from .manifest import MANIFEST_FILE

TYPE_FOLDERS = {
    "video": "Videos",
    "podcast": "Podcasts",
    "conference": "Conferences",
    "conference-talk": "Conferences",
    "dossier": "Dossiers",
    "recipe": "Recipes",
    "textbook": "Textbooks",
    "textbook-chapter": "Textbooks",
}

_SKIP_DIRS = {".work", "images", "pages", "candidates", "frames", "_tiles", "sources"}
_CODE_SPAN_SPLIT_RE = re.compile(r"(```.*?```|~~~.*?~~~|`[^`\n]+`)", re.DOTALL)


def _base_yaml(folder: str | None, name: str, columns: list[str], sort_prop: str = "date") -> str:
    lines = ["filters:", "  and:"]
    if folder:
        lines.extend([f'    - file.inFolder("{folder}")', '    - \'file.ext == "md"\''])
    else:
        lines.extend(['    - \'file.ext == "md"\'', '    - \'!file.inFolder("Bases")\'', '    - \'file.name != "Home.md"\''])
    lines.extend(["views:", "  - type: table", f'    name: "{name}"', "    order:"])
    lines.extend(f"      - {col}" for col in columns)
    lines.extend(["    sort:", f"      - property: {sort_prop}", "        direction: DESC"])
    return "\n".join(lines) + "\n"


def init_vault(vault_dir: Path) -> Path:
    """Create standard folders, Obsidian settings, Home note, and Bases views."""
    vault = safe_path(vault_dir)
    for folder in ("Videos", "Podcasts", "Conferences", "Dossiers", "Recipes", "Textbooks", "Attachments", "Bases"):
        (vault / folder).mkdir(parents=True, exist_ok=True)
    app_json = vault / ".obsidian" / "app.json"
    if not app_json.exists():
        atomic_write_text(
            app_json,
            json.dumps({"propertiesInDocument": "hidden", "alwaysUpdateLinks": True, "strictLineBreaks": True, "attachmentFolderPath": "Attachments"}, indent=2) + "\n",
        )
    bases = {
        "All Summaries.base": _base_yaml(None, "All Summaries", ["file.name", "type", "speaker", "show", "date", "duration", "tags"]),
        "Videos.base": _base_yaml("Videos", "Videos", ["file.name", "speaker", "channel", "date", "duration", "tags"]),
        "Podcasts.base": _base_yaml("Podcasts", "Podcasts", ["file.name", "show", "hosts", "guests", "date", "duration", "diarized"]),
        "Conferences.base": _base_yaml("Conferences", "Conferences", ["file.name", "event", "session", "speaker", "date", "tags"]),
        "Dossiers.base": _base_yaml("Dossiers", "Dossiers", ["file.name", "date_range", "compiled", "sources", "tags"], sort_prop="compiled"),
        "Recipes.base": _base_yaml("Recipes", "Recipes", ["file.name", "source_type", "cuisine", "course", "total_time", "author"]),
        "Textbooks.base": _base_yaml("Textbooks", "Textbooks", ["file.name", "book", "chapter", "pages", "authors", "tags"], sort_prop="chapter"),
    }
    for fname, content in bases.items():
        target = vault / "Bases" / fname
        if not target.exists():
            atomic_write_text(target, content)
    home = vault / "Home.md"
    if not home.exists():
        atomic_write_text(
            home,
            "---\ntitle: Summarizer Vault\ntype: index\n---\n\n# Summarizer Vault\n\n## Views\n\n"
            "- [[Bases/Videos.base|Videos]]\n- [[Bases/Podcasts.base|Podcasts]]\n- [[Bases/Conferences.base|Conferences]]\n"
            "- [[Bases/Dossiers.base|Dossiers]]\n- [[Bases/Recipes.base|Recipes]]\n- [[Bases/Textbooks.base|Textbooks]]\n\n"
            "![[Bases/All Summaries.base]]\n",
        )
    return vault


def classify_item(source_dir: Path, props: dict, body: str, *, explicit_type: str | None = None) -> str:
    """Classify an item via manifest.json first, falling back cleanly to legacy cues."""
    if explicit_type:
        return "textbook-chapter" if explicit_type == "textbook" else explicit_type
    mf = source_dir / MANIFEST_FILE
    if mf.is_file():
        try:
            kind = str(json.loads(mf.read_text(encoding="utf-8")).get("kind") or "").lower()
            if kind == "textbook":
                return "textbook-chapter"
            if kind in TYPE_FOLDERS:
                return kind
        except (OSError, json.JSONDecodeError):
            pass

    for marker, mapped in (("conference.json", "conference"), ("dossier.json", "dossier"), ("recipe.json", "recipe"), ("textbook.json", "textbook-chapter"), ("podcast.json", "podcast")):
        if (source_dir / marker).is_file():
            return mapped

    prop_type = str(props.get("type") or "").strip().lower()
    if prop_type in TYPE_FOLDERS:
        return "textbook-chapter" if prop_type == "textbook" else prop_type
    if (source_dir / "synthesis.md").is_file() or (source_dir / "source-synthesis.md").is_file() or "cross-source synthesis" in str(props.get("title", "")).lower():
        return "dossier"
    if any(p.is_dir() and re.match(r"^\d{2}-", p.name) for p in source_dir.iterdir()):
        return "conference"
    if len(re.findall(r"^##\s+\d+\.\s+", body, re.MULTILINE)) >= 3 and (props.get("session") or "track-" in source_dir.name.lower() or "day-" in source_dir.name.lower()):
        return "conference"
    if props.get("cuisine") or props.get("servings") or "## recipe at a glance" in body.lower() or "## ingredients" in body.lower():
        return "recipe"
    if props.get("book") and props.get("chapter") is not None:
        return "textbook-chapter"
    if props.get("show") or list(source_dir.glob("*.mka")):
        return "podcast"
    return "video"


def _collect_notes(source_dir: Path) -> list[Path]:
    notes = []
    for p in sorted(source_dir.rglob("*.md")):
        if any(part in _SKIP_DIRS for part in p.relative_to(source_dir).parts):
            continue
        if p.name == "smoke-test.md" or p.name.endswith((".review.md", ".draft.md")):
            continue
        notes.append(p)
    return notes


def _load_safe_meta(source_dir: Path) -> dict:
    raw: dict = {}
    mf = source_dir / MANIFEST_FILE
    if mf.is_file():
        try:
            raw = dict(json.loads(mf.read_text(encoding="utf-8")).get("metadata") or {})
        except (OSError, json.JSONDecodeError):
            raw = {}
    if not raw:
        meta_files = sorted(source_dir.glob("*.meta.json"))
        if meta_files:
            try:
                raw = json.loads(meta_files[0].read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                raw = {}
    out: dict = {}
    if raw.get("webpage_url") or raw.get("source_url") or raw.get("source"):
        out["source"] = raw.get("webpage_url") or raw.get("source_url") or raw.get("source")
    if raw.get("uploader"):
        out["channel"] = raw["uploader"]
    if raw.get("speaker"):
        out["speaker"] = raw["speaker"]
    if raw.get("upload_date") or raw.get("date"):
        out["date"] = format_date(raw.get("upload_date") or raw.get("date"))
    if raw.get("duration") is not None:
        out["duration"] = format_duration(raw["duration"])
    if raw.get("id"):
        out["source_id"] = raw["id"]
    return out


def _index_by_source_slug(vault: Path) -> dict[str, Path]:
    mapping: dict[str, Path] = {}
    for md in vault.rglob("*.md"):
        if any(part in (".obsidian", "Attachments", "Bases") for part in md.parts):
            continue
        try:
            text = md.read_text(encoding="utf-8-sig")
        except OSError:
            continue
        if text.startswith("---\n"):
            props, _ = parse_markdown(text)
            key = props.get("source_slug")
            if isinstance(key, str) and key:
                mapping[key] = md
    return mapping


def _sanitize_embed_alt(alt: str) -> str:
    clean = re.sub(r"\s+", " ", re.sub(r"[\[\]|\\\n\r]+", " ", alt)).strip()
    return "" if (clean.isdigit() or re.fullmatch(r"\d+x\d+", clean)) else clean


def _rewrite_links(
    body: str,
    note_path: Path,
    *,
    vault: Path,
    vault_note_dir: Path,
    attach_rel_dir: Path,
    sibling_map: dict[Path, Path],
    link_style: str,
    dry_run: bool,
) -> tuple[str, list[Path]]:
    copied: list[Path] = []
    out_parts: list[str] = []

    def repl(match: re.Match[str]) -> str:
        bang, label, raw_target = match.group(1), match.group(2), match.group(3)
        target_str = raw_target.strip()
        if target_str.startswith("<") and ">" in target_str:
            target_part = target_str[1 : target_str.index(">")]
        else:
            target_part = target_str if (note_path.parent / target_str).exists() else target_str.split()[0]
        if target_part.startswith(("http://", "https://", "mailto:", "obsidian://", "#")):
            return match.group(0)
        rel_part, has_frag, frag = target_part.partition("#")
        src_file = (note_path.parent / unquote(rel_part)).resolve()
        if not src_file.is_file():
            return match.group(0)

        if src_file in sibling_map:
            dest_note = sibling_map[src_file]
            suffix = f"#{frag}" if has_frag and frag else ""
            if link_style == "markdown":
                rel_md = Path(os.path.relpath(dest_note, vault_note_dir)).as_posix().replace(" ", "%20")
                return f"[{label}]({rel_md}{suffix})"
            return f"[[{dest_note.relative_to(vault).with_suffix('').as_posix()}{suffix}|{label}]]"

        if src_file.suffix.lower() in ASSET_EXTS or bang == "!":
            dest_asset = vault / attach_rel_dir / src_file.name
            if not dry_run:
                dest_asset.parent.mkdir(parents=True, exist_ok=True)
                if not dest_asset.exists() or sha256_file(src_file) != sha256_file(dest_asset):
                    shutil.copy2(src_file, dest_asset)
            copied.append(dest_asset)
            asset_rel = (attach_rel_dir / src_file.name).as_posix()
            if link_style == "markdown":
                rel_asset = Path(os.path.relpath(dest_asset, vault_note_dir)).as_posix().replace(" ", "%20")
                return f"{bang}[{label}]({rel_asset})"
            clean_alt = _sanitize_embed_alt(label)
            if bang == "!":
                return f"![[{asset_rel}|{clean_alt}]]" if clean_alt else f"![[{asset_rel}]]"
            return f"[[{asset_rel}|{clean_alt}]]" if clean_alt else f"[[{asset_rel}]]"

        return match.group(0)

    for idx, chunk in enumerate(_CODE_SPAN_SPLIT_RE.split(body)):
        out_parts.append(chunk if idx % 2 == 1 else MD_LINK_RE.sub(repl, chunk))
    return "".join(out_parts), copied


def publish_summary(
    source_dir: Path,
    vault_dir: Path,
    *,
    content_type: str | None = None,
    link_style: str = "wikilink",
    dry_run: bool = False,
    existing_index: dict[str, Path] | None = None,
) -> dict:
    """Publish one summary directory (or legacy plain directory) to an Obsidian vault."""
    src_dir = safe_path(source_dir)
    require(src_dir.is_dir(), f"Summary directory not found: {src_dir}")
    vault = init_vault(vault_dir) if not dry_run else safe_path(vault_dir)
    notes = _collect_notes(src_dir)
    if not notes:
        return {"status": "skipped", "source": str(src_dir), "reason": "no publishable markdown files"}
    if existing_index is None:
        existing_index = _index_by_source_slug(vault) if vault.exists() else {}

    meta_fallback = _load_safe_meta(src_dir)
    multi_note = len(notes) > 1
    slug = src_dir.name
    primary = next((n for n in notes if n.name in ("README.md", "synthesis.md", "source-synthesis.md")), notes[0])
    p_props, p_body = parse_markdown(primary.read_text(encoding="utf-8-sig"))
    folder_type = classify_item(src_dir, p_props, p_body, explicit_type=content_type)
    base_folder = TYPE_FOLDERS.get(folder_type, "Videos")

    plan: list[tuple[Path, dict, str, str, Path, Path]] = []
    sibling_map: dict[Path, Path] = {}
    used_names: set[Path] = set()
    for note in notes:
        rel_note = note.relative_to(src_dir)
        props, body = parse_markdown(note.read_text(encoding="utf-8-sig"))
        title = extract_title(props, body, note.stem if multi_note else slug)
        source_slug = slug if not multi_note else f"{slug}/{rel_note.with_suffix('').as_posix()}"

        if folder_type == "conference" and multi_note:
            dest_dir = vault / "Conferences" / slug
            sub_attach = Path("Attachments") / slug / (rel_note.parent if rel_note.parent != Path(".") else Path())
        elif folder_type == "dossier" and multi_note:
            dest_dir = vault / "Dossiers" / slug
            sub_attach = Path("Attachments") / slug
        elif folder_type == "textbook-chapter" and props.get("book"):
            dest_dir = vault / "Textbooks" / slugify(str(props["book"]), max_words=6)
            sub_attach = Path("Attachments") / slug
        else:
            dest_dir = vault / base_folder
            sub_attach = Path("Attachments") / slug

        dest_path = dest_dir / f"{safe_filename(title)}.md"
        while dest_path in used_names:
            dest_path = dest_dir / f"{dest_path.stem} ({note.stem}).md"
        used_names.add(dest_path)
        sibling_map[note.resolve()] = dest_path
        plan.append((note, props, body, source_slug, dest_path, sub_attach))

    published_notes: list[str] = []
    copied_assets: list[str] = []
    for note, props, body, source_slug, dest_path, sub_attach in plan:
        merged = dict(meta_fallback)
        merged.update({k: v for k, v in props.items() if v is not None})
        merged["title"] = extract_title(merged, body, note.stem if multi_note else slug)
        merged["type"] = "conference-talk" if (folder_type == "conference" and note != primary) else folder_type
        merged["source_slug"] = source_slug
        rewritten, assets = _rewrite_links(
            body, note, vault=vault, vault_note_dir=dest_path.parent,
            attach_rel_dir=sub_attach, sibling_map=sibling_map, link_style=link_style, dry_run=dry_run,
        )
        if not dry_run:
            old = existing_index.get(source_slug)
            if old and old != dest_path and old.is_file():
                old.unlink()
            atomic_write_text(dest_path, dump_frontmatter(merged) + "\n" + rewritten.lstrip("\n"))
        published_notes.append(str(dest_path))
        copied_assets.extend(str(a) for a in assets)

    return {"status": "ok", "source": str(src_dir), "type": folder_type, "notes": published_notes, "attachments": sorted(set(copied_assets)), "dry_run": dry_run}


def publish_all(summaries_root: Path, vault_dir: Path, *, link_style: str = "wikilink", dry_run: bool = False) -> dict:
    """Publish every valid summary directory under summaries_root."""
    root = safe_path(summaries_root)
    require(root.is_dir(), f"Summaries root not found: {root}")
    vault = init_vault(vault_dir) if not dry_run else safe_path(vault_dir)
    existing = _index_by_source_slug(vault) if vault.exists() else {}
    published, skipped = [], []
    for entry in sorted(root.iterdir()):
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        res = publish_summary(entry, vault, link_style=link_style, dry_run=dry_run, existing_index=existing)
        (published if res["status"] == "ok" else skipped).append(res)
    return {"status": "ok", "vault": str(vault), "published_count": len(published), "skipped_count": len(skipped), "published": published, "skipped": skipped, "dry_run": dry_run}
