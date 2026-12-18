"""Obsidian vault scaffolding, Bases generation, and idempotent summary publishing."""

import json
import os
from pathlib import Path
import re
import shutil
from urllib.parse import unquote

from .core import atomic_write_text, require, safe_filename, safe_path, sha256_file, slugify, stamp_ms
from .frontmatter import dump_frontmatter, extract_title, parse_markdown
from .lint import _MD_LINK_RE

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

ASSET_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".svg", ".pdf", ".mp3", ".m4a", ".wav"}

_CODE_SPAN_SPLIT_RE = re.compile(r"(```.*?```|~~~.*?~~~|`[^`\n]+`)", re.DOTALL)


def _format_duration(seconds: object) -> str | None:
    if seconds is None:
        return None
    if isinstance(seconds, str):
        return seconds
    try:
        total = int(round(float(seconds)))
    except (TypeError, ValueError):
        return None
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def _format_upload_date(raw: object) -> str | None:
    if not raw:
        return None
    s = str(raw).strip()
    if re.fullmatch(r"\d{8}", s):
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return s


def _base_yaml(folder: str | None, name: str, columns: list[str], sort_prop: str = "date") -> str:
    lines = []
    if folder:
        lines.extend(["filters:", "  and:", f'    - file.inFolder("{folder}")', '    - \'file.ext == "md"\''])
    else:
        lines.extend([
            "filters:",
            "  and:",
            '    - \'file.ext == "md"\'',
            '    - \'!file.inFolder("Bases")\'',
            '    - \'file.name != "Home.md"\'',
        ])
    lines.extend([
        "views:",
        "  - type: table",
        f'    name: "{name}"',
        "    order:",
    ])
    for col in columns:
        lines.append(f"      - {col}")
    lines.extend([
        "    sort:",
        f"      - property: {sort_prop}",
        "        direction: DESC",
    ])
    return "\n".join(lines) + "\n"


def init_vault(vault_dir: Path) -> Path:
    """Create standard folder structure, Obsidian settings, Home dashboard, and Bases views."""
    vault = safe_path(vault_dir)
    for folder in ("Videos", "Podcasts", "Conferences", "Dossiers", "Recipes", "Textbooks", "Attachments", "Bases"):
        (vault / folder).mkdir(parents=True, exist_ok=True)

    obs_dir = vault / ".obsidian"
    obs_dir.mkdir(exist_ok=True)
    app_json = obs_dir / "app.json"
    if not app_json.exists():
        atomic_write_text(
            app_json,
            json.dumps(
                {
                    "propertiesInDocument": "hidden",
                    "alwaysUpdateLinks": True,
                    "strictLineBreaks": True,
                    "attachmentFolderPath": "Attachments",
                },
                indent=2,
            )
            + "\n",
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
            "---\ntitle: Summarizer Vault\ntype: index\n---\n\n# Summarizer Vault\n\n"
            "## Views\n\n"
            "- [[Bases/Videos.base|Videos]]\n"
            "- [[Bases/Podcasts.base|Podcasts]]\n"
            "- [[Bases/Conferences.base|Conferences]]\n"
            "- [[Bases/Dossiers.base|Dossiers]]\n"
            "- [[Bases/Recipes.base|Recipes]]\n"
            "- [[Bases/Textbooks.base|Textbooks]]\n\n"
            "![[Bases/All Summaries.base]]\n",
        )
    return vault


def classify_summary(source_dir: Path, props: dict, body: str, explicit_type: str | None = None) -> str:
    """Determine canonical content type for a summary directory/note."""
    if explicit_type:
        return explicit_type
    if (source_dir / "conference.json").is_file():
        return "conference"
    if (source_dir / "dossier.json").is_file():
        return "dossier"
    if (source_dir / "recipe.json").is_file():
        return "recipe"
    if (source_dir / "textbook.json").is_file():
        return "textbook-chapter"
    if (source_dir / "podcast.json").is_file():
        return "podcast"

    prop_type = str(props.get("type") or "").strip().lower()
    if prop_type in TYPE_FOLDERS:
        return prop_type

    if (source_dir / "source-synthesis.md").is_file() or "cross-source synthesis" in str(props.get("title", "")).lower():
        return "dossier"
    if any(p.is_dir() and re.match(r"^\d{2}-", p.name) for p in source_dir.iterdir()):
        return "conference"
    if len(re.findall(r"^##\s+\d+\.\s+", body, re.MULTILINE)) >= 3 and (
        props.get("session") or "track-" in source_dir.name.lower() or "day-" in source_dir.name.lower()
    ):
        return "conference"
    if props.get("cuisine") or props.get("servings") or "## recipe at a glance" in body.lower() or "## ingredients" in body.lower():
        return "recipe"
    if props.get("book") and props.get("chapter") is not None:
        return "textbook-chapter"
    if props.get("show") or list(source_dir.glob("*.mka")):
        return "podcast"
    return "video"


def _collect_note_files(source_dir: Path) -> list[Path]:
    notes: list[Path] = []
    for p in sorted(source_dir.rglob("*.md")):
        rel_parts = p.relative_to(source_dir).parts
        if any(part in ("images", "pages", "candidates", "frames", "_tiles", "sources") for part in rel_parts):
            continue
        if p.name == "smoke-test.md" or p.name.endswith(".review.md") or p.name.endswith(".draft.md"):
            continue
        notes.append(p)
    return notes


def _load_safe_meta(source_dir: Path) -> dict:
    meta_files = sorted(source_dir.glob("*.meta.json"))
    if not meta_files:
        return {}
    try:
        raw = json.loads(meta_files[0].read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    out: dict = {}
    if raw.get("webpage_url") or raw.get("source_url"):
        out["source"] = raw.get("webpage_url") or raw.get("source_url")
    if raw.get("uploader"):
        out["channel"] = raw["uploader"]
    if raw.get("speaker") and "speaker" not in out:
        out["speaker"] = raw["speaker"]
    if raw.get("upload_date") or raw.get("date"):
        out["date"] = _format_upload_date(raw.get("upload_date") or raw.get("date"))
    if raw.get("duration") is not None:
        out["duration"] = _format_duration(raw.get("duration"))
    if raw.get("id"):
        out["source_id"] = raw["id"]
    return out


def _index_existing_by_source_slug(vault: Path) -> dict[str, Path]:
    mapping: dict[str, Path] = {}
    for md in vault.rglob("*.md"):
        if ".obsidian" in md.parts or "Attachments" in md.parts or "Bases" in md.parts:
            continue
        try:
            text = md.read_text(encoding="utf-8-sig")
        except OSError:
            continue
        if not text.startswith("---\n"):
            continue
        props, _ = parse_markdown(text)
        key = props.get("source_slug")
        if isinstance(key, str) and key:
            mapping[key] = md
    return mapping


def _sanitize_embed_alt(alt: str) -> str:
    clean = re.sub(r"[\[\]|\\\n\r]+", " ", alt)
    clean = re.sub(r"\s+", " ", clean).strip()
    if clean.isdigit() or re.fullmatch(r"\d+x\d+", clean):
        return ""
    return clean


def _rewrite_body_links(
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
    copied_assets: list[Path] = []
    parts = _CODE_SPAN_SPLIT_RE.split(body)
    out_parts: list[str] = []

    def replace_match(match: re.Match[str]) -> str:
        bang, label, raw_target = match.group(1), match.group(2), match.group(3)
        target_str = raw_target.strip()
        if target_str.startswith("<") and ">" in target_str:
            target_part = target_str[1 : target_str.index(">")]
        else:
            # Handle optional markdown link title 'path/to/img.jpg "title"' while supporting spaces if file exists.
            candidate_raw = note_path.parent / target_str
            if candidate_raw.exists():
                target_part = target_str
            else:
                target_part = target_str.split()[0]

        if target_part.startswith(("http://", "https://", "mailto:", "obsidian://", "#")):
            return match.group(0)

        rel_part, has_frag, frag = target_part.partition("#")
        src_file = (note_path.parent / unquote(rel_part)).resolve()
        if not src_file.is_file():
            return match.group(0)

        if src_file in sibling_map:
            dest_note = sibling_map[src_file]
            vault_rel_no_ext = str(dest_note.relative_to(vault).with_suffix("")).replace("\\", "/")
            suffix = f"#{frag}" if has_frag and frag else ""
            if link_style == "markdown":
                rel_md = Path(os.path.relpath(dest_note, vault_note_dir)).as_posix().replace(" ", "%20")
                return f"[{label}]({rel_md}{suffix})"
            return f"[[{vault_rel_no_ext}{suffix}|{label}]]"

        if src_file.suffix.lower() in ASSET_EXTS or bang == "!":
            dest_asset = vault / attach_rel_dir / src_file.name
            if not dry_run:
                dest_asset.parent.mkdir(parents=True, exist_ok=True)
                if not dest_asset.exists() or sha256_file(src_file) != sha256_file(dest_asset):
                    shutil.copy2(src_file, dest_asset)
            copied_assets.append(dest_asset)
            asset_rel = str(attach_rel_dir / src_file.name).replace("\\", "/")
            if link_style == "markdown":
                rel_asset = Path(os.path.relpath(dest_asset, vault_note_dir)).as_posix().replace(" ", "%20")
                return f"{bang}[{label}]({rel_asset})"
            clean_label = _sanitize_embed_alt(label)
            if bang == "!":
                return f"![[{asset_rel}|{clean_label}]]" if clean_label else f"![[{asset_rel}]]"
            return f"[[{asset_rel}|{clean_label}]]" if clean_label else f"[[{asset_rel}]]"

        return match.group(0)

    for idx, chunk in enumerate(parts):
        if idx % 2 == 1:
            out_parts.append(chunk)
        else:
            out_parts.append(_MD_LINK_RE.sub(replace_match, chunk))
    return "".join(out_parts), copied_assets


def publish_summary(
    source_dir: Path,
    vault_dir: Path,
    *,
    content_type: str | None = None,
    link_style: str = "wikilink",
    dry_run: bool = False,
    existing_index: dict[str, Path] | None = None,
) -> dict:
    """Publish one summary directory (single note, conference session, or dossier) to Obsidian vault."""
    src_dir = safe_path(source_dir)
    require(src_dir.is_dir(), f"Summary directory not found: {src_dir}")
    vault = init_vault(vault_dir) if not dry_run else safe_path(vault_dir)
    notes = _collect_note_files(src_dir)
    if not notes:
        return {"status": "skipped", "source": str(src_dir), "reason": "no publishable markdown files"}

    if existing_index is None:
        existing_index = _index_existing_by_source_slug(vault) if vault.exists() else {}

    meta_fallback = _load_safe_meta(src_dir)
    multi_note = len(notes) > 1
    slug = src_dir.name

    # Classify the folder using primary note (README.md / source-synthesis.md / first note).
    primary_note = next((n for n in notes if n.name in ("README.md", "source-synthesis.md")), notes[0])
    primary_props, primary_body = parse_markdown(primary_note.read_text(encoding="utf-8-sig"))
    folder_type = classify_summary(src_dir, primary_props, primary_body, explicit_type=content_type)
    base_folder = TYPE_FOLDERS.get(folder_type, "Videos")

    # Pre-compute vault destinations for all notes so sibling links rewrite cleanly.
    plan_items: list[tuple[Path, dict, str, str, Path, Path]] = []
    sibling_map: dict[Path, Path] = {}
    used_names: set[Path] = set()

    for note_path in notes:
        rel_note = note_path.relative_to(src_dir)
        props, body = parse_markdown(note_path.read_text(encoding="utf-8-sig"))
        note_type = folder_type
        if folder_type == "conference" and note_path != primary_note:
            note_type = "conference-talk"
        title = extract_title(props, body, note_path.stem if multi_note else slug)

        # Build canonical source_slug key for idempotent updates.
        source_slug = slug if not multi_note else f"{slug}/{rel_note.with_suffix('').as_posix()}"

        # Destination folder inside vault.
        if folder_type == "conference" and multi_note:
            dest_dir = vault / "Conferences" / slug
            dest_name = f"{safe_filename(title)}.md" if note_path != primary_note else f"{safe_filename(title)}.md"
            sub_attach = Path("Attachments") / slug / (rel_note.parent.as_posix() if rel_note.parent != Path(".") else "")
        elif folder_type == "dossier" and multi_note:
            dest_dir = vault / "Dossiers" / slug
            dest_name = f"{safe_filename(title)}.md"
            sub_attach = Path("Attachments") / slug
        elif folder_type in ("textbook", "textbook-chapter") and props.get("book"):
            dest_dir = vault / "Textbooks" / slugify(str(props["book"]), max_words=6)
            dest_name = f"{safe_filename(title)}.md"
            sub_attach = Path("Attachments") / slug
        else:
            dest_dir = vault / base_folder
            dest_name = f"{safe_filename(title)}.md"
            sub_attach = Path("Attachments") / slug

        dest_path = dest_dir / dest_name
        # Avoid colliding inside same folder when two talks share a title prefix.
        while dest_path in used_names:
            dest_path = dest_dir / f"{dest_path.stem} ({note_path.stem}).md"
        used_names.add(dest_path)

        sibling_map[note_path.resolve()] = dest_path
        plan_items.append((note_path, props, body, source_slug, dest_path, sub_attach))

    published_notes: list[str] = []
    copied_attachments: list[str] = []

    for note_path, props, body, source_slug, dest_path, sub_attach in plan_items:
        merged = dict(meta_fallback)
        merged.update({k: v for k, v in props.items() if v is not None})
        merged["title"] = extract_title(merged, body, note_path.stem if multi_note else slug)
        merged["type"] = "conference-talk" if (folder_type == "conference" and note_path != primary_note) else folder_type
        merged["source_slug"] = source_slug

        rewritten_body, assets = _rewrite_body_links(
            body,
            note_path,
            vault=vault,
            vault_note_dir=dest_path.parent,
            attach_rel_dir=sub_attach,
            sibling_map=sibling_map,
            link_style=link_style,
            dry_run=dry_run,
        )
        final_md = dump_frontmatter(merged) + "\n" + rewritten_body.lstrip("\n")

        if not dry_run:
            old_path = existing_index.get(source_slug)
            if old_path and old_path != dest_path and old_path.is_file():
                old_path.unlink()
            atomic_write_text(dest_path, final_md)

        published_notes.append(str(dest_path))
        copied_attachments.extend(str(a) for a in assets)

    return {
        "status": "ok",
        "source": str(src_dir),
        "type": folder_type,
        "notes": published_notes,
        "attachments": sorted(set(copied_attachments)),
        "dry_run": dry_run,
    }


def publish_all(
    summaries_root: Path,
    vault_dir: Path,
    *,
    link_style: str = "wikilink",
    dry_run: bool = False,
) -> dict:
    """Publish every valid summary directory under summaries_root into an Obsidian vault."""
    root = safe_path(summaries_root)
    require(root.is_dir(), f"Summaries root not found: {root}")
    vault = init_vault(vault_dir) if not dry_run else safe_path(vault_dir)
    existing_index = _index_existing_by_source_slug(vault) if vault.exists() else {}

    published: list[dict] = []
    skipped: list[dict] = []
    for entry in sorted(root.iterdir()):
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        res = publish_summary(
            entry,
            vault,
            link_style=link_style,
            dry_run=dry_run,
            existing_index=existing_index,
        )
        if res["status"] == "ok":
            published.append(res)
        else:
            skipped.append(res)

    return {
        "status": "ok",
        "vault": str(vault),
        "published_count": len(published),
        "skipped_count": len(skipped),
        "published": published,
        "skipped": skipped,
        "dry_run": dry_run,
    }
