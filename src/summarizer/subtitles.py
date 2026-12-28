"""Subtitle parsing, rolling-caption deduplication, grouping, relabeling, and slicing."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re

from .core import FFMPEG, FFMPEG_FORCE, require, run_cmd, stamp_ms

_SPEAKER_TOKEN = (
    r"(?:SPEAKER_\d+|Speaker[ \t]*\d+"
    r"|(?:(?:Dr|Mr|Mrs|Ms|Prof)\.[ \t]+)?[A-Z][A-Za-z0-9.'-]*"
    r"(?:[ \t]+(?:(?:de|da|del|van|von|la|le|al)[ \t]+)?(?:[A-Z][A-Za-z0-9.'-]*|\d{1,2})){0,3})"
)
_SPEAKER_LABEL_RE = re.compile(rf"^{_SPEAKER_TOKEN}$")
_SPEAKER_PREFIX_RE = re.compile(rf"^({_SPEAKER_TOKEN}):[ \t]+(.+)$", re.DOTALL)
_VTT_VOICE_RE = re.compile(r"^<v\s+([^>]+)>(.+)$", re.DOTALL)
_NON_SPEAKER_WORDS = {
    "note", "warning", "tip", "step", "example", "figure", "table", "equation",
    "summary", "chapter", "part", "section", "title", "source", "caption", "music",
}


def _is_reserved_speaker(candidate: str) -> bool:
    low = candidate.lower()
    if low in _NON_SPEAKER_WORDS:
        return True
    m = re.fullmatch(r"([a-z]+)[ \t]*\d+", low)
    return bool(m and m.group(1) in _NON_SPEAKER_WORDS)


def validate_speaker_name(name: str) -> str:
    """Validate that a speaker name is single-line, colon-free, and round-trips through SRT parsing."""
    cleaned = name.strip()
    require(bool(cleaned), "Speaker name cannot be empty")
    require(":" not in cleaned and "\n" not in cleaned and "\r" not in cleaned, f"Invalid speaker name '{name}': must be single-line without ':'")
    require(not _is_reserved_speaker(cleaned), f"Reserved label cannot be used as speaker name: '{name}'")
    require(bool(_SPEAKER_LABEL_RE.fullmatch(cleaned)), f"Invalid speaker name '{name}'; start with a capital letter and use letters, digits, spaces, ., ', or -")
    return cleaned


@dataclass(frozen=True)
class Cue:
    """One timed subtitle or transcript cue, optionally attributed to a speaker."""

    start_ms: int
    end_ms: int
    text: str
    speaker: str | None = None

    def display_text(self) -> str:
        return f"{self.speaker}: {self.text}" if self.speaker else self.text


def _split_speaker_prefix(text: str) -> tuple[str | None, str]:
    stripped = text.strip()
    voice = _VTT_VOICE_RE.match(stripped)
    if voice:
        cleaned = re.sub(r"</v>\s*$", "", voice.group(2)).strip()
        return voice.group(1).strip(), cleaned
    match = _SPEAKER_PREFIX_RE.match(stripped)
    if match:
        candidate = match.group(1).strip()
        if _is_reserved_speaker(candidate):
            return None, stripped
        if _SPEAKER_LABEL_RE.fullmatch(candidate):
            return candidate, match.group(2).strip()
    return None, stripped


def _srt_ms(h: str, m: str, s: str, ms: str) -> int:
    return (int(h) * 3600 + int(m) * 60 + int(s)) * 1000 + int(ms)


def parse_srt(text: str) -> list[Cue]:
    """Parse strict SRT text into validated chronological Cue objects."""
    cues: list[Cue] = []
    cleaned = text.replace("\r\n", "\n").strip("\ufeff\n")
    for block in re.split(r"\n[ \t]*\n", cleaned):
        lines = block.splitlines()
        if not lines:
            continue
        require(len(lines) >= 3 and lines[0].strip().isdigit(), "Invalid SRT cue index")
        match = re.fullmatch(
            r"(\d{2,}):([0-5]\d):([0-5]\d),(\d{3})\s+-->\s+(\d{2,}):([0-5]\d):([0-5]\d),(\d{3})(?:\s+.*)?",
            lines[1].strip(),
        )
        require(match is not None, "Invalid SRT timestamp")
        assert match is not None
        vals = match.groups()
        start = _srt_ms(*vals[:4])
        end = _srt_ms(*vals[4:])
        raw_content = "\n".join(lines[2:]).lstrip()
        require(raw_content.strip() and end > start, "Empty or non-positive SRT cue")
        require(not cues or start >= cues[-1].start_ms, "Subtitle cues out of chronological order")
        speaker, body = _split_speaker_prefix(raw_content)
        if not body:
            body, speaker = raw_content.strip(), None
        cues.append(Cue(start_ms=start, end_ms=end, text=body, speaker=speaker))
    require(cues, "No usable subtitle cues")
    return cues


def _parse_vtt_ts(raw: str) -> int:
    parts = raw.strip().replace(",", ".").split(":")
    require(len(parts) in (2, 3), f"Invalid VTT timestamp: {raw}")
    if len(parts) == 2:
        hours, mins, sec_part = 0, int(parts[0]), parts[1]
    else:
        hours, mins, sec_part = int(parts[0]), int(parts[1]), parts[2]
    require(0 <= mins < 60, f"Invalid VTT minutes: {raw}")
    sec_str, _, ms_str = sec_part.partition(".")
    secs = int(sec_str)
    require(0 <= secs < 60, f"Invalid VTT seconds: {raw}")
    ms = int((ms_str + "000")[:3]) if ms_str else 0
    return (hours * 3600 + mins * 60 + secs) * 1000 + ms


def parse_vtt(text: str) -> list[Cue]:
    """Parse WebVTT directly, preserving `<v Speaker>` voice tags."""
    cues: list[Cue] = []
    normalized = text.replace("\r\n", "\n").lstrip("\ufeff")
    for block in re.split(r"\n[ \t]*\n", normalized):
        lines = [ln for ln in block.splitlines() if ln.strip()]
        if not lines or lines[0].startswith(("WEBVTT", "NOTE", "STYLE", "REGION")):
            continue
        ts_idx = 0 if "-->" in lines[0] else (1 if len(lines) > 1 and "-->" in lines[1] else -1)
        if ts_idx < 0:
            continue
        left, _, right = lines[ts_idx].partition("-->")
        start = _parse_vtt_ts(left.strip())
        end = _parse_vtt_ts(right.strip().split()[0])
        raw_body = "\n".join(lines[ts_idx + 1 :]).strip()
        if not raw_body or end <= start:
            continue
        stripped_tags = re.sub(r"</?(?:c|b|i|u|lang)[^>]*>", "", raw_body)
        speaker, clean_body = _split_speaker_prefix(stripped_tags)
        clean_body = re.sub(r"</?v[^>]*>", "", clean_body).strip()
        if clean_body:
            cues.append(Cue(start_ms=start, end_ms=end, text=clean_body, speaker=speaker))
    return cues


def dedupe_rolling_cues(cues: list[Cue]) -> list[Cue]:
    """Collapse progressive/overlapping duplicate lines emitted by rolling auto-captions."""
    if len(cues) < 2:
        return cues
    cleaned: list[Cue] = []
    for cue in cues:
        lines = [ln.strip() for ln in cue.text.splitlines() if ln.strip()]
        if not cleaned or not lines:
            cleaned.append(cue)
            continue
        prev = cleaned[-1]
        prev_lines = [ln.strip() for ln in prev.text.splitlines() if ln.strip()]
        if prev.speaker == cue.speaker and prev_lines and len(lines) > 1 and lines[0] == prev_lines[-1] and cue.start_ms <= prev.end_ms + 1500:
            lines = lines[1:]
        joined = "\n".join(lines).strip()
        if not joined:
            continue
        if prev.speaker == cue.speaker and cue.start_ms - prev.start_ms <= 1500 and cue.start_ms <= prev.end_ms + 300 and joined.startswith(prev.text):
            cleaned[-1] = Cue(prev.start_ms, max(prev.end_ms, cue.end_ms), joined, prev.speaker)
            continue
        if prev.speaker == cue.speaker and joined == prev.text and cue.start_ms <= prev.end_ms + 300:
            cleaned[-1] = Cue(prev.start_ms, max(prev.end_ms, cue.end_ms), prev.text, prev.speaker)
            continue
        cleaned.append(Cue(cue.start_ms, cue.end_ms, joined, cue.speaker))
    return cleaned


def parse_json3(text: str, *, dedupe: bool = True) -> list[Cue]:
    """Parse YouTube JSON3 caption events into chronological Cue objects."""
    raw_cues: list[Cue] = []
    data = json.loads(text)
    for event in data.get("events", []):
        body = "".join(seg.get("utf8", "") for seg in event.get("segs", [])).strip()
        if not body:
            continue
        start, duration = event.get("tStartMs"), event.get("dDurationMs")
        require(type(start) is int and type(duration) is int and start >= 0 and duration > 0, "JSON3 text event lacks usable timing")
        raw_cues.append(Cue(start_ms=start, end_ms=start + duration, text=body))
    require(raw_cues, "No usable JSON3 subtitle cues")
    return dedupe_rolling_cues(raw_cues) if dedupe else raw_cues


def parse_podcast_json(text: str) -> list[Cue]:
    """Parse Podcasting 2.0 JSON transcript (`{segments: [...]}`) into Cue objects."""
    data = json.loads(text)
    if isinstance(data, dict):
        segments = data.get("segments", [])
    elif isinstance(data, list):
        segments = data
    else:
        segments = []
    cues: list[Cue] = []
    for seg in segments:
        body = str(seg.get("body") or seg.get("text") or "").strip()
        if not body:
            continue
        start_s = float(seg.get("startTime", seg.get("start", 0)))
        end_s = float(seg.get("endTime", seg.get("end", start_s + 1)))
        start_ms = max(0, int(round(start_s * 1000)))
        end_ms = max(start_ms + 1, int(round(end_s * 1000)))
        speaker = seg.get("speaker")
        cues.append(Cue(start_ms=start_ms, end_ms=end_ms, text=body, speaker=str(speaker).strip() if speaker else None))
    require(cues, "No usable podcast JSON transcript segments")
    return cues


def load_cues(path: Path, *, temp_srt: Path | None = None, log: Path | None = None) -> list[Cue]:
    """Load `.srt`, `.vtt`, `.json3`, or Podcasting 2.0 `.json` into validated Cue objects."""
    suffix = path.suffix.lower()
    if suffix == ".json3":
        return parse_srt(render_srt(parse_json3(path.read_text(encoding="utf-8-sig"))))
    if suffix == ".json":
        return parse_srt(render_srt(parse_podcast_json(path.read_text(encoding="utf-8-sig"))))
    if suffix == ".vtt":
        direct = parse_vtt(path.read_text(encoding="utf-8-sig"))
        if direct and any(c.speaker for c in direct):
            return parse_srt(render_srt(dedupe_rolling_cues(direct)))
        if temp_srt is not None:
            run_cmd([*FFMPEG_FORCE, "-i", path, temp_srt], log=log)
            return parse_srt(temp_srt.read_text(encoding="utf-8-sig"))
        require(direct, "No usable VTT subtitle cues")
        return parse_srt(render_srt(dedupe_rolling_cues(direct)))
    require(suffix == ".srt", f"Supported subtitle formats: .srt, .vtt, .json3, .json (got {path.suffix})")
    return parse_srt(path.read_text(encoding="utf-8-sig"))


def render_srt(cues: list[Cue], *, include_speaker: bool = True) -> str:
    """Serialize cues as normalized SRT text."""
    blocks = []
    for idx, cue in enumerate(cues, 1):
        body = cue.display_text() if include_speaker else cue.text
        blocks.append(f"{idx}\n{stamp_ms(cue.start_ms, ',')} --> {stamp_ms(cue.end_ms, ',')}\n{body}\n\n")
    return "".join(blocks)


def format_transcript(
    cues: list[Cue],
    *,
    paragraph_gap_ms: int = 2500,
    max_block_ms: int = 35000,
    group_paragraphs: bool = True,
) -> str:
    """Format timed cues into a readable timestamped transcript."""
    if not cues:
        return ""
    if not group_paragraphs:
        return "\n\n".join(f"[{stamp_ms(c.start_ms)}] {c.display_text()}" for c in cues) + "\n"

    paragraphs: list[str] = []
    buf_start, buf_end, buf_speaker = cues[0].start_ms, cues[0].end_ms, cues[0].speaker
    buf_parts: list[str] = [cues[0].text]

    def flush() -> None:
        text = " ".join(part.replace("\n", " ").strip() for part in buf_parts if part.strip())
        prefix = f"[{stamp_ms(buf_start)}] {buf_speaker}: " if buf_speaker else f"[{stamp_ms(buf_start)}] "
        paragraphs.append(prefix + text)

    for cue in cues[1:]:
        if cue.speaker != buf_speaker or (cue.start_ms - buf_end) >= paragraph_gap_ms or (cue.end_ms - buf_start) >= max_block_ms:
            flush()
            buf_start, buf_end, buf_speaker, buf_parts = cue.start_ms, cue.end_ms, cue.speaker, [cue.text]
        else:
            buf_end = max(buf_end, cue.end_ms)
            buf_parts.append(cue.text)
    flush()
    return "\n\n".join(paragraphs) + "\n"


def detect_diarization(cues: list[Cue]) -> tuple[bool, list[str]]:
    """Return (is_diarized, ordered_unique_speakers) when at least two speakers appear."""
    speakers: list[str] = []
    seen: set[str] = set()
    for cue in cues:
        if cue.speaker and cue.speaker not in seen:
            seen.add(cue.speaker)
            speakers.append(cue.speaker)
    return len(speakers) >= 2, speakers


def relabel_cues(cues: list[Cue], mapping: dict[str, str]) -> list[Cue]:
    """Replace speaker IDs using mapping while leaving unmapped speakers unchanged."""
    return [
        Cue(c.start_ms, c.end_ms, c.text, mapping.get(c.speaker, c.speaker) if c.speaker else None)
        for c in cues
    ]


def slice_cues(cues: list[Cue], start_ms: int, end_ms: int) -> list[Cue]:
    """Extract cues overlapping [start_ms, end_ms] rebased to start_ms = 0."""
    sliced: list[Cue] = []
    for cue in cues:
        if cue.end_ms <= start_ms or cue.start_ms >= end_ms:
            continue
        rel_start = max(0, cue.start_ms - start_ms)
        rel_end = max(rel_start + 1, min(end_ms, cue.end_ms) - start_ms)
        sliced.append(Cue(rel_start, rel_end, cue.text, cue.speaker))
    return sliced


def embedded_cues(archive: Path, index: int) -> list[Cue]:
    """Extract and parse an embedded subtitle stream from a Matroska archive."""
    raw = run_cmd([*FFMPEG, "-i", archive, "-map", f"0:{index}", "-f", "srt", "-"]).decode("utf-8")
    return parse_srt(raw)
