"""Layer 0 utilities: paths, validation, atomic I/O, safe HTTP, subprocesses, timestamps, and locks."""

from __future__ import annotations

import fcntl
import hashlib
import html as html_lib
import http.client
import ipaddress
import os
from pathlib import Path
import re
import socket
import ssl
import subprocess
import tempfile
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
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
_SECRET_QUERY_KEYS = {
    "auth", "authkey", "token", "access_token", "id_token", "refresh_token",
    "key", "apikey", "api_key", "secret", "sig", "signature", "hmac",
    "hdnea", "hdnts", "sid", "pass",
    "x-amz-signature", "x-amz-credential", "x-amz-security-token",
    "expires", "policy", "key-pair-id", "password", "passwd", "session", "jwt",
}
_URL_SCAN_RE = re.compile(r"https?://[^\s<>\"'`]+", re.IGNORECASE)


def _is_secret_query_key(key: str) -> bool:
    low = key.lower()
    return low in _SECRET_QUERY_KEYS or any(
        frag in low for frag in ("signature", "token", "secret", "apikey", "api_key", "passwd", "password", "credential", "amz-", "authkey", "goog-", "hdnea", "hdnts", "hmac")
    )


def _split_kv_pairs(raw: str) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for part in re.split(r"[&;]", raw):
        if not part:
            continue
        k, sep, v = part.partition("=")
        pairs.append((k, v if sep else ""))
    return pairs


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
    """Execute a subprocess, optionally append output to a private (0600) log, and raise on failure."""
    str_args = [str(a) for a in args]
    result = subprocess.run(str_args, capture_output=True, env=env, input=input_bytes)
    if log is not None:
        log.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
            with os.fdopen(fd, "ab", closefd=False) as stream:
                stream.write(("\n$ " + repr(str_args) + "\n").encode("utf-8"))
                stream.write(result.stdout + result.stderr)
        finally:
            os.close(fd)
    require(
        result.returncode == 0,
        f"Command failed ({str_args[0]}); "
        + (f"see {log}" if log is not None else result.stderr.decode(errors="replace")[-2000:]),
    )
    return result.stdout


def allow_private_net() -> bool:
    """Return True only when private/loopback HTTP access is explicitly opted in."""
    return os.environ.get("SUMMARIZER_ALLOW_PRIVATE_NET") == "1"


def is_secret_url(url: str) -> bool:
    """Return True if URL carries userinfo credentials or secret query/path/fragment parameters."""
    unescaped = html_lib.unescape(url.strip())
    parsed = urlparse(unescaped)
    if parsed.username or parsed.password:
        return True
    for blob in (parsed.query, parsed.params, parsed.fragment):
        if blob and any(_is_secret_query_key(k) for k, _ in _split_kv_pairs(blob)):
            return True
    return False


def find_secret_urls(text: str) -> list[str]:
    """Scan full text (including bare URLs, HTML attrs, autolinks, and code spans) for secret URLs."""
    unescaped = html_lib.unescape(text)
    found: list[str] = []
    for raw_match in _URL_SCAN_RE.findall(unescaped):
        candidate = raw_match.rstrip(").,;]")
        if is_secret_url(candidate):
            found.append(candidate)
    return found


def sanitize_public_url(url: str | None) -> str | None:
    """Strip credentials, secret query/path params, and secret fragments; return None for non-HTTP(S)."""
    if not url or not isinstance(url, str):
        return None
    cleaned = html_lib.unescape(url.strip())
    if not is_http_url(cleaned):
        return None
    parsed = urlparse(cleaned)
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{parsed.port}" if parsed.port else host
    filtered_q = [(k, v) for k, v in _split_kv_pairs(parsed.query) if not _is_secret_query_key(k)]
    filtered_p = ";".join(f"{k}={v}" if v else k for k, v in _split_kv_pairs(parsed.params) if not _is_secret_query_key(k))
    frag = "" if (parsed.fragment and any(_is_secret_query_key(k) for k, _ in _split_kv_pairs(parsed.fragment))) else parsed.fragment
    return urlunparse((parsed.scheme, netloc, parsed.path, filtered_p, urlencode(filtered_q), frag))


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


def _is_public_ip(ip_str: str) -> bool:
    clean = ip_str.split("%", 1)[0]
    addr = ipaddress.ip_address(clean)
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return addr.is_global and not addr.is_multicast and not addr.is_reserved and not addr.is_site_local


def _resolve_and_check_host(hostname: str, port: int) -> str:
    """Resolve hostname and require all addresses to be public unless opted in; return pinned IP."""
    try:
        infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise SummarizerError(f"Failed resolving host '{hostname}': {exc}") from exc
    require(infos, f"No addresses resolved for host '{hostname}'")
    ips = [info[4][0] for info in infos]
    if not allow_private_net():
        for ip_str in ips:
            require(
                _is_public_ip(ip_str),
                f"Refused non-public address {ip_str} for host '{hostname}' (set SUMMARIZER_ALLOW_PRIVATE_NET=1 to allow local networks)",
            )
    return ips[0]


def _check_and_pin_url(url: str, ip_map: dict[tuple[str, int], str]) -> str:
    target = _require_http_url(url)
    parsed = urlparse(target)
    host = parsed.hostname or ""
    require(host, f"Missing hostname in URL: {url}")
    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    pinned = _resolve_and_check_host(host, port)
    ip_map[(host.lower(), port)] = pinned
    return target


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host: str, port: int | None = None, *, ip_map: dict[tuple[str, int], str], **kwargs):
        super().__init__(host, port, **kwargs)
        self._ip_map = ip_map

    def connect(self) -> None:
        port = self.port or 80
        pinned = self._ip_map.get((self.host.lower(), port)) or _resolve_and_check_host(self.host, port)
        self.sock = socket.create_connection((pinned, port), self.timeout, self.source_address)
        if self._tunnel_host:
            self._tunnel()


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, port: int | None = None, *, ip_map: dict[tuple[str, int], str], context: ssl.SSLContext | None = None, **kwargs):
        super().__init__(host, port, context=context, **kwargs)
        self._ip_map = ip_map

    def connect(self) -> None:
        port = self.port or 443
        pinned = self._ip_map.get((self.host.lower(), port)) or _resolve_and_check_host(self.host, port)
        raw_sock = socket.create_connection((pinned, port), self.timeout, self.source_address)
        server_hostname = self._tunnel_host if self._tunnel_host else self.host
        if self._tunnel_host:
            self.sock = raw_sock
            self._tunnel()
        self.sock = self._context.wrap_socket(raw_sock, server_hostname=server_hostname)


class _PinnedHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, ip_map: dict[tuple[str, int], str]):
        super().__init__()
        self._ip_map = ip_map

    def http_open(self, req):  # type: ignore[override]
        return self.do_open(lambda host, **kw: _PinnedHTTPConnection(host, ip_map=self._ip_map, **kw), req)


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, ip_map: dict[tuple[str, int], str]):
        super().__init__()
        self._ip_map = ip_map

    def https_open(self, req):  # type: ignore[override]
        return self.do_open(
            lambda host, **kw: _PinnedHTTPSConnection(host, ip_map=self._ip_map, context=self._context, **kw),
            req,
        )


class _HttpOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, ip_map: dict[tuple[str, int], str]):
        super().__init__()
        self._ip_map = ip_map

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        _check_and_pin_url(newurl, self._ip_map)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open_http(url: str, *, timeout: int):
    ip_map: dict[tuple[str, int], str] = {}
    target = _check_and_pin_url(url, ip_map)
    opener = urllib.request.build_opener(
        _PinnedHTTPHandler(ip_map),
        _PinnedHTTPSHandler(ip_map),
        _HttpOnlyRedirectHandler(ip_map),
    )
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
