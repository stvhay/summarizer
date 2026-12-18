"""Core archival media acquisition, subtitle selection, ASR, verification, and cleanup."""

from importlib import resources
import json
import math
import os
from pathlib import Path
import re
import shutil
import time
from urllib.parse import urlparse

from .config import Config
from .core import (
    FFMPEG,
    SummarizerError,
    WorkLock,
    atomic_write_json,
    ffprobe_info,
    require,
    run_cmd,
    safe_path,
    same_media,
    sha256_file,
)
from .frames import capture_burst, capture_overview
from .subtitles import Cue, detect_diarization, embedded_cues, format_transcript, load_subtitle_cues, parse_srt, render_srt

MANIFEST_NAMES = (".summarizer.json", ".media-prep.json")
SMALL_HASH_LIMIT = 16 * 1024 * 1024  # Cryptographically verify small files on every read; large media on verify/--deep.
YTDLP_NIGHTLY_FROM = "yt-dlp[default] @ https://github.com/yt-dlp/yt-dlp-nightly-builds/releases/latest/download/yt-dlp.tar.gz"


def archive_conf_path() -> Path:
    """Locate bundled archive.conf inside the package data directory."""
    with resources.as_file(resources.files("summarizer.data").joinpath("archive.conf")) as p:
        return Path(p)


def compact_metadata(raw: dict) -> dict:
    """Extract durable non-bloated metadata fields for manifest storage."""
    keys = (
        "id",
        "title",
        "uploader",
        "uploader_url",
        "channel",
        "channel_url",
        "upload_date",
        "release_date",
        "duration",
        "extractor",
        "webpage_url",
        "original_filename",
        "original_path",
        "sha256",
        "speaker",
        "date",
        "source_url",
        "source_type",
    )
    return {k: raw[k] for k in keys if k in raw and raw[k] is not None}


def ytdlp_cmd(config: Config, *, refresh: bool = False) -> tuple[list[str], Path | None]:
    """Return (command_prefix, refresh_stamp_to_touch) with TTL-cached GitHub nightly resolution."""
    override = os.environ.get("SUMMARIZER_YTDLP_CMD")
    if override:
        import shlex
        return shlex.split(override), None

    stamp = config.cache_dir / "yt-dlp-refresh.stamp"
    ttl_sec = max(0, config.ytdlp_ttl_hours) * 3600
    need_refresh = refresh or ttl_sec == 0 or not stamp.is_file()
    if not need_refresh:
        try:
            age = time.time() - stamp.stat().st_mtime
            need_refresh = age >= ttl_sec
        except OSError:
            need_refresh = True

    cmd = ["uv", "--no-config", "tool", "run", "--isolated"]
    if need_refresh:
        cmd.append("--refresh")
    cmd.extend(["--from", YTDLP_NIGHTLY_FROM, "python", "-I", "-m", "yt_dlp", "--js-runtimes", "node"])
    return cmd, (stamp if need_refresh else None)


def run_ytdlp(config: Config, args: list[object], *, log: Path | None = None, refresh: bool = False) -> bytes:
    """Execute yt-dlp via TTL-cached uv launcher, updating refresh stamp only on success."""
    cmd, stamp = ytdlp_cmd(config, refresh=refresh)
    out = run_cmd([*cmd, *args], log=log)
    if stamp is not None:
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.touch()
    return out


def _fingerprint(path: Path) -> dict:
    st = path.stat()
    return {"sha256": sha256_file(path), "size": st.st_size, "mtime_ns": st.st_mtime_ns}


def _check_fingerprint(path: Path, expected: object, *, verify_sha: bool = False) -> None:
    require(path.is_file(), f"Missing/changed recorded artifact: {path}")
    if isinstance(expected, str):
        # Legacy v1 plain sha256 string
        require(sha256_file(path) == expected, f"Missing/changed recorded artifact: {path}")
        return
    assert isinstance(expected, dict)
    st = path.stat()
    if st.st_size != expected.get("size") or st.st_mtime_ns != expected.get("mtime_ns"):
        require(sha256_file(path) == expected.get("sha256"), f"Missing/changed recorded artifact: {path}")
        return
    if verify_sha or st.st_size <= SMALL_HASH_LIMIT:
        require(sha256_file(path) == expected.get("sha256"), f"Missing/changed recorded artifact: {path}")


def find_manifest(directory: Path) -> Path | None:
    """Locate .summarizer.json (v2) or legacy .media-prep.json (v1) in directory."""
    for name in MANIFEST_NAMES:
        cand = safe_path(directory / name)
        if cand.is_file():
            return cand
    return None


class Work:
    """Source-owned workspace state with flock protection and atomic manifest commits."""

    def __init__(self, directory: Path, *, readonly: bool = False, verify_hashes: bool = False):
        self.directory = safe_path(directory)
        manifest = find_manifest(self.directory)
        require(manifest is not None, f"Missing manifest in {self.directory}")
        assert manifest is not None
        self.manifest = manifest
        self.data = json.loads(self.manifest.read_text(encoding="utf-8"))
        require(self.data.get("version") in (1, 2), "Unsupported preparation manifest")
        self.workspace = safe_path(self.data["workspace"])
        require(self.directory == self.workspace / "summaries" / self.data["slug"], "Workspace location changed")
        self.prep = safe_path(self.workspace / "transcripts" / (self.data["id"] + ".prep"))
        self._lock = WorkLock(self.prep / "lock", readonly=readonly)
        try:
            # Reload after acquiring lock to avoid reading stale pre-commit state.
            self.data = json.loads(self.manifest.read_text(encoding="utf-8"))
            self.log = None if readonly else safe_path(self.prep / "commands.log")
            self.check_files(verify_hashes=verify_hashes)
        except Exception:
            self._lock.close()
            raise

    def close(self) -> None:
        self._lock.close()

    def __enter__(self) -> "Work":
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def path(self, relative: str | Path) -> Path:
        p = safe_path(self.workspace / relative)
        require(
            p.is_relative_to(self.directory)
            or p.is_relative_to(self.prep)
            or (p.parent == self.workspace / "transcripts" and p.name.startswith(self.data["id"] + ".")),
            "Artifact outside source workspace",
        )
        return p

    def key(self, path: Path) -> str:
        return str(path.relative_to(self.workspace))

    def archive_path(self) -> Path:
        ext = self.data.get("archive_ext", ".mkv")
        return self.directory / f"{self.data['id']}{ext}"

    def check_files(self, *, verify_hashes: bool = False) -> None:
        tracked = dict(self.data.get("files", {}))
        tracked.update(self.data.get("pending_downloads", {}))
        for relative, expected in tracked.items():
            _check_fingerprint(self.path(relative), expected, verify_sha=verify_hashes)

    def save(self) -> None:
        atomic_write_json(self.manifest, self.data)

    def record_file(self, path: Path) -> str:
        key = self.key(safe_path(path))
        self.data["files"][key] = _fingerprint(path)
        self.data.get("pending_downloads", {}).pop(key, None)
        return key

    def output(self, path: Path, produce) -> Path:
        path = self.path(self.key(path))
        key = self.key(path)
        if key not in self.data["files"]:
            require(not path.exists() or key in self.data.get("pending_downloads", {}), f"Unrecorded artifact; inspect before resuming: {path}")
            produce(path)
            require(path.is_file() and path.stat().st_size > 0, f"Missing/empty output: {path}")
            self.record_file(path)
            self.save()
        return path

    def download(self, prefix: Path, produce) -> None:
        self.check_files()
        pending = self.data.get("pending_downloads", {})

        def outputs() -> dict[str, Path]:
            paths = [self.path(self.key(p)) for p in prefix.parent.glob(prefix.name + ".*")]
            require(all(p.is_file() for p in paths), "Non-file download output refused")
            return {self.key(p): p for p in paths if self.key(p) not in self.data["files"]}

        before = outputs()
        require(all(k in pending for k in before), "Unrecorded download files; inspect before resuming")
        try:
            produce()
        finally:
            after = outputs()
            self.data["pending_downloads"] = {k: v for k, v in pending.items() if k not in before}
            self.data["pending_downloads"].update({k: _fingerprint(p) for k, p in after.items()})
            self.save()

    def text(self, path: Path, text: str) -> Path:
        def write(dest: Path) -> None:
            with dest.open("x", encoding="utf-8") as stream:
                stream.write(text)

        return self.output(path, write)

    def copy(self, source: Path, destination: Path) -> Path:
        def do_copy(dest: Path) -> None:
            with source.open("rb") as src, dest.open("xb") as dst:
                shutil.copyfileobj(src, dst)
            require(sha256_file(source) == sha256_file(dest), f"Provenance copy differs: {dest}")

        self.output(destination, do_copy)
        require(sha256_file(source) == sha256_file(destination), f"Provenance copy differs: {destination}")
        return destination

    def result(self, **extra: object) -> dict:
        return {
            "status": "ok",
            "type": self.data.get("type", "video"),
            "directory": str(self.directory),
            "archive": str(self.archive_path()),
            "transcript": str(self.directory / f"{self.data['id']}.transcript.txt"),
            "manifest": str(self.manifest),
            "log": str(self.prep / "commands.log"),
            "warnings": self.data.get("warnings", [])
            + ["Mechanical checks only; full transcript, factual and visual review, summary and final editing remain."],
            **extra,
        }


def initialize_work(
    *,
    workspace: Path,
    slug: str,
    ident: str,
    identity: dict,
    metadata: dict,
    content_type: str = "video",
    archive_ext: str = ".mkv",
) -> Work:
    """Create or resume a source-owned preparation directory safely."""
    ws = safe_path(workspace)
    directory = safe_path(ws / "summaries" / slug)
    prep = safe_path(ws / "transcripts" / (ident + ".prep"))
    if directory.exists():
        manifest = find_manifest(directory)
        require(manifest is not None, f"Existing unowned summary directory: {directory}")
        work = Work(directory)
        require(work.data["identity"] == identity, "Source or preparation options differ from recorded owner")
        return work
    require(not prep.exists(), f"Source ID already reserved: {prep}")
    transcripts = safe_path(ws / "transcripts")
    require(not transcripts.exists() or not list(transcripts.glob(ident + ".*")), "Existing transcript artifacts; choose a fresh ID or inspect manually")
    directory.parent.mkdir(parents=True, exist_ok=True)
    transcripts.mkdir(parents=True, exist_ok=True)
    prep.mkdir()
    directory.mkdir()
    (prep / "lock").touch(exist_ok=False)
    data = {
        "version": 2,
        "type": content_type,
        "archive_ext": archive_ext,
        "id": ident,
        "slug": slug,
        "workspace": str(ws),
        "identity": identity,
        "metadata": compact_metadata(metadata),
        "files": {},
        "warnings": [],
        "ready": False,
    }
    atomic_write_json(directory / ".summarizer.json", data)
    return Work(directory)


def verify_archive_file(archive: Path, *, no_subtitles: bool = False, audio_only: bool = False, log: Path | None = None) -> None:
    """Read-only structural check for Matroska video/audio archives."""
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


def verify_work(work: Work, *, deep: bool = False) -> dict:
    """Verify archive structure, optional deep packet fidelity, embedded subtitles, and provenance."""
    require(work.data.get("ready"), "Preparation incomplete; resume prepare after resolving blocker")
    work.check_files(verify_hashes=True)
    archive = work.archive_path()
    audio_only = work.data.get("archive_ext") == ".mka" or work.data.get("type") == "podcast"
    no_subtitles = not bool(work.data.get("subtitle"))
    verify_archive_file(archive, no_subtitles=no_subtitles, audio_only=audio_only)
    original = work.directory / (work.data["id"] + ".pre-subs.mkv")
    if original.exists():
        same_media(original, archive, deep=deep)
    if work.data.get("subtitle"):
        expected = parse_srt(work.path(work.data["subtitle"]).read_text(encoding="utf-8-sig"))
        require(embedded_cues(archive, work.data["subtitle_index"]) == expected, "Embedded subtitle text/timing differs")
    for source, destination in work.data.get("copies", []):
        require(sha256_file(work.path(source)) == sha256_file(work.path(destination)), "Preserved provenance differs")
    return work.result()


def _online_subtitles(work: Work, config: Config, source: str, language: str, source_subtitles_checked: bool) -> Path | None:
    prefix = work.prep / (work.data["id"] + ".source")
    if not work.data.get("subtitle_search_done"):
        youtube = "youtube" in str(work.data["metadata"].get("extractor", "")).lower()
        sub_fmt = "json3" if youtube else "srt/vtt/best"
        work.download(
            prefix,
            lambda: run_ytdlp(
                config,
                [
                    "--ignore-config",
                    "--no-playlist",
                    "--no-overwrites",
                    "--write-subs",
                    "--write-auto-subs",
                    "--sub-langs",
                    language,
                    "--sub-format",
                    sub_fmt,
                    "--skip-download",
                    "-o",
                    str(prefix).replace("%", "%%"),
                    "--",
                    source,
                ],
                log=work.log,
            ),
        )
        paths = sorted(work.prep.glob(prefix.name + ".*"))
        require(all(p.suffix in (".srt", ".vtt", ".json3") and p.is_file() for p in paths), "Unsupported downloaded subtitles; supply --subtitles FILE")
        require(len(paths) <= 1, "Multiple downloaded subtitles; select one with --subtitles FILE")
        for p in paths:
            work.record_file(p)
        work.data["downloaded_subtitles"] = [work.key(p) for p in paths]
        work.data["subtitle_search_done"] = True
        work.save()
    paths = work.data["downloaded_subtitles"]
    if paths:
        return work.path(paths[0])
    if urlparse(source).hostname in ("archive.org", "www.archive.org"):
        require(
            source_subtitles_checked,
            "Check archive.org item download page for .srt/.vtt; supply --subtitles FILE, or --source-subtitles-checked only after finding none",
        )
    return None


def _select_subtitles(
    work: Work,
    config: Config,
    archive: Path,
    *,
    source: str,
    subtitles: str | Path | None,
    subtitle_stream: int | None,
    language: str,
    model_path: Path,
    source_subtitles_checked: bool,
) -> Path:
    selected = work.data.get("selection")
    if selected:
        if subtitles:
            p = safe_path(subtitles)
            require(selected.get("input") == str(p) and selected.get("sha256") == sha256_file(p), "Subtitle input differs from recorded selection")
        if subtitle_stream is not None:
            require(selected.get("index") == subtitle_stream, "Subtitle stream differs from recorded selection")
        if selected.get("input"):
            require(sha256_file(safe_path(selected["input"])) == selected["sha256"], "Subtitle input changed")
        return work.path(selected["raw"])

    ident = work.data["id"]
    if subtitles:
        p = safe_path(subtitles)
        require(p.suffix.lower() in (".srt", ".vtt", ".json3", ".json"), "Supported sidecars: .srt, .vtt, .json3, .json")
        raw = work.copy(p, work.prep / p.name)
        selected = {"input": str(p), "sha256": sha256_file(p)}
    else:
        streams = ffprobe_info(archive)["streams"]
        text_tracks = [s for s in streams if s.get("codec_name") in ("subrip", "webvtt", "ass", "ssa", "mov_text", "text")]
        if subtitle_stream is not None:
            tracks = [s for s in text_tracks if s["index"] == subtitle_stream]
            require(tracks, "Requested subtitle stream is not a usable text track")
        else:
            langs = {language, "eng"} if language == "en" else {language}
            tracks = [s for s in text_tracks if s.get("tags", {}).get("language") in langs]
            if not tracks and len(text_tracks) == 1 and text_tracks[0].get("tags", {}).get("language", "und") == "und":
                tracks = text_tracks
            require(len(tracks) <= 1 and (tracks or not text_tracks), "Ambiguous/nonmatching text subtitles; choose --subtitle-stream INDEX or --subtitles FILE")
        if tracks:
            index = tracks[0]["index"]
            raw = work.output(
                work.workspace / "transcripts" / (ident + ".embedded.srt"),
                lambda p: run_cmd([*FFMPEG, "-i", archive, "-map", f"0:{index}", p], log=work.log),
            )
            selected = {"index": index}
        else:
            downloaded = _online_subtitles(work, config, source, language, source_subtitles_checked) if urlparse(source).scheme in ("http", "https") else None
            if downloaded:
                work.data["selection"] = {"raw": work.key(downloaded)}
                work.save()
                return downloaded
            model = safe_path(model_path)
            require(model.is_file() and model.stat().st_size > 0, f"Whisper model unavailable: {model}; provide --model or source subtitles")
            require(shutil.which("whisper-cli"), "whisper-cli unavailable; install it or supply source subtitles")
            wav = work.output(
                work.workspace / "transcripts" / (ident + ".wav"),
                lambda p: run_cmd([*FFMPEG, "-i", archive, "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", p], log=work.log),
            )
            raw = work.output(
                work.workspace / "transcripts" / (ident + ".asr.srt"),
                lambda p: run_cmd(
                    ["whisper-cli", "-m", model, "-f", wav, "-l", language, "-t", "8", "-osrt", "-of", str(p)[:-4]],
                    log=work.log,
                ),
            )
            selected = {"asr_model": str(model), "model_sha256": sha256_file(model)}
            work.data["warnings"].append("ASR is uncorrected; verify names, technical terms and quotations against primary sources and visuals.")
    selected["raw"] = work.key(raw)
    work.data["selection"] = selected
    work.save()
    return raw


def embed_and_preserve_subtitles(
    work: Work,
    archive: Path,
    cues: list[Cue],
    raw: Path,
    meta_file: Path,
    *,
    keep_pre_subs: bool = False,
    group_transcript: bool = True,
) -> dict:
    """Write normalized SRT + transcript, preserve provenance copies, and embed subtitles safely."""
    ident = work.data["id"]
    normalized = work.text(work.workspace / "transcripts" / (ident + ".normalized.srt"), render_srt(cues))
    transcript = work.text(
        work.workspace / "transcripts" / (ident + ".transcript.txt"),
        format_transcript(cues, group_paragraphs=group_transcript),
    )
    copies = [[work.key(meta_file), work.key(work.directory / meta_file.name)]]
    for path in (raw, normalized, transcript):
        preserved = work.copy(path, work.directory / path.name)
        copies.append([work.key(path), work.key(preserved)])

    index = work.data["selection"].get("index")
    if index is None or embedded_cues(archive, index) != cues:
        candidate = work.directory / (ident + ".with-subs" + work.archive_path().suffix)
        work.output(
            candidate,
            lambda p: run_cmd([*FFMPEG, "-i", archive, "-i", normalized, "-map", "0", "-map", "1:0", "-c", "copy", p], log=work.log),
        )
        audio_only = work.archive_path().suffix == ".mka"
        verify_archive_file(candidate, audio_only=audio_only, log=work.log)
        same_media(archive, candidate, deep=True)
        index = len(ffprobe_info(archive)["streams"])
        require(embedded_cues(candidate, index) == cues, "Candidate subtitle text/timing differs")
        if keep_pre_subs:
            work.copy(archive, work.directory / (ident + ".pre-subs" + work.archive_path().suffix))
        os.replace(candidate, archive)
        work.data["files"][work.key(archive)] = work.data["files"].pop(work.key(candidate))

    diarized, speakers = detect_diarization(cues)
    work.data.update(
        ready=True,
        subtitle=work.key(normalized),
        subtitle_index=index,
        copies=copies,
        diarized=diarized,
        speakers=speakers,
    )
    work.save()
    return verify_work(work, deep=False)


def prepare_video(
    config: Config,
    *,
    source: str,
    slug: str,
    ident: str | None = None,
    title: str | None = None,
    speaker: str | None = None,
    date: str | None = None,
    source_url: str | None = None,
    subtitles: str | Path | None = None,
    subtitle_stream: int | None = None,
    language: str | None = None,
    model: str | Path | None = None,
    source_subtitles_checked: bool = False,
    keep_pre_subs: bool = False,
    content_type: str = "video",
    group_transcript: bool = True,
) -> dict:
    """Acquire one archival .mkv, obtain/embed subtitles, write transcript, and verify."""
    require(re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+){3,5}", slug), "Slug must contain 4-6 lowercase hyphenated words")
    lang = language or config.language
    require(re.fullmatch(r"[a-z]{2,3}(?:-[A-Za-z0-9]+)*", lang), "Invalid subtitle language")
    remote = urlparse(source).scheme in ("http", "https")

    if remote:
        src_dir = safe_path(config.workspace / "summaries" / slug)
        existing_manifest = find_manifest(src_dir)
        if src_dir.exists() and existing_manifest is None:
            raise SummarizerError(f"Existing unowned summary directory: {src_dir}")
        if existing_manifest is not None:
            saved = json.loads(existing_manifest.read_text(encoding="utf-8"))
            raw_meta_file = safe_path(src_dir / f"{saved['id']}.meta.json")
            raw_metadata = json.loads(raw_meta_file.read_text(encoding="utf-8")) if raw_meta_file.is_file() else saved["metadata"]
        else:
            raw_metadata = json.loads(run_ytdlp(config, ["--ignore-config", "--no-playlist", "--dump-json", "--no-download", "--", source]))
        require(ident is None or ident == raw_metadata["id"], "Online ID must match yt-dlp metadata")
        ident = raw_metadata["id"]
        identity = {"source": source, "language": lang}
    else:
        src_path = safe_path(source)
        require(src_path.is_file(), f"Local source unavailable: {src_path}")
        source_hash = sha256_file(src_path)
        ident = ident or ("local-" + source_hash[:16])
        info = ffprobe_info(src_path)
        raw_metadata = {
            "id": ident,
            "original_filename": src_path.name,
            "original_path": str(src_path),
            "sha256": source_hash,
            "title": title or src_path.stem,
            "speaker": speaker,
            "date": date,
            "source_url": source_url,
            "duration": float(info["format"]["duration"]),
        }
        identity = {"source": str(src_path), "sha256": source_hash, "metadata": raw_metadata, "language": lang}
        source = str(src_path)

    require(isinstance(ident, str) and re.fullmatch(r"[A-Za-z0-9_-]+", ident), "Unsafe source ID")
    with initialize_work(
        workspace=config.workspace,
        slug=slug,
        ident=ident,
        identity=identity,
        metadata=raw_metadata,
        content_type=content_type,
        archive_ext=".mkv",
    ) as work:
        model_path = Path(model) if model else config.whisper_model
        if work.data.get("ready"):
            _select_subtitles(
                work,
                config,
                work.archive_path(),
                source=source,
                subtitles=subtitles,
                subtitle_stream=subtitle_stream,
                language=lang,
                model_path=model_path,
                source_subtitles_checked=source_subtitles_checked,
            )
            return verify_work(work)

        archive = work.archive_path()
        meta_file = work.text(work.workspace / "transcripts" / (ident + ".meta.json"), json.dumps(raw_metadata, indent=2) + "\n")
        work.copy(meta_file, work.directory / meta_file.name)
        if remote:
            def download(dest: Path) -> None:
                work.download(
                    dest.with_suffix(""),
                    lambda: run_ytdlp(
                        config,
                        [
                            "--ignore-config",
                            "--config-locations",
                            archive_conf_path(),
                            "-o",
                            str(dest.with_suffix("")).replace("%", "%%") + ".%(ext)s",
                            "--",
                            source,
                        ],
                        log=work.log,
                    ),
                )

            work.output(archive, download)
        else:
            work.output(archive, lambda p: run_cmd([*FFMPEG, "-i", source, "-map", "0", "-c", "copy", p], log=work.log))

        verify_archive_file(archive, no_subtitles=True, log=work.log)
        if not remote:
            same_media(Path(source), archive, acquisition=True, deep=True)
        duration = float(ffprobe_info(archive)["format"]["duration"])
        require(math.isfinite(duration) and duration > 0, "Invalid archive duration")
        if raw_metadata.get("duration") is not None:
            require(abs(duration - float(raw_metadata["duration"])) <= 1.0, "Archive duration differs from source metadata")

        raw_sub = _select_subtitles(
            work,
            config,
            archive,
            source=source,
            subtitles=subtitles,
            subtitle_stream=subtitle_stream,
            language=lang,
            model_path=model_path,
            source_subtitles_checked=source_subtitles_checked,
        )
        temp_vtt_srt = work.prep / f"{ident}.from-vtt.srt"
        cues = load_subtitle_cues(raw_sub, work_temp_srt=temp_vtt_srt, log=work.log)
        if temp_vtt_srt.is_file() and work.key(temp_vtt_srt) not in work.data["files"]:
            work.record_file(temp_vtt_srt)
            work.save()
        require(cues[-1].end_ms <= int(duration * 1000) + 1000, "Subtitle timing exceeds archive duration")

        return embed_and_preserve_subtitles(
            work,
            archive,
            cues,
            raw_sub,
            meta_file,
            keep_pre_subs=keep_pre_subs,
            group_transcript=group_transcript,
        )


def recover_workspace(
    directory: Path,
    *,
    source: str,
    archive_sha256: str,
    subtitles: str | Path,
    provenance: list[str | Path] | None = None,
) -> dict:
    """Verify manually completed artifacts in an existing workspace and reconcile manifest."""
    with Work(directory) as work:
        require(source == work.data["identity"]["source"], "Source differs from recorded owner")
        ident = work.data["id"]
        archive = work.path(work.key(work.archive_path()))
        require(re.fullmatch(r"[0-9a-f]{64}", archive_sha256 or ""), "Expected archive SHA-256 required")
        require(sha256_file(archive) == archive_sha256, "Archive differs from expected SHA-256")
        if work.data.get("ready"):
            require(work.path(work.data["subtitle"]) == safe_path(subtitles), "Subtitle differs from recovered selection")
            return verify_work(work)

        raw = work.path(work.key(safe_path(subtitles)))
        require(raw.suffix == ".srt", "Recovery requires preserved SRT subtitles")
        require(not work.data.get("selection") or work.data["selection"]["raw"] == work.key(raw), "Subtitle differs from recorded selection")
        original = work.path(work.key(work.directory / (ident + ".pre-subs.mkv")))
        require(original.is_file(), "Recovery requires retained pre-subtitle archive")

        meta = work.path("transcripts/" + ident + ".meta.json")
        transcript = work.path("transcripts/" + ident + ".transcript.txt")
        copies: list[list[str]] = []
        files = dict(work.data["files"])
        for src in (meta, raw, transcript, *(safe_path(p) for p in (provenance or []))):
            src_path = work.path(work.key(src))
            dest_path = work.path(work.key(work.directory / src_path.name))
            require(src_path != dest_path, "Recovery needs original provenance outside summary directory")
            copies.append([work.key(src_path), work.key(dest_path)])
            for p in (src_path, dest_path):
                files[work.key(p)] = _fingerprint(p)
            require(sha256_file(src_path) == sha256_file(dest_path), "Preserved provenance differs")
        for p in (archive, original):
            files[work.key(p)] = _fingerprint(p)
        require(files[work.key(archive)]["sha256"] == archive_sha256, "Archive changed during recovery")

        cues = parse_srt(raw.read_text(encoding="utf-8-sig"))
        saved_meta = work.data["metadata"]
        disk_meta = json.loads(meta.read_text(encoding="utf-8"))
        # Support v1 full metadata match OR v2 compact subset match.
        for k, v in saved_meta.items():
            require(disk_meta.get(k) == v, "Metadata differs from recorded source")
        require(disk_meta.get("id") == ident, "Metadata source ID differs")

        duration = float(ffprobe_info(archive)["format"]["duration"])
        expected_dur = float(saved_meta["duration"])
        require(math.isfinite(duration) and duration > 0 and abs(duration - expected_dur) <= 1.0, "Archive duration differs from source metadata")
        require(cues[-1].end_ms <= int(duration * 1000) + 1000, "Subtitle timing exceeds archive duration")
        expected_text = format_transcript(cues, group_paragraphs=False)
        require(transcript.read_text(encoding="utf-8").split() == expected_text.split(), "Transcript differs from subtitle cues")
        if "sha256" in work.data["identity"]:
            local_src = safe_path(source)
            require(sha256_file(local_src) == work.data["identity"]["sha256"], "Local source changed")
            same_media(local_src, original, acquisition=True, deep=True)
        verify_archive_file(archive)
        same_media(original, archive, deep=True)
        matches = [
            s["index"]
            for s in ffprobe_info(archive)["streams"]
            if s.get("codec_name") == "subrip" and embedded_cues(archive, s["index"]) == cues
        ]
        require(len(matches) == 1, "Recovery requires exactly one matching embedded SRT track")

        for k, expected in files.items():
            _check_fingerprint(work.path(k), expected, verify_sha=True)
        work.check_files(verify_hashes=True)
        work.data.update(
            ready=True,
            files=files,
            subtitle=work.key(raw),
            subtitle_index=matches[0],
            copies=copies,
            selection={"raw": work.key(raw), "input": str(raw), "sha256": files[work.key(raw)]["sha256"]},
            recovery={"source": source, "archive_sha256": archive_sha256},
        )
        work.data["pending_downloads"] = {k: v for k, v in work.data.get("pending_downloads", {}).items() if k not in files}
        work.save()
        return work.result()


def capture_workspace(directory: Path, *, timestamps: list[float] | None = None) -> dict:
    """Extract overview or burst candidate frames inside a prepared workspace."""
    with Work(directory) as work:
        verify_work(work)
        archive = work.archive_path()
        duration = float(ffprobe_info(archive)["format"]["duration"])
        times = timestamps if timestamps is not None else [duration * (i + 0.5) / 12 for i in range(12)]
        require(all(math.isfinite(t) and 0 <= t < duration for t in times), "Capture time must be within archive duration")
        if timestamps is None:
            paths, _ = capture_overview(archive, work.prep, count=12, log=work.log)
        else:
            paths = capture_burst(archive, work.prep, timestamps, burst_size=5, log=work.log)
        changed = False
        for p in paths:
            k = work.key(p)
            if k not in work.data["files"]:
                work.record_file(p)
                changed = True
        if changed:
            work.save()
        return work.result(frames=[str(p) for p in paths], timestamps=times)


def clean_workspace(directory: Path, *, apply: bool = False) -> dict:
    """Dry-run or apply safe cleanup of disposable scratch artifacts in a verified workspace."""
    with Work(directory, readonly=not apply) as work:
        verify_work(work, deep=False)
        disposable: list[Path] = []
        ident = work.data["id"]

        # 1. Scratch WAV & temporary pre-subs backup & candidate frames inside transcripts/<id>.prep
        wav = work.workspace / "transcripts" / f"{ident}.wav"
        if wav.is_file():
            disposable.append(wav)
        pre_subs = work.directory / f"{ident}.pre-subs{work.archive_path().suffix}"
        if pre_subs.is_file():
            disposable.append(pre_subs)
        for pattern in ("overview-*.jpg", "candidate-*.jpg", "scene-*.jpg", f"{ident}.from-vtt.srt", f"{ident}.enclosure*"):
            for p in sorted(work.prep.glob(pattern)):
                if p.is_file():
                    disposable.append(p)
        # 2. Exact duplicate copies in transcripts/ when preserved identically in summary directory
        for src_rel, dst_rel in work.data.get("copies", []):
            src_p = work.path(src_rel)
            dst_p = work.path(dst_rel)
            if src_p.is_file() and dst_p.is_file() and src_p != dst_p and sha256_file(src_p) == sha256_file(dst_p):
                if src_p.is_relative_to(work.workspace / "transcripts"):
                    disposable.append(src_p)

        seen: set[Path] = set()
        unique_disposable: list[Path] = []
        for p in disposable:
            if p not in seen:
                seen.add(p)
                unique_disposable.append(p)

        reclaimed = sum(p.stat().st_size for p in unique_disposable if p.is_file())
        if apply and unique_disposable:
            for p in unique_disposable:
                k = work.key(p)
                p.unlink(missing_ok=True)
                work.data["files"].pop(k, None)
            # Rebase subtitle pointer if it pointed to deleted transcript-dir file
            sub_rel = work.data.get("subtitle")
            if sub_rel and not (work.workspace / sub_rel).exists():
                local_sub = work.directory / Path(sub_rel).name
                if local_sub.is_file():
                    work.data["subtitle"] = work.key(local_sub)
            work.data["copies"] = [
                pair for pair in work.data.get("copies", []) if (work.workspace / pair[0]).exists() and (work.workspace / pair[1]).exists()
            ]
            work.save()

        return {
            "status": "ok",
            "applied": apply,
            "directory": str(work.directory),
            "disposable": [str(p) for p in unique_disposable],
            "reclaimed_bytes": reclaimed,
        }
