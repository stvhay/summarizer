"""Layer 0 utilities: paths, validation, atomic I/O, safe HTTP, subprocesses, timestamps, and locks."""

from __future__ import annotations

import fcntl
import hashlib
import html as html_lib
from html.parser import HTMLParser
import http.client
import ipaddress
import os
from pathlib import Path
import re
import socket
import ssl
import subprocess
import tempfile
from urllib.parse import parse_qsl, unquote, unquote_plus, urlencode, urlparse, urlunparse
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
    "auth", "xauth", "authkey", "authcode", "token", "accesstoken", "idtoken", "refreshtoken",
    "key", "apikey", "accesskey", "privatekey", "subscriptionkey",
    "consumerkey", "accountkey", "licensekey", "sessionkey",
    "secret", "sig", "signature", "hmac",
    "hdnea", "hdnts", "hdntl", "sid", "sessid", "session", "sessionid", "jsessionid", "phpsessid",
    "pass", "passwd", "password", "passphrase", "passcode", "pwd", "pw",
    "authorization", "bearer", "otp", "oauth", "ticket", "ticketid",
    "casticket", "serviceticket", "authticket", "samlresponse",
    "expires", "policy", "keypairid", "jwt", "credential", "credentials",
    "xamzsignature", "xamzcredential", "xamzsecuritytoken",
}
_SECRET_KEY_SUBSTRINGS = (
    "signature", "token", "secret", "apikey", "accesskey", "privatekey",
    "authkey", "authcode", "subscriptionkey", "consumerkey", "accountkey", "licensekey",
    "sessionkey", "passwd", "password", "passphrase", "passcode", "credential",
    "amz", "goog", "hdnea", "hdnts", "hdntl", "hmac", "sessid", "sessionid", "jsessionid",
    "authorization", "bearer", "oauth", "casticket", "serviceticket", "authticket",
    "ticketid", "samlresponse",
)
_SECRET_WORD_TOKENS = {
    "auth", "token", "secret", "sig", "signature", "hmac", "pass", "passwd",
    "password", "passphrase", "passcode", "pwd", "pw", "oauth", "ticket",
    "samlresponse", "jwt", "otp", "bearer", "apikey", "sessid", "session",
    "sessionid", "sid", "jsessionid", "hdnea", "hdnts", "hdntl", "credential",
    "credentials", "authorization",
}
_ALLOWED_KEY_NAMES = {
    "sortkey", "groupkey", "hotkey", "primarykey", "foreignkey", "cachekey",
    "lookupkey", "searchkey", "partitionkey", "shardingkey", "monkey", "turkey",
    "donkey", "jockey", "hockey", "whiskey", "turnkey", "keyboard", "keyframe",
    "keyword", "primarykeys", "foreignkeys", "boardingpass",
    "sessiontype", "sessionname", "sessiontitle", "sessiondate",
    "sessiontrack", "sessionroom", "sessioncount", "sessionnumber",
    "supportticket", "jiraticket", "bugticket", "issueticket", "helpticket",
    "movieticket", "flightticket", "trainticket", "concertticket",
}
_PUBLIC_USER_SCHEMES = {"ssh", "git+ssh", "ssh+git", "svn+ssh", "sftp", "scp", "rsync", "ftp", "git"}
_PUBLIC_USERNAMES = {"git", "anonymous", "anon", "guest", "hg", "svn", "readonly", "public"}
_UNAMBIGUOUS_SEMI_KEYS = {
    "jsessionid", "phpsessid", "sessionid", "sessid",
    "accesstoken", "idtoken", "refreshtoken", "authtoken", "bearertoken",
    "apikey", "accesskey", "privatekey", "subscriptionkey", "authkey",
    "consumerkey", "accountkey", "licensekey", "sessionkey",
    "hdnea", "hdnts", "hdntl", "hmac", "signature",
    "xamzsignature", "xamzcredential", "xamzsecuritytoken",
    "authorization", "bearer", "passwd", "password", "passphrase", "passcode",
    "credential", "credentials", "casticket", "serviceticket", "authticket",
    "proxyticket", "loginticket", "ticketid", "samlresponse",
}
_UNAMBIGUOUS_SEMI_SUBSTRINGS = (
    "jsessionid", "phpsessid", "sessionid", "sessid",
    "accesstoken", "idtoken", "refreshtoken", "authtoken", "bearertoken",
    "apikey", "accesskey", "privatekey", "subscriptionkey", "authkey",
    "consumerkey", "accountkey", "licensekey", "sessionkey",
    "hdnea", "hdnts", "hdntl", "hmac", "signature",
    "xamzsignature", "xamzcredential", "xamzsecuritytoken",
    "authorization", "password", "passwd", "passphrase", "passcode",
    "credential", "casticket", "serviceticket", "authticket",
    "proxyticket", "loginticket", "ticketid", "samlresponse",
)
_HOST_PORT_RE = re.compile(
    r"^(?:[a-z0-9_-]{0,62}[a-z][a-z0-9_-]{0,62}|[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+|\[[0-9a-f:]+\]):\d{1,5}$",
    re.IGNORECASE,
)
_BOOL_FLAG_VALUES = {"", "0", "1", "true", "false", "on", "off", "yes", "no"}
_URL_START_RE = r"(?:[a-z][a-z0-9+.-]{0,31}://(?=[^\s<>\"`])|https?:[\\/]*+(?=[^\s<>\"`])|(?:(?://|\\\\|/\\|\\\/)(?=[^\s<>\"`])))"
_ANGLE_URL_RE = re.compile(rf"<({_URL_START_RE}[^<>\r\n]++)>", re.IGNORECASE)
_URL_SCAN_RE = re.compile(
    r"(?:[a-z][a-z0-9+.-]{0,31}://(?=[^\s<>\"`])|https?:[\\/]*+(?=[^\s<>\"`])|(?<=[\(\[\s\"'=`,/])(?://|\\\\|/\\|\\\/)(?=[^\s<>\"`]))[^\s<>\"`]++",
    re.IGNORECASE,
)
_EMBEDDED_URL_RE = re.compile(
    r"(?:[a-z][a-z0-9+.-]{0,31}://(?=[^\s<>\"`])|https?:[\\/]*+(?=[^\s<>\"`])|(?<=[\s=\"'/(,:])(?://|\\\\|/\\|\\\/)(?=[^\s<>\"`]))[^\s<>\"`]++",
    re.IGNORECASE,
)
_URL_LINE_CHECK_RE = re.compile(r"(?:[a-z][a-z0-9+.-]{0,31}://|https?:|//|\]\()", re.IGNORECASE)
_URL_LINE_QA_RE = re.compile(r"[?&][ \t]*([A-Za-z0-9_.%\\\[\]-]{1,64})=([^\s<>\"'`&;#]*+)")
_MD_REFDEF_RE = re.compile(
    r"^[ \t>]{0,16}(?:(?:[-*+]|\d{1,6}[.)])[ \t>]{1,4}){0,4}\[[^\]\r\n]{1,200}\]:[ \t]*(?:\r?\n[ \t>]{0,16})?(?:<([^<>\r\n]++)>|(\S++))",
    re.MULTILINE,
)
_HTML_ATTR_URL_RE = re.compile(r"""\b(?:href|src|cite|srcset|poster|action|formaction|data)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'<>`]+))""", re.IGNORECASE)
_HTML_SEMICOLON_ENTITY_RE = re.compile(r"&(?:[A-Za-z][A-Za-z0-9]{1,31}|#\d{1,7}|#x[0-9a-fA-F]{1,6});")
_MD_ESC_RE = re.compile(r"\\([!\"#$%&'()*+,\-./:;<=>?@\[\\\]^_`{|}~])")


def _find_md_dest_spans(text: str) -> tuple[list[tuple[int, int]], list[tuple[int, int]]]:
    leaf_spans: list[tuple[int, int]] = []
    outer_spans: list[tuple[int, int]] = []
    stack: list[list] = []
    md_stack: list[list] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "]" and i + 1 < n and text[i + 1] == "(":
            if md_stack:
                md_stack[-1][2] = True
            frame = ["md", i + 2, False]
            stack.append(frame)
            md_stack.append(frame)
            i += 2
        elif ch == "(":
            stack.append(["p", i, False])
            i += 1
        elif ch == ")":
            if stack:
                kind, start, has_child = stack.pop()
                if kind == "md":
                    md_stack.pop()
                    if not md_stack:
                        outer_spans.append((start, i))
                    if not has_child:
                        leaf_spans.append((start, i))
            i += 1
        else:
            i += 1
    leaf_spans.sort()
    outer_spans.sort()
    return leaf_spans, outer_spans


def _iter_md_targets(text: str):
    leaf_spans, outer_spans = _find_md_dest_spans(text)
    seen: set[tuple[int, int]] = set()
    for span in sorted((*leaf_spans, *outer_spans)):
        if span not in seen:
            seen.add(span)
            yield text[span[0] : span[1]]


def _unescape_md(raw: str) -> str:
    return _MD_ESC_RE.sub(r"\1", raw)


def _unescape_html_entities(text: str) -> str:
    return _HTML_SEMICOLON_ENTITY_RE.sub(lambda m: html_lib.unescape(m.group(0)), text)


def _normalize_url_scheme(raw: str, *, keep_scheme: bool = False) -> str:
    text = raw.strip()
    m = re.match(r"^(https?):[\\/]*", text, re.IGNORECASE)
    if m:
        return f"{m.group(1).lower()}://{text[m.end():]}"
    if text.startswith(("\\\\", "/\\", "\\/")):
        return f"https://{text[2:]}"
    if text.startswith("//"):
        return f"https:{text}"
    m2 = re.match(r"^([a-z][a-z0-9+.-]{0,31})://", text, re.IGNORECASE)
    if m2:
        scheme = m2.group(1).lower() if keep_scheme else "https"
        return f"{scheme}://{text[m2.end():]}"
    return text


def _is_secret_query_key(key: str) -> bool:
    raw_decoded = unquote_plus(_unescape_md(_unescape_html_entities(key))).strip()
    if "%" in raw_decoded:
        raw_decoded = unquote_plus(raw_decoded).strip()
    norm = raw_decoded.lower()
    compact_full = re.sub(r"[^a-z0-9]+", "", norm)
    if compact_full in _ALLOWED_KEY_NAMES:
        return False
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", raw_decoded).lower()
    for word in re.findall(r"[a-z0-9]+", spaced):
        base_word = word.rstrip("0123456789")
        if word in _SECRET_WORD_TOKENS or base_word in _SECRET_WORD_TOKENS:
            return True
    tokens: set[str] = {compact_full} if compact_full else set()
    for part in re.findall(r"[a-z0-9_-]+", norm):
        cp = re.sub(r"[^a-z0-9]+", "", part)
        if cp:
            tokens.add(cp)
    for tok in tokens:
        if tok in _SECRET_QUERY_KEYS or any(frag in tok for frag in _SECRET_KEY_SUBSTRINGS):
            return True
        if (tok.endswith("key") or tok.endswith("ticket")) and tok not in _ALLOWED_KEY_NAMES:
            return True
    return False


def _is_secret_kv(key: str, val: str = "", *, allow_bare_key: bool = False) -> bool:
    raw_k = unquote_plus(_unescape_md(_unescape_html_entities(key))).strip().lower()
    if "%" in raw_k:
        raw_k = unquote_plus(raw_k).strip().lower()
    compact_k = re.sub(r"[^a-z0-9]+", "", raw_k)
    if allow_bare_key and compact_k == "key":
        cleaned_v = re.sub(r"</[a-z][a-z0-9]{0,15}>?$", "", unquote_plus(val).strip().lower()).rstrip("*_~$.,;:!?'\")`]>")
        if cleaned_v in _BOOL_FLAG_VALUES or cleaned_v.isdigit():
            return False
    if compact_k == "basicauth":
        return unquote_plus(val).strip().lower() not in _BOOL_FLAG_VALUES
    return _is_secret_query_key(key)


def _is_unambiguous_semi_secret(raw: str) -> bool:
    if not raw:
        return False
    cur = _unescape_html_entities(raw)
    seen: set[str] = set()
    for _ in range(3):
        if cur in seen:
            break
        seen.add(cur)
        for chunk in re.split(r"[&;~]", cur):
            if "=" not in chunk:
                continue
            k, _, _v = chunk.partition("=")
            raw_k = unquote_plus(_unescape_md(_unescape_html_entities(k))).strip()
            if "%" in raw_k:
                raw_k = unquote_plus(raw_k).strip()
            compact_k = re.sub(r"[^a-z0-9]+", "", raw_k.lower())
            if compact_k in _ALLOWED_KEY_NAMES:
                continue
            if compact_k in _UNAMBIGUOUS_SEMI_KEYS or any(sub in compact_k for sub in _UNAMBIGUOUS_SEMI_SUBSTRINGS):
                return True
            if compact_k.endswith("ticket"):
                return True
        if "%" not in cur:
            break
        cur = unquote_plus(cur)
    return False


def _split_kv_pairs(raw: str) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for part in re.split(r"[&;~]", raw):
        if not part:
            continue
        k, sep, v = part.partition("=")
        pairs.append((k, v if sep else ""))
    return pairs


def _blob_has_secret(raw: str, _depth: int = 0, *, allow_bare_key: bool = False) -> bool:
    if not raw or _depth >= 3:
        return False
    cur = _unescape_html_entities(raw)
    seen: set[str] = set()
    checked_emb: set[str] = set()
    for _ in range(3):
        if cur in seen:
            break
        seen.add(cur)
        stripped_cur = cur.strip()
        if _depth < 2 and stripped_cur not in checked_emb and (
            stripped_cur.startswith(("//", "\\\\", "/\\", "\\/"))
            or re.match(r"^(?:[a-z][a-z0-9+.-]{0,31}://|https?:[\\/]*+[^\s<>\"`])", stripped_cur, re.IGNORECASE)
        ):
            checked_emb.add(stripped_cur)
            if is_secret_url(stripped_cur, _depth=_depth + 1):
                return True
        if _depth < 2:
            for emb in _EMBEDDED_URL_RE.findall(cur):
                if emb not in checked_emb:
                    checked_emb.add(emb)
                    if is_secret_url(emb, _depth=_depth + 1):
                        return True
        for seg in re.split(r"[&;#~]", cur):
            eq_idx = seg.find("=")
            if eq_idx == -1:
                continue
            q_before = seg.rfind("?", 0, eq_idx)
            first_seg = seg[q_before + 1 :] if q_before != -1 else seg
            fk, _, fv = first_seg.partition("=")
            if _is_secret_kv(fk, fv, allow_bare_key=allow_bare_key):
                return True
            for sub in seg.split("?"):
                if "=" not in sub:
                    continue
                k, _, v = sub.partition("=")
                if _is_secret_kv(k, v, allow_bare_key=allow_bare_key):
                    return True
                if _depth < 2 and v and _blob_has_secret(v, _depth + 1):
                    return True
        if "%" not in cur:
            break
        cur = unquote_plus(cur)
    return False


def _filter_raw_kv(raw: str, sep: str, *, split_pattern: str = r"[&;]") -> str:
    kept: list[str] = []
    for part in re.split(split_pattern, raw):
        if not part:
            continue
        if "=" not in part:
            if not _blob_has_secret(part):
                kept.append(part)
            continue
        k, _, v = part.partition("=")
        if not _is_secret_kv(k, v) and not _blob_has_secret(v):
            kept.append(part)
    return sep.join(kept)


def _trim_url_candidate(raw: str) -> str:
    open_p = raw.count("(")
    close_p = raw.count(")")
    open_b = raw.count("[")
    close_b = raw.count("]")
    open_a = raw.count("<")
    close_a = raw.count(">")
    end = len(raw)
    while end > 0:
        ch = raw[end - 1]
        if ch in ".,;'\"`!":
            end -= 1
        elif ch == ")" and close_p > open_p:
            close_p -= 1
            end -= 1
        elif ch == "]" and close_b > open_b:
            close_b -= 1
            end -= 1
        elif ch == ">" and close_a > open_a:
            close_a -= 1
            end -= 1
        else:
            break
    return raw[:end]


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


def redact_url(url: str) -> str:
    """Return only scheme://host (never userinfo, path, params, query, fragment, or invalid ports)."""
    cleaned = _normalize_url_scheme(_unescape_md(_unescape_html_entities(url.strip())), keep_scheme=True)
    try:
        parsed = urlparse(cleaned)
        host = parsed.hostname or ""
        _ = parsed.port
    except ValueError:
        return "<redacted-url>"
    if not parsed.scheme or not host:
        return "<redacted-url>"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"{parsed.scheme}://{host}"


def _is_host_port_prefix(prefix: str) -> str:
    if ":" not in prefix:
        return ""
    head = prefix.split("/", 1)[0]
    tail = re.split(r"[\(\"'`<>|={@*~]", head)[-1]
    if tail.startswith("[") and "]:" not in tail:
        tail = tail[1:]
    if not _HOST_PORT_RE.fullmatch(tail):
        return ""
    host = tail.rsplit(":", 1)[0]
    return "dotted" if ("." in host or host.startswith("[")) else "single"


def _classify_ref_prefix(prefix: str, sep_kind: str) -> str:
    if not prefix:
        return ""
    if prefix.startswith(("/", "./", "../")):
        return "strong"
    hp = _is_host_port_prefix(prefix)
    if hp == "dotted" or (hp == "single" and ("/" in prefix or sep_kind != ";")):
        return "strong"
    if hp == "single" and sep_kind == ";":
        return "dotted_semi"
    first_seg = prefix.split("/", 1)[0]
    has_dotted_head = "." in first_seg and not first_seg.startswith(".") and not first_seg.endswith(".")
    if "/" in prefix:
        if has_dotted_head or prefix.count("/") >= 2:
            return "strong"
        if sep_kind in ("?", "#", "%3f"):
            return "weak_slash"
        return "slash_semi" if sep_kind == ";" else ""
    if has_dotted_head:
        if sep_kind in ("?", "#", "%3f"):
            return "strong"
        return "dotted_semi" if sep_kind == ";" else ""
    return ""


def _find_next_sep(low: str, start: int) -> tuple[int, int, str] | None:
    earliest: tuple[int, int, str] | None = None
    for sep, kind in (("?", "?"), ("#", "#"), (";", ";"), ("%3f", "%3f"), ("%3b", ";")):
        idx = low.find(sep, start)
        if idx != -1 and (earliest is None or idx < earliest[0]):
            earliest = (idx, len(sep), kind)
    return earliest


def _check_single_token_ref(raw_tok: str) -> bool:
    left = 0
    while left < len(raw_tok) and raw_tok[left] in "'\"`<>([":
        left += 1
    tok = _trim_url_candidate(raw_tok[left:])
    if not tok:
        return False
    low = tok.lower()
    if re.match(rf"^{_URL_START_RE}", tok, re.IGNORECASE):
        if is_secret_url(tok):
            return True
        return any(sep in low for sep in ("?", "#", ";", "%3f", "%3b")) and _blob_has_secret(tok)
    seg_start = 0
    search_pos = 0
    semi_kind = ""
    for _ in range(16):
        found = _find_next_sep(low, search_pos)
        if found is None:
            return False
        sep_idx, sep_len, sep_kind = found
        seg_prefix = tok[seg_start:sep_idx]
        tail = tok[sep_idx + sep_len :]
        if not tail or ("=" not in tail and "%" not in tail):
            return False
        if seg_start > 0:
            p_left = 0
            while p_left < len(seg_prefix) and seg_prefix[p_left] in "'\"`<>([":
                p_left += 1
            seg_prefix_clean = seg_prefix[p_left:]
            if re.match(rf"^{_URL_START_RE}", seg_prefix_clean, re.IGNORECASE) and is_secret_url(tok[seg_start + p_left :]):
                return True
            cls = _classify_ref_prefix(seg_prefix_clean, sep_kind)
        else:
            cls = _classify_ref_prefix(seg_prefix, sep_kind)
        if semi_kind == "dotted" and sep_kind in ("?", "#", "%3f"):
            cls = "strong"
        elif semi_kind == "slash" and sep_kind in ("?", "#", "%3f"):
            cls = "weak_slash"
        if cls == "strong":
            return _blob_has_secret(tail)
        if cls == "weak_slash":
            if _blob_has_secret(tail, allow_bare_key=True):
                return True
        elif cls in ("dotted_semi", "slash_semi") or (semi_kind and sep_kind == ";"):
            semi_kind = "dotted" if (cls == "dotted_semi" or semi_kind == "dotted") else "slash"
            next_qf: int | None = None
            tail_low = low[sep_idx + sep_len :]
            for qsep in ("?", "#", "%3f"):
                qidx = tail_low.find(qsep)
                if qidx != -1 and (next_qf is None or qidx < next_qf):
                    next_qf = qidx
            semi_slice = tail[:next_qf] if next_qf is not None else tail
            if _is_unambiguous_semi_secret(semi_slice):
                return True
        else:
            semi_kind = ""
        seg_start = sep_idx + sep_len
        search_pos = seg_start
    if _find_next_sep(low, search_pos) is not None:
        rem = tok[search_pos:]
        if ("=" in rem or "%" in rem) and _blob_has_secret(rem, allow_bare_key=True):
            return True
    return False


def _token_is_secret_ref(raw_tok: str) -> bool:
    remaining = raw_tok
    for _ in range(16):
        md_idx = remaining.find("](")
        ang_idx = remaining.find("<")
        if ang_idx != -1 and (md_idx == -1 or ang_idx < md_idx) and not remaining[:ang_idx].strip("*_~'\"`(["):
            ang_end = remaining.find(">", ang_idx + 1)
            if ang_end != -1:
                inner_ang = remaining[ang_idx + 1 : ang_end]
                if re.match(rf"^{_URL_START_RE}", inner_ang, re.IGNORECASE):
                    before_ang = remaining[:ang_idx]
                    if before_ang and _check_single_token_ref(before_ang):
                        return True
                    if _check_single_token_ref(inner_ang):
                        return True
                    remaining = remaining[ang_end + 1 :]
                    if not remaining:
                        return False
                    continue
        if md_idx == -1:
            return _check_single_token_ref(remaining)
        before = remaining[:md_idx]
        if before and _check_single_token_ref(before):
            return True
        after = remaining[md_idx + 2 :]
        depth = 1
        end = -1
        for pos, ch in enumerate(after):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    end = pos
                    break
        if end == -1:
            return _check_single_token_ref(after)
        md_target = after[:end].strip()
        if md_target.startswith("<") and md_target.endswith(">"):
            md_target = md_target[1:-1].strip()
        if md_target and _check_single_token_ref(md_target):
            return True
        remaining = after[end + 1 :]
        if not remaining:
            return False
    return _check_single_token_ref(remaining)


def _is_secret_url_once(url: str, _depth: int = 0) -> bool:
    cleaned = _normalize_url_scheme(_unescape_html_entities(url.strip()), keep_scheme=True)
    try:
        parsed = urlparse(cleaned)
        _ = parsed.port
    except ValueError:
        scheme_raw, sep, rest = cleaned.partition("://")
        if not sep:
            return False
        scheme = scheme_raw.lower()
        before_qf = re.split(r"[?#]", rest, maxsplit=1)[0]
        authority = before_qf.split("/", 1)[0]
        if "@" in authority:
            userinfo = authority.rpartition("@")[0]
            if ":" in userinfo:
                return True
            if userinfo and not (scheme in _PUBLIC_USER_SCHEMES and userinfo.lower() in _PUBLIC_USERNAMES):
                return True
        elif scheme in ("http", "https") and ":" in authority and "@" in before_qf:
            return True
        return _blob_has_secret(rest, _depth)
    scheme = (parsed.scheme or "").lower()
    if parsed.password is not None:
        return True
    if parsed.username:
        if not (scheme in _PUBLIC_USER_SCHEMES and parsed.username.lower() in _PUBLIC_USERNAMES):
            return True
    if _blob_has_secret(parsed.path, _depth):
        return True
    for seg in parsed.path.split("/"):
        if seg and _blob_has_secret(seg, _depth):
            return True
    for blob in (parsed.params, parsed.query, parsed.fragment):
        if blob and _blob_has_secret(blob, _depth):
            return True
    return False


def is_secret_url(url: str, _depth: int = 0) -> bool:
    """Return True if URL carries credentials, secret query/path/fragment params, or nested secret URLs."""
    if _is_secret_url_once(url, _depth):
        return True
    unesc = _unescape_md(url)
    return unesc != url and _is_secret_url_once(unesc, _depth)


def _check_url_piece(raw: str, found: list[str]) -> None:
    candidate = _trim_url_candidate(raw)
    if not candidate:
        return
    if re.match(rf"^{_URL_START_RE}", candidate, re.IGNORECASE):
        if is_secret_url(candidate) and candidate not in found:
            found.append(candidate)
    elif "=" in candidate and _blob_has_secret(candidate):
        if "<secret-parameter>" not in found:
            found.append("<secret-parameter>")


def _continues_unclamped_url(after: str) -> bool:
    return bool(after) and (after[0] not in "[<*_~.,;:!?'\"`)]" or "@" in after.partition("](")[0])


def find_secret_urls(text: str) -> list[str]:
    """Statelessly scan raw, Markdown-unescaped, and entity-decoded text for secret URLs."""
    md_text = _unescape_md(text)
    ent_text = _unescape_html_entities(text)
    views: list[str] = []
    for candidate_view in (text, md_text, ent_text, _unescape_md(ent_text), _unescape_html_entities(md_text)):
        if candidate_view not in views:
            views.append(candidate_view)
    found: list[str] = []
    for view in views:
        leaf_spans, outer_spans = _find_md_dest_spans(view)
        for angle_match in _ANGLE_URL_RE.findall(view):
            candidate = re.sub(r"[\r\n\t]+", "", angle_match).strip()
            if is_secret_url(candidate) and candidate not in found:
                found.append(candidate)
        seen_spans: set[tuple[int, int]] = set()
        for s, e in sorted((*leaf_spans, *outer_spans)):
            if (s, e) in seen_spans:
                continue
            seen_spans.add((s, e))
            stripped = re.sub(r"[\r\n\t]+", "", view[s:e]).strip()
            if not stripped:
                continue
            if stripped.startswith("<") and ">" in stripped:
                collapsed = stripped[1 : stripped.find(">")].strip()
            else:
                collapsed = stripped.split()[0]
            if not collapsed:
                continue
            if re.match(rf"^{_URL_START_RE}", collapsed, re.IGNORECASE):
                if is_secret_url(collapsed) and collapsed not in found:
                    found.append(collapsed)
            collapsed_low = collapsed.lower()
            if ("=" in collapsed or "://" in collapsed or any(tok in collapsed_low for tok in ("?", ";", "#", "%3f", "%3b"))) and _blob_has_secret(collapsed):
                if "<secret-parameter>" not in found:
                    found.append("<secret-parameter>")
        si = 0
        for m in _URL_SCAN_RE.finditer(view):
            ms, me = m.start(), m.end()
            while si < len(leaf_spans) and leaf_spans[si][1] <= ms:
                si += 1
            pos = ms
            while pos < me:
                while si < len(leaf_spans) and leaf_spans[si][1] <= pos:
                    si += 1
                if si < len(leaf_spans) and leaf_spans[si][0] <= pos < leaf_spans[si][1]:
                    candidate = _trim_url_candidate(view[pos : min(me, leaf_spans[si][1])])
                    if candidate and is_secret_url(candidate) and candidate not in found:
                        found.append(candidate)
                    if me > leaf_spans[si][1] + 1 and _continues_unclamped_url(view[leaf_spans[si][1] + 1 : me]):
                        unclamped = _trim_url_candidate(view[pos:me])
                        if unclamped and is_secret_url(unclamped) and unclamped not in found:
                            found.append(unclamped)
                    pos = leaf_spans[si][1] + 1
                elif si < len(leaf_spans) and pos < leaf_spans[si][0] - 2 < me:
                    _check_url_piece(view[pos : leaf_spans[si][0] - 2], found)
                    pos = leaf_spans[si][1] + 1
                else:
                    chunk = view[pos:me]
                    if "](" in chunk:
                        for part in chunk.split("]("):
                            _check_url_piece(part, found)
                    else:
                        candidate = _trim_url_candidate(chunk)
                        if candidate and is_secret_url(candidate) and candidate not in found:
                            found.append(candidate)
                    break
        for angle_ref, bare_ref in _MD_REFDEF_RE.findall(view):
            cleaned_ref = (angle_ref or bare_ref).strip()
            if not cleaned_ref:
                continue
            if re.match(rf"^{_URL_START_RE}", cleaned_ref, re.IGNORECASE):
                if is_secret_url(cleaned_ref) and cleaned_ref not in found:
                    found.append(cleaned_ref)
            if any(tok in cleaned_ref.lower() for tok in ("?", ";", "#", "%3f", "%3b")) and _blob_has_secret(cleaned_ref):
                if "<secret-parameter>" not in found:
                    found.append("<secret-parameter>")
        for attr_match in _HTML_ATTR_URL_RE.finditer(view):
            raw_val = attr_match.group(1) if attr_match.group(1) is not None else (
                attr_match.group(2) if attr_match.group(2) is not None else attr_match.group(3)
            )
            collapsed = re.sub(r"[\r\n\t]+", "", raw_val).strip()
            attr_name = attr_match.group(0).split("=", 1)[0].strip().lower()
            parts = (p.strip().split()[0] for p in collapsed.split(",") if p.strip()) if attr_name == "srcset" else (collapsed,)
            for part in parts:
                if re.match(rf"^{_URL_START_RE}", part, re.IGNORECASE):
                    if is_secret_url(part) and part not in found:
                        found.append(part)
                elif any(tok in part.lower() for tok in ("?", ";", "#", "%3f", "%3b")) and _blob_has_secret(part):
                    if "<secret-parameter>" not in found:
                        found.append("<secret-parameter>")
        ti = 0
        for tm in re.finditer(r"\S+", view):
            ts, te = tm.start(), tm.end()
            while ti < len(leaf_spans) and leaf_spans[ti][1] <= ts:
                ti += 1
            if ti < len(leaf_spans) and leaf_spans[ti][0] <= ts < leaf_spans[ti][1]:
                tok_end = min(te, leaf_spans[ti][1])
                if _token_is_secret_ref(view[ts:tok_end]):
                    if "<secret-parameter>" not in found:
                        found.append("<secret-parameter>")
                    break
                if te > leaf_spans[ti][1] + 1:
                    after_tok = view[leaf_spans[ti][1] + 1 : te]
                    if _continues_unclamped_url(after_tok) and _token_is_secret_ref(view[ts:te]):
                        if "<secret-parameter>" not in found:
                            found.append("<secret-parameter>")
                        break
                    if after_tok and _token_is_secret_ref(after_tok):
                        if "<secret-parameter>" not in found:
                            found.append("<secret-parameter>")
                        break
            elif _token_is_secret_ref(tm.group(0)):
                if "<secret-parameter>" not in found:
                    found.append("<secret-parameter>")
                break
        for line in view.splitlines():
            if _URL_LINE_CHECK_RE.search(line):
                line_leaf_spans, _ = _find_md_dest_spans(line) if "](" in line else ([], [])
                li = 0
                for m in _URL_LINE_QA_RE.finditer(line):
                    ks, vs, ve = m.start(1), m.start(2), m.end(2)
                    while li < len(line_leaf_spans) and line_leaf_spans[li][1] <= ks:
                        li += 1
                    if li < len(line_leaf_spans) and line_leaf_spans[li][0] <= ks and vs <= line_leaf_spans[li][1]:
                        val = line[vs : min(ve, line_leaf_spans[li][1])]
                    else:
                        val = _trim_url_candidate(m.group(2).partition("](")[0])
                    if _is_secret_kv(m.group(1), val) or ("?" in val and _blob_has_secret(val)):
                        if "<secret-parameter>" not in found:
                            found.append("<secret-parameter>")
                        break
    return found


def sanitize_public_url(url: str | None) -> str | None:
    """Strip credentials, secret query/path params, nested secret URLs, and secret fragments."""
    if not url or not isinstance(url, str):
        return None
    cleaned = _unescape_html_entities(url.strip())
    if not is_http_url(cleaned):
        return None
    try:
        parsed = urlparse(cleaned)
        port = parsed.port
    except ValueError:
        return None
    host = parsed.hostname or ""
    if not host:
        return None
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{port}" if port else host
    clean_segs: list[str] = []
    for seg in parsed.path.split("/"):
        if ";" in seg:
            head, _, tail = seg.partition(";")
            kept = _filter_raw_kv(tail, ";", split_pattern=r"[&;]")
            clean_segs.append(f"{head};{kept}" if kept else head)
        elif "%3b" in seg.lower():
            work_seg = re.sub(r"%3[bB]", ";", seg)
            head, _, tail = work_seg.partition(";")
            raw_parts = [p for p in re.split(r"[&;]", tail) if p]
            kept = _filter_raw_kv(tail, ";", split_pattern=r"[&;]")
            kept_parts = [p for p in kept.split(";") if p]
            if len(kept_parts) < len(raw_parts):
                clean_segs.append(f"{head};{kept}" if kept else head)
            else:
                clean_segs.append(seg)
        elif "=" in seg and _blob_has_secret(seg):
            continue
        else:
            clean_segs.append(seg)
    filtered_q = _filter_raw_kv(parsed.query, "&", split_pattern=r"[&;]")
    filtered_p = _filter_raw_kv(parsed.params, ";", split_pattern=r"[&;]")
    frag_secret = bool(parsed.fragment and _blob_has_secret(parsed.fragment))
    result = urlunparse((parsed.scheme, netloc, "/".join(clean_segs), filtered_p, filtered_q, "" if frag_secret else parsed.fragment))
    return None if is_secret_url(result) else result


def is_http_url(raw: str) -> bool:
    """Return True if raw is an http or https URL with a hostname."""
    try:
        parsed = urlparse(raw.strip())
    except ValueError:
        return False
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
    return addr.is_global and not addr.is_multicast and not addr.is_reserved and not (isinstance(addr, ipaddress.IPv6Address) and addr.is_site_local)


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
