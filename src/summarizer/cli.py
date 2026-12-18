"""Unified command-line interface for summarizer."""

import argparse
import json
from pathlib import Path
import sys

from .asr import fetch_diarize_models, models_status
from .conference import build_index, extract_talk_frames, init_session, set_talks, transcribe_talks
from .config import load_config, set_config_value
from .core import SummarizerError, parse_timestamp_seconds, safe_path
from .dossier import add_source, dossier_status, init_dossier, scaffold_synthesis
from .frames import build_montage, capture_scenes, optimize_images
from .gist import publish_gist
from .lint import check_directory, check_vault
from .media import Work, capture_workspace, clean_workspace, prepare_video, recover_workspace
from .obsidian import publish_all, publish_summary
from .podcast import label_speakers, list_episodes, prepare_podcast, transcribe_workspace
from .recipe import prepare_recipe
from .textbook import crop_figure, prepare_textbook, textbook_toc


def _add_prepare_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("source", help="Video URL or local video file path")
    parser.add_argument("--workspace", help="Local workspace root override")
    parser.add_argument("--slug", required=True, help="4-6 word lowercase hyphenated slug")
    for option in ("id", "title", "speaker", "date", "source-url", "subtitles"):
        parser.add_argument(f"--{option}")
    parser.add_argument("--subtitle-stream", type=int, help="Absolute ffprobe subtitle stream index")
    parser.add_argument("--language", help="Preferred subtitle/ASR language (default: en)")
    parser.add_argument("--model", help="Path to Whisper GGML model file")
    parser.add_argument(
        "--source-subtitles-checked",
        action="store_true",
        help="Confirm archive.org direct sidecars were checked and none were usable",
    )
    parser.add_argument(
        "--keep-pre-subs",
        action="store_true",
        help="Retain <id>.pre-subs.mkv backup alongside final archive",
    )
    parser.add_argument(
        "--no-group-transcript",
        action="store_true",
        help="Emit one line per cue instead of grouping cues into paragraphs",
    )


def build_parser() -> argparse.ArgumentParser:
    """Build top-level ArgumentParser for summarizer."""
    parser = argparse.ArgumentParser(prog="summarizer", description="Archival media, document, and recipe summarizer helper")
    sub = parser.add_subparsers(dest="command", required=True)

    # Video preparation (prepare + video alias)
    for name in ("prepare", "video"):
        p = sub.add_parser(name, help="Acquire archival .mkv, subtitles/ASR, and grouped transcript")
        _add_prepare_args(p)

    # Legacy-compatible recovery
    rec = sub.add_parser("recover", help="Verify manually completed workspace and update manifest")
    rec.add_argument("directory", help="Summary directory")
    rec.add_argument("--source", required=True, help="Exact recorded source")
    rec.add_argument("--archive-sha256", required=True, help="Expected SHA-256 of final archive")
    rec.add_argument("--subtitles", required=True, help="Original SRT in source workspace")
    rec.add_argument("--provenance", nargs="*", default=[], help="Extra sidecars with matching summary copies")

    # Capture (backwards-compatible) + rich frames subcommand
    cap = sub.add_parser("capture", help="Capture 12 overview frames or 5-frame bursts at --at seconds")
    cap.add_argument("directory", help="Summary directory")
    cap.add_argument("--at", nargs="+", type=float, help="Timestamps in seconds")

    frames_p = sub.add_parser("frames", help="Extract overview, bursts, scene keyframes, contact sheets, or optimize images")
    frames_sub = frames_p.add_subparsers(dest="frames_cmd", required=True)

    f_ov = frames_sub.add_parser("overview", help="Extract 12 evenly spaced overview frames")
    f_ov.add_argument("directory")
    f_ov.add_argument("--at", nargs="+", type=float)

    f_sc = frames_sub.add_parser("scenes", help="Extract scene-change keyframes (for slide decks)")
    f_sc.add_argument("directory")
    f_sc.add_argument("--threshold", type=float, default=0.25)
    f_sc.add_argument("--min-interval", type=float, default=2.0)
    f_sc.add_argument("--start", help="Window start (seconds or HH:MM:SS)")
    f_sc.add_argument("--end", help="Window end (seconds or HH:MM:SS)")
    f_sc.add_argument("--max-frames", type=int, default=48)

    f_mon = frames_sub.add_parser("montage", help="Build timestamp-labeled contact sheets")
    f_mon.add_argument("directory")
    f_mon.add_argument("--interval", type=float, default=240.0, help="Sampling interval in seconds (default: 240)")
    f_mon.add_argument("--cols", type=int, default=4)
    f_mon.add_argument("--rows", type=int, default=4)
    f_mon.add_argument("--start", help="Window start (seconds or HH:MM:SS)")
    f_mon.add_argument("--end", help="Window end (seconds or HH:MM:SS)")

    f_opt = frames_sub.add_parser("optimize", help="Strip metadata & resize selected frames into output images/")
    f_opt.add_argument("images", nargs="+", help="Input image files")
    f_opt.add_argument("--out", required=True, help="Destination directory (e.g. local/summaries/<slug>/images)")
    f_opt.add_argument("--names", nargs="+", help="Optional destination filenames matching inputs")
    f_opt.add_argument("--max-width", type=int, default=1280)
    f_opt.add_argument("--quality", type=int, default=85)

    # Check & verify
    ver = sub.add_parser("verify", help="Read-only verification of prepared workspace")
    ver.add_argument("directory")
    ver.add_argument("--deep", action="store_true", help="Include full streaming packet hash comparison")

    chk = sub.add_parser("check", help="Validate workspace archive + markdown links/anchors/timestamps, or an Obsidian vault")
    chk.add_argument("directory", nargs="?", help="Summary directory to check")
    chk.add_argument("--vault", help="Obsidian vault directory to lint")
    chk.add_argument("--deep", action="store_true", help="Run full streaming packet verification")

    # Clean
    cln = sub.add_parser("clean", help="Dry-run or apply cleanup of disposable scratch artifacts")
    cln.add_argument("directory")
    cln.add_argument("--apply", action="store_true", help="Delete listed disposable files")

    # Publish
    pub = sub.add_parser("publish", help="Publish summaries to Obsidian vault or GitHub Gist")
    pub_sub = pub.add_subparsers(dest="publish_target", required=True)

    p_obs = pub_sub.add_parser("obsidian", help="Publish one summary directory or --all summaries to an Obsidian vault")
    p_obs.add_argument("directory", nargs="?", help="Summary directory to publish")
    p_obs.add_argument("--all", action="store_true", help="Publish all summaries in workspace/summaries")
    p_obs.add_argument("--workspace", help="Workspace root override")
    p_obs.add_argument("--vault", help="Obsidian vault path override")
    p_obs.add_argument("--type", dest="content_type", choices=["video", "podcast", "conference", "dossier", "recipe", "textbook-chapter"])
    p_obs.add_argument("--link-style", choices=["wikilink", "markdown"], default="wikilink")
    p_obs.add_argument("--dry-run", action="store_true")

    p_gist = pub_sub.add_parser("gist", help="Publish a summary directory to GitHub Gist")
    p_gist.add_argument("directory", help="Summary directory to publish")
    p_gist.add_argument("--file", dest="md_file", help="Specific markdown file inside directory")
    p_gist.add_argument("--public", action="store_true", help="Create a public gist (default: secret)")
    p_gist.add_argument("--update", dest="update_gist_id", help="Existing gist ID or URL to update")
    p_gist.add_argument("--description", help="Override gist description")
    p_gist.add_argument("--dry-run", action="store_true")

    # Config
    cfg = sub.add_parser("config", help="Inspect or update ~/.config/summarizer/config.toml")
    cfg_sub = cfg.add_subparsers(dest="config_cmd", required=True)
    cfg_sub.add_parser("show", help="Print resolved configuration")
    cfg_set = cfg_sub.add_parser("set", help="Set a config value")
    cfg_set.add_argument("key")
    cfg_set.add_argument("value")

    # Podcast
    pod = sub.add_parser("podcast", help="List RSS episodes, archive audio-only .mka, diarize, and label speakers")
    pod_sub = pod.add_subparsers(dest="podcast_cmd", required=True)
    pod_list = pod_sub.add_parser("list", help="List episodes from an RSS/Atom feed")
    pod_list.add_argument("source", help="RSS/Atom feed URL or local XML path")
    pod_list.add_argument("--limit", type=int, default=15)

    pod_prep = pod_sub.add_parser("prepare", help="Prepare audio-only .mka archive, transcript, and speaker diarization")
    pod_prep.add_argument("source", help="RSS feed, audio URL, video URL, or local audio file")
    pod_prep.add_argument("--workspace", help="Workspace root override")
    pod_prep.add_argument("--slug", required=True)
    pod_prep.add_argument("--episode", default="0", help="Episode index (0=latest) or title substring")
    for option in ("id", "title", "show", "date", "subtitles", "language", "model"):
        pod_prep.add_argument(f"--{option}")
    pod_prep.add_argument("--diarize", choices=["auto", "sherpa-onnx", "tinydiarize", "off"])
    pod_prep.add_argument("--num-speakers", type=int)

    pod_lbl = pod_sub.add_parser("label", help="Map speaker IDs to names (e.g. SPEAKER_00='Host Name')")
    pod_lbl.add_argument("directory")
    pod_lbl.add_argument("mappings", nargs="+", help="SPEAKER_ID=Name pairs")

    # Transcribe / re-diarize existing workspace
    trn = sub.add_parser("transcribe", help="Run or re-run ASR and speaker diarization on a prepared workspace")
    trn.add_argument("directory")
    trn.add_argument("--language")
    trn.add_argument("--model")
    trn.add_argument("--diarize", choices=["auto", "sherpa-onnx", "tinydiarize", "off"])
    trn.add_argument("--num-speakers", type=int)

    # Models status / download
    mod = sub.add_parser("models", help="Inspect or download local ASR and diarization models")
    mod_sub = mod.add_subparsers(dest="models_cmd", required=True)
    mod_sub.add_parser("status", help="Show installed Whisper and sherpa-onnx diarization models")
    mod_fetch = mod_sub.add_parser("fetch", help="Download local models (currently: diarize)")
    mod_fetch.add_argument("kind", choices=["diarize"])
    mod_fetch.add_argument("--force", action="store_true")

    # Conference sessions
    conf = sub.add_parser("conference", help="Multi-talk session archiving, MKV chapters, talk slicing, and MOC indexing")
    conf_sub = conf.add_subparsers(dest="conference_cmd", required=True)

    c_init = conf_sub.add_parser("init", help="Acquire shared conference .mkv and generate timestamped contact sheets")
    c_init.add_argument("source")
    c_init.add_argument("--workspace")
    c_init.add_argument("--slug", required=True)
    c_init.add_argument("--title")
    c_init.add_argument("--event")
    c_init.add_argument("--date")
    c_init.add_argument("--subtitles")
    c_init.add_argument("--montage-interval", type=float, default=240.0)

    c_set = conf_sub.add_parser("set-talks", help="Register talk boundaries, create talk dirs, and write MKV chapters")
    c_set.add_argument("directory")
    c_set.add_argument("--schedule", help="JSON or CSV schedule file")
    c_set.add_argument("--talk", action="append", help="Repeatable START|END|TITLE[|SPEAKER]")
    c_set.add_argument("--no-chapters", action="store_true")

    c_tr = conf_sub.add_parser("transcribe", help="Slice/transcribe individual talks")
    c_tr.add_argument("directory")
    c_tr.add_argument("--talk", nargs="+", type=int, help="1-based talk numbers (default: all)")
    c_tr.add_argument("--language")
    c_tr.add_argument("--model")
    c_tr.add_argument("--diarize", choices=["auto", "sherpa-onnx", "tinydiarize", "off"])
    c_tr.add_argument("--num-speakers", type=int)

    c_fr = conf_sub.add_parser("frames", help="Extract slides/frames for a specific talk window")
    c_fr.add_argument("directory")
    c_fr.add_argument("--talk", type=int, required=True)
    c_fr.add_argument("--mode", choices=["scenes", "montage", "burst"], default="scenes")
    c_fr.add_argument("--threshold", type=float, default=0.25)
    c_fr.add_argument("--interval", type=float, default=30.0)
    c_fr.add_argument("--at", nargs="+", type=float)

    c_idx = conf_sub.add_parser("index", help="Build or refresh conference README.md Map of Content")
    c_idx.add_argument("directory")

    # Dossiers
    dos = sub.add_parser("dossier", help="Multi-source research dossiers (video, podcast, web, PDF, markdown)")
    dos_sub = dos.add_subparsers(dest="dossier_cmd", required=True)

    d_init = dos_sub.add_parser("init", help="Initialize a multi-source dossier directory")
    d_init.add_argument("--workspace")
    d_init.add_argument("--slug", required=True)
    d_init.add_argument("--title")

    d_add = dos_sub.add_parser("add", help="Ingest a source into an existing dossier")
    d_add.add_argument("directory")
    d_add.add_argument("source", help="URL or local file path")
    d_add.add_argument("--kind", choices=["auto", "video", "podcast", "web", "pdf", "markdown"], default="auto")
    d_add.add_argument("--id")
    d_add.add_argument("--label")
    d_add.add_argument("--subtitles")
    d_add.add_argument("--language")

    d_st = dos_sub.add_parser("status", help="List ingested dossier sources and word counts")
    d_st.add_argument("directory")

    d_sc = dos_sub.add_parser("scaffold", help="Generate initial source-synthesis.md scaffold if absent")
    d_sc.add_argument("directory")

    # Cooking recipes
    recp = sub.add_parser("recipe", help="Extract cooking recipes from websites, videos, or cookbooks (PDF/EPUB/photos)")
    recp_sub = recp.add_subparsers(dest="recipe_cmd", required=True)
    r_prep = recp_sub.add_parser("prepare", help="Prepare structured recipe workspace and recipe.draft.md")
    r_prep.add_argument("sources", nargs="+", help="Recipe URL, video file, PDF/EPUB, or page photos")
    r_prep.add_argument("--workspace")
    r_prep.add_argument("--slug", required=True)
    r_prep.add_argument("--from", dest="source_from", choices=["auto", "web", "video", "book"], default="auto")
    r_prep.add_argument("--title")
    r_prep.add_argument("--author")
    r_prep.add_argument("--book")
    r_prep.add_argument("--isbn")
    r_prep.add_argument("--edition")
    r_prep.add_argument("--page")
    r_prep.add_argument("--pages", help="PDF page or range (e.g. 42-44)")
    r_prep.add_argument("--section", help="EPUB chapter index or title match")
    r_prep.add_argument("--subtitles")

    # Textbook chapters
    tb = sub.add_parser("textbook", help="Inspect TOC, extract PDF/EPUB textbook chapters, and crop page figures")
    tb_sub = tb.add_subparsers(dest="textbook_cmd", required=True)

    tb_toc = tb_sub.add_parser("toc", help="Print table of contents / chapter bounds for PDF or EPUB")
    tb_toc.add_argument("source", help="PDF or EPUB file path")

    tb_prep = tb_sub.add_parser("prepare", help="Extract chapter text, rendered pages/images, and chapter.draft.md")
    tb_prep.add_argument("sources", nargs="+", help="PDF, EPUB, or scanned page images")
    tb_prep.add_argument("--workspace")
    tb_prep.add_argument("--slug", required=True)
    tb_prep.add_argument("--chapter", help="Chapter number or title substring")
    tb_prep.add_argument("--pages", help="PDF page range (e.g. 55-82)")
    tb_prep.add_argument("--book", help="Book title override")
    tb_prep.add_argument("--authors", nargs="+", help="Author name(s)")
    tb_prep.add_argument("--edition")
    tb_prep.add_argument("--isbn")
    tb_prep.add_argument("--title", help="Chapter title override")
    tb_prep.add_argument("--no-render-pages", action="store_true", help="Skip PNG page rendering for PDF")
    tb_prep.add_argument("--dpi", type=int, default=150)

    tb_crop = tb_sub.add_parser("crop", help="Crop a diagram/equation from a rendered PDF page into images/")
    tb_crop.add_argument("directory")
    tb_crop.add_argument("--page", type=int, required=True)
    tb_crop.add_argument("--box", required=True, help="Pixel bounding box x,y,w,h")
    tb_crop.add_argument("--name", required=True, help="Output figure filename (under images/)")
    tb_crop.add_argument("--max-width", type=int, default=1280)

    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entry point returning 0 on success or 1 on blocked/domain error."""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        result = _dispatch(args)
        print(json.dumps(result))
        return 0
    except (OSError, ValueError, KeyError, TypeError, SummarizerError) as error:
        print(json.dumps({"status": "blocked", "error": str(error), "warnings": ["Partial files preserved; no cleanup performed."]}))
        return 1


def _dispatch(args: argparse.Namespace) -> dict:
    cmd = args.command
    if cmd in ("prepare", "video"):
        cfg = load_config(workspace=args.workspace, whisper_model=args.model, language=args.language)
        return prepare_video(
            cfg,
            source=args.source,
            slug=args.slug,
            ident=args.id,
            title=args.title,
            speaker=args.speaker,
            date=args.date,
            source_url=args.source_url,
            subtitles=args.subtitles,
            subtitle_stream=args.subtitle_stream,
            language=args.language,
            model=args.model,
            source_subtitles_checked=args.source_subtitles_checked,
            keep_pre_subs=args.keep_pre_subs,
            group_transcript=not args.no_group_transcript,
        )
    if cmd == "recover":
        return recover_workspace(
            Path(args.directory),
            source=args.source,
            archive_sha256=args.archive_sha256,
            subtitles=args.subtitles,
            provenance=args.provenance,
        )
    if cmd == "capture":
        return capture_workspace(Path(args.directory), timestamps=args.at)
    if cmd == "frames":
        return _dispatch_frames(args)
    if cmd == "verify":
        from .media import verify_work
        with Work(Path(args.directory), readonly=True, verify_hashes=True) as work:
            return verify_work(work, deep=args.deep)
    if cmd == "check":
        if args.vault:
            res = check_vault(Path(args.vault))
        else:
            if not args.directory:
                raise SummarizerError("Provide a summary directory or --vault PATH")
            res = check_directory(Path(args.directory), deep=args.deep)
        if res.get("errors"):
            raise SummarizerError("; ".join(res["errors"]))
        return res
    if cmd == "clean":
        return clean_workspace(Path(args.directory), apply=args.apply)
    if cmd == "publish":
        return _dispatch_publish(args)
    if cmd == "config":
        if args.config_cmd == "show":
            return {"status": "ok", **load_config().to_dict()}
        cfg = set_config_value(args.key, args.value)
        return {"status": "ok", **cfg.to_dict()}
    if cmd == "podcast":
        return _dispatch_podcast(args)
    if cmd == "transcribe":
        cfg = load_config(whisper_model=args.model, language=args.language, diarize_backend=args.diarize)
        return transcribe_workspace(
            Path(args.directory),
            cfg,
            language=args.language,
            model=args.model,
            diarize=args.diarize,
            num_speakers=args.num_speakers,
        )
    if cmd == "models":
        cfg = load_config()
        if args.models_cmd == "status":
            return models_status(cfg)
        return fetch_diarize_models(cfg, force=args.force)
    if cmd == "conference":
        return _dispatch_conference(args)
    if cmd == "dossier":
        return _dispatch_dossier(args)
    if cmd == "recipe":
        if args.recipe_cmd == "prepare":
            cfg = load_config(workspace=args.workspace)
            return prepare_recipe(
                cfg,
                sources=args.sources,
                slug=args.slug,
                source_from=args.source_from,
                title=args.title,
                author=args.author,
                book=args.book,
                isbn=args.isbn,
                edition=args.edition,
                page=args.page,
                pages=args.pages,
                section=args.section,
                subtitles=args.subtitles,
            )
    if cmd == "textbook":
        return _dispatch_textbook(args)
    raise SummarizerError(f"Unknown command: {cmd}")


def _dispatch_textbook(args: argparse.Namespace) -> dict:
    sub = args.textbook_cmd
    if sub == "toc":
        return textbook_toc(args.source)
    if sub == "prepare":
        cfg = load_config(workspace=args.workspace)
        return prepare_textbook(
            cfg,
            sources=args.sources,
            slug=args.slug,
            chapter=args.chapter,
            pages=args.pages,
            book=args.book,
            authors=args.authors,
            edition=args.edition,
            isbn=args.isbn,
            title=args.title,
            render_pages=not args.no_render_pages,
            dpi=args.dpi,
        )
    if sub == "crop":
        return crop_figure(
            Path(args.directory),
            page=args.page,
            box=args.box,
            name=args.name,
            max_width=args.max_width,
        )
    raise SummarizerError(f"Unknown textbook subcommand: {sub}")


def _dispatch_dossier(args: argparse.Namespace) -> dict:
    sub = args.dossier_cmd
    if sub == "init":
        cfg = load_config(workspace=args.workspace)
        return init_dossier(cfg, slug=args.slug, title=args.title)
    if sub == "add":
        cfg = load_config(language=args.language)
        return add_source(
            Path(args.directory),
            cfg,
            args.source,
            kind=args.kind,
            ident=args.id,
            label=args.label,
            subtitles=args.subtitles,
            language=args.language,
        )
    if sub == "status":
        return dossier_status(Path(args.directory))
    if sub == "scaffold":
        return scaffold_synthesis(Path(args.directory))
    raise SummarizerError(f"Unknown dossier subcommand: {sub}")


def _dispatch_conference(args: argparse.Namespace) -> dict:
    sub = args.conference_cmd
    if sub == "init":
        cfg = load_config(workspace=args.workspace)
        return init_session(
            cfg,
            source=args.source,
            slug=args.slug,
            title=args.title,
            event=args.event,
            date=args.date,
            subtitles=args.subtitles,
            montage_interval=args.montage_interval,
        )
    if sub == "set-talks":
        return set_talks(
            Path(args.directory),
            schedule=args.schedule,
            talks=args.talk,
            write_chapters=not args.no_chapters,
        )
    if sub == "transcribe":
        cfg = load_config(whisper_model=args.model, language=args.language, diarize_backend=args.diarize)
        return transcribe_talks(
            Path(args.directory),
            cfg,
            talk_numbers=args.talk,
            language=args.language,
            model=args.model,
            diarize=args.diarize,
            num_speakers=args.num_speakers,
        )
    if sub == "frames":
        return extract_talk_frames(
            Path(args.directory),
            talk_number=args.talk,
            mode=args.mode,
            threshold=args.threshold,
            interval=args.interval,
            timestamps=args.at,
        )
    if sub == "index":
        return build_index(Path(args.directory))
    raise SummarizerError(f"Unknown conference subcommand: {sub}")


def _dispatch_podcast(args: argparse.Namespace) -> dict:
    sub = args.podcast_cmd
    if sub == "list":
        return list_episodes(args.source, limit=args.limit)
    if sub == "prepare":
        cfg = load_config(workspace=args.workspace, whisper_model=args.model, language=args.language, diarize_backend=args.diarize)
        return prepare_podcast(
            cfg,
            source=args.source,
            slug=args.slug,
            episode=args.episode,
            ident=args.id,
            title=args.title,
            show=args.show,
            date=args.date,
            subtitles=args.subtitles,
            language=args.language,
            model=args.model,
            diarize=args.diarize,
            num_speakers=args.num_speakers,
        )
    if sub == "label":
        mapping: dict[str, str] = {}
        for item in args.mappings:
            if "=" not in item:
                raise SummarizerError(f"Invalid speaker mapping '{item}'; expected SPEAKER_ID=Name")
            k, _, v = item.partition("=")
            mapping[k.strip()] = v.strip()
        return label_speakers(Path(args.directory), mapping)
    raise SummarizerError(f"Unknown podcast subcommand: {sub}")


def _resolve_archive_and_prep(directory: Path) -> tuple[Path, Path, Path | None]:
    d = safe_path(directory)
    try:
        with Work(d, readonly=True) as work:
            return work.archive_path(), work.prep, work.prep / "commands.log"
    except SummarizerError:
        mkvs = sorted(d.glob("*.mkv"))
        if not mkvs:
            raise
        prep = d / "frames"
        return mkvs[0], prep, None


def _dispatch_frames(args: argparse.Namespace) -> dict:
    sub = args.frames_cmd
    if sub == "overview":
        return capture_workspace(Path(args.directory), timestamps=args.at)
    if sub == "optimize":
        out_paths = optimize_images(
            [Path(p) for p in args.images],
            Path(args.out),
            names=args.names,
            max_width=args.max_width,
            quality=args.quality,
        )
        return {"status": "ok", "images": [str(p) for p in out_paths]}

    archive, prep, log = _resolve_archive_and_prep(Path(args.directory))
    start = parse_timestamp_seconds(args.start) if args.start else None
    end = parse_timestamp_seconds(args.end) if args.end else None
    if sub == "scenes":
        items = capture_scenes(
            archive,
            prep / "scenes",
            threshold=args.threshold,
            min_interval=args.min_interval,
            start=start,
            end=end,
            max_frames=args.max_frames,
            log=log,
        )
        return {"status": "ok", "archive": str(archive), "frames": items}
    if sub == "montage":
        sheets = build_montage(
            archive,
            prep / "montage",
            interval=args.interval,
            cols=args.cols,
            rows=args.rows,
            start=start,
            end=end,
            log=log,
        )
        return {"status": "ok", "archive": str(archive), "montages": [str(p) for p in sheets]}
    raise SummarizerError(f"Unknown frames subcommand: {sub}")


def _dispatch_publish(args: argparse.Namespace) -> dict:
    if args.publish_target == "obsidian":
        cfg = load_config(workspace=args.workspace, vault=args.vault)
        if args.all:
            return publish_all(
                cfg.workspace / "summaries",
                cfg.vault,
                link_style=args.link_style,
                dry_run=args.dry_run,
            )
        if not args.directory:
            raise SummarizerError("Provide a summary directory or --all")
        return publish_summary(
            Path(args.directory),
            cfg.vault,
            content_type=args.content_type,
            link_style=args.link_style,
            dry_run=args.dry_run,
        )
    if args.publish_target == "gist":
        return publish_gist(
            Path(args.directory),
            md_file=Path(args.md_file) if args.md_file else None,
            public=args.public,
            update_gist_id=args.update_gist_id,
            description=args.description,
            dry_run=args.dry_run,
        )
    raise SummarizerError(f"Unknown publish target: {args.publish_target}")


if __name__ == "__main__":
    sys.exit(main())
