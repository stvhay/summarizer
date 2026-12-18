"""Podcast RSS/Atom ingestion, audio-only .mka archiving, speaker diarization, and speaker labeling."""

import email.utils
import json
import os
from pathlib import Path
import re
import shutil
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from .asr import (
    align_speakers,
    diarize_audio,
    parse_tinydiarize_cues,
    run_asr,
    save_diarization_segments,
)
from .config import Config
from .core import (
    FFMPEG,
    FFMPEG_FORCE,
    atomic_write_json,
    atomic_write_text,
    ffprobe_info,
    require,
    run_cmd,
    safe_path,
    sha256_file,
    stamp_ms,
)
from .media import (
    Work,
    embed_and_preserve_subtitles,
    find_manifest,
    initialize_work,
    run_ytdlp,
    verify_archive_file,
)
from .subtitles import Cue, detect_diarization, format_transcript, load_subtitle_cues, parse_srt, render_srt

PODCAST_NS = "https://podcastindex.org/namespace/1.0"
ITUNES_NS = "http://www.itunes.com/dtds/podcast-1.0.dtd"
ATOM_NS = "http://www.w3.org/2005/Atom"

AUDIO_EXTS = {".mp3", ".m4a", ".aac", ".opus", ".ogg", ".oga", ".wav", ".flac", ".mka", ".webm"}


def _fetch_bytes(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "summarizer/0.2 (+https://github.com/stvhay/summarizer)"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read()


def _parse_pub_date(raw: str | None) -> str | None:
    if not raw:
        return None
    text = raw.strip()
    if re.match(r"^\d{4}-\d{2}-\d{2}", text):
        return text[:10]
    try:
        dt = email.utils.parsedate_to_datetime(text)
        return dt.date().isoformat()
    except (TypeError, ValueError):
        return text


def _strip_ns(tag: str) -> str:
    return tag.split("}", 1)[-1].lower()


def parse_feed(xml_bytes: bytes, *, source_url: str = "") -> dict:
    """Parse RSS 2.0 or Atom podcast feed XML into structured show and episodes metadata."""
    root = ET.fromstring(xml_bytes)
    root_name = _strip_ns(root.tag)
    episodes: list[dict] = []

    if root_name == "rss" or root.find("channel") is not None:
        channel = root.find("channel")
        require(channel is not None, "Invalid RSS feed: missing <channel>")
        assert channel is not None
        show_title = (channel.findtext("title") or "").strip()
        show_link = (channel.findtext("link") or source_url).strip()
        show_author = (
            channel.findtext(f"{{{ITUNES_NS}}}author")
            or channel.findtext("managingEditor")
            or ""
        ).strip()

        for idx, item in enumerate(channel.findall("item")):
            enclosure = item.find("enclosure")
            audio_url = enclosure.attrib.get("url", "").strip() if enclosure is not None else ""
            audio_type = enclosure.attrib.get("type", "").strip() if enclosure is not None else ""
            transcripts = []
            for tr in item.findall(f"{{{PODCAST_NS}}}transcript"):
                t_url = tr.attrib.get("url", "").strip()
                if t_url:
                    transcripts.append({"url": t_url, "type": tr.attrib.get("type", "").strip()})
            chapters_el = item.find(f"{{{PODCAST_NS}}}chapters")
            chapters_url = chapters_el.attrib.get("url", "").strip() if chapters_el is not None else None
            episodes.append(
                {
                    "index": idx,
                    "title": (item.findtext("title") or f"Episode {idx + 1}").strip(),
                    "guid": (item.findtext("guid") or audio_url or f"ep-{idx}").strip(),
                    "link": (item.findtext("link") or "").strip(),
                    "date": _parse_pub_date(item.findtext("pubDate")),
                    "duration": (item.findtext(f"{{{ITUNES_NS}}}duration") or "").strip() or None,
                    "audio_url": audio_url,
                    "audio_type": audio_type,
                    "transcripts": transcripts,
                    "chapters_url": chapters_url,
                    "description": (item.findtext("description") or "").strip(),
                }
            )
    elif root_name == "feed":
        show_title = (root.findtext(f"{{{ATOM_NS}}}title") or root.findtext("title") or "").strip()
        show_author = (root.findtext(f"{{{ATOM_NS}}}author/{{{ATOM_NS}}}name") or "").strip()
        show_link = source_url
        for idx, entry in enumerate(root.findall(f"{{{ATOM_NS}}}entry") or root.findall("entry")):
            audio_url, audio_type = "", ""
            for link in entry.findall(f"{{{ATOM_NS}}}link") or entry.findall("link"):
                if link.attrib.get("rel") == "enclosure":
                    audio_url = link.attrib.get("href", "").strip()
                    audio_type = link.attrib.get("type", "").strip()
                    break
            episodes.append(
                {
                    "index": idx,
                    "title": (entry.findtext(f"{{{ATOM_NS}}}title") or entry.findtext("title") or f"Episode {idx + 1}").strip(),
                    "guid": (entry.findtext(f"{{{ATOM_NS}}}id") or entry.findtext("id") or f"ep-{idx}").strip(),
                    "link": "",
                    "date": _parse_pub_date(entry.findtext(f"{{{ATOM_NS}}}published") or entry.findtext("published")),
                    "duration": None,
                    "audio_url": audio_url,
                    "audio_type": audio_type,
                    "transcripts": [],
                    "chapters_url": None,
                    "description": "",
                }
            )
    else:
        require(False, f"Unsupported feed root tag: {root.tag}")

    return {"show": show_title, "author": show_author or None, "link": show_link or None, "episodes": episodes}


def _is_rss_source(source: str) -> bool:
    parsed = urllib.parse.urlparse(source)
    if parsed.scheme in ("http", "https"):
        path_lower = parsed.path.lower()
        return path_lower.endswith((".xml", ".rss", ".atom")) or "rss" in path_lower or "feed" in path_lower
    p = Path(source)
    return p.is_file() and p.suffix.lower() in (".xml", ".rss", ".atom")


def _looks_like_feed_bytes(data: bytes) -> bool:
    head = data.lstrip()[:200].decode("utf-8", errors="ignore").lower()
    return head.startswith("<?xml") or "<rss" in head or "<feed" in head


def list_episodes(source: str, *, limit: int = 15) -> dict:
    """List recent episodes from a podcast RSS/Atom feed URL or local XML file."""
    if urllib.parse.urlparse(source).scheme in ("http", "https"):
        xml_bytes = _fetch_bytes(source)
    else:
        xml_bytes = safe_path(source).read_bytes()
    feed = parse_feed(xml_bytes, source_url=source)
    return {
        "status": "ok",
        "show": feed["show"],
        "author": feed["author"],
        "total_episodes": len(feed["episodes"]),
        "episodes": [
            {
                "index": ep["index"],
                "title": ep["title"],
                "date": ep["date"],
                "duration": ep["duration"],
                "has_transcript": bool(ep["transcripts"]),
                "has_chapters": bool(ep["chapters_url"]),
                "audio_url": ep["audio_url"],
            }
            for ep in feed["episodes"][:limit]
        ],
    }


def _pick_episode(episodes: list[dict], selector: str) -> dict:
    require(episodes, "Feed contains no episodes")
    if re.fullmatch(r"\d+", selector.strip()):
        idx = int(selector.strip())
        require(0 <= idx < len(episodes), f"Episode index {idx} out of range (0..{len(episodes) - 1})")
        return episodes[idx]
    needle = selector.strip().lower()
    matches = [ep for ep in episodes if needle in ep["title"].lower() or needle in ep["guid"].lower()]
    require(matches, f"No episode matched '{selector}'")
    return matches[0]


def _pick_feed_transcript(transcripts: list[dict]) -> dict | None:
    if not transcripts:
        return None
    priority = ("application/json", "application/srt", "application/x-subrip", "text/vtt", "text/srt")
    for mime in priority:
        for tr in transcripts:
            if mime in tr.get("type", "").lower():
                return tr
    for ext in (".json", ".srt", ".vtt"):
        for tr in transcripts:
            if urllib.parse.urlparse(tr["url"]).path.lower().endswith(ext):
                return tr
    return transcripts[0]


def _ext_from_transcript(tr: dict) -> str:
    t = tr.get("type", "").lower()
    path = urllib.parse.urlparse(tr["url"]).path.lower()
    if "json" in t or path.endswith(".json"):
        return ".json"
    if "vtt" in t or path.endswith(".vtt"):
        return ".vtt"
    return ".srt"


def _embed_podcast_chapters(archive: Path, chapters_json: dict, log: Path | None = None) -> None:
    """Write Podcasting 2.0 JSON chapters into an MKA container without re-encoding."""
    chapters = chapters_json.get("chapters") or []
    if not chapters:
        return
    duration_ms = int(round(float(ffprobe_info(archive)["format"]["duration"]) * 1000))
    lines = [";FFMETADATA1"]
    for idx, ch in enumerate(chapters):
        start_ms = max(0, int(round(float(ch.get("startTime", 0)) * 1000)))
        if idx + 1 < len(chapters):
            end_ms = max(start_ms + 1, int(round(float(chapters[idx + 1].get("startTime", 0)) * 1000)))
        else:
            end_ms = max(start_ms + 1, duration_ms)
        title = str(ch.get("title") or f"Chapter {idx + 1}").replace("\n", " ").replace("=", r"\=").replace(";", r"\;")
        lines.extend(["[CHAPTER]", "TIMEBASE=1/1000", f"START={start_ms}", f"END={end_ms}", f"title={title}"])

    meta_txt = archive.parent / (archive.stem + ".chapters.ffmeta")
    atomic_write_text(meta_txt, "\n".join(lines) + "\n")
    candidate = archive.parent / (archive.stem + ".with-chapters.mka")
    try:
        run_cmd([*FFMPEG_FORCE, "-i", archive, "-i", meta_txt, "-map", "0", "-map_metadata", "1", "-c", "copy", candidate], log=log)
        os.replace(candidate, archive)
    finally:
        meta_txt.unlink(missing_ok=True)
        candidate.unlink(missing_ok=True)


def _apply_diarization_if_needed(
    work: Work,
    config: Config,
    cues: list[Cue],
    archive: Path,
    *,
    diarize: str,
    num_speakers: int | None,
    wav_path: Path | None = None,
) -> tuple[list[Cue], str | None]:
    already, existing_speakers = detect_diarization(cues)
    if already:
        return cues, "source"

    if diarize == "off":
        return cues, None

    # Check Whisper tinydiarize markers first.
    if any("[SPEAKER_TURN]" in c.text for c in cues):
        tdrz = parse_tinydiarize_cues(cues)
        is_tdrz, _ = detect_diarization(tdrz)
        if is_tdrz:
            return tdrz, "tinydiarize"

    if diarize == "tinydiarize":
        return cues, None

    ident = work.data["id"]
    if wav_path is None or not wav_path.is_file():
        wav_path = work.output(
            work.workspace / "transcripts" / f"{ident}.wav",
            lambda p: run_cmd([*FFMPEG, "-i", archive, "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", p], log=work.log),
        )
    segments = diarize_audio(wav_path, config, backend=diarize, num_speakers=num_speakers, log=work.log)
    if not segments:
        if diarize == "auto":
            work.data.setdefault("warnings", []).append(
                "Audio is not diarized and local diarization models are absent; "
                "run `summarizer models fetch diarize` then `summarizer transcribe`."
            )
        return cues, None

    save_diarization_segments(work.directory / "diarization.json", segments)
    work.record_file(work.directory / "diarization.json")
    return align_speakers(cues, segments), "sherpa-onnx"


def prepare_podcast(
    config: Config,
    *,
    source: str,
    slug: str,
    episode: str = "0",
    ident: str | None = None,
    title: str | None = None,
    show: str | None = None,
    date: str | None = None,
    subtitles: str | Path | None = None,
    language: str | None = None,
    model: str | Path | None = None,
    diarize: str | None = None,
    num_speakers: int | None = None,
) -> dict:
    """Acquire audio-only .mka archive from RSS, URL, or local audio, transcribe, and diarize."""
    require(re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+){3,5}", slug), "Slug must contain 4-6 lowercase hyphenated words")
    lang = language or config.language
    diarize_mode = diarize or config.diarize_backend

    parsed = urllib.parse.urlparse(source)
    remote = parsed.scheme in ("http", "https")

    feed_episode: dict | None = None
    feed_info: dict | None = None
    audio_source = source
    raw_metadata: dict = {}

    if _is_rss_source(source) or (remote and parsed.path.lower().endswith((".xml", ".rss"))):
        xml_bytes = _fetch_bytes(source) if remote else safe_path(source).read_bytes()
        feed_info = parse_feed(xml_bytes, source_url=source)
        feed_episode = _pick_episode(feed_info["episodes"], episode)
        require(feed_episode["audio_url"], f"Episode '{feed_episode['title']}' lacks an audio enclosure URL")
        audio_source = feed_episode["audio_url"]
        raw_guid = re.sub(r"[^A-Za-z0-9_-]+", "-", feed_episode["guid"]).strip("-")
        ident = ident or (raw_guid[:32] if raw_guid else "ep-" + sha256_file_str(audio_source))
        raw_metadata = {
            "id": ident,
            "title": title or feed_episode["title"],
            "show": show or feed_info["show"],
            "author": feed_info["author"],
            "date": date or feed_episode["date"],
            "webpage_url": feed_episode["link"] or source,
            "audio_url": audio_source,
            "feed_url": source if remote else None,
            "source_type": "podcast",
        }
        identity = {"source": source, "episode_guid": feed_episode["guid"], "language": lang}
    elif remote:
        # Either direct audio URL (.mp3/.m4a/.opus), an XML feed without .xml suffix, or a yt-dlp media URL.
        if parsed.path.lower().endswith(tuple(AUDIO_EXTS)):
            ident = ident or ("pod-" + sha256_file_str(source))
            raw_metadata = {
                "id": ident,
                "title": title or Path(parsed.path).stem,
                "show": show,
                "date": date,
                "webpage_url": source,
                "audio_url": source,
                "source_type": "podcast",
            }
            identity = {"source": source, "language": lang}
        else:
            # Probe whether HTTP URL actually returns RSS/Atom XML before falling back to yt-dlp.
            try:
                head_bytes = _fetch_bytes(source)
            except Exception:
                head_bytes = b""
            if head_bytes and _looks_like_feed_bytes(head_bytes):
                feed_info = parse_feed(head_bytes, source_url=source)
                feed_episode = _pick_episode(feed_info["episodes"], episode)
                require(feed_episode["audio_url"], f"Episode '{feed_episode['title']}' lacks an audio enclosure URL")
                audio_source = feed_episode["audio_url"]
                raw_guid = re.sub(r"[^A-Za-z0-9_-]+", "-", feed_episode["guid"]).strip("-")
                ident = ident or (raw_guid[:32] if raw_guid else "ep-" + sha256_file_str(audio_source))
                raw_metadata = {
                    "id": ident,
                    "title": title or feed_episode["title"],
                    "show": show or feed_info["show"],
                    "author": feed_info["author"],
                    "date": date or feed_episode["date"],
                    "webpage_url": feed_episode["link"] or source,
                    "audio_url": audio_source,
                    "feed_url": source,
                    "source_type": "podcast",
                }
                identity = {"source": source, "episode_guid": feed_episode["guid"], "language": lang}
            else:
                yt_meta = json.loads(run_ytdlp(config, ["--ignore-config", "--no-playlist", "--dump-json", "--no-download", "--", source]))
                ident = ident or yt_meta["id"]
                raw_metadata = {**yt_meta, "show": show or yt_meta.get("series") or yt_meta.get("uploader"), "source_type": "podcast"}
                identity = {"source": source, "language": lang}
    else:
        src_path = safe_path(source)
        require(src_path.is_file(), f"Local audio file not found: {src_path}")
        src_hash = sha256_file(src_path)
        ident = ident or ("pod-" + src_hash[:16])
        info = ffprobe_info(src_path)
        raw_metadata = {
            "id": ident,
            "original_filename": src_path.name,
            "original_path": str(src_path),
            "sha256": src_hash,
            "title": title or src_path.stem,
            "show": show,
            "date": date,
            "duration": float(info["format"]["duration"]),
            "source_type": "podcast",
        }
        identity = {"source": str(src_path), "sha256": src_hash, "language": lang}
        audio_source = str(src_path)

    require(isinstance(ident, str) and re.fullmatch(r"[A-Za-z0-9_-]+", ident), "Unsafe podcast ID")

    with initialize_work(
        workspace=config.workspace,
        slug=slug,
        ident=ident,
        identity=identity,
        metadata=raw_metadata,
        content_type="podcast",
        archive_ext=".mka",
    ) as work:
        archive = work.archive_path()
        if work.data.get("ready"):
            return work.result(diarized=work.data.get("diarized", False), speakers=work.data.get("speakers", []))

        meta_file = work.text(work.workspace / "transcripts" / f"{ident}.meta.json", json.dumps(raw_metadata, indent=2) + "\n")
        work.copy(meta_file, work.directory / meta_file.name)

        # Acquire audio-only .mka archive without re-encoding audio stream.
        if feed_episode is not None or (remote and urllib.parse.urlparse(audio_source).path.lower().endswith(tuple(AUDIO_EXTS))):
            def download_audio(dest: Path) -> None:
                ext = Path(urllib.parse.urlparse(audio_source).path).suffix or ".mp3"
                raw_audio = work.prep / f"{ident}.enclosure{ext}"
                if not raw_audio.exists():
                    raw_audio.write_bytes(_fetch_bytes(audio_source))
                run_cmd([*FFMPEG, "-i", raw_audio, "-vn", "-map", "0:a:0", "-c:a", "copy", dest], log=work.log)

            work.output(archive, download_audio)
        elif remote:
            def download_ytdlp_audio(dest: Path) -> None:
                work.download(
                    dest.with_suffix(""),
                    lambda: run_ytdlp(
                        config,
                        [
                            "--ignore-config",
                            "--no-playlist",
                            "-f",
                            "bestaudio/best",
                            "--remux-video",
                            "mka",
                            "-o",
                            str(dest.with_suffix("")).replace("%", "%%") + ".%(ext)s",
                            "--",
                            audio_source,
                        ],
                        log=work.log,
                    ),
                )

            work.output(archive, download_ytdlp_audio)
        else:
            work.output(archive, lambda p: run_cmd([*FFMPEG, "-i", audio_source, "-vn", "-map", "0:a:0", "-c:a", "copy", p], log=work.log))

        verify_archive_file(archive, no_subtitles=True, audio_only=True, log=work.log)
        duration = float(ffprobe_info(archive)["format"]["duration"])
        raw_metadata["duration"] = duration
        work.data["metadata"]["duration"] = duration

        if feed_episode and feed_episode.get("chapters_url"):
            try:
                chapters_data = json.loads(_fetch_bytes(feed_episode["chapters_url"]).decode("utf-8"))
                _embed_podcast_chapters(archive, chapters_data, log=work.log)
                work.record_file(archive)
            except Exception as exc:
                work.data.setdefault("warnings", []).append(f"Podcast chapters skipped: {exc}")

        # Obtain transcript/subtitles.
        wav_path: Path | None = None
        if subtitles:
            p = safe_path(subtitles)
            require(p.suffix.lower() in (".srt", ".vtt", ".json3", ".json"), "Supported podcast transcript formats: .srt, .vtt, .json3, .json")
            raw_sub = work.copy(p, work.prep / p.name)
            work.data["selection"] = {"input": str(p), "sha256": sha256_file(p), "raw": work.key(raw_sub)}
            cues = load_subtitle_cues(raw_sub, work_temp_srt=work.prep / f"{ident}.from-vtt.srt", log=work.log)
        elif feed_episode and feed_episode.get("transcripts"):
            tr = _pick_feed_transcript(feed_episode["transcripts"])
            assert tr is not None
            ext = _ext_from_transcript(tr)
            raw_sub = work.text(work.prep / f"{ident}.feed{ext}", _fetch_bytes(tr["url"]).decode("utf-8-sig"))
            work.data["selection"] = {"feed_transcript": tr["url"], "raw": work.key(raw_sub)}
            cues = load_subtitle_cues(raw_sub, work_temp_srt=work.prep / f"{ident}.from-vtt.srt", log=work.log)
        else:
            # Check embedded subtitle track first, else run local ASR.
            streams = ffprobe_info(archive)["streams"]
            text_tracks = [s for s in streams if s.get("codec_name") in ("subrip", "webvtt", "ass", "ssa", "text")]
            if text_tracks:
                idx = text_tracks[0]["index"]
                raw_sub = work.output(
                    work.workspace / "transcripts" / f"{ident}.embedded.srt",
                    lambda p: run_cmd([*FFMPEG, "-i", archive, "-map", f"0:{idx}", p], log=work.log),
                )
                work.data["selection"] = {"index": idx, "raw": work.key(raw_sub)}
                cues = parse_srt(raw_sub.read_text(encoding="utf-8-sig"))
            else:
                wav_path = work.output(
                    work.workspace / "transcripts" / f"{ident}.wav",
                    lambda p: run_cmd([*FFMPEG, "-i", archive, "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", p], log=work.log),
                )
                asr_srt = work.workspace / "transcripts" / f"{ident}.asr.srt"
                cues, asr_info = run_asr(
                    wav_path,
                    asr_srt,
                    config,
                    language=lang,
                    model_path=Path(model) if model else config.whisper_model,
                    tinydiarize=(diarize_mode == "tinydiarize"),
                    log=work.log,
                )
                work.record_file(asr_srt)
                raw_sub = asr_srt
                work.data["selection"] = {**asr_info, "raw": work.key(raw_sub)}

        cues, diarizer_used = _apply_diarization_if_needed(
            work,
            config,
            cues,
            archive,
            diarize=diarize_mode,
            num_speakers=num_speakers,
            wav_path=wav_path,
        )
        res = embed_and_preserve_subtitles(work, archive, cues, raw_sub, meta_file, group_transcript=True)

        diarized, speakers = detect_diarization(cues)
        atomic_write_json(
            work.directory / "podcast.json",
            {
                "type": "podcast",
                "id": ident,
                "slug": slug,
                "title": raw_metadata.get("title"),
                "show": raw_metadata.get("show"),
                "date": raw_metadata.get("date"),
                "duration": duration,
                "diarized": diarized,
                "diarizer": diarizer_used,
                "speakers": speakers,
                "source": raw_metadata.get("webpage_url") or audio_source,
            },
        )
        return {**res, "diarized": diarized, "diarizer": diarizer_used, "speakers": speakers}


def sha256_file_str(text: str) -> str:
    import hashlib
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def label_speakers(directory: Path, mapping: dict[str, str]) -> dict:
    """Replace generic speaker IDs (e.g. SPEAKER_00) with real names across transcript and SRT."""
    require(mapping, "Provide at least one SPEAKER_ID=Name mapping")
    with Work(directory) as work:
        require(work.data.get("ready"), "Prepare workspace before labeling speakers")
        sub_rel = work.data.get("subtitle")
        require(sub_rel, "Workspace has no subtitle track to relabel")
        sub_path = work.path(sub_rel)
        cues = parse_srt(sub_path.read_text(encoding="utf-8-sig"))

        updated: list[Cue] = []
        for cue in cues:
            new_spk = mapping.get(cue.speaker, cue.speaker) if cue.speaker else None
            updated.append(Cue(cue.start_ms, cue.end_ms, cue.text, new_spk))

        ident = work.data["id"]
        new_srt = render_srt(updated)
        new_txt = format_transcript(updated, group_paragraphs=True)

        atomic_write_text(sub_path, new_srt)
        work.record_file(sub_path)
        local_srt = work.directory / sub_path.name
        if local_srt != sub_path and local_srt.exists():
            atomic_write_text(local_srt, new_srt)
            work.record_file(local_srt)

        for tx_path in {work.workspace / "transcripts" / f"{ident}.transcript.txt", work.directory / f"{ident}.transcript.txt"}:
            if tx_path.exists():
                atomic_write_text(tx_path, new_txt)
                work.record_file(tx_path)

        # Update embedded subtitle track inside archive if index is recorded.
        archive = work.archive_path()
        if work.data.get("subtitle_index") is not None:
            candidate = work.directory / f"{ident}.relabeled{archive.suffix}"
            # Strip old subtitle stream and replace with relabeled SRT while preserving all non-sub streams & chapters.
            run_cmd(
                [*FFMPEG_FORCE, "-i", archive, "-i", sub_path, "-map", "0:v?", "-map", "0:a", "-map", "1:0", "-map_metadata", "0", "-map_chapters", "0", "-c", "copy", candidate],
                log=work.log,
            )
            os.replace(candidate, archive)
            work.record_file(archive)
            streams = ffprobe_info(archive)["streams"]
            sub_streams = [s["index"] for s in streams if s.get("codec_type") == "subtitle"]
            work.data["subtitle_index"] = sub_streams[-1]

        diarized, speakers = detect_diarization(updated)
        work.data["diarized"] = diarized
        work.data["speakers"] = speakers
        work.save()

        pod_json = work.directory / "podcast.json"
        if pod_json.is_file():
            pod_data = json.loads(pod_json.read_text(encoding="utf-8"))
            pod_data["speakers"] = speakers
            pod_data["diarized"] = diarized
            atomic_write_json(pod_json, pod_data)

        return {"status": "ok", "directory": str(work.directory), "speakers": speakers, "diarized": diarized}


def transcribe_workspace(
    directory: Path,
    config: Config,
    *,
    language: str | None = None,
    model: str | Path | None = None,
    diarize: str | None = None,
    num_speakers: int | None = None,
) -> dict:
    """Run or re-run ASR and speaker diarization on an existing prepared workspace."""
    with Work(directory) as work:
        archive = work.archive_path()
        require(archive.is_file(), f"Archive missing in {directory}")
        ident = work.data["id"]
        lang = language or config.language
        diarize_mode = diarize or config.diarize_backend

        wav_path = work.workspace / "transcripts" / f"{ident}.wav"
        if not wav_path.is_file():
            run_cmd([*FFMPEG, "-i", archive, "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", wav_path], log=work.log)
            work.record_file(wav_path)

        sub_rel = work.data.get("subtitle")
        if sub_rel and work.path(sub_rel).is_file():
            cues = parse_srt(work.path(sub_rel).read_text(encoding="utf-8-sig"))
        else:
            asr_srt = work.workspace / "transcripts" / f"{ident}.asr.srt"
            cues, _ = run_asr(
                wav_path,
                asr_srt,
                config,
                language=lang,
                model_path=Path(model) if model else config.whisper_model,
                tinydiarize=(diarize_mode == "tinydiarize"),
                log=work.log,
            )
            work.record_file(asr_srt)

        cues, diarizer_used = _apply_diarization_if_needed(
            work,
            config,
            cues,
            archive,
            diarize=diarize_mode,
            num_speakers=num_speakers,
            wav_path=wav_path,
        )
        new_srt = render_srt(cues)
        new_txt = format_transcript(cues, group_paragraphs=True)

        norm_srt = work.workspace / "transcripts" / f"{ident}.normalized.srt"
        atomic_write_text(norm_srt, new_srt)
        work.record_file(norm_srt)
        atomic_write_text(work.directory / norm_srt.name, new_srt)
        work.record_file(work.directory / norm_srt.name)

        for tx_path in (work.workspace / "transcripts" / f"{ident}.transcript.txt", work.directory / f"{ident}.transcript.txt"):
            atomic_write_text(tx_path, new_txt)
            work.record_file(tx_path)

        candidate = work.directory / f"{ident}.transcribed{archive.suffix}"
        run_cmd([*FFMPEG_FORCE, "-i", archive, "-i", norm_srt, "-map", "0:v?", "-map", "0:a", "-map", "1:0", "-map_metadata", "0", "-map_chapters", "0", "-c", "copy", candidate], log=work.log)
        os.replace(candidate, archive)
        work.record_file(archive)
        streams = ffprobe_info(archive)["streams"]
        sub_streams = [s["index"] for s in streams if s.get("codec_type") == "subtitle"]

        diarized, speakers = detect_diarization(cues)
        work.data.update(
            ready=True,
            subtitle=work.key(norm_srt),
            subtitle_index=sub_streams[-1],
            diarized=diarized,
            speakers=speakers,
        )
        work.save()
        return {**work.result(), "diarized": diarized, "diarizer": diarizer_used, "speakers": speakers}
