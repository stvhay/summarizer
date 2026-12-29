"""Unified media engine: yt-dlp nightly, ffprobe, packet verification, chapters, subtitles, ASR, diarization."""

from __future__ import annotations

from collections.abc import Callable
import copy
import hashlib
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
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
import uuid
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
    atomic_write_bytes,
    atomic_write_json,
    atomic_write_text,
    download_url,
    fetch_text,
    format_date,
    host_matches,
    is_http_url,
    is_secret_url,
    require,
    run_cmd,
    safe_path,
    sanitize_public_url,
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
    validate_speaker_name,
)

YTDLP_NIGHTLY_FROM = (
    "yt-dlp[default] @ https://github.com/yt-dlp/yt-dlp-nightly-builds/releases/latest/download/yt-dlp.tar.gz"
)
_COMPACT_META_KEYS = (
    "id", "title", "uploader", "uploader_url", "channel", "channel_url",
    "upload_date", "release_date", "duration", "extractor", "webpage_url",
    "original_filename", "sha256", "speaker", "show", "date", "source_url", "source_type",
)
_BLOCKED_ENCLOSURE_EXTS = {".m3u", ".m3u8", ".pls", ".asx", ".xspf", ".txt", ".html", ".htm", ".xml", ".rss", ".json"}
_PODCAST_FORMAT_WHITELIST = "mp3,aac,mov,mp4,m4a,3gp,3g2,mj2,ogg,opus,flac,wav,matroska,webm"
_TEXT_SUB_CODECS = {"subrip", "webvtt", "ass", "ssa", "mov_text", "text"}


def archive_conf_path() -> Path:
    """Return filesystem path to bundled `summarizer/data/archive.conf`."""
    with resources.as_file(resources.files("summarizer.data").joinpath("archive.conf")) as p:
        return Path(p)


def compact_metadata(raw: dict) -> dict:
    """Retain durable, sanitized metadata fields without private URLs or secrets."""
    out: dict = {}
    for key in _COMPACT_META_KEYS:
        val = raw.get(key)
        if val is None:
            continue
        if key in ("webpage_url", "source_url", "uploader_url", "channel_url"):
            cleaned = sanitize_public_url(str(val))
            if cleaned:
                out[key] = cleaned
        else:
            out[key] = val
    return out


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
    """Probe container format, streams, and chapters via ffprobe JSON output."""
    return json.loads(
        run_cmd(["ffprobe", "-v", "error", "-show_format", "-show_streams", "-show_chapters", "-of", "json", path], log=log)
    )


def packet_hash(path: Path, index: int, *, timing: bool = True) -> str:
    """Hash one stream's packets in O(1) memory, ignoring container side-data columns."""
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
    count = 0
    assert proc.stdout is not None and proc.stderr is not None
    try:
        for line in proc.stdout:
            cols = line.rstrip(b"\r\n").split(b",")[:field_count]
            if cols and any(cols):
                digest.update(b",".join(cols) + b"\n")
                count += 1
        stderr = proc.stderr.read()
        code = proc.wait()
    finally:
        proc.stdout.close()
        proc.stderr.close()
    require(code == 0, f"Command failed (ffprobe); {stderr.decode(errors='replace')[-2000:]}")
    require(count > 0, f"No packets found for stream {index} in {path}")
    return digest.hexdigest()


def _record_packet_hashes(archive: Path) -> dict[str, str]:
    info = ffprobe_info(archive)
    return {str(s["index"]): packet_hash(archive, int(s["index"]), timing=True) for s in info.get("streams", [])}


def same_media(
    original: Path,
    candidate: Path,
    *,
    acquisition: bool = False,
    audio_only: bool = False,
    deep: bool = True,
) -> None:
    """Verify two containers preserve duration and selected media streams' properties & packets."""
    before, after = ffprobe_info(original), ffprobe_info(candidate)
    tolerance = 1.0 if acquisition else (0.15 if original.suffix == ".mka" else 0.05)
    dur_before = float(before["format"]["duration"])
    dur_after = float(after["format"]["duration"])
    require(abs(dur_before - dur_after) <= tolerance, "Archive duration changed")

    if audio_only:
        old_streams = [s for s in before["streams"] if s.get("codec_type") == "audio"][:1]
        new_streams = [s for s in after["streams"] if s.get("codec_type") == "audio"][:1]
    else:
        old_streams = [s for s in before["streams"] if s.get("codec_type") in ("video", "audio") and not s.get("disposition", {}).get("attached_pic")]
        new_streams = [s for s in after["streams"] if s.get("codec_type") in ("video", "audio") and not s.get("disposition", {}).get("attached_pic")]
        if not old_streams:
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
    """Embed/replace chapter markers (`[{title, start_sec, end_sec}]`) without re-encoding."""
    require(chapters, "No chapters to embed")
    expected_titles = [str(ch["title"]) for ch in chapters]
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
        title = str(ch["title"]).replace("\n", " ").replace("\\", "\\\\").replace("=", r"\=").replace(";", r"\;")
        lines.extend(["[CHAPTER]", "TIMEBASE=1/1000", f"START={s_ms}", f"END={e_ms}", f"title={title}"])
    meta_path = archive.parent / ".tmp-chapters.ffmeta"
    candidate = archive.parent / f".tmp-ch-{archive.name}"
    atomic_write_text(meta_path, "\n".join(lines) + "\n")
    try:
        # `-map_chapters 1` replaces any obsolete chapters while `-map_metadata 0` keeps original tags.
        run_cmd(
            [*FFMPEG_FORCE, "-i", archive, "-i", meta_path, "-map", "0", "-map_metadata", "0", "-map_chapters", "1", "-c", "copy", candidate],
            log=log,
        )
        same_media(archive, candidate, audio_only=(archive.suffix == ".mka"), deep=True)
        got = [c.get("tags", {}).get("title") for c in ffprobe_info(candidate).get("chapters", [])]
        require(got == expected_titles, f"Embedded chapter titles mismatch: {got} != {expected_titles}")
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
) -> tuple[int, dict[str, str]]:
    """Losslessly embed/replace SRT subtitles, verifying A/V packet hashes, cues, and computing hashes before swap."""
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
        same_media(archive, candidate, audio_only=audio_only, deep=True)
        sub_streams = [s["index"] for s in info["streams"] if s.get("codec_type") == "subtitle"]
        require(sub_streams, "Embedded subtitle stream missing in candidate archive")
        sub_index = sub_streams[-1]
        require(embedded_cues(candidate, sub_index) == cues, "Embedded subtitle text/timing differs")
        hashes = _record_packet_hashes(candidate)
        os.replace(candidate, archive)
        return sub_index, hashes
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
    force: bool = False,
    log: Path | None,
) -> tuple[list[Cue], str | None, Path | None]:
    original_cues = cues
    already, _ = detect_diarization(cues)
    if already and not force:
        return cues, "source", None
    if diarize == "off":
        return cues, None, None
    work_cues = [Cue(c.start_ms, c.end_ms, c.text, None) for c in cues] if (force and already) else cues
    if any("[SPEAKER_TURN]" in c.text for c in work_cues):
        tdrz = parse_tinydiarize_cues(work_cues)
        if detect_diarization(tdrz)[0]:
            return tdrz, "tinydiarize", None
    if diarize == "tinydiarize":
        return (original_cues, "source", None) if already else (cues, None, None)
    if wav_path is None or not wav_path.is_file():
        wav_path = extract_wav(archive, work_dir / f"{ident}.wav", log=log)
    segments = diarize_audio(wav_path, config, backend=diarize, num_speakers=num_speakers, log=log)
    if not segments:
        if already:
            item.add_warning("Replacement diarization returned no segments; existing speaker labels preserved.")
            return original_cues, "source", None
        if diarize == "auto":
            item.add_warning(
                "Audio is not diarized and local diarization models are absent; "
                "run `summarizer models fetch diarize` then `summarizer transcribe`."
            )
        return cues, None, None
    diar_path = work_dir / f"{ident}.diarization.staged.json"
    atomic_write_json(diar_path, [{"start_ms": s.start_ms, "end_ms": s.end_ms, "speaker": s.speaker} for s in segments])
    return align_speakers(work_cues, segments), "sherpa-onnx", diar_path


def _finalize_media_transcript(
    item: Item,
    archive: Path,
    cues: list[Cue],
    *,
    ident: str,
    out_dir: Path,
    group_transcript: bool = True,
    staged_diar: Path | None = None,
    diar_out: Path | None = None,
    on_commit: Callable[[Path, Path, int, dict[str, str]], None] | None = None,
) -> tuple[Path, Path, int, dict[str, str]]:
    """Stage SRT/transcript/diarization/archive, verify hashes, and roll back safely through manifest save."""
    work_dir = item.ensure_work_dir()
    staged_srt = work_dir / f"{ident}.staged.srt"
    srt_text = render_srt(cues)
    atomic_write_text(staged_srt, srt_text)
    roundtripped = parse_srt(staged_srt.read_text(encoding="utf-8-sig"))
    require(
        [(c.start_ms, c.end_ms, c.text, c.speaker) for c in roundtripped]
        == [(c.start_ms, c.end_ms, c.text, c.speaker) for c in cues],
        "Subtitle serialization round-trip changed speaker or cue content",
    )
    txt_text = format_transcript(roundtripped, group_paragraphs=group_transcript)
    tx_id = uuid.uuid4().hex[:8]
    srt_out = out_dir / f"{ident}.srt"
    txt_out = out_dir / f"{ident}.transcript.txt"
    tmp_srt = out_dir / f".tmp-{ident}-{tx_id}.srt"
    tmp_txt = out_dir / f".tmp-{ident}-{tx_id}.transcript.txt"
    if staged_diar is not None and diar_out is None:
        diar_out = out_dir / f"{ident}.diarization.json"
    elif staged_diar is None:
        diar_out = None
    tmp_diar = (out_dir / f".tmp-{ident}-{tx_id}.diarization.json") if diar_out is not None else None
    prev_data = copy.deepcopy(item.data)
    targets: list[tuple[Path, Path]] = [
        (archive, out_dir / f".bak-{ident}-{tx_id}{archive.suffix}"),
        (srt_out, out_dir / f".bak-{ident}-{tx_id}.srt"),
        (txt_out, out_dir / f".bak-{ident}-{tx_id}.transcript.txt"),
    ]
    if diar_out is not None:
        targets.append((diar_out, out_dir / f".bak-{ident}-{tx_id}.diarization.json"))
    existed: dict[Path, bool] = {}
    created_backups: set[Path] = set()
    unrestored: set[Path] = set()
    try:
        atomic_write_text(tmp_srt, srt_text)
        atomic_write_text(tmp_txt, txt_text)
        if staged_diar is not None and tmp_diar is not None:
            atomic_write_bytes(tmp_diar, staged_diar.read_bytes())
        for target, bak in targets:
            existed[target] = target.is_file()
            if existed[target]:
                try:
                    os.link(target, bak)
                except OSError:
                    shutil.copy2(target, bak)
                created_backups.add(bak)
        sub_index, hashes = embed_subtitles_verified(
            archive, staged_srt, roundtripped, audio_only=(archive.suffix == ".mka"), log=item.log
        )
        os.replace(tmp_srt, srt_out)
        os.replace(tmp_txt, txt_out)
        if diar_out is not None and tmp_diar is not None:
            os.replace(tmp_diar, diar_out)
        item.record(archive)
        item.record(srt_out)
        item.record(txt_out)
        if diar_out is not None:
            item.record(diar_out)
        if on_commit is not None:
            on_commit(srt_out, txt_out, sub_index, hashes)
    except BaseException as exc:
        # Mark every backup created by this tx as retained before restoring so interrupts never delete them.
        unrestored.update(created_backups)
        for target, bak in targets:
            if target not in existed:
                continue
            try:
                if existed[target] and bak in created_backups and bak.is_file():
                    os.replace(bak, target)
                    unrestored.discard(bak)
                elif not existed[target]:
                    target.unlink(missing_ok=True)
            except OSError:
                pass
        item.data = prev_data
        if unrestored:
            exc.add_note(f"Retained recovery backup(s): {', '.join(str(p) for p in sorted(unrestored))}")
        raise
    finally:
        tmp_srt.unlink(missing_ok=True)
        tmp_txt.unlink(missing_ok=True)
        if tmp_diar is not None:
            tmp_diar.unlink(missing_ok=True)
        for bak in created_backups:
            if bak not in unrestored:
                bak.unlink(missing_ok=True)
    return srt_out, txt_out, sub_index, hashes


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


def _select_text_track(streams: list[dict], *, language: str, subtitle_stream: int | None) -> list[dict]:
    text_tracks = [s for s in streams if s.get("codec_name") in _TEXT_SUB_CODECS]
    if subtitle_stream is not None:
        tracks = [s for s in text_tracks if s["index"] == subtitle_stream]
        require(tracks, "Requested subtitle stream is not a usable text track")
        return tracks
    langs = {language, "eng"} if language == "en" else {language}
    tracks = [s for s in text_tracks if s.get("tags", {}).get("language") in langs]
    if not tracks and len(text_tracks) == 1 and text_tracks[0].get("tags", {}).get("language", "und") == "und":
        tracks = text_tracks
    require(len(tracks) <= 1 and (tracks or not text_tracks), "Ambiguous text subtitles; choose --subtitle-stream INDEX or --subtitles FILE")
    return tracks


def _recorded_sha256(item: Item, rel_path: str | None) -> str | None:
    if not rel_path:
        return None
    rec = item.data.get("files", {}).get(rel_path)
    if isinstance(rec, dict):
        sha = rec.get("sha256")
        return sha if isinstance(sha, str) and sha else None
    return rec if isinstance(rec, str) and rec else None


def _expected_archive_sha256(item: Item, src: dict) -> str | None:
    canonical = _recorded_sha256(item, src.get("archive"))
    if canonical is not None:
        return canonical
    legacy = src.get("archive_sha256")
    return legacy if isinstance(legacy, str) and legacy else None


def canonical_source_digest(source: str) -> str:
    """Compute a stable SHA-256 prefix for HTTP(S) URLs or normalized local file paths."""
    if is_http_url(source):
        return sha256_text(source.strip(), 32)
    return sha256_text(str(safe_path(source)), 32)


def normalize_episode_guid(feed_episode: dict) -> str:
    """Return raw non-URL GUID, or SHA-256 digest when derived from an enclosure/URL."""
    audio_url = str(feed_episode["audio_url"])
    raw_guid = str(feed_episode.get("guid") or "")
    if raw_guid and raw_guid != audio_url and not is_http_url(raw_guid):
        return raw_guid
    return "sha256:" + sha256_text(raw_guid or audio_url, 32)


def _legacy_url_candidates(source: str) -> set[str]:
    candidates = {source.strip()}
    pub = sanitize_public_url(source)
    if pub:
        candidates.add(pub)
        try:
            parsed = urlparse(pub)
            if parsed.query:
                q_plus = urlencode(parse_qsl(parsed.query, keep_blank_values=True))
                candidates.add(urlunparse((parsed.scheme, parsed.netloc, parsed.path, parsed.params, q_plus, parsed.fragment)))
        except ValueError:
            pass
    return candidates


def _legacy_url_matches(stored_src: str, source: str) -> bool:
    if is_secret_url(source):
        return stored_src == source.strip()
    return stored_src in _legacy_url_candidates(source)


def source_matches_identity(
    entry: dict,
    *,
    source: str,
    source_digest: str,
    feed_digest: str | None = None,
    episode_guid: str | None = None,
    src_sha256: str | None = None,
) -> bool:
    """Return True if an existing manifest source entry represents the same underlying source."""
    if episode_guid is not None:
        if entry.get("episode_guid") != episode_guid:
            return False
        if entry.get("feed_digest") is not None:
            return entry["feed_digest"] == feed_digest
        if entry.get("source_digest") is not None:
            if entry["source_digest"] == feed_digest:
                return True
            if not is_http_url(source) and entry["source_digest"] == sha256_text(source.strip(), 32):
                return True
            return False
        stored_src = entry.get("source")
        if isinstance(stored_src, str) and is_http_url(stored_src):
            return _legacy_url_matches(stored_src, source)
        return False
    if src_sha256 is not None:
        return entry.get("source_sha256") == src_sha256 or entry.get("sha256") == src_sha256
    if entry.get("source_digest") is not None:
        return entry["source_digest"] == source_digest
    stored = entry.get("source")
    return isinstance(stored, str) and bool(stored) and _legacy_url_matches(stored, source)


def find_matching_source(
    item: Item,
    *,
    source: str,
    source_digest: str,
    feed_digest: str | None = None,
    episode_guid: str | None = None,
    src_sha256: str | None = None,
    source_id: str | None = None,
) -> dict | None:
    """Return the first existing manifest source matching identity (and optional ID)."""
    for prev in item.data.get("sources", []):
        if source_matches_identity(
            prev,
            source=source,
            source_digest=source_digest,
            feed_digest=feed_digest,
            episode_guid=episode_guid,
            src_sha256=src_sha256,
        ) and (source_id is None or prev.get("id") == source_id):
            return prev
    return None


def _enforce_source_identity(
    item: Item,
    ident: str,
    *,
    source: str,
    source_digest: str,
    feed_digest: str | None = None,
    episode_guid: str | None = None,
    src_sha256: str | None = None,
) -> dict | None:
    """Prevent reusing an existing source ID for a different URL, episode GUID, or file hash."""
    existing = item.find_source(source_id=ident)
    if existing is None:
        return None
    same_origin = source_matches_identity(
        existing,
        source=source,
        source_digest=source_digest,
        feed_digest=feed_digest,
        episode_guid=episode_guid,
        src_sha256=src_sha256,
    )
    require(same_origin, f"Source ID '{ident}' already belongs to a different source; pick a unique --id")
    return existing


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
    """Acquire video (.mkv) or audio (.mka) into `item`, verifying streams, subtitles, and diarization."""
    lang = language or config.language
    require(re.fullmatch(r"[a-z]{2,3}(?:-[A-Za-z0-9]+)*", lang), f"Invalid language: {lang}")
    diarize_mode = diarize or config.diarize_backend
    ext = ".mka" if audio_only else ".mkv"
    out_dir = item.resolve(subdir) if subdir else item.directory
    out_dir.mkdir(parents=True, exist_ok=True)
    work_dir = item.ensure_work_dir()

    remote = is_http_url(source)
    audio_url = source
    episode_guid: str | None = None
    src_sha256: str | None = None
    feed_digest: str | None = canonical_source_digest(source) if feed_episode is not None else None

    if feed_episode is not None:
        audio_url = feed_episode["audio_url"]
        episode_guid = normalize_episode_guid(feed_episode)
        raw_guid = str(feed_episode.get("guid") or "")
        matched_id: str | None = None
        if source_id is None:
            assert feed_digest is not None
            matched = find_matching_source(
                item,
                source=source,
                source_digest=feed_digest,
                feed_digest=feed_digest,
                episode_guid=episode_guid,
            )
            if matched is not None:
                matched_id = matched["id"]
        if source_id is not None or matched_id is not None:
            ident = validate_id(source_id or matched_id or "ep")
        elif not episode_guid.startswith("sha256:"):
            slug_part = re.sub(r"[^A-Za-z0-9_-]+", "-", raw_guid).strip("-")[:24] or "ep"
            ident = validate_id(f"{slug_part}-{sha256_text(f'{feed_digest}:{raw_guid}', 8)}")
        else:
            key = raw_guid or audio_url
            ident = validate_id(f"ep-{sha256_text(f'{feed_digest}:{key}', 12)}")
        public_page = sanitize_public_url(feed_episode.get("link"))
        raw_meta = {
            "id": ident,
            "title": title or feed_episode["title"],
            "show": show or (feed_info or {}).get("show"),
            "uploader": author or (feed_info or {}).get("author"),
            "date": format_date(date or feed_episode.get("date")),
            "webpage_url": public_page,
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
            "webpage_url": sanitize_public_url(source),
            "source_type": "podcast",
        }
    elif remote:
        # Never log raw `--dump-json` output (it can contain signed media URLs or auth headers).
        yt_meta = json.loads(run_ytdlp(config, ["--ignore-config", "--no-playlist", "--dump-json", "--no-download", "--", source], log=None))
        ident = validate_id(source_id or yt_meta["id"])
        raw_meta = {
            **yt_meta,
            "id": ident,
            "title": title or yt_meta.get("title") or ident,
            "speaker": author or yt_meta.get("speaker"),
            "show": show or yt_meta.get("series"),
            "date": format_date(date or yt_meta.get("upload_date")),
            "webpage_url": sanitize_public_url(yt_meta.get("webpage_url") or source),
            "source_type": "podcast" if audio_only else item.kind,
        }
    else:
        src_path = safe_path(source)
        require(src_path.is_file(), f"Media file not found: {src_path}")
        src_sha256 = sha256_file(src_path)
        ident = validate_id(source_id or (("pod-" if audio_only else "local-") + src_sha256[:16]))
        probe = ffprobe_info(src_path, log=item.log)
        raw_meta = {
            "id": ident,
            "original_filename": src_path.name,
            "sha256": src_sha256,
            "title": title or src_path.stem,
            "speaker": author,
            "show": show,
            "date": format_date(date),
            "duration": float(probe["format"]["duration"]),
            "source_type": "podcast" if audio_only else item.kind,
        }
        source = str(src_path)

    source_digest = canonical_source_digest(source)
    existing = _enforce_source_identity(
        item,
        ident,
        source=source,
        source_digest=source_digest,
        feed_digest=feed_digest,
        episode_guid=episode_guid,
        src_sha256=src_sha256,
    )
    if existing and existing.get("ready") and existing.get("archive") and item.resolve(existing["archive"]).is_file():
        if skip_transcript or existing.get("transcript"):
            return existing

    # Pre-extract text subtitles from local video containers (e.g. MP4 mov_text) before Matroska remux.
    preextracted_cues: list[Cue] | None = None
    src_av_streams: list[dict] = []
    if not remote and not audio_only:
        src_streams = ffprobe_info(Path(source))["streams"]
        src_av_streams = [
            s for s in src_streams
            if s.get("codec_type") in ("video", "audio") and not s.get("disposition", {}).get("attached_pic")
        ]
        if not subtitles and not skip_transcript:
            tracks = _select_text_track(src_streams, language=lang, subtitle_stream=subtitle_stream)
            if tracks:
                emb_srt = work_dir / f"{ident}.embedded.srt"
                run_cmd([*FFMPEG_FORCE, "-i", source, "-map", f"0:{tracks[0]['index']}", emb_srt], log=item.log)
                preextracted_cues = parse_srt(emb_srt.read_text(encoding="utf-8-sig"))

    archive = out_dir / f"{ident}{ext}"
    meta_path = out_dir / f"{ident}.meta.json"
    # Refuse reusing unrecorded archive or metadata files; never delete pre-existing artifacts.
    require(not (existing is None and archive.exists()), f"Unrecorded archive already exists for source ID '{ident}': {archive}")
    require(not (existing is None and meta_path.exists()), f"Unrecorded metadata already exists for source ID '{ident}': {meta_path}")
    need_acquire = not archive.is_file()
    if archive.is_file() and existing is not None and existing.get("ready") is False:
        recorded_sha = _expected_archive_sha256(item, existing)
        if existing.get("archive_verified") is True and recorded_sha:
            try:
                if sha256_file(archive) == recorded_sha:
                    verify_archive(archive, no_subtitles=True, audio_only=audio_only)
                    need_acquire = False
                else:
                    need_acquire = True
            except Exception:
                need_acquire = True
        else:
            need_acquire = True
    stored_source = (sanitize_public_url(feed_episode.get("link")) or f"podcast:{ident}") if feed_episode is not None else (sanitize_public_url(source) if remote else source)
    if existing is None:
        prev_data_init = copy.deepcopy(item.data)
        created_meta = False
        try:
            atomic_write_json(meta_path, compact_metadata(raw_meta))
            created_meta = True
            item.record(meta_path)
            item.upsert_source({
                "id": ident,
                "kind": "podcast" if audio_only else "video",
                "source": stored_source,
                "source_digest": source_digest,
                "feed_digest": feed_digest,
                "episode_guid": episode_guid,
                "source_sha256": src_sha256,
                "archive": item.rel(archive),
                "archive_verified": False,
                "metadata_file": item.rel(meta_path),
                "ready": False,
            })
            item.save()
        except BaseException:
            if created_meta:
                meta_path.unlink(missing_ok=True)
            item.data = prev_data_init
            raise

    tmp_archive = out_dir / f".tmp-acq-{ident}{ext}"
    staged_archive: Path | None = None
    bak_arch: Path | None = None
    arch_bak_created = False
    arch_unrestored = False
    try:
        if need_acquire:
            for stale in out_dir.glob(f".tmp-acq-{ident}.*"):
                stale.unlink(missing_ok=True)
            if feed_episode is not None or (remote and audio_only and urlparse(audio_url).path.lower().endswith(tuple(AUDIO_EXTS))):
                enc_ext = Path(urlparse(audio_url).path).suffix.lower()
                require(enc_ext not in _BLOCKED_ENCLOSURE_EXTS, f"Refused non-audio podcast enclosure extension: {enc_ext}")
                safe_ext = enc_ext if enc_ext in AUDIO_EXTS else ".audio"
                raw_audio = work_dir / f"{ident}.enclosure{safe_ext}"
                download_url(audio_url, raw_audio)
                run_cmd(
                    [
                        *FFMPEG_FORCE,
                        "-protocol_whitelist", "file,pipe",
                        "-format_whitelist", _PODCAST_FORMAT_WHITELIST,
                        "-i", raw_audio,
                        "-vn", "-map", "0:a:0", "-c:a", "copy", tmp_archive,
                    ],
                    log=item.log,
                )
            elif remote:
                yt_args = ["--ignore-config", "--no-playlist"]
                if audio_only:
                    yt_args.extend(["-f", "bestaudio/best", "--remux-video", "mka"])
                else:
                    yt_args.extend(["--config-locations", archive_conf_path()])
                yt_args.extend(["-o", str(out_dir / f".tmp-acq-{ident}").replace("%", "%%") + ".%(ext)s", "--", source])
                run_ytdlp(config, yt_args, log=item.log)
            else:
                if audio_only:
                    cmd = [*FFMPEG_FORCE, "-i", source, "-vn", "-map", "0:a:0", "-c:a", "copy", tmp_archive]
                else:
                    # Preserve exact original A/V stream ordering (e.g. audio-first MP4/MKV) while dropping mov_text/attached_pic.
                    cmd = [*FFMPEG_FORCE, "-i", source]
                    for stream in src_av_streams:
                        cmd.extend(["-map", f"0:{stream['index']}"])
                    cmd.extend(["-map_metadata", "0", "-map_chapters", "0", "-c", "copy", tmp_archive])
                run_cmd(cmd, log=item.log)
            info = verify_archive(tmp_archive, no_subtitles=True, audio_only=audio_only, log=item.log)
            if not remote and feed_episode is None:
                same_media(Path(source), tmp_archive, acquisition=True, audio_only=audio_only, deep=True)
            staged_archive = tmp_archive
        else:
            info = verify_archive(archive, no_subtitles=True, audio_only=audio_only, log=item.log)
            if not remote and feed_episode is None:
                same_media(Path(source), archive, acquisition=True, audio_only=audio_only, deep=True)

        duration_raw = info.get("format", {}).get("duration")
        require(duration_raw is not None, "Invalid archive duration")
        duration = float(duration_raw)
        require(math.isfinite(duration) and duration > 0, "Invalid archive duration")
        raw_meta["duration"] = duration

        if feed_episode and feed_episode.get("chapters_url"):
            chap_archive = out_dir / f".tmp-acq-{ident}.chapters{ext}"
            try:
                chapters_json = json.loads(fetch_text(feed_episode["chapters_url"])[0])
                raw_ch = chapters_json.get("chapters") or []
                norm_ch = []
                for idx, ch in enumerate(raw_ch):
                    s_sec = float(ch.get("startTime", 0))
                    e_sec = float(raw_ch[idx + 1].get("startTime", duration)) if idx + 1 < len(raw_ch) else duration
                    norm_ch.append({"title": str(ch.get("title") or f"Chapter {idx + 1}"), "start_sec": max(0.0, s_sec), "end_sec": max(s_sec + 0.001, e_sec)})
                if norm_ch:
                    base_for_ch = staged_archive if staged_archive is not None else archive
                    shutil.copy2(base_for_ch, chap_archive)
                    embed_chapters(chap_archive, norm_ch, log=item.log)
                    ch_info = verify_archive(chap_archive, no_subtitles=True, audio_only=audio_only, log=item.log)
                    ch_dur_raw = ch_info.get("format", {}).get("duration")
                    require(ch_dur_raw is not None, "Invalid archive duration after chapter embedding")
                    ch_dur = float(ch_dur_raw)
                    require(math.isfinite(ch_dur) and ch_dur > 0, "Invalid archive duration after chapter embedding")
                    if staged_archive is not None:
                        os.replace(chap_archive, staged_archive)
                    else:
                        os.replace(chap_archive, tmp_archive)
                        staged_archive = tmp_archive
            except Exception as exc:
                item.add_warning(f"Podcast chapters skipped: {exc}")
            finally:
                chap_archive.unlink(missing_ok=True)

        # Atomically promote staged archive/chapters + finalized metadata + manifest record together.
        meta_existed = meta_path.is_file()
        prev_meta_bytes = meta_path.read_bytes() if meta_existed else None
        arch_existed = archive.is_file()
        prev_data_meta = copy.deepcopy(item.data)
        try:
            if staged_archive is not None:
                if arch_existed:
                    bak_arch = out_dir / f".bak-acq-{ident}-{uuid.uuid4().hex[:8]}{ext}"
                    try:
                        os.link(archive, bak_arch)
                    except OSError:
                        shutil.copy2(archive, bak_arch)
                    arch_bak_created = True
                os.replace(staged_archive, archive)
                staged_archive = None
            atomic_write_json(meta_path, compact_metadata(raw_meta))
            item.record(meta_path)
            item.record(archive)
            pending = item.find_source(source_id=ident)
            if pending is not None:
                pending.update(
                    archive_verified=True,
                    archive=item.rel(archive),
                    duration=duration,
                    metadata_file=item.rel(meta_path),
                )
                pending.pop("archive_sha256", None)
            item.save()
        except BaseException as exc:
            if arch_bak_created and bak_arch is not None:
                arch_unrestored = True
                try:
                    os.replace(bak_arch, archive)
                    arch_unrestored = False
                except OSError:
                    exc.add_note(f"Retained recovery backup: {bak_arch}")
            elif not arch_existed and bak_arch is None:
                archive.unlink(missing_ok=True)
            if meta_existed and prev_meta_bytes is not None:
                atomic_write_bytes(meta_path, prev_meta_bytes)
            elif not meta_existed:
                meta_path.unlink(missing_ok=True)
            item.data = prev_data_meta
            raise
    finally:
        for stale in out_dir.glob(f".tmp-acq-{ident}.*"):
            stale.unlink(missing_ok=True)
        if arch_bak_created and bak_arch is not None and not arch_unrestored:
            bak_arch.unlink(missing_ok=True)

    # Record clean public source reference (never raw feed URL with tokens).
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
            "source": stored_source,
            "source_digest": source_digest,
            "feed_digest": feed_digest,
            "episode_guid": episode_guid,
            "source_sha256": src_sha256,
            "title": raw_meta.get("title") or ident,
            "duration": duration,
            "archive": item.rel(archive),
            "archive_verified": True,
            "metadata_file": item.rel(meta_path),
            "session_subtitles": item.rel(raw_sub_path) if raw_sub_path else None,
            "packet_hashes": _record_packet_hashes(archive),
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

    wav_path: Path | None = None
    asr_meta: dict = {}
    if subtitles:
        p = safe_path(subtitles)
        require(p.suffix.lower() in (".srt", ".vtt", ".json3", ".json"), "Supported sidecars: .srt, .vtt, .json3, .json")
        cues = load_cues(p, temp_srt=work_dir / f"{ident}.from-vtt.srt", log=item.log)
    elif preextracted_cues is not None:
        cues = preextracted_cues
    elif feed_episode and feed_episode.get("transcripts"):
        tr = pick_feed_transcript(feed_episode["transcripts"])
        assert tr is not None
        tr_text, _ = fetch_text(tr["url"])
        raw_tr = work_dir / f"{ident}.feed{transcript_ext(tr)}"
        atomic_write_text(raw_tr, tr_text)
        cues = load_cues(raw_tr, temp_srt=work_dir / f"{ident}.from-vtt.srt", log=item.log)
    else:
        tracks = _select_text_track(ffprobe_info(archive)["streams"], language=lang, subtitle_stream=subtitle_stream)
        if tracks:
            emb_srt = work_dir / f"{ident}.embedded.srt"
            run_cmd([*FFMPEG_FORCE, "-i", archive, "-map", f"0:{tracks[0]['index']}", emb_srt], log=item.log)
            cues = parse_srt(emb_srt.read_text(encoding="utf-8-sig"))
        else:
            downloaded = None
            if remote and feed_episode is None and not (audio_only and urlparse(source).path.lower().endswith(tuple(AUDIO_EXTS))):
                downloaded = _download_online_subtitles(
                    config, source, ident, work_dir, lang,
                    extractor=str(raw_meta.get("extractor", "")),
                    source_subtitles_checked=source_subtitles_checked,
                    log=item.log,
                )
            if downloaded is not None:
                cues = load_cues(downloaded, temp_srt=work_dir / f"{ident}.from-vtt.srt", log=item.log)
            else:
                wav_path = extract_wav(archive, work_dir / f"{ident}.wav", log=item.log)
                cues, asr_meta = transcribe_audio(
                    wav_path, work_dir / f"{ident}.asr.srt", config,
                    language=lang, model_path=Path(model) if model else config.whisper_model,
                    tinydiarize=(diarize_mode == "tinydiarize"), log=item.log,
                )
                item.add_warning("ASR is uncorrected; verify names, technical terms, and quotations against primary sources.")

    require(cues[-1].end_ms <= int(duration * 1000) + 1500, "Subtitle timing exceeds archive duration")

    cues, diarizer_used, diar_path = _apply_diarization(
        cues, archive, work_dir, config, ident=ident, diarize=diarize_mode,
        num_speakers=num_speakers, wav_path=wav_path, out_dir=out_dir, item=item, log=item.log,
    )
    entry: dict = {}

    diar_target = out_dir / f"{ident}.diarization.json"

    def _commit_acquire(srt_out: Path, txt_out: Path, sub_index: int, packet_hashes: dict[str, str]) -> None:
        diar_rel = item.rel(diar_target) if diar_path is not None else None
        diarized, speakers = detect_diarization(cues)
        entry.clear()
        entry.update({
            "id": ident,
            "kind": "podcast" if audio_only else "video",
            "source": stored_source,
            "source_digest": source_digest,
            "feed_digest": feed_digest,
            "episode_guid": episode_guid,
            "source_sha256": src_sha256,
            "title": raw_meta.get("title") or ident,
            "duration": duration,
            "archive": item.rel(archive),
            "archive_verified": True,
            "subtitles": item.rel(srt_out),
            "subtitle_index": sub_index,
            "transcript": item.rel(txt_out),
            "metadata_file": item.rel(meta_path),
            "diarization": diar_rel,
            "packet_hashes": packet_hashes,
            "diarized": diarized,
            "diarizer": diarizer_used,
            "speakers": speakers,
            "word_count": len(txt_out.read_text(encoding="utf-8").split()),
            "asr": asr_meta or None,
            "ready": True,
        })
        item.upsert_source(entry)
        if subdir is None:
            item.data["metadata"] = compact_metadata(raw_meta)
            if raw_meta.get("title") and item.data.get("title") == item.slug.replace("-", " ").title():
                item.data["title"] = raw_meta["title"]
        item.data["ready"] = True
        item.save()

    _finalize_media_transcript(
        item,
        archive,
        cues,
        ident=ident,
        out_dir=out_dir,
        group_transcript=group_transcript,
        staged_diar=diar_path,
        diar_out=diar_target,
        on_commit=_commit_acquire,
    )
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
    reuse_transcript: bool = False,
) -> dict:
    """Run fresh ASR (or reuse existing SRT with `--reuse-transcript`) and diarization."""
    with Item.open(directory, readonly=False) as item:
        src = _select_media_source(item, source_id)
        ident = src["id"]
        archive = item.resolve(src["archive"])
        if src.get("ready") is False:
            recorded_sha = _expected_archive_sha256(item, src)
            require(
                src.get("archive_verified") is True and bool(recorded_sha),
                f"Cannot complete unverified pending source '{ident}'; re-run ingest or add first",
            )
            require(
                archive.is_file() and sha256_file(archive) == recorded_sha,
                f"Pending archive fingerprint mismatch for source '{ident}'; re-run ingest or add first",
            )
        out_dir = archive.parent
        work_dir = item.ensure_work_dir()
        lang = language or config.language
        diarize_mode = diarize or config.diarize_backend

        wav_path = extract_wav(archive, work_dir / f"{ident}.wav", log=item.log)
        existing_srt = item.resolve(src["subtitles"]) if src.get("subtitles") else None
        if reuse_transcript and existing_srt and existing_srt.is_file():
            cues = parse_srt(existing_srt.read_text(encoding="utf-8-sig"))
        else:
            cues, asr_meta = transcribe_audio(
                wav_path, work_dir / f"{ident}.asr.srt", config, language=lang,
                model_path=Path(model) if model else config.whisper_model,
                tinydiarize=(diarize_mode == "tinydiarize"), log=item.log,
            )
            src["asr"] = asr_meta

        cues, diarizer_used, diar_path = _apply_diarization(
            cues, archive, work_dir, config, ident=ident, diarize=diarize_mode,
            num_speakers=num_speakers, wav_path=wav_path, out_dir=out_dir, item=item,
            force=(diarize_mode != "off"), log=item.log,
        )

        diar_target = out_dir / f"{ident}.diarization.json"
        existing_diar_rel = src.get("diarization")
        if existing_diar_rel:
            shared_by_other = any(
                s.get("id") != ident and s.get("diarization") == existing_diar_rel
                for s in item.data.get("sources", [])
            )
            if not shared_by_other:
                diar_target = item.resolve(existing_diar_rel)

        def _commit_retranscribe(srt_out: Path, txt_out: Path, sub_index: int, packet_hashes: dict[str, str]) -> None:
            if diar_path is not None:
                src["diarization"] = item.rel(diar_target)
            diarized, speakers = detect_diarization(cues)
            src.update(
                subtitles=item.rel(srt_out),
                subtitle_index=sub_index,
                transcript=item.rel(txt_out),
                packet_hashes=packet_hashes,
                diarized=diarized,
                diarizer=diarizer_used,
                speakers=speakers,
                word_count=len(txt_out.read_text(encoding="utf-8").split()),
                archive_verified=True,
                ready=True,
            )
            src.pop("archive_sha256", None)
            if not src.get("duration"):
                src["duration"] = float(ffprobe_info(archive)["format"]["duration"])
            item.data["ready"] = True
            item.save()

        _finalize_media_transcript(
            item,
            archive,
            cues,
            ident=ident,
            out_dir=out_dir,
            group_transcript=True,
            staged_diar=diar_path,
            diar_out=diar_target,
            on_commit=_commit_retranscribe,
        )
        return {"status": "ok", "directory": str(item.directory), "source": src}


def relabel_item_speakers(directory: Path, mapping: dict[str, str], *, source_id: str | None = None) -> dict:
    """Validate speaker names, stage/verify embedding, and atomically update SRT, transcript, and manifest."""
    require(mapping, "Provide at least one SPEAKER_ID=Name mapping")
    validated_map = {k.strip(): validate_speaker_name(v) for k, v in mapping.items()}
    with Item.open(directory, readonly=False) as item:
        src = _select_media_source(item, source_id)
        require(src.get("subtitles"), "Media source has no subtitles to relabel")
        srt_path = item.resolve(src["subtitles"])
        archive = item.resolve(src["archive"])

        updated = relabel_cues(parse_srt(srt_path.read_text(encoding="utf-8-sig")), validated_map)

        def _commit_relabel(_srt_out: Path, _txt_out: Path, sub_index: int, packet_hashes: dict[str, str]) -> None:
            diarized, speakers = detect_diarization(updated)
            src.update(subtitle_index=sub_index, packet_hashes=packet_hashes, diarized=diarized, speakers=speakers)
            item.save()

        _finalize_media_transcript(
            item, archive, updated, ident=src["id"], out_dir=srt_path.parent, group_transcript=True, on_commit=_commit_relabel
        )
        return {"status": "ok", "directory": str(item.directory), "speakers": src["speakers"], "diarized": src["diarized"]}
