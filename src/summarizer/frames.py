"""Visual frame extraction: overview, targeted bursts, scene changes, contact-sheet montages, and optimization."""

from pathlib import Path
import shutil

from .core import FFMPEG, FFMPEG_FORCE, ffprobe_info, require, run_cmd, safe_path, stamp_ms


def _media_duration(archive: Path) -> float:
    return float(ffprobe_info(archive)["format"]["duration"])


def capture_overview(archive: Path, out_dir: Path, *, count: int = 12, log: Path | None = None) -> tuple[list[Path], list[float]]:
    """Extract evenly spaced overview JPEG frames across an archive."""
    require(count > 0, "Frame count must be positive")
    duration = _media_duration(archive)
    times = [duration * (i + 0.5) / count for i in range(count)]
    out_dir.mkdir(parents=True, exist_ok=True)
    outputs: list[Path] = []
    for idx, t in enumerate(times, 1):
        out_file = safe_path(out_dir / f"overview-{idx:02d}-001.jpg")
        if not out_file.exists():
            run_cmd([*FFMPEG, "-ss", f"{t:.3f}", "-i", archive, "-map", "0:v:0", "-frames:v", "1", "-q:v", "2", out_file], log=log)
        require(out_file.is_file() and out_file.stat().st_size > 0, f"Empty overview frame: {out_file}")
        outputs.append(out_file)
    return outputs, times


def capture_burst(
    archive: Path,
    out_dir: Path,
    timestamps: list[float],
    *,
    burst_size: int = 5,
    log: Path | None = None,
) -> list[Path]:
    """Extract short multi-frame bursts starting at each requested timestamp (seconds)."""
    duration = _media_duration(archive)
    require(all(0 <= t < duration for t in timestamps), "Capture time must be within archive duration")
    out_dir.mkdir(parents=True, exist_ok=True)
    outputs: list[Path] = []
    for t in timestamps:
        prefix = f"candidate-{t}"
        expected = [safe_path(out_dir / f"{prefix}-{n:03d}.jpg") for n in range(1, burst_size + 1)]
        if not all(p.is_file() and p.stat().st_size > 0 for p in expected):
            require(not any(p.exists() for p in expected), f"Partial capture; inspect before resuming: {prefix}")
            run_cmd(
                [*FFMPEG, "-ss", str(t), "-i", archive, "-map", "0:v:0", "-frames:v", str(burst_size), "-q:v", "2", out_dir / f"{prefix}-%03d.jpg"],
                log=log,
            )
            require(all(p.is_file() and p.stat().st_size > 0 for p in expected), "Incomplete frame burst; choose earlier timestamp")
        outputs.extend(expected)
    return outputs


def capture_scenes(
    archive: Path,
    out_dir: Path,
    *,
    threshold: float = 0.25,
    min_interval: float = 2.0,
    start: float | None = None,
    end: float | None = None,
    max_frames: int = 48,
    log: Path | None = None,
) -> list[dict]:
    """Extract scene-change keyframes (useful for slide decks) and return timestamp metadata."""
    require(0.0 < threshold < 1.0, "Scene threshold must be between 0 and 1")
    duration = _media_duration(archive)
    t_start = 0.0 if start is None else start
    t_end = duration if end is None else min(end, duration)
    require(0.0 <= t_start < t_end, "Invalid scene-capture window")
    out_dir.mkdir(parents=True, exist_ok=True)

    # Clear previous scene run in a clean subdir only when empty; never clobber unknown files.
    pattern = out_dir / "scene-%04d.jpg"
    vf = (
        f"select='eq(n,0)+gt(scene,{threshold})*(isnan(prev_selected_t)+gte(t-prev_selected_t,{min_interval}))',"
        "showinfo,format=yuvj420p"
    )
    cmd = ["ffmpeg", "-v", "info", "-nostdin", "-y"]
    if t_start > 0:
        cmd.extend(["-ss", f"{t_start:.3f}"])
    if end is not None:
        cmd.extend(["-t", f"{t_end - t_start:.3f}"])
    cmd.extend(["-i", str(archive), "-map", "0:v:0", "-vf", vf, "-fps_mode", "vfr", "-frames:v", str(max_frames), "-q:v", "2", str(pattern)])
    # ffmpeg showinfo writes PTS info to stderr.
    import subprocess
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if log:
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("ab") as stream:
            stream.write(("\n$ " + repr(cmd) + "\n").encode())
            stream.write(proc.stderr.encode("utf-8", errors="replace"))
    if proc.returncode != 0 and "Nothing was written into output file" not in proc.stderr:
        require(False, f"Scene extraction failed: {proc.stderr[-1500:]}")

    import re
    pts_list: list[float] = []
    for line in proc.stderr.splitlines():
        if "showinfo" in line:
            m = re.search(r"pts_time:([0-9]+(?:\.[0-9]+)?)", line)
            if m:
                pts_list.append(t_start + float(m.group(1)))

    files = sorted(out_dir.glob("scene-*.jpg"))
    # Fall back gracefully to evenly spaced frames if scene detector emitted zero frames (e.g. static video).
    if not files:
        span = t_end - t_start
        fallback_times = [t_start + span * (i + 0.5) / min(6, max_frames) for i in range(min(6, max_frames))]
        results: list[dict] = []
        for idx, ts in enumerate(fallback_times, 1):
            p = out_dir / f"scene-{idx:04d}.jpg"
            run_cmd([*FFMPEG_FORCE, "-ss", f"{ts:.3f}", "-i", archive, "-map", "0:v:0", "-frames:v", "1", "-q:v", "2", p], log=log)
            results.append({"path": str(p), "timestamp": round(ts, 3), "hms": stamp_ms(int(round(ts * 1000)))[:8]})
        return results

    results = []
    for idx, fpath in enumerate(files):
        ts = pts_list[idx] if idx < len(pts_list) else t_start
        results.append({"path": str(fpath), "timestamp": round(ts, 3), "hms": stamp_ms(int(round(ts * 1000)))[:8]})
    return results


def _find_font() -> str | None:
    candidates = (
        "/System/Library/Fonts/Monaco.ttf",
        "/System/Library/Fonts/Menlo.ttc",
        "/System/Library/Fonts/SFNSMono.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationMono-Regular.ttf",
    )
    return next((c for c in candidates if Path(c).is_file()), None)


def build_montage(
    archive: Path,
    out_dir: Path,
    *,
    interval: float = 240.0,
    cols: int = 4,
    rows: int = 4,
    tile_width: int = 400,
    start: float | None = None,
    end: float | None = None,
    log: Path | None = None,
) -> list[Path]:
    """Sample frames at fixed intervals and build timestamp-labeled contact sheets."""
    require(interval > 0, "Montage interval must be positive")
    duration = _media_duration(archive)
    t_start = 0.0 if start is None else start
    t_end = duration if end is None else min(end, duration)
    require(0.0 <= t_start < t_end, "Invalid montage window")

    tiles_dir = out_dir / "_tiles"
    tiles_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    times: list[float] = []
    t = t_start
    while t < t_end:
        times.append(t)
        t += interval
    if not times:
        times = [t_start]

    tile_paths: list[Path] = []
    has_magick = bool(shutil.which("magick"))
    font = _find_font()
    for idx, ts in enumerate(times, 1):
        raw_tile = tiles_dir / f"tile-{idx:04d}.jpg"
        label = stamp_ms(int(round(ts * 1000)))[:8]
        if not raw_tile.exists():
            run_cmd(
                [*FFMPEG_FORCE, "-ss", f"{ts:.3f}", "-i", archive, "-map", "0:v:0", "-frames:v", "1", "-vf", f"scale={tile_width}:-2", "-q:v", "3", raw_tile],
                log=log,
            )
        if has_magick and font:
            labeled_tile = tiles_dir / f"labeled-{idx:04d}.jpg"
            if not labeled_tile.exists():
                run_cmd(
                    [
                        "magick",
                        raw_tile,
                        "-font",
                        font,
                        "-gravity",
                        "SouthWest",
                        "-fill",
                        "white",
                        "-undercolor",
                        "#000000B0",
                        "-pointsize",
                        "20",
                        "-annotate",
                        "+6+6",
                        label,
                        labeled_tile,
                    ],
                    log=log,
                )
            tile_paths.append(labeled_tile)
        else:
            tile_paths.append(raw_tile)

    per_sheet = max(1, cols * rows)
    sheets: list[Path] = []
    for sheet_idx, offset in enumerate(range(0, len(tile_paths), per_sheet), 1):
        batch = tile_paths[offset : offset + per_sheet]
        sheet_path = safe_path(out_dir / f"montage-{sheet_idx:02d}.jpg")
        if has_magick and font:
            run_cmd(
                [
                    "magick",
                    "montage",
                    "-font",
                    font,
                    *batch,
                    "-tile",
                    f"{cols}x",
                    "-geometry",
                    f"{tile_width}x+4+4",
                    "-background",
                    "#111111",
                    "-quality",
                    "85",
                    sheet_path,
                ],
                log=log,
            )
        else:
            cols_eff = min(cols, len(batch))
            batch_rows = (len(batch) + cols_eff - 1) // cols_eff
            inputs: list[object] = []
            for b in batch:
                inputs.extend(["-i", str(b)])
            filter_in = "".join(f"[{i}:v]" for i in range(len(batch)))
            run_cmd(
                [
                    *FFMPEG_FORCE,
                    *inputs,
                    "-filter_complex",
                    f"{filter_in}concat=n={len(batch)}:v=1:a=0,tile={cols_eff}x{batch_rows}:padding=4:margin=4,format=yuvj420p",
                    "-q:v",
                    "3",
                    sheet_path,
                ],
                log=log,
            )
        sheets.append(sheet_path)
    return sheets


def optimize_images(
    inputs: list[Path],
    out_dir: Path,
    *,
    names: list[str] | None = None,
    max_width: int = 1280,
    quality: int = 85,
    log: Path | None = None,
) -> list[Path]:
    """Strip EXIF/metadata, resize to <= max_width, and write optimized images to out_dir."""
    require(inputs, "No input images provided")
    if names is not None:
        require(len(names) == len(inputs), "--names count must match input image count")
    out_dir.mkdir(parents=True, exist_ok=True)
    has_magick = bool(shutil.which("magick"))
    outputs: list[Path] = []
    for idx, src in enumerate(inputs):
        src_path = safe_path(src)
        require(src_path.is_file(), f"Image not found: {src_path}")
        dest_name = names[idx] if names else src_path.name
        if not Path(dest_name).suffix:
            dest_name += src_path.suffix or ".jpg"
        dest = safe_path(out_dir / dest_name)
        if has_magick:
            run_cmd(["magick", src_path, "-strip", "-quality", str(quality), "-resize", f"{max_width}x>", dest], log=log)
        else:
            run_cmd([*FFMPEG_FORCE, "-i", src_path, "-vf", f"scale='min({max_width},iw)':-2", "-q:v", "2", dest], log=log)
        require(dest.is_file() and dest.stat().st_size > 0, f"Failed optimizing image: {dest}")
        outputs.append(dest)
    return outputs
