"""Orthogonal 13-verb CLI for summarizer v1.0."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import xml.etree.ElementTree as ET

from .asr import fetch_diarize_models, models_status
from .check import check_item, check_vault
from .config import load_config, set_config_value
from .core import SummarizerError
from .gist import publish_gist
from .manifest import clean_item
from .media import relabel_item_speakers, retranscribe_item
from .obsidian import publish_all, publish_summary
from .workflows import (
    add_source,
    build_conference_index,
    ingest,
    inspect_source,
    run_visuals,
    scaffold_item,
    set_talks,
    transcribe_talks,
)


def build_parser() -> argparse.ArgumentParser:
    """Build the top-level ArgumentParser with 13 orthogonal verbs."""
    parser = argparse.ArgumentParser(prog="summarizer", description="Unified archival media, document, recipe, and textbook CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    # 1. ingest
    ing = sub.add_parser("ingest", help="Acquire any video, podcast, conference, recipe, textbook, or dossier")
    ing.add_argument("sources", nargs="*", help="Source URL(s) or local file path(s) (omit for empty dossier)")
    ing.add_argument("--slug", required=True, help="Lowercase hyphenated item slug")
    ing.add_argument("--kind", choices=["auto", "video", "podcast", "conference", "recipe", "textbook", "dossier"], default="auto")
    ing.add_argument("--workspace")
    ing.add_argument("--id", dest="source_id")
    ing.add_argument("--title")
    ing.add_argument("--author")
    ing.add_argument("--show")
    ing.add_argument("--event")
    ing.add_argument("--date")
    ing.add_argument("--episode", default="0", help="Podcast episode index (0=latest) or title match")
    ing.add_argument("--subtitles")
    ing.add_argument("--subtitle-stream", type=int)
    ing.add_argument("--language")
    ing.add_argument("--model")
    ing.add_argument("--diarize", choices=["auto", "sherpa-onnx", "tinydiarize", "off"])
    ing.add_argument("--num-speakers", type=int)
    ing.add_argument("--source-subtitles-checked", action="store_true")
    ing.add_argument("--no-group-transcript", action="store_true")
    ing.add_argument("--montage-interval", type=float, default=240.0)
    ing.add_argument("--from", dest="source_from", choices=["auto", "web", "video", "book"], default="auto")
    ing.add_argument("--book")
    ing.add_argument("--authors", nargs="+")
    ing.add_argument("--edition")
    ing.add_argument("--isbn")
    ing.add_argument("--page")
    ing.add_argument("--pages")
    ing.add_argument("--chapter")
    ing.add_argument("--no-render-pages", action="store_true")
    ing.add_argument("--dpi", type=int, default=150)
    ing.add_argument("--copy-source", action="store_true", help="Copy large source PDF/EPUB into item directory")

    # 2. add
    add = sub.add_parser("add", help="Add a source (web, pdf, epub, markdown, video, podcast) to an existing item")
    add.add_argument("directory")
    add.add_argument("source")
    add.add_argument("--kind", choices=["auto", "video", "podcast", "web", "pdf", "epub", "markdown"], default="auto")
    add.add_argument("--id", dest="source_id")
    add.add_argument("--label")
    add.add_argument("--subtitles")
    add.add_argument("--language")
    add.add_argument("--chapter")
    add.add_argument("--episode", default="0", help="Podcast episode index (0=latest) or title match")
    add.add_argument("--copy-source", action="store_true")

    # 3. inspect
    ins = sub.add_parser("inspect", help="Read-only inspection of RSS episodes, PDF/EPUB TOC, or media probe")
    ins.add_argument("source")
    ins.add_argument("--limit", type=int, default=15)

    # 4. scaffold
    scf = sub.add_parser("scaffold", help="Generate synthesis.md (dossier) or README.md (conference)")
    scf.add_argument("directory")

    # 5. talks
    tlk = sub.add_parser("talks", help="Manage conference session talks (set, transcribe, index)")
    tlk_sub = tlk.add_subparsers(dest="talks_cmd", required=True)
    t_set = tlk_sub.add_parser("set", help="Register talk boundaries and write MKV chapters")
    t_set.add_argument("directory")
    t_set.add_argument("--schedule")
    t_set.add_argument("--talk", action="append", help="START|END|TITLE[|SPEAKER]")
    t_set.add_argument("--no-chapters", action="store_true")

    t_tr = tlk_sub.add_parser("transcribe", help="Slice or transcribe individual conference talks")
    t_tr.add_argument("directory")
    t_tr.add_argument("--talk", nargs="+", type=int)
    t_tr.add_argument("--language")
    t_tr.add_argument("--model")
    t_tr.add_argument("--diarize", choices=["auto", "sherpa-onnx", "tinydiarize", "off"])
    t_tr.add_argument("--num-speakers", type=int)

    t_idx = tlk_sub.add_parser("index", help="Build or refresh conference README.md MOC")
    t_idx.add_argument("directory")

    # 6. transcribe
    trn = sub.add_parser("transcribe", help="Run or re-run ASR and diarization on any media item")
    trn.add_argument("directory")
    trn.add_argument("--source-id")
    trn.add_argument("--language")
    trn.add_argument("--model")
    trn.add_argument("--diarize", choices=["auto", "sherpa-onnx", "tinydiarize", "off"])
    trn.add_argument("--num-speakers", type=int)
    trn.add_argument("--reuse-transcript", action="store_true", help="Reuse existing SRT instead of rerunning ASR")

    # 7. speakers
    spk = sub.add_parser("speakers", help="Relabel speaker IDs (e.g. SPEAKER_00=Alice)")
    spk.add_argument("directory")
    spk.add_argument("mappings", nargs="+")
    spk.add_argument("--source-id")

    # 8. visuals
    vis = sub.add_parser("visuals", help="Extract overview frames, bursts, scenes, montages, crops, or optimize images")
    vis_sub = vis.add_subparsers(dest="visuals_cmd", required=True)
    for name in ("overview", "burst", "scenes", "montage"):
        p = vis_sub.add_parser(name)
        p.add_argument("directory")
        p.add_argument("--talk", type=int)
        if name == "burst":
            p.add_argument("--at", nargs="+", type=float, required=True)
        if name == "scenes":
            p.add_argument("--threshold", type=float, default=0.25)
            p.add_argument("--min-interval", type=float, default=2.0)
            p.add_argument("--start")
            p.add_argument("--end")
            p.add_argument("--max-frames", type=int, default=48)
        if name == "montage":
            p.add_argument("--interval", type=float, default=240.0)
            p.add_argument("--cols", type=int, default=4)
            p.add_argument("--rows", type=int, default=4)
            p.add_argument("--start")
            p.add_argument("--end")

    v_crop = vis_sub.add_parser("crop", help="Crop a diagram or equation from rendered page PNGs into images/")
    v_crop.add_argument("directory")
    v_crop.add_argument("--page", type=int, required=True)
    v_crop.add_argument("--box", required=True, help="x,y,w,h pixels")
    v_crop.add_argument("--name", required=True)
    v_crop.add_argument("--max-width", type=int, default=1280)

    v_opt = vis_sub.add_parser("optimize", help="Strip metadata and resize selected images")
    v_opt.add_argument("images", nargs="+")
    v_opt.add_argument("--out", required=True)
    v_opt.add_argument("--names", nargs="+")
    v_opt.add_argument("--max-width", type=int, default=1280)
    v_opt.add_argument("--quality", type=int, default=85)

    # 9. check
    chk = sub.add_parser("check", help="Read-only verification of an item or Obsidian vault")
    chk.add_argument("directory", nargs="?")
    chk.add_argument("--vault")
    chk.add_argument("--deep", action="store_true")

    # 10. clean
    cln = sub.add_parser("clean", help="Dry-run or remove disposable .work/ artifacts")
    cln.add_argument("directory")
    cln.add_argument("--apply", action="store_true")
    cln.add_argument("--include-pages", action="store_true")

    # 11. publish
    pub = sub.add_parser("publish", help="Publish summaries to Obsidian vault or GitHub Gist")
    pub_sub = pub.add_subparsers(dest="publish_target", required=True)
    p_obs = pub_sub.add_parser("obsidian")
    p_obs.add_argument("directory", nargs="?")
    p_obs.add_argument("--all", action="store_true")
    p_obs.add_argument("--workspace")
    p_obs.add_argument("--vault")
    p_obs.add_argument("--type", dest="content_type", choices=["video", "podcast", "conference", "dossier", "recipe", "textbook", "textbook-chapter"])
    p_obs.add_argument("--link-style", choices=["wikilink", "markdown"], default="wikilink")
    p_obs.add_argument("--dry-run", action="store_true")

    p_gist = pub_sub.add_parser("gist")
    p_gist.add_argument("directory")
    p_gist.add_argument("--file", dest="md_file")
    p_gist.add_argument("--public", action="store_true")
    p_gist.add_argument("--update", dest="update_gist_id")
    p_gist.add_argument("--description")
    p_gist.add_argument("--dry-run", action="store_true")

    # 12. config
    cfg = sub.add_parser("config", help="Show or update ~/.config/summarizer/config.toml")
    cfg_sub = cfg.add_subparsers(dest="config_cmd", required=True)
    cfg_sub.add_parser("show")
    c_set = cfg_sub.add_parser("set")
    c_set.add_argument("key")
    c_set.add_argument("value")

    # 13. models
    mod = sub.add_parser("models", help="Inspect or download local diarization models")
    mod_sub = mod.add_subparsers(dest="models_cmd", required=True)
    mod_sub.add_parser("status")
    m_fetch = mod_sub.add_parser("fetch")
    m_fetch.add_argument("kind", choices=["diarize"])
    m_fetch.add_argument("--force", action="store_true")

    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entry point returning 0 on ok, 1 on blocked/domain error."""
    args = build_parser().parse_args(argv)
    try:
        res = _dispatch(args)
        print(json.dumps(res))
        return 0
    except (OSError, ValueError, KeyError, TypeError, ET.ParseError, SummarizerError) as exc:
        notes = list(getattr(exc, "__notes__", []))
        payload: dict[str, object] = {
            "status": "blocked",
            "error": f"{exc} ({'; '.join(notes)})" if notes else str(exc),
        }
        if notes:
            payload["notes"] = notes
        print(json.dumps(payload))
        return 1


def _dispatch(args: argparse.Namespace) -> dict:
    cmd = args.command
    if cmd == "ingest":
        cfg = load_config(workspace=args.workspace, whisper_model=args.model, language=args.language, diarize_backend=args.diarize)
        return ingest(
            cfg, sources=args.sources, slug=args.slug, kind=args.kind, source_id=args.source_id,
            title=args.title, author=args.author, show=args.show, event=args.event, date=args.date,
            episode=args.episode, subtitles=args.subtitles, subtitle_stream=args.subtitle_stream,
            language=args.language, model=args.model, diarize=args.diarize, num_speakers=args.num_speakers,
            source_subtitles_checked=args.source_subtitles_checked, group_transcript=not args.no_group_transcript,
            montage_interval=args.montage_interval, source_from=args.source_from, book=args.book,
            authors=args.authors, edition=args.edition, isbn=args.isbn, page=args.page, pages=args.pages,
            chapter=args.chapter, render_pages=not args.no_render_pages, dpi=args.dpi, copy_source=args.copy_source,
        )
    if cmd == "add":
        return add_source(
            Path(args.directory), load_config(language=args.language), args.source,
            kind=args.kind, source_id=args.source_id, label=args.label, subtitles=args.subtitles,
            language=args.language, chapter=args.chapter, episode=args.episode, copy_source=args.copy_source,
        )
    if cmd == "inspect":
        return inspect_source(args.source, load_config(), limit=args.limit)
    if cmd == "scaffold":
        return scaffold_item(Path(args.directory))
    if cmd == "talks":
        if args.talks_cmd == "set":
            return set_talks(Path(args.directory), schedule=args.schedule, talks=args.talk, write_chapters=not args.no_chapters)
        if args.talks_cmd == "transcribe":
            cfg = load_config(whisper_model=args.model, language=args.language, diarize_backend=args.diarize)
            return transcribe_talks(Path(args.directory), cfg, talk_numbers=args.talk, language=args.language, model=args.model, diarize=args.diarize, num_speakers=args.num_speakers)
        if args.talks_cmd == "index":
            return build_conference_index(Path(args.directory))
    if cmd == "transcribe":
        cfg = load_config(whisper_model=args.model, language=args.language, diarize_backend=args.diarize)
        return retranscribe_item(
            Path(args.directory), cfg, source_id=args.source_id, language=args.language,
            model=args.model, diarize=args.diarize, num_speakers=args.num_speakers,
            reuse_transcript=args.reuse_transcript,
        )
    if cmd == "speakers":
        mapping: dict[str, str] = {}
        for item in args.mappings:
            if "=" not in item:
                raise SummarizerError(f"Invalid mapping '{item}'; expected SPEAKER_ID=Name")
            k, _, v = item.partition("=")
            mapping[k.strip()] = v.strip()
        return relabel_item_speakers(Path(args.directory), mapping, source_id=args.source_id)
    if cmd == "visuals":
        act = args.visuals_cmd
        if act == "optimize":
            return run_visuals(None, act, images=args.images, out=args.out, names=args.names, max_width=args.max_width, quality=args.quality)
        if act == "crop":
            return run_visuals(Path(args.directory), act, page=args.page, box=args.box, name=args.name, max_width=args.max_width)
        return run_visuals(
            Path(args.directory), act, talk=args.talk,
            at=getattr(args, "at", None),
            threshold=getattr(args, "threshold", 0.25),
            min_interval=getattr(args, "min_interval", 2.0),
            interval=getattr(args, "interval", 240.0),
            cols=getattr(args, "cols", 4),
            rows=getattr(args, "rows", 4),
            start=getattr(args, "start", None),
            end=getattr(args, "end", None),
            max_frames=getattr(args, "max_frames", 48),
        )
    if cmd == "check":
        res = check_vault(Path(args.vault)) if args.vault else (check_item(Path(args.directory), deep=args.deep) if args.directory else None)
        if res is None:
            raise SummarizerError("Provide an item directory or --vault PATH")
        if res.get("errors"):
            raise SummarizerError("; ".join(res["errors"]))
        return res
    if cmd == "clean":
        return clean_item(Path(args.directory), apply=args.apply, include_pages=args.include_pages)
    if cmd == "publish":
        if args.publish_target == "obsidian":
            cfg = load_config(workspace=args.workspace, vault=args.vault)
            if args.all:
                return publish_all(cfg.workspace / "summaries", cfg.vault, link_style=args.link_style, dry_run=args.dry_run)
            if not args.directory:
                raise SummarizerError("Provide an item directory or --all")
            return publish_summary(Path(args.directory), cfg.vault, content_type=args.content_type, link_style=args.link_style, dry_run=args.dry_run)
        return publish_gist(Path(args.directory), md_file=Path(args.md_file) if args.md_file else None, public=args.public, update_gist_id=args.update_gist_id, description=args.description, dry_run=args.dry_run)
    if cmd == "config":
        if args.config_cmd == "show":
            return {"status": "ok", **load_config().to_dict()}
        return {"status": "ok", **set_config_value(args.key, args.value).to_dict()}
    if cmd == "models":
        cfg = load_config()
        return models_status(cfg) if args.models_cmd == "status" else fetch_diarize_models(cfg, force=args.force)
    raise SummarizerError(f"Unknown command: {cmd}")


if __name__ == "__main__":
    sys.exit(main())
