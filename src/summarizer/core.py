"""Layer 0 utilities: paths, validation, atomic I/O, safe HTTP, subprocesses, timestamps, and locks."""

from __future__ import annotations

import fcntl
import hashlib
import os
from pathlib import Path
import re
import subprocess
import tempfile
from urllib.parse import urlparse
import urllib.request

FFMPEG = ["ffmpeg", "-v", "error", "-nostdin", "-n"]
FFMPEG_FORCE = ["ffmpeg", "-v", "error", "-nostdin", "-y"]
USER_AGENT = "summarizer/1.0 (+https://github.com/stvhay/summarizer)"

VIDEO_DOMAINS = ("youtube.com", "youtu.be", "archive.org", "vimeo.com")
VIDEO_EXTS = {".mkv", ".mp4", ".mov", ".webm", ".avi", ".m4v"}
AUDIO_EXTS = {".mp3", ".m4a", ".aac", ".opus", ".ogg", ".oga", ".wav", ".flac", ".mka"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".tif", ".tiff"}
ASSET_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".svg", ".pdf", ".mp3", ".m4a", ".wav"}
TEXT_EXTS = {".md", ".markdown", ".txt", ".rst"}

_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")


class SummarizerError(ValueError):
    """Domain error surfaced cleanly as a blocked JSON response."""


def require(condition: object, message: str) -> None:
    """Raise SummarizerError when condition is falsy."""
    if not condition:
        raise SummarizerError(message)


def safe_path(path: str | Path) -> Path:
    """Normalize path without following symlinks and reject any symlink component."""
    resolved = Path(os.path.abspath(os.fspath(path)))
    require(not any(p.is_symlink() for p in (resolved, *resolved.parents)), f"Symlink path refused: {resolved}")
    return resolved


def contained_path(root: Path, relative: str | Path) -> Path:
    """Resolve a relative path strictly inside root, refusing traversal and symlinks."""
    rel = Path(relative)
    require(not rel.is_absolute() and ".." not in rel.parts, f"Path escapes item directory: {relative}")
    base = safe_path(root)
    candidate = safe_path(base / rel)
    require(candidate.is_relative_to(base), f"Path escapes item directory: {relative}")
    return candidate


def validate_slug(slug: str, max_len: int = 100) -> str:
    """Validate lowercase hyphenated slug."""
    require(
        isinstance(slug, str) and 1 <= len(slug) <= max_len and bool(_SLUG_RE.fullmatch(slug)),
        f"Invalid slug '{slug}'; expected lowercase letters, digits, and single hyphens",
    )
    return slug


def validate_id(ident: str, max_len: int = 128) -> str:
    """Validate safe ASCII identifier for source IDs and filenames."""
    require(
        isinstance(ident, str) and 1 <= len(ident) <= max_len and bool(_ID_RE.fullmatch(ident)),
        f"Unsafe source ID '{ident}'",
    )
    return ident


def slugify(text: str, max_words: int = 6) -> str:
    """Convert arbitrary text into a lowercase hyphenated slug."""
    words = re.findall(r"[a-z0-9]+", text.lower())
    return "-".join(words[:max_words]) if words else "untitled"


def safe_filename(title: str, max_len: int = 120) -> str:
    """Sanitize a title for cross-platform Obsidian Markdown filenames."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", title)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned:
        return "Untitled"
    return cleaned[:max_len].rstrip(" .") if len(cleaned) > max_len else cleaned


def sha256_file(path: Path) -> str:
    """Compute SHA-256 hex digest in O(1) memory."""
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def sha256_text(text: str, length: int = 16) -> str:
    """Compute short SHA-256 hex prefix of UTF-8 text."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:length]


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Atomically write bytes via sibling temp file, fsync, and os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="wb", dir=path.parent, prefix=".tmp-", delete=False) as stream:
        tmp_name = stream.name
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        except Exception:
            Path(tmp_name).unlink(missing_ok=True)
            raise
    os.replace(tmp_name, path)


def atomic_write_text(path: Path, text: str) -> None:
    """Atomically write UTF-8 text."""
    atomic_write_bytes(path, text.encode("utf-8"))


def atomic_write_json(path: Path, data: object) -> None:
    """Atomically write pretty-printed JSON."""
    import json

    atomic_write_text(path, json.dumps(data, indent=2) + "\n")


def run_cmd(
    args: list[object],
    log: Path | None = None,
    env: dict[str, str] | None = None,
    input_bytes: bytes | None = None,
) -> bytes:
    """Run a subprocess, optionally append output to log, and raise SummarizerError on failure."""
    str_args = [str(a) for a in args]
    result = subprocess.run(str_args, capture_output=True, env=env, input=input_bytes)
    if log is not None:
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("ab") as stream:
            stream.write(("\n$ " + repr(str_args) + "\n").encode("utf-8"))
            stream.write(result.stdout + result.stderr)
    require(
        result.returncode == 0,
        f"Command failed ({str_args[0]}); "
        + (f"see {log}" if log is not None else result.stderr.decode(errors="replace")[-2000:]),
    )
    return result.stdout


def is_http_url(raw: str) -> bool:
    """Return True if raw is an http or https URL with a hostname."""
    parsed = urlparse(raw.strip())
    return parsed.scheme.lower() in ("http", "https") and bool(parsed.hostname)


def host_matches(url: str, domains: tuple[str, ...] = VIDEO_DOMAINS) -> bool:
    """Return True if URL hostname equals or is a subdomain of any listed domain."""
    host = (urlparse(url).hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in domains)


def _require_http_url(url: str) -> str:
    cleaned = url.strip()
    require(is_http_url(cleaned), f"Only http/https URLs are permitted: {url}")
    return cleaned


class _HttpOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        _require_http_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open_http(url: str, *, timeout: int):
    target = _require_http_url(url)
    opener = urllib.request.build_opener(_HttpOnlyRedirectHandler())
    req = urllib.request.Request(target, headers={"User-Agent": USER_AGENT})
    return opener.open(req, timeout=timeout)


def _content_charset(content_type: str) -> str:
    m = re.search(r"charset=([A-Za-z0-9_.-]+)", content_type, flags=re.IGNORECASE)
    return m.group(1).strip() if m else "utf-8"


def fetch_url(url: str, *, timeout: int = 60, max_bytes: int = 50 * 1024 * 1024) -> tuple[bytes, str]:
    """Fetch an http/https URL into memory with strict scheme and size limits."""
    with _open_http(url, timeout=timeout) as resp:
        ctype = resp.headers.get("Content-Type", "")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            total += len(chunk)
            require(total <= max_bytes, f"Response exceeded {max_bytes} byte limit: {url}")
            chunks.append(chunk)
        return b"".join(chunks), ctype


def fetch_text(url: str, *, timeout: int = 60, max_bytes: int = 50 * 1024 * 1024) -> tuple[str, str]:
    """Fetch an http/https URL and decode text using Content-Type charset (default UTF-8)."""
    data, ctype = fetch_url(url, timeout=timeout, max_bytes=max_bytes)
    charset = _content_charset(ctype)
    try:
        text = data.decode(charset, errors="replace")
    except LookupError:
        text = data.decode("utf-8", errors="replace")
    return text, ctype


def sniff_url(url: str, *, timeout: int = 20, max_bytes: int = 8192) -> tuple[bytes, str]:
    """Read at most max_bytes from an http/https URL to detect feeds or content types safely."""
    with _open_http(url, timeout=timeout) as resp:
        ctype = resp.headers.get("Content-Type", "")
        head = resp.read(max_bytes)
        return head, ctype


def download_url(url: str, dest: Path, *, timeout: int = 120, max_bytes: int = 2 * 1024 * 1024 * 1024) -> Path:
    """Stream an http/https URL directly to dest via atomic temp file replacement."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="wb", dir=dest.parent, prefix=".tmp-dl-", delete=False) as stream:
        tmp_path = Path(stream.name)
        total = 0
        try:
            with _open_http(url, timeout=timeout) as resp:
                while True:
                    chunk = resp.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    require(total <= max_bytes, f"Download exceeded {max_bytes} byte limit: {url}")
                    stream.write(chunk)
            stream.flush()
            os.fsync(stream.fileno())
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
    os.replace(tmp_path, dest)
    return dest


def stamp_ms(ms: int, separator: str = ".") -> str:
    """Format milliseconds as HH:MM:SS.mmm or HH:MM:SS,mmm."""
    seconds, millis = divmod(max(0, int(ms)), 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02}{separator}{millis:03}"


def format_hms(seconds: float) -> str:
    """Format seconds as HH:MM:SS."""
    return stamp_ms(int(round(max(0.0, float(seconds)) * 1000)))[:8]


def format_duration(value: object) -> str | None:
    """Format numeric seconds as H:MM:SS or MM:SS, preserving existing strings."""
    if value is None:
        return None
    if isinstance(value, str):
        return value.strip() or None
    try:
        total = int(round(float(value)))
    except (TypeError, ValueError):
        return None
    hours, rem = divmod(max(0, total), 3600)
    mins, secs = divmod(rem, 60)
    return f"{hours}:{mins:02d}:{secs:02d}" if hours else f"{mins:02d}:{secs:02d}"


def format_date(value: object) -> str | None:
    """Normalize YYYYMMDD or ISO datetime strings to YYYY-MM-DD."""
    if not value:
        return None
    text = str(value).strip()
    if re.fullmatch(r"\d{8}", text):
        return f"{text[:4]}-{text[4:6]}-{text[6:8]}"
    if re.match(r"^\d{4}-\d{2}-\d{2}", text):
        return text[:10]
    return text or None


def parse_timestamp(raw: str) -> float:
    """Parse seconds, MM:SS(.ms), or HH:MM:SS(.ms) into float seconds."""
    text = raw.strip()
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        return float(text)
    parts = text.split(":")
    require(len(parts) in (2, 3), f"Invalid timestamp: {raw}")
    try:
        nums = [float(p) for p in parts]
    except ValueError as exc:
        raise SummarizerError(f"Invalid timestamp: {raw}") from exc
    if len(nums) == 2:
        require(0 <= nums[1] < 60, f"Invalid timestamp seconds: {raw}")
        return nums[0] * 60 + nums[1]
    require(0 <= nums[1] < 60 and 0 <= nums[2] < 60, f"Invalid timestamp components: {raw}")
    return nums[0] * 3600 + nums[1] * 60 + nums[2]


class FileLock:
    """Non-blocking flock guard; read-only mode never creates missing lock files."""

    def __init__(self, lock_path: Path, *, readonly: bool = False):
        self.lock_path = safe_path(lock_path)
        self._stream = None
        if readonly and not self.lock_path.is_file():
            return
        if not readonly:
            self.lock_path.parent.mkdir(parents=True, exist_ok=True)
            self._stream = self.lock_path.open("a+b")
        else:
            self._stream = self.lock_path.open("rb")
        mode = (fcntl.LOCK_SH if readonly else fcntl.LOCK_EX) | fcntl.LOCK_NB
        try:
            fcntl.flock(self._stream, mode)
        except OSError:
            self._stream.close()
            self._stream = None
            raise

    def close(self) -> None:
        if self._stream is not None and not self._stream.closed:
            try:
                fcntl.flock(self._stream, fcntl.LOCK_UN)
            finally:
                self._stream.close()
                self._stream = None

    def __enter__(self) -> FileLock:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()
