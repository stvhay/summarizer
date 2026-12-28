"""Unified media engine: yt-dlp nightly, ffprobe, packet verification, chapters, subtitles, ASR, diarization."""

from __future__ import annotations

from importlib import resources
import json
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import time
from urllib.parse import urlparse
import xml.etree.ElementTree as ET

from .asr import (
    align_speakers,
    diarize_audio,
    extract_wav,
    parse_tinydiarize_cues,
    transcribe_audio,
)
from .config import Config
from .core import (
    AUDIO_EXTS,
    FFMPEG,
    FFMPEG_FORCE,
    atomic_write_json,
    atomic_write_text,
    download_url,
    fetch_text,
    fetch_url,
    format_date,
    host_matches,
    is_http_url,
    require,
    run_cmd,
    safe_path,
    sha256_file,
    sha256_text,
    stamp_ms,
    validate_id,
)
from .docs import pick_feed_transcript, transcript_ext
from .manifest import Item
from .subtitles import (
    Cue,
    detect_diarization,
    embedded_cues,
    format_transcript,
    load_cues,
    parse_srt,
    relabel_cues,
    render_srt,
)

YTDLP_NIGHTLY_FROM = (
    "yt-dlp[default] @ https://github.com/yt-dlp/yt-dlp-nightly-builds/releases/latest/download/yt-dlp.tar.gz"
)
_COMPACT_META_KEYS = (
    "id", "title", "uploader", "uploader_url", "channel", "channel_url",
    "upload_date", "release_date", "duration", "extractor", "webpage_url",
    "original_filename", "sha256", "speaker", "show", "date", "source_url", "source_type",
)


def archive_conf_path() -> Path:
    """Return filesystem path to bundled `summarizer/data/archive.conf`."""
    with resources.as_file(resources.files("summarizer.data").joinpath("archive.conf")) as p:
        return Path(p)


def compact_metadata(raw: dict) -> dict:
    """Retain durable, non-bloated metadata fields."""
    return {k: raw[k] for k in _COMPACT_META_KEYS if k in raw and raw[k] is not None}


def ytdlp_cmd(config: Config, *, refresh: bool = False) -> tuple[list[str], Path | None]:
    """Return (command_prefix, stamp_to_touch) using TTL-cached isolated uv nightly yt-dlp."""
    override = os.environ.get("SUMMARIZER_YTDLP_CMD")
    if override:
        return shlex.split(override), None
    stamp = config.cache_dir / "yt-dlp-refresh.stamp"
    ttl_sec = max(0, config.ytdlp_ttl_hours) * 3600
    need_refresh = refresh or ttl_sec == 0 or not stamp.is_file()
    if not need_refresh:
        try:
            need_refresh = (time.time() - stamp.stat().st_mtime) >= ttl_sec
        except OSError:
            need_refresh = True
    cmd = ["uv", "--no-config", "tool", "run", "--isolated"]
    if need_refresh:
        cmd.append("--refresh")
    cmd.extend(["--from", YTDLP_NIGHTLY_FROM, "python", "-I", "-m", "yt_dlp", "--js-runtimes", "node"])
    return cmd, (stamp if need_refresh else None)


def run_ytdlp(config: Config, args: list[object], *, log: Path | None = None, refresh: bool = False) -> bytes:
    """Execute yt-dlp via TTL-cached uv launcher; touch refresh stamp only on success."""
    cmd, stamp = ytdlp_cmd(config, refresh=refresh)
    out = run_cmd([*cmd, *args], log=log)
    if stamp is not None:
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.touch()
    return out


def ffprobe_info(path: Path, *, log: Path | None = None) -> dict:
    """Probe container format and streams via ffprobe JSON output."""
    return json.loads(run_cmd(["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", path], log=log))


def packet_hash(path: Path, index: int, *, timing: bool = True) -> str:
    """Hash one stream's packets in O(1) memory by streaming ffprobe CSV output."""
    import hashlib

    fields = "pts_time,dts_time,duration_time,data_hash" if timing else "data_hash"
    field_count = 4 if timing else 1
    cmd = [
        "ffprobe", "-v", "error",
        "-select_streams", str(index),
        "-show_packets",
        "-show_data_hash", "sha256",
        "-show_entries", f"packet={fields}",
        "-of", "csv=p=0",
        str(path),
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    digest = hashlib.sha256()
    assert proc.stdout is not None and proc.stderr is not None
    try:
        for line in proc.stdout:
            cols = line.rstrip(b"\r\n").split(b",")[:field_count]
            digest.update(b",".join(cols) + b"\n")
        stderr = proc.stderr.read()
        code = proc.wait()
    finally:
        proc.stdout.close()
        proc.stderr.close()
    require(code == 0, f"Command failed (ffprobe); {stderr.decode(errors='replace')[-2000:]}")
    return digest.hexdigest()


def same_media(original: Path, candidate: Path, *, acquisition: bool = False, deep: bool = True) -> None:
    """Verify two containers preserve duration and every non-subtitle stream's properties & packets."""
    before, after = ffprobe_info(original), ffprobe_info(candidate)
    tolerance = 1.0 if acquisition else (0.15 if original.suffix == ".mka" else 0.05)
    dur_before = float(before["format"]["duration"])
    dur_after = float(after["format"]["duration"])
    require(abs(dur_before - dur_after) <= tolerance, "Archive duration changed")

    old_streams = [s for s in before["streams"] if s.get("codec_type") != "subtitle"]
    new_streams = [s for s in after["streams"] if s.get("codec_type") != "subtitle"]
    require(len(new_streams) >= len(old_streams), "Archive lost media streams")
    fields = ("codec_type", "codec_name", "width", "height", "pix_fmt", "sample_rate", "channels", "channel_layout")
    for old, new in zip(old_streams, new_streams):
        require(all(old.get(k) == new.get(k) for k in fields), "Archive stream properties changed")
        if deep:
            require(
                packet_hash(original, old["index"], timing=not acquisition)
                == packet_hash(candidate, new["index"], timing=not acquisition),
                "Archive packet data/timing changed",
            )


def verify_archive(archive: Path, *, no_subtitles: bool = False, audio_only: bool = False, log: Path | None = None) -> dict:
    """Verify Matroska container structure and required stream types."""
    require(archive.is_file() and archive.stat().st_size > 0, f"Missing or empty archive: {archive}")
    info = ffprobe_info(archive, log=log)
    fmt = str(info.get("format", {}).get("format_name", ""))
    require("matroska" in fmt.split(","), "Archive must be Matroska")
    kinds = {s.get("codec_type") for s in info.get("streams", [])}
    required = ["audio"] if audio_only else ["video", "audio"]
    if not no_subtitles:
        required.append("subtitle")
    for kind in required:
        require(kind in kinds, f"Archive missing {kind} stream")
    return info


def embed_chapters(archive: Path, chapters: list[dict], *, log: Path | None = None) -> str:
    """Embed chapter markers (`[{title, start_sec, end_sec}]`) without re-encoding."""
    require(chapters, "No chapters to embed")
    if shutil.which("mkvpropedit"):
        root = ET.Element("Chapters")
        edition = ET.SubElement(root, "EditionEntry")
        for ch in chapters:
            atom = ET.SubElement(edition, "ChapterAtom")
            ET.SubElement(atom, "ChapterTimeStart").text = stamp_ms(int(round(float(ch["start_sec"]) * 1000)))
            ET.SubElement(atom, "ChapterTimeEnd").text = stamp_ms(int(round(float(ch["end_sec"]) * 1000)))
            disp = ET.SubElement(atom, "ChapterDisplay")
            ET.SubElement(disp, "ChapterString").text = str(ch["title"])
            ET.SubElement(disp, "ChapterLanguage").text = "eng"
        xml_path = archive.parent / ".tmp-chapters.xml"
        atomic_write_text(xml_path, '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode") + "\n")
        try:
            run_cmd(["mkvpropedit", str(archive), "--chapters", str(xml_path)], log=log)
        finally:
            xml_path.unlink(missing_ok=True)
        return "mkvpropedit"

    lines = [";FFMETADATA1"]
    for ch in chapters:
        s_ms = int(round(float(ch["start_sec"]) * 1000))
        e_ms = max(s_ms + 1, int(round(float(ch["end_sec"]) * 1000)))
        title = str(ch["title"]).replace("\n", " ").replace("=", r"\=").replace(";", r"\;")
        lines.extend(["[CHAPTER]", "TIMEBASE=1/1000", f"START={s_ms}", f"END={e_ms}", f"title={title}"])
    meta_path = archive.parent / ".tmp-chapters.ffmeta"
    candidate = archive.parent / f".tmp-ch-{archive.name}"
    atomic_write_text(meta_path, "\n".join(lines) + "\n")
    try:
        run_cmd([*FFMPEG_FORCE, "-i", archive, "-i", meta_path, "-map", "0", "-map_metadata", "1", "-c", "copy", candidate], log=log)
        os.replace(candidate, archive)
    finally:
        meta_path.unlink(missing_ok=True)
        candidate.unlink(missing_ok=True)
    return "ffmpeg"


def embed_subtitles_verified(
    archive: Path,
    srt_path: Path,
    cues: list[Cue],
    *,
    audio_only: bool = False,
    log: Path | None = None,
) -> int:
    """Losslessly embed/replace SRT subtitles, verifying A/V packet hashes and exact cue round-trip."""
    candidate = archive.parent / f".tmp-sub-{archive.name}"
    try:
        run_cmd(
            [
                *FFMPEG_FORCE,
                "-i", archive,
                "-i", srt_path,
                "-map", "0",
                "-map", "-0:s",
                "-map", "1:0",
                "-map_metadata", "0",
                "-map_chapters", "0",
                "-c", "copy",
                candidate,
            ],
            log=log,
        )
        info = verify_archive(candidate, audio_only=audio_only, log=log)
        same_media(archive, candidate, deep=True)
        sub_streams = [s["index"] for s in info["streams"] if s.get("codec_type") == "subtitle"]
        require(sub_streams, "Embedded subtitle stream missing in candidate archive")
        sub_index = sub_streams[-1]
        require(embedded_cues(candidate, sub_index) == cues, "Embedded subtitle text/timing differs")
        os.replace(candidate, archive)
        return sub_index
    finally:
        candidate.unlink(missing_ok=True)


def _apply_diarization(
    cues: list[Cue],
    archive: Path,
    work_dir: Path,
    config: Config,
    *,
    ident: str,
    diarize: str,
    num_speakers: int | None,
    wav_path: Path | None,
    out_dir: Path,
    item: Item,
    log: Path | None,
) -> tuple[list[Cue], str | None, Path | None]:
    already, _ = detect_diarization(cues)
    if already:
        return cues, "source", None
    if diarize == "off":
        return cues, None, None
    if any("[SPEAKER_TURN]" in c.text for c in cues):
        tdrz = parse_tinydiarize_cues(cues)
        if detect_diarization(tdrz)[0]:
            return tdrz, "tinydiarize", None
    if diarize == "tinydiarize":
        return cues, None, None
    if wav_path is None or not wav_path.is_file():
        wav_path = extract_wav(archive, work_dir / f"{ident}.wav", log=log)
    segments = diarize_audio(wav_path, config, backend=diarize, num_speakers=num_speakers, log=log)
    if not segments:
        if diarize == "auto":
            item.add_warning(
                "Audio is not diarized and local diarization models are absent; "
                "run `summarizer models fetch diarize` then `summarizer transcribe`."
            )
        return cues, None, None
    diar_path = out_dir / "diarization.json"
    atomic_write_json(diar_path, [{"start_ms": s.start_ms, "end_ms": s.end_ms, "speaker": s.speaker} for s in segments])
    return align_speakers(cues, segments), "sherpa-onnx", diar_path


def _download_online_subtitles(
    config: Config,
    source: str,
    ident: str,
    work_dir: Path,
    language: str,
    *,
    extractor: str,
    source_subtitles_checked: bool,
    log: Path | None,
) -> Path | None:
    prefix = work_dir / f"{ident}.source"
    for old in work_dir.glob(f"{ident}.source.*"):
        old.unlink(missing_ok=True)
    sub_fmt = "json3" if "youtube" in extractor.lower() else "srt/vtt/best"
    run_ytdlp(
        config,
        [
            "--ignore-config",
            "--no-playlist",
            "--no-overwrites",
            "--write-subs",
            "--write-auto-subs",
            "--sub-langs", language,
            "--sub-format", sub_fmt,
            "--skip-download",
            "-o", str(prefix).replace("%", "%%"),
            "--", source,
        ],
        log=log,
    )
    matches = sorted(p for p in work_dir.glob(f"{ident}.source.*") if p.is_file())
    if matches:
        require(all(p.suffix.lower() in (".srt", ".vtt", ".json3") for p in matches), "Unsupported downloaded subtitle format; supply --subtitles FILE")
        require(len(matches) == 1, "Multiple downloaded subtitles found; select one with --subtitles FILE")
        return matches[0]
    if host_matches(source, ("archive.org",)):
        require(
            source_subtitles_checked,
            "Check archive.org item download page for .srt/.vtt; supply --subtitles FILE or --source-subtitles-checked",
        )
    return None


def acquire_media(
    item: Item,
    config: Config,
    *,
    source: str,
    source_id: str | None = None,
    title: str | None = None,
    author: str | None = None,
    show: str | None = None,
    date: str | None = None,
    audio_only: bool = False,
    subtitles: str | Path | None = None,
    subtitle_stream: int | None = None,
    language: str | None = None,
    model: str | Path | None = None,
    diarize: str | None = None,
    num_speakers: int | None = None,
    skip_transcript: bool = False,
    group_transcript: bool = True,
    feed_episode: dict | None = None,
    feed_info: dict | None = None,
    source_subtitles_checked: bool = False,
    subdir: str | None = None,
) -> dict:
    """Acquire video (.mkv) or audio (.mka) into `item`, optionally embedding subtitles and diarizing."""
    lang = language or config.language
    require(re.fullmatch(r"[a-z]{2,3}(?:-[A-Za-z0-9]+)*", lang), f"Invalid language: {lang}")
    diarize_mode = diarize or config.diarize_backend
    ext = ".mka" if audio_only else ".mkv"
    out_dir = item.resolve(subdir) if subdir else item.directory
    out_dir.mkdir(parents=True, exist_ok=True)
    work_dir = item.work_dir
    work_dir.mkdir(parents=True, exist_ok=True)

    # Check if matching source already completed.
    existing = item.find_source(url_or_path=source) if feed_episode is None else item.find_source(source_id)
    if existing and existing.get("ready") and existing.get("archive") and item.resolve(existing["archive"]).is_file():
        if skip_transcript or existing.get("transcript"):
            return existing

    # Resolve source URL/path, identifier, and metadata.
    remote = is_http_url(source)
    audio_url = source
    if feed_episode is not None:
        audio_url = feed_episode["audio_url"]
        raw_guid = re.sub(r"[^A-Za-z0-9_-]+", "-", str(feed_episode.get("guid", ""))).strip("-")
        ident = validate_id(source_id or raw_guid[:32] or ("ep-" + sha256_text(audio_url)))
        raw_meta = {
            "id": ident,
            "title": title or feed_episode["title"],
            "show": show or (feed_info or {}).get("show"),
            "uploader": author or (feed_info or {}).get("author"),
            "date": format_date(date or feed_episode.get("date")),
            "webpage_url": feed_episode.get("link") or source,
            "audio_url": audio_url,
            "source_type": "podcast",
        }
    elif remote and audio_only and urlparse(source).path.lower().endswith(tuple(AUDIO_EXTS)):
        ident = validate_id(source_id or ("pod-" + sha256_text(source)))
        raw_meta = {
            "id": ident,
            "title": title or Path(urlparse(source).path).stem,
            "show": show,
            "uploader": author,
            "date": format_date(date),
            "webpage_url": source,
            "audio_url": source,
            "source_type": "podcast",
        }
    elif remote:
        yt_meta = json.loads(run_ytdlp(config, ["--ignore-config", "--no-playlist", "--dump-json", "--no-download", "--", source], log=item.log))
        ident = validate_id(source_id or yt_meta["id"])
        raw_meta = {
            **yt_meta,
            "id": ident,
            "title": title or yt_meta.get("title") or ident,
            "speaker": author or yt_meta.get("speaker"),
            "show": show or yt_meta.get("series"),
            "date": format_date(date or yt_meta.get("upload_date")),
            "source_type": "podcast" if audio_only else item.kind,
        }
    else:
        src_path = safe_path(source)
        require(src_path.is_file(), f"Media file not found: {src_path}")
        src_hash = sha256_file(src_path)
        prefix = "pod-" if audio_only else "local-"
        ident = validate_id(source_id or (prefix + src_hash[:16]))
        probe = ffprobe_info(src_path, log=item.log)
        raw_meta = {
            "id": ident,
            "original_filename": src_path.name,
            "sha256": src_hash,
            "title": title or src_path.stem,
            "speaker": author,
            "show": show,
            "date": format_date(date),
            "duration": float(probe["format"]["duration"]),
            "source_type": "podcast" if audio_only else item.kind,
        }
        source = str(src_path)

    archive = out_dir / f"{ident}{ext}"
    meta_path = out_dir / f"{ident}.meta.json"
    atomic_write_json(meta_path, compact_metadata(raw_meta))
    item.record(meta_path)

    # Acquire lossless Matroska container (no re-encode).
    if not archive.is_file():
        if feed_episode is not None or (remote and audio_only and urlparse(audio_url).path.lower().endswith(tuple(AUDIO_EXTS))):
            enc_ext = Path(urlparse(audio_url).path).suffix or ".mp3"
            raw_audio = work_dir / f"{ident}.enclosure{enc_ext}"
            download_url(audio_url, raw_audio)
            run_cmd([*FFMPEG_FORCE, "-i", raw_audio, "-vn", "-map", "0:a:0", "-c:a", "copy", archive], log=item.log)
        elif remote:
            yt_args = ["--ignore-config", "--no-playlist"]
            if audio_only:
                yt_args.extend(["-f", "bestaudio/best", "--remux-video", "mka"])
            else:
                yt_args.extend(["--config-locations", archive_conf_path()])
            yt_args.extend(["-o", str(archive.with_suffix("")).replace("%", "%%") + ".%(ext)s", "--", source])
            run_ytdlp(config, yt_args, log=item.log)
        else:
            cmd = [*FFMPEG_FORCE, "-i", source, "-map", "0:a:0" if audio_only else "0"]
            if audio_only:
                cmd.append("-vn")
            cmd.extend(["-c", "copy", archive])
            run_cmd(cmd, log=item.log)

    info = verify_archive(archive, no_subtitles=True, audio_only=audio_only, log=item.log)
    if not remote:
        same_media(Path(source), archive, acquisition=True, deep=True)
    duration = float(info["format"]["duration"])
    require(math.isfinite(duration) and duration > 0, "Invalid archive duration")
    raw_meta["duration"] = duration
    atomic_write_json(meta_path, compact_metadata(raw_meta))
    item.record(meta_path)

    # Embed Podcasting 2.0 chapters when provided.
    if feed_episode and feed_episode.get("chapters_url"):
        try:
            chapters_json = json.loads(fetch_text(feed_episode["chapters_url"])[0])
            raw_ch = chapters_json.get("chapters") or []
            norm_ch = []
            for idx, ch in enumerate(raw_ch):
                s_sec = float(ch.get("startTime", 0))
                e_sec = float(raw_ch[idx + 1].get("startTime", duration)) if idx + 1 < len(raw_ch) else duration
                norm_ch.append({"title": str(ch.get("title") or f"Chapter {idx + 1}"), "start_sec": max(0.0, s_sec), "end_sec": max(s_sec + 0.001, e_sec)})
            if norm_ch:
                embed_chapters(archive, norm_ch, log=item.log)
        except Exception as exc:
            item.add_warning(f"Podcast chapters skipped: {exc}")

    # Conference session init skips full-session transcript by default.
    if skip_transcript:
        raw_sub_path: Path | None = None
        if subtitles:
            p = safe_path(subtitles)
            cues = load_cues(p, temp_srt=work_dir / f"{ident}.from-vtt.srt", log=item.log)
            raw_sub_path = out_dir / f"{ident}.session.srt"
            atomic_write_text(raw_sub_path, render_srt(cues))
            item.record(raw_sub_path)
        item.record(archive)
        entry = {
            "id": ident,
            "kind": "podcast" if audio_only else "video",
            "source": source,
            "title": raw_meta.get("title") or ident,
            "duration": duration,
            "archive": item.rel(archive),
            "metadata_file": item.rel(meta_path),
            "session_subtitles": item.rel(raw_sub_path) if raw_sub_path else None,
            "diarized": False,
            "speakers": [],
            "ready": True,
        }
        item.upsert_source(entry)
        if not item.data.get("metadata"):
            item.data["metadata"] = compact_metadata(raw_meta)
        else:
            item.data["metadata"].setdefault("duration", duration)
        if raw_meta.get("title") and item.data.get("title") == item.slug.replace("-", " ").title():
            item.data["title"] = raw_meta["title"]
        item.data["ready"] = True
        item.save()
        return entry

    # Obtain subtitles / transcript.
    wav_path: Path | None = None
    asr_meta: dict = {}
    if subtitles:
        p = safe_path(subtitles)
        require(p.suffix.lower() in (".srt", ".vtt", ".json3", ".json"), "Supported sidecars: .srt, .vtt, .json3, .json")
        cues = load_cues(p, temp_srt=work_dir / f"{ident}.from-vtt.srt", log=item.log)
    elif feed_episode and feed_episode.get("transcripts"):
        tr = pick_feed_transcript(feed_episode["transcripts"])
        assert tr is not None
        tr_text, _ = fetch_text(tr["url"])
        raw_tr = work_dir / f"{ident}.feed{transcript_ext(tr)}"
        atomic_write_text(raw_tr, tr_text)
        cues = load_cues(raw_tr, temp_srt=work_dir / f"{ident}.from-vtt.srt", log=item.log)
    else:
        streams = ffprobe_info(archive)["streams"]
        text_tracks = [s for s in streams if s.get("codec_name") in ("subrip", "webvtt", "ass", "ssa", "mov_text", "text")]
        if subtitle_stream is not None:
            tracks = [s for s in text_tracks if s["index"] == subtitle_stream]
            require(tracks, "Requested subtitle stream is not a usable text track")
        else:
            langs = {lang, "eng"} if lang == "en" else {lang}
            tracks = [s for s in text_tracks if s.get("tags", {}).get("language") in langs]
            if not tracks and len(text_tracks) == 1 and text_tracks[0].get("tags", {}).get("language", "und") == "und":
                tracks = text_tracks
            require(len(tracks) <= 1 and (tracks or not text_tracks), "Ambiguous text subtitles; choose --subtitle-stream INDEX or --subtitles FILE")
        if tracks:
            idx = tracks[0]["index"]
            emb_srt = work_dir / f"{ident}.embedded.srt"
            run_cmd([*FFMPEG_FORCE, "-i", archive, "-map", f"0:{idx}", emb_srt], log=item.log)
            cues = parse_srt(emb_srt.read_text(encoding="utf-8-sig"))
        else:
            downloaded = None
            if remote and feed_episode is None and not (audio_only and urlparse(source).path.lower().endswith(tuple(AUDIO_EXTS))):
                downloaded = _download_online_subtitles(
                    config,
                    source,
                    ident,
                    work_dir,
                    lang,
                    extractor=str(raw_meta.get("extractor", "")),
                    source_subtitles_checked=source_subtitles_checked,
                    log=item.log,
                )
            if downloaded is not None:
                cues = load_cues(downloaded, temp_srt=work_dir / f"{ident}.from-vtt.srt", log=item.log)
            else:
                wav_path = extract_wav(archive, work_dir / f"{ident}.wav", log=item.log)
                cues, asr_meta = transcribe_audio(
                    wav_path,
                    work_dir / f"{ident}.asr.srt",
                    config,
                    language=lang,
                    model_path=Path(model) if model else config.whisper_model,
                    tinydiarize=(diarize_mode == "tinydiarize"),
                    log=item.log,
                )
                item.add_warning("ASR is uncorrected; verify names, technical terms, and quotations against primary sources.")

    require(cues[-1].end_ms <= int(duration * 1000) + 1500, "Subtitle timing exceeds archive duration")

    # Apply diarization when requested/available and not already diarized.
    cues, diarizer_used, diar_path = _apply_diarization(
        cues,
        archive,
        work_dir,
        config,
        ident=ident,
        diarize=diarize_mode,
        num_speakers=num_speakers,
        wav_path=wav_path,
        out_dir=out_dir,
        item=item,
        log=item.log,
    )

    srt_out = out_dir / f"{ident}.srt"
    txt_out = out_dir / f"{ident}.transcript.txt"
    atomic_write_text(srt_out, render_srt(cues))
    atomic_write_text(txt_out, format_transcript(cues, group_paragraphs=group_transcript))
    sub_index = embed_subtitles_verified(archive, srt_out, cues, audio_only=audio_only, log=item.log)

    item.record(archive)
    item.record(srt_out)
    item.record(txt_out)
    if diar_path is not None:
        item.record(diar_path)

    diarized, speakers = detect_diarization(cues)
    entry = {
        "id": ident,
        "kind": "podcast" if audio_only else "video",
        "source": source,
        "title": raw_meta.get("title") or ident,
        "duration": duration,
        "archive": item.rel(archive),
        "subtitles": item.rel(srt_out),
        "subtitle_index": sub_index,
        "transcript": item.rel(txt_out),
        "metadata_file": item.rel(meta_path),
        "diarization": item.rel(diar_path) if diar_path else None,
        "diarized": diarized,
        "diarizer": diarizer_used,
        "speakers": speakers,
        "word_count": len(txt_out.read_text(encoding="utf-8").split()),
        "asr": asr_meta or None,
        "ready": True,
    }
    item.upsert_source(entry)
    if subdir is None:
        item.data["metadata"] = compact_metadata(raw_meta)
        if raw_meta.get("title") and item.data.get("title") == item.slug.replace("-", " ").title():
            item.data["title"] = raw_meta["title"]
    item.data["ready"] = True
    item.save()
    return entry


def _select_media_source(item: Item, source_id: str | None) -> dict:
    src = item.find_source(source_id) if source_id else item.primary_media_source()
    require(src is not None and src.get("archive"), f"No media archive found in {item.directory}")
    assert src is not None
    return src


def retranscribe_item(
    directory: Path,
    config: Config,
    *,
    source_id: str | None = None,
    language: str | None = None,
    model: str | Path | None = None,
    diarize: str | None = None,
    num_speakers: int | None = None,
) -> dict:
    """Run or re-run ASR and diarization on an existing item's media archive."""
    with Item.open(directory, readonly=False) as item:
        src = _select_media_source(item, source_id)
        ident = src["id"]
        archive = item.resolve(src["archive"])
        out_dir = archive.parent
        lang = language or config.language
        diarize_mode = diarize or config.diarize_backend
        audio_only = archive.suffix == ".mka"

        wav_path = extract_wav(archive, item.work_dir / f"{ident}.wav", log=item.log)
        existing_srt = item.resolve(src["subtitles"]) if src.get("subtitles") else None
        if existing_srt and existing_srt.is_file():
            cues = parse_srt(existing_srt.read_text(encoding="utf-8-sig"))
        else:
            cues, asr_meta = transcribe_audio(
                wav_path,
                item.work_dir / f"{ident}.asr.srt",
                config,
                language=lang,
                model_path=Path(model) if model else config.whisper_model,
                tinydiarize=(diarize_mode == "tinydiarize"),
                log=item.log,
            )
            src["asr"] = asr_meta

        cues, diarizer_used, diar_path = _apply_diarization(
            cues,
            archive,
            item.work_dir,
            config,
            ident=ident,
            diarize=diarize_mode,
            num_speakers=num_speakers,
            wav_path=wav_path,
            out_dir=out_dir,
            item=item,
            log=item.log,
        )
        srt_out = out_dir / f"{ident}.srt"
        txt_out = out_dir / f"{ident}.transcript.txt"
        atomic_write_text(srt_out, render_srt(cues))
        atomic_write_text(txt_out, format_transcript(cues, group_paragraphs=True))
        sub_index = embed_subtitles_verified(archive, srt_out, cues, audio_only=audio_only, log=item.log)

        item.record(archive)
        item.record(srt_out)
        item.record(txt_out)
        if diar_path is not None:
            item.record(diar_path)
            src["diarization"] = item.rel(diar_path)

        diarized, speakers = detect_diarization(cues)
        src.update(
            subtitles=item.rel(srt_out),
            subtitle_index=sub_index,
            transcript=item.rel(txt_out),
            diarized=diarized,
            diarizer=diarizer_used,
            speakers=speakers,
            word_count=len(txt_out.read_text(encoding="utf-8").split()),
        )
        item.data["ready"] = True
        item.save()
        return {"status": "ok", "directory": str(item.directory), "source": src}


def relabel_item_speakers(directory: Path, mapping: dict[str, str], *, source_id: str | None = None) -> dict:
    """Replace generic speaker IDs across SRT, transcript, embedded archive subtitles, and manifest."""
    require(mapping, "Provide at least one SPEAKER_ID=Name mapping")
    with Item.open(directory, readonly=False) as item:
        src = _select_media_source(item, source_id)
        require(src.get("subtitles"), "Media source has no subtitles to relabel")
        srt_path = item.resolve(src["subtitles"])
        txt_path = item.resolve(src["transcript"])
        archive = item.resolve(src["archive"])

        updated = relabel_cues(parse_srt(srt_path.read_text(encoding="utf-8-sig")), mapping)
        atomic_write_text(srt_path, render_srt(updated))
        atomic_write_text(txt_path, format_transcript(updated, group_paragraphs=True))
        sub_index = embed_subtitles_verified(archive, srt_path, updated, audio_only=(archive.suffix == ".mka"), log=item.log)

        item.record(archive)
        item.record(srt_path)
        item.record(txt_path)
        diarized, speakers = detect_diarization(updated)
        src.update(subtitle_index=sub_index, diarized=diarized, speakers=speakers)
        item.save()
        return {"status": "ok", "directory": str(item.directory), "speakers": speakers, "diarized": diarized}
