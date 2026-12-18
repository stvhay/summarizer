"""Shared low-level utilities: safety checks, atomic writes, ffprobe streaming, and locking."""

import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

FFMPEG = ["ffmpeg", "-v", "error", "-nostdin", "-n"]
FFMPEG_FORCE = ["ffmpeg", "-v", "error", "-nostdin", "-y"]


class SummarizerError(ValueError):
    """Domain error surfaced cleanly as a blocked JSON status."""


def require(condition: object, message: str) -> None:
    """Raise SummarizerError when condition is falsy."""
    if not condition:
        raise SummarizerError(message)


def safe_path(path: str | Path) -> Path:
    """Normalize path without following symlinks and reject any symlink component."""
    resolved = Path(os.path.abspath(path))
    require(not any(p.is_symlink() for p in (resolved, *resolved.parents)), f"Symlink path refused: {resolved}")
    return resolved


def sha256_file(path: Path) -> str:
    """Compute SHA-256 hex digest using Python's streaming file_digest."""
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def atomic_write_text(path: Path, text: str) -> None:
    """Atomically write UTF-8 text via sibling temporary file + fsync + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, prefix=".tmp-", delete=False) as stream:
        tmp_name = stream.name
        try:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        except Exception:
            Path(tmp_name).unlink(missing_ok=True)
            raise
    os.replace(tmp_name, path)


def atomic_write_json(path: Path, data: object) -> None:
    """Atomically write pretty-printed JSON."""
    atomic_write_text(path, json.dumps(data, indent=2) + "\n")


def slugify(text: str, max_words: int = 6) -> str:
    """Convert arbitrary title text into a safe lowercase hyphenated slug."""
    words = re.findall(r"[a-z0-9]+", text.lower())
    if not words:
        return "untitled"
    return "-".join(words[:max_words])


def safe_filename(title: str, max_len: int = 120) -> str:
    """Sanitize a title for safe Obsidian/macOS/Windows/Linux markdown filenames."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", title)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned:
        return "Untitled"
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip(" .")
    return cleaned


def run_cmd(
    args: list[object],
    log: Path | None = None,
    env: dict[str, str] | None = None,
    input_bytes: bytes | None = None,
) -> bytes:
    """Execute a subprocess, optionally append command & output to log, and raise on failure."""
    str_args = [str(a) for a in args]
    result = subprocess.run(str_args, capture_output=True, env=env, input=input_bytes)
    if log:
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("ab") as stream:
            stream.write(("\n$ " + repr(str_args) + "\n").encode("utf-8"))
            stream.write(result.stdout + result.stderr)
    require(
        result.returncode == 0,
        f"Command failed ({str_args[0]}); " + (f"see {log}" if log else result.stderr.decode(errors="replace")[-2000:]),
    )
    return result.stdout


def ffprobe_info(path: Path, log: Path | None = None) -> dict:
    """Probe container format and streams via ffprobe JSON output."""
    out = run_cmd(["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", path], log=log)
    return json.loads(out)


def packet_hash(path: Path, index: int, timing: bool = True) -> str:
    """Hash a single stream's packets in O(1) memory by streaming ffprobe CSV output."""
    fields = "pts_time,dts_time,duration_time,data_hash" if timing else "data_hash"
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        str(index),
        "-show_packets",
        "-show_data_hash",
        "sha256",
        "-show_entries",
        f"packet={fields}",
        "-of",
        "csv=p=0",
        str(path),
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    digest = hashlib.sha256()
    assert proc.stdout is not None and proc.stderr is not None
    try:
        for line in proc.stdout:
            digest.update(line)
        stderr = proc.stderr.read()
        code = proc.wait()
    finally:
        proc.stdout.close()
        proc.stderr.close()
    require(code == 0, f"Command failed (ffprobe); {stderr.decode(errors='replace')[-2000:]}")
    return digest.hexdigest()


def same_media(original: Path, candidate: Path, acquisition: bool = False, deep: bool = True) -> None:
    """Verify two media containers share duration bounds, stream properties, and packet hashes."""
    before, after = ffprobe_info(original), ffprobe_info(candidate)
    # Initial container remux may shift negative timestamps (e.g. AAC priming); audio-only MKA rounds up by ~1 frame.
    tolerance = 1.0 if acquisition else (0.15 if original.suffix == ".mka" else 0.05)
    dur_before = float(before["format"]["duration"])
    dur_after = float(after["format"]["duration"])
    require(abs(dur_before - dur_after) <= tolerance, "Archive duration changed")
    require(len(after["streams"]) >= len(before["streams"]), "Archive lost streams")
    fields = ("codec_type", "codec_name", "width", "height", "pix_fmt", "sample_rate", "channels", "channel_layout")
    for old, new in zip(before["streams"], after["streams"]):
        require(all(old.get(k) == new.get(k) for k in fields), "Archive stream properties changed")
        if deep:
            require(
                packet_hash(original, old["index"], not acquisition)
                == packet_hash(candidate, new["index"], not acquisition),
                "Archive packet data/timing changed",
            )


def stamp_ms(ms: int, separator: str = ".") -> str:
    """Format milliseconds as HH:MM:SS.mmm or HH:MM:SS,mmm."""
    seconds, millis = divmod(ms, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02}{separator}{millis:03}"


def parse_timestamp_seconds(raw: str) -> float:
    """Parse HH:MM:SS(.ms), MM:SS(.ms), or numeric seconds into float seconds."""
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
        return nums[0] * 60 + nums[1]
    return nums[0] * 3600 + nums[1] * 60 + nums[2]


class WorkLock:
    """Non-blocking flock guard over a preparation lock file."""

    def __init__(self, lock_path: Path, readonly: bool = False):
        self.lock_path = safe_path(lock_path)
        self._stream = self.lock_path.open("rb")
        mode = (fcntl.LOCK_SH if readonly else fcntl.LOCK_EX) | fcntl.LOCK_NB
        try:
            fcntl.flock(self._stream, mode)
        except OSError:
            self._stream.close()
            raise

    def close(self) -> None:
        """Release flock and close file handle."""
        if self._stream and not self._stream.closed:
            try:
                fcntl.flock(self._stream, fcntl.LOCK_UN)
            finally:
                self._stream.close()

    def __enter__(self) -> "WorkLock":
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()
