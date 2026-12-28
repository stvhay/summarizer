"""Unified self-contained item model (`manifest.json`, stable lock, and disposable `.work/`)."""

from __future__ import annotations

from datetime import date as dt_date
import json
from pathlib import Path
import shutil

from .core import (
    FileLock,
    atomic_write_json,
    contained_path,
    require,
    safe_path,
    sha256_file,
    validate_slug,
)

MANIFEST_FILE = "manifest.json"
LOCK_FILE = ".summarizer.lock"
WORK_DIR = ".work"
SMALL_HASH_LIMIT = 16 * 1024 * 1024
ITEM_KINDS = ("video", "podcast", "conference", "dossier", "recipe", "textbook")
_EDITABLE_ROOT_NOTES = {"synthesis.md", "README.md", "recipe.draft.md", "chapter.draft.md"}


def _fingerprint(path: Path) -> dict[str, object]:
    st = path.stat()
    return {"sha256": sha256_file(path), "size": st.st_size, "mtime_ns": st.st_mtime_ns}


def _check_fingerprint(path: Path, expected: dict, *, verify_sha: bool = False) -> None:
    require(path.is_file(), f"Missing recorded artifact: {path}")
    st = path.stat()
    size_or_mtime_changed = st.st_size != expected.get("size") or st.st_mtime_ns != expected.get("mtime_ns")
    if size_or_mtime_changed or verify_sha or st.st_size <= SMALL_HASH_LIMIT:
        require(sha256_file(path) == expected.get("sha256"), f"Modified recorded artifact: {path}")


class Item:
    """Portable summary directory owned by one relative-path `manifest.json`."""

    def __init__(self, directory: Path, data: dict, *, readonly: bool = False):
        self.directory = safe_path(directory)
        self.manifest_path = self.directory / MANIFEST_FILE
        self.work_dir = self.directory / WORK_DIR
        self.lock_path = self.directory / LOCK_FILE
        self.readonly = readonly
        self.data = data
        # Lock lives OUTSIDE `.work/` so `clean --apply` holds an unbroken exclusive lock during rmtree.
        self._lock = FileLock(self.lock_path, readonly=readonly)
        try:
            if self.manifest_path.is_file():
                self.data = json.loads(self.manifest_path.read_text(encoding="utf-8"))
            self._migrate_legacy_editable_notes()
        except Exception:
            self._lock.close()
            raise

    def _migrate_legacy_editable_notes(self) -> None:
        files = self.data.get("files")
        if not isinstance(files, dict):
            return
        notes: list[str] = self.data.setdefault("notes", [])
        for key in list(files.keys()):
            if key in _EDITABLE_ROOT_NOTES:
                files.pop(key, None)
                if key not in notes:
                    notes.append(key)

    @property
    def log(self) -> Path | None:
        return None if self.readonly else (self.work_dir / "commands.log")

    @property
    def kind(self) -> str:
        return str(self.data.get("kind", "video"))

    @property
    def slug(self) -> str:
        return str(self.data.get("slug", self.directory.name))

    def ensure_work_dir(self) -> Path:
        """Create `.work/` lazily only when a writer needs scratch space."""
        require(not self.readonly, "Cannot create .work/ in read-only mode")
        self.work_dir.mkdir(parents=True, exist_ok=True)
        return self.work_dir

    @classmethod
    def create(
        cls,
        directory: Path,
        *,
        kind: str,
        slug: str,
        title: str | None = None,
        metadata: dict | None = None,
    ) -> Item:
        """Create a new item directory or reopen an existing matching item."""
        require(kind in ITEM_KINDS, f"Unsupported item kind: {kind}")
        validate_slug(slug)
        d = safe_path(directory)
        manifest_path = d / MANIFEST_FILE
        if d.exists():
            require(manifest_path.is_file(), f"Existing directory lacks {MANIFEST_FILE}: {d}")
            item = cls.open(d, readonly=False)
            require(item.kind == kind, f"Existing item kind '{item.kind}' differs from requested '{kind}'")
            return item
        d.mkdir(parents=True)
        data = {
            "version": 1,
            "kind": kind,
            "slug": slug,
            "title": title or slug.replace("-", " ").title(),
            "created": dt_date.today().isoformat(),
            "metadata": dict(metadata or {}),
            "sources": [],
            "talks": [],
            "notes": [],
            "files": {},
            "warnings": [],
            "ready": False,
        }
        atomic_write_json(manifest_path, data)
        return cls(d, data, readonly=False)

    @classmethod
    def open(cls, directory: Path, *, readonly: bool = False, verify_hashes: bool = False) -> Item:
        """Open an existing item. Read-only mode never creates `.work/` or lock files."""
        d = safe_path(directory)
        manifest_path = d / MANIFEST_FILE
        require(manifest_path.is_file(), f"Missing {MANIFEST_FILE} in {d}")
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        require(data.get("version") == 1, f"Unsupported manifest version in {manifest_path}")
        item = cls(d, data, readonly=readonly)
        if verify_hashes:
            try:
                item.verify_artifacts(deep_hash=True)
            except Exception:
                item.close()
                raise
        return item

    def close(self) -> None:
        self._lock.close()

    def __enter__(self) -> Item:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def rel(self, path: Path) -> str:
        """Convert an absolute path inside the item directory into a POSIX relative path."""
        resolved = safe_path(path)
        require(resolved.is_relative_to(self.directory), f"Artifact outside item directory: {resolved}")
        return resolved.relative_to(self.directory).as_posix()

    def resolve(self, relative: str | Path) -> Path:
        """Resolve a relative manifest path strictly inside the item directory."""
        return contained_path(self.directory, relative)

    def record(self, path: Path) -> str:
        """Record an immutable acquisition/derived artifact fingerprint by relative POSIX path."""
        rel_key = self.rel(path)
        self.data.setdefault("files", {})[rel_key] = _fingerprint(self.resolve(rel_key))
        return rel_key

    def register_note(self, path: Path) -> str:
        """Register an editable editorial note/scaffold without hashing it in `files`."""
        rel_key = self.rel(path)
        notes: list[str] = self.data.setdefault("notes", [])
        if rel_key not in notes:
            notes.append(rel_key)
        # Ensure legacy manifests that recorded this note stop enforcing an immutable hash.
        self.data.setdefault("files", {}).pop(rel_key, None)
        return rel_key

    def forget(self, relative: str) -> None:
        self.data.setdefault("files", {}).pop(relative, None)

    def verify_artifacts(self, *, deep_hash: bool = False) -> None:
        """Verify every recorded immutable file fingerprint."""
        for rel_key, expected in dict(self.data.get("files", {})).items():
            if not isinstance(expected, dict):
                continue
            _check_fingerprint(self.resolve(rel_key), expected, verify_sha=deep_hash)

    def find_source(self, source_id: str | None = None, *, url_or_path: str | None = None) -> dict | None:
        for src in self.data.get("sources", []):
            if source_id is not None and src.get("id") == source_id:
                return src
            if url_or_path is not None and src.get("source") == url_or_path:
                return src
        return None

    def upsert_source(self, entry: dict) -> dict:
        sources: list[dict] = self.data.setdefault("sources", [])
        for idx, existing in enumerate(sources):
            if existing.get("id") == entry.get("id"):
                sources[idx] = entry
                return entry
        sources.append(entry)
        return entry

    def primary_media_source(self) -> dict | None:
        for src in self.data.get("sources", []):
            if src.get("archive"):
                return src
        return None

    def add_warning(self, message: str) -> None:
        warnings: list[str] = self.data.setdefault("warnings", [])
        if message not in warnings:
            warnings.append(message)

    def save(self) -> None:
        require(not self.readonly, "Cannot save manifest in read-only mode")
        atomic_write_json(self.manifest_path, self.data)


def _dir_size(path: Path) -> int:
    if not path.exists():
        return 0
    if path.is_file():
        return path.stat().st_size
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


def clean_item(directory: Path, *, apply: bool = False, include_pages: bool = False) -> dict:
    """Dry-run or remove disposable `.work/` (and optionally `pages/`) under one unbroken lock."""
    d = safe_path(directory)
    require(d.is_dir(), f"Item directory not found: {d}")
    work_dir = d / WORK_DIR
    pages_dir = d / "pages"

    targets: list[Path] = []
    if work_dir.is_dir():
        targets.append(work_dir)
    if include_pages and pages_dir.is_dir():
        targets.append(pages_dir)

    with Item.open(d, readonly=not apply, verify_hashes=True) as item:
        reclaimed = sum(_dir_size(t) for t in targets)
        rel_targets = [t.relative_to(d).as_posix() for t in targets]
        if apply and targets:
            for target in targets:
                if target.exists():
                    shutil.rmtree(target)
            for rel_prefix in rel_targets:
                prefix = rel_prefix + "/"
                for key in [k for k in item.data.get("files", {}) if k == rel_prefix or k.startswith(prefix)]:
                    item.forget(key)
            if include_pages:
                item.data.setdefault("metadata", {}).pop("pages_rendered", None)
            item.save()

    return {
        "status": "ok",
        "applied": apply,
        "directory": str(d),
        "disposable": rel_targets,
        "reclaimed_bytes": reclaimed,
    }
