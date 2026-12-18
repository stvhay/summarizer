"""Multi-talk conference session archiving, MKV chapter tagging, per-talk slicing, and MOC indexing."""

import csv
import json
import os
from pathlib import Path
import re
import shutil
from urllib.parse import urlparse
import xml.etree.ElementTree as ET

from .asr import align_speakers, diarize_audio, run_asr
from .config import Config
from .core import (
    FFMPEG,
    FFMPEG_FORCE,
    atomic_write_json,
    atomic_write_text,
    ffprobe_info,
    parse_timestamp_seconds,
    require,
    run_cmd,
    safe_path,
    sha256_file,
    slugify,
    stamp_ms,
)
from .frames import build_montage, capture_burst, capture_scenes
from .media import archive_conf_path, run_ytdlp, verify_archive_file
from .subtitles import Cue, detect_diarization, format_transcript, load_subtitle_cues, parse_srt, render_srt


def _load_conference(directory: Path) -> tuple[Path, dict]:
    d = safe_path(directory)
    cfg_file = d / "conference.json"
    require(cfg_file.is_file(), f"Not a conference workspace (missing conference.json): {d}")
    return d, json.loads(cfg_file.read_text(encoding="utf-8"))


def _save_conference(directory: Path, data: dict) -> None:
    atomic_write_json(directory / "conference.json", data)


def _format_hms(seconds: float) -> str:
    return stamp_ms(int(round(seconds * 1000)))[:8]


def _write_mkv_chapters(archive: Path, talks: list[dict], log: Path | None = None) -> str:
    """Embed chapter markers into shared MKV using mkvpropedit (in-place) or ffmpeg fallback."""
    if shutil.which("mkvpropedit"):
        root = ET.Element("Chapters")
        edition = ET.SubElement(root, "EditionEntry")
        for idx, talk in enumerate(talks, 1):
            atom = ET.SubElement(edition, "ChapterAtom")
            ET.SubElement(atom, "ChapterTimeStart").text = stamp_ms(int(round(talk["start_sec"] * 1000)))
            ET.SubElement(atom, "ChapterTimeEnd").text = stamp_ms(int(round(talk["end_sec"] * 1000)))
            disp = ET.SubElement(atom, "ChapterDisplay")
            label = f"{idx:02d}. {talk['title']}" + (f" — {talk['speaker']}" if talk.get("speaker") else "")
            ET.SubElement(disp, "ChapterString").text = label
            ET.SubElement(disp, "ChapterLanguage").text = "eng"
        xml_path = archive.parent / ".chapters.xml"
        atomic_write_text(xml_path, '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode") + "\n")
        try:
            run_cmd(["mkvpropedit", str(archive), "--chapters", str(xml_path)], log=log)
        finally:
            xml_path.unlink(missing_ok=True)
        return "mkvpropedit"

    lines = [";FFMETADATA1"]
    for idx, talk in enumerate(talks, 1):
        s_ms = int(round(talk["start_sec"] * 1000))
        e_ms = int(round(talk["end_sec"] * 1000))
        label = f"{idx:02d}. {talk['title']}".replace("=", r"\=").replace(";", r"\;")
        lines.extend(["[CHAPTER]", "TIMEBASE=1/1000", f"START={s_ms}", f"END={e_ms}", f"title={label}"])
    meta_path = archive.parent / ".chapters.ffmeta"
    cand = archive.parent / f".{archive.stem}.chapters.mkv"
    atomic_write_text(meta_path, "\n".join(lines) + "\n")
    try:
        run_cmd([*FFMPEG_FORCE, "-i", archive, "-i", meta_path, "-map", "0", "-map_metadata", "1", "-c", "copy", cand], log=log)
        os.replace(cand, archive)
    finally:
        meta_path.unlink(missing_ok=True)
        cand.unlink(missing_ok=True)
    return "ffmpeg"


def init_session(
    config: Config,
    *,
    source: str,
    slug: str,
    title: str | None = None,
    event: str | None = None,
    date: str | None = None,
    subtitles: str | Path | None = None,
    montage_interval: float = 240.0,
) -> dict:
    """Acquire shared conference recording .mkv and build timestamp-labeled contact sheets."""
    require(re.fullmatch(r"[a-z0-9-]+", slug), "Slug must be lowercase alphanumeric/hyphenated")
    directory = safe_path(config.workspace / "summaries" / slug)
    if (directory / "conference.json").is_file():
        _, existing = _load_conference(directory)
        return {"status": "ok", "resumed": True, **existing, "directory": str(directory)}

    require(not directory.exists(), f"Directory already exists without conference.json: {directory}")
    directory.mkdir(parents=True)
    log = directory / "conference.log"
    remote = urlparse(source).scheme in ("http", "https")

    if remote:
        meta = json.loads(run_ytdlp(config, ["--ignore-config", "--no-playlist", "--dump-json", "--no-download", "--", source], log=log))
        ident = meta["id"]
        archive = directory / f"{ident}.mkv"
        run_ytdlp(
            config,
            [
                "--ignore-config",
                "--config-locations",
                archive_conf_path(),
                "-o",
                str(archive.with_suffix("")).replace("%", "%%") + ".%(ext)s",
                "--",
                source,
            ],
            log=log,
        )
        sess_title = title or meta.get("title") or slug
        sess_date = date or meta.get("upload_date")
        if sess_date and re.fullmatch(r"\d{8}", str(sess_date)):
            sess_date = f"{sess_date[:4]}-{sess_date[4:6]}-{sess_date[6:8]}"
        src_url = meta.get("webpage_url") or source
    else:
        src_path = safe_path(source)
        require(src_path.is_file(), f"Conference recording not found: {src_path}")
        ident = slug
        archive = directory / f"{ident}.mkv"
        run_cmd([*FFMPEG, "-i", src_path, "-map", "0", "-c", "copy", archive], log=log)
        meta = {"id": ident, "original_filename": src_path.name, "sha256": sha256_file(src_path)}
        sess_title = title or src_path.stem
        sess_date = date
        src_url = None

    verify_archive_file(archive, no_subtitles=True, log=log)
    duration = float(ffprobe_info(archive)["format"]["duration"])
    atomic_write_json(directory / f"{ident}.meta.json", meta)

    session_srt: Path | None = None
    if subtitles:
        sub_p = safe_path(subtitles)
        cues = load_subtitle_cues(sub_p, work_temp_srt=directory / ".session.from-vtt.srt", log=log)
        session_srt = directory / f"{ident}.session.srt"
        atomic_write_text(session_srt, render_srt(cues))

    frames_dir = directory / "frames"
    montages = build_montage(archive, frames_dir, interval=montage_interval, log=log)

    data = {
        "type": "conference",
        "id": ident,
        "slug": slug,
        "title": sess_title,
        "event": event,
        "date": sess_date,
        "source": src_url or str(source),
        "duration": duration,
        "duration_hms": _format_hms(duration),
        "archive": archive.name,
        "session_subtitles": session_srt.name if session_srt else None,
        "montages": [str(m.relative_to(directory)) for m in montages],
        "talks": [],
    }
    _save_conference(directory, data)
    return {"status": "ok", "directory": str(directory), **data}


def _parse_talks_input(schedule_file: Path | None, talk_specs: list[str] | None) -> list[dict]:
    items: list[dict] = []
    if schedule_file is not None:
        p = safe_path(schedule_file)
        require(p.is_file(), f"Schedule file not found: {p}")
        if p.suffix.lower() == ".json":
            raw = json.loads(p.read_text(encoding="utf-8"))
            items = list(raw if isinstance(raw, list) else raw["talks"])
        elif p.suffix.lower() == ".csv":
            with p.open("r", encoding="utf-8-sig", newline="") as handle:
                items = list(csv.DictReader(handle))
        else:
            require(False, "Schedule file must be .json or .csv")
    if talk_specs:
        for spec in talk_specs:
            parts = [part.strip() for part in spec.split("|")]
            require(len(parts) >= 3, f"Invalid --talk '{spec}'; expected START|END|TITLE[|SPEAKER]")
            items.append({
                "start": parts[0],
                "end": parts[1],
                "title": parts[2],
                "speaker": parts[3] if len(parts) > 3 else None,
            })
    require(items, "Provide --schedule FILE or at least one --talk START|END|TITLE[|SPEAKER]")
    return items


def set_talks(
    directory: Path,
    *,
    schedule: str | Path | None = None,
    talks: list[str] | None = None,
    write_chapters: bool = True,
) -> dict:
    """Register chronological talk boundaries, create talk folders, and write MKV chapters."""
    d, data = _load_conference(directory)
    archive = d / data["archive"]
    duration = float(data["duration"])
    raw_items = _parse_talks_input(Path(schedule) if schedule else None, talks)

    parsed: list[dict] = []
    prev_end = 0.0
    for idx, item in enumerate(raw_items, 1):
        start_sec = parse_timestamp_seconds(str(item["start"]))
        end_sec = parse_timestamp_seconds(str(item["end"]))
        require(0.0 <= start_sec < end_sec <= duration + 1.0, f"Talk {idx} timestamps out of bounds: {start_sec}..{end_sec} (duration {duration:.2f}s)")
        require(start_sec + 0.01 >= prev_end, f"Talk {idx} overlaps previous talk")
        prev_end = end_sec

        talk_title = str(item.get("title") or f"Talk {idx}").strip()
        talk_slug = slugify(talk_title, max_words=5)
        folder_name = f"{idx:02d}-{talk_slug}"
        (d / folder_name / "images").mkdir(parents=True, exist_ok=True)
        abstract_id = str(item.get("abstract") or item.get("id") or f"talk-{idx:02d}").strip()
        parsed.append({
            "number": idx,
            "id": abstract_id,
            "title": talk_title,
            "speaker": item.get("speaker") or None,
            "affiliation": item.get("affiliation") or None,
            "start_sec": round(start_sec, 3),
            "end_sec": round(end_sec, 3),
            "start_hms": _format_hms(start_sec),
            "end_hms": _format_hms(end_sec),
            "folder": folder_name,
            "summary_file": f"{folder_name}/{abstract_id}.md",
        })

    chapter_backend = _write_mkv_chapters(archive, parsed, log=d / "conference.log") if write_chapters else None
    data["talks"] = parsed
    _save_conference(d, data)
    return {"status": "ok", "directory": str(d), "talks": parsed, "chapter_backend": chapter_backend}


def _slice_session_cues(session_srt: Path, start_ms: int, end_ms: int) -> list[Cue]:
    cues = parse_srt(session_srt.read_text(encoding="utf-8-sig"))
    sliced: list[Cue] = []
    for cue in cues:
        if cue.end_ms <= start_ms or cue.start_ms >= end_ms:
            continue
        rel_start = max(0, cue.start_ms - start_ms)
        rel_end = max(rel_start + 1, min(end_ms, cue.end_ms) - start_ms)
        sliced.append(Cue(rel_start, rel_end, cue.text, cue.speaker))
    return sliced


def transcribe_talks(
    directory: Path,
    config: Config,
    *,
    talk_numbers: list[int] | None = None,
    language: str | None = None,
    model: str | Path | None = None,
    diarize: str | None = None,
    num_speakers: int | None = None,
) -> dict:
    """Transcribe or slice transcripts for selected (or all) talks without processing dead gaps."""
    d, data = _load_conference(directory)
    talks = data.get("talks", [])
    require(talks, "No talks registered yet; run `summarizer conference set-talks` first")
    archive = d / data["archive"]
    lang = language or config.language
    diarize_mode = diarize or config.diarize_backend
    log = d / "conference.log"

    targets = talks if not talk_numbers else [t for t in talks if t["number"] in set(talk_numbers)]
    require(targets, f"No talks matched {talk_numbers}")

    session_srt_name = data.get("session_subtitles")
    session_srt = (d / session_srt_name) if session_srt_name else None

    completed: list[dict] = []
    for talk in targets:
        talk_dir = d / talk["folder"]
        talk_dir.mkdir(parents=True, exist_ok=True)
        start_sec = float(talk["start_sec"])
        end_sec = float(talk["end_sec"])
        out_srt = talk_dir / "subtitles.srt"
        out_txt = talk_dir / "transcript.txt"

        if session_srt and session_srt.is_file():
            cues = _slice_session_cues(session_srt, int(round(start_sec * 1000)), int(round(end_sec * 1000)))
            require(cues, f"No session subtitle cues fell inside talk {talk['number']} ({talk['start_hms']}..{talk['end_hms']})")
            atomic_write_text(out_srt, render_srt(cues))
        else:
            tmp_wav = talk_dir / f".talk-{talk['number']:02d}.wav"
            try:
                run_cmd(
                    [
                        *FFMPEG_FORCE,
                        "-ss",
                        f"{start_sec:.3f}",
                        "-t",
                        f"{end_sec - start_sec:.3f}",
                        "-i",
                        archive,
                        "-vn",
                        "-ac",
                        "1",
                        "-ar",
                        "16000",
                        "-c:a",
                        "pcm_s16le",
                        tmp_wav,
                    ],
                    log=log,
                )
                cues, _ = run_asr(
                    tmp_wav,
                    out_srt,
                    config,
                    language=lang,
                    model_path=Path(model) if model else config.whisper_model,
                    tinydiarize=(diarize_mode == "tinydiarize"),
                    log=log,
                )
                already, _ = detect_diarization(cues)
                if not already and diarize_mode not in ("off", "tinydiarize"):
                    segs = diarize_audio(tmp_wav, config, backend=diarize_mode, num_speakers=num_speakers, log=log)
                    if segs:
                        cues = align_speakers(cues, segs)
                atomic_write_text(out_srt, render_srt(cues))
            finally:
                tmp_wav.unlink(missing_ok=True)

        header = f"# {talk['title']}\n# Session window: {talk['start_hms']} - {talk['end_hms']} (timestamps below relative to talk start)\n\n"
        atomic_write_text(out_txt, header + format_transcript(cues, group_paragraphs=True))
        completed.append({
            "number": talk["number"],
            "folder": talk["folder"],
            "transcript": str(out_txt),
            "subtitles": str(out_srt),
            "cue_count": len(cues),
        })

    return {"status": "ok", "directory": str(d), "transcribed": completed}


def extract_talk_frames(
    directory: Path,
    *,
    talk_number: int,
    mode: str = "scenes",
    threshold: float = 0.25,
    interval: float = 30.0,
    timestamps: list[float] | None = None,
) -> dict:
    """Extract scene keyframes, montage, or timestamp bursts scoped to one talk's window."""
    d, data = _load_conference(directory)
    talk = next((t for t in data.get("talks", []) if t["number"] == talk_number), None)
    require(talk is not None, f"Talk #{talk_number} not found in conference.json")
    assert talk is not None

    archive = d / data["archive"]
    cand_dir = d / talk["folder"] / "candidates"
    start_sec = float(talk["start_sec"])
    end_sec = float(talk["end_sec"])
    log = d / "conference.log"

    if mode == "scenes":
        items = capture_scenes(archive, cand_dir, threshold=threshold, start=start_sec, end=end_sec, log=log)
        return {"status": "ok", "talk": talk_number, "mode": "scenes", "frames": items}
    if mode == "montage":
        sheets = build_montage(archive, cand_dir, interval=interval, start=start_sec, end=end_sec, log=log)
        return {"status": "ok", "talk": talk_number, "mode": "montage", "montages": [str(s) for s in sheets]}
    if mode == "burst":
        require(timestamps, "Provide --at timestamps (relative to session start in seconds)")
        assert timestamps is not None
        require(all(start_sec <= t < end_sec for t in timestamps), f"Timestamps must fall inside talk window {start_sec}..{end_sec}")
        paths = capture_burst(archive, cand_dir, timestamps, log=log)
        return {"status": "ok", "talk": talk_number, "mode": "burst", "frames": [str(p) for p in paths]}
    require(False, f"Unsupported frame mode: {mode}")
    raise AssertionError("unreachable")


def build_index(directory: Path) -> dict:
    """Generate or refresh conference session README.md Map of Content linking all talk notes."""
    d, data = _load_conference(directory)
    talks = data.get("talks", [])
    require(talks, "No talks registered yet; run `summarizer conference set-talks` first")

    lines = [
        "---",
        f'title: "{data["title"]}"',
        "type: conference",
    ]
    if data.get("event"):
        lines.append(f'event: "{data["event"]}"')
    if data.get("date"):
        lines.append(f'date: {data["date"]}')
    if data.get("source"):
        lines.append(f'source: "{data["source"]}"')
    lines.extend([
        f'duration: "{data["duration_hms"]}"',
        f"talks: {len(talks)}",
        "tags:",
        "  - conference",
        "---",
        "",
        f"# {data['title']}",
        "",
        "| # | Window | Talk | Speaker |",
        "|---|---|---|---|",
    ])
    for talk in talks:
        speaker = talk.get("speaker") or "—"
        lines.append(
            f"| {talk['number']} | `{talk['start_hms']}–{talk['end_hms']}` | [{talk['title']}]({talk['summary_file']}) | {speaker} |"
        )
    lines.append("")
    readme = d / "README.md"
    atomic_write_text(readme, "\n".join(lines))
    return {"status": "ok", "directory": str(d), "index": str(readme), "talks": len(talks)}
