"""Visual extraction: overview frames, bursts, scenes, montages, crops, and image optimization."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile

from .core import FFMPEG_FORCE, contained_path, require, run_cmd, safe_path, sha256_text, stamp_ms


def _probe_duration(archive: Path) -> float:
    out = run_cmd(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", archive])
    return float(json.loads(out)["format"]["duration"])


def _clear_glob(directory: Path, pattern: str) -> None:
    if directory.is_dir():
        for old in directory.glob(pattern):
            if old.is_file():
                old.unlink()


def extract_overview(
    archive: Path,
    out_dir: Path,
    *,
    count: int = 12,
    start: float | None = None,
    end: float | None = None,
    log: Path | None = None,
) -> tuple[list[Path], list[float]]:
    """Extract evenly spaced overview JPEG frames within [start, end]."""
    require(count > 0, "Frame count must be positive")
    duration = _probe_duration(archive)
    t_start = 0.0 if start is None else start
    t_end = duration if end is None else min(end, duration)
    require(0.0 <= t_start < t_end, "Invalid overview window")
    span = t_end - t_start
    times = [t_start + span * (i + 0.5) / count for i in range(count)]
    out_dir.mkdir(parents=True, exist_ok=True)
    _clear_glob(out_dir, "overview-*.jpg")
    outputs: list[Path] = []
    for idx, t in enumerate(times, 1):
        out_file = safe_path(out_dir / f"overview-{idx:02d}.jpg")
        run_cmd([*FFMPEG_FORCE, "-ss", f"{t:.3f}", "-i", archive, "-map", "0:v:0", "-frames:v", "1", "-q:v", "2", out_file], log=log)
        require(out_file.is_file() and out_file.stat().st_size > 0, f"Empty overview frame: {out_file}")
        outputs.append(out_file)
    return outputs, times


def extract_burst(
    archive: Path,
    out_dir: Path,
    timestamps: list[float],
    *,
    burst_size: int = 5,
    log: Path | None = None,
) -> list[Path]:
    """Extract short multi-frame bursts starting at each requested timestamp (seconds)."""
    duration = _probe_duration(archive)
    require(timestamps and all(0.0 <= t < duration for t in timestamps), "Capture timestamps must be within archive duration")
    out_dir.mkdir(parents=True, exist_ok=True)
    outputs: list[Path] = []
    for t in timestamps:
        prefix = f"candidate-{t:.3f}"
        _clear_glob(out_dir, f"{prefix}-*.jpg")
        run_cmd(
            [*FFMPEG_FORCE, "-ss", f"{t:.3f}", "-i", archive, "-map", "0:v:0", "-frames:v", str(burst_size), "-q:v", "2", out_dir / f"{prefix}-%03d.jpg"],
            log=log,
        )
        expected = [safe_path(out_dir / f"{prefix}-{n:03d}.jpg") for n in range(1, burst_size + 1)]
        require(all(p.is_file() and p.stat().st_size > 0 for p in expected), f"Incomplete burst at {t}s; choose earlier timestamp")
        outputs.extend(expected)
    return outputs


def extract_scenes(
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
    """Extract scene-change keyframes after clearing stale scenes so timestamps stay exact."""
    require(0.0 < threshold < 1.0, "Scene threshold must be between 0 and 1")
    duration = _probe_duration(archive)
    t_start = 0.0 if start is None else start
    t_end = duration if end is None else min(end, duration)
    require(0.0 <= t_start < t_end, "Invalid scene-capture window")
    out_dir.mkdir(parents=True, exist_ok=True)
    _clear_glob(out_dir, "scene-*.jpg")

    vf = (
        f"select='eq(n,0)+gt(scene,{threshold})*(isnan(prev_selected_t)+gte(t-prev_selected_t,{min_interval}))',"
        "showinfo,format=yuvj420p"
    )
    cmd = ["ffmpeg", "-v", "info", "-nostdin", "-y"]
    if t_start > 0:
        cmd.extend(["-ss", f"{t_start:.3f}"])
    if end is not None:
        cmd.extend(["-t", f"{t_end - t_start:.3f}"])
    cmd.extend(["-i", str(archive), "-map", "0:v:0", "-vf", vf, "-fps_mode", "vfr", "-frames:v", str(max_frames), "-q:v", "2", str(out_dir / "scene-%04d.jpg")])
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if log is not None:
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("ab") as stream:
            stream.write(("\n$ " + repr(cmd) + "\n").encode("utf-8"))
            stream.write(proc.stderr.encode("utf-8", errors="replace"))
    if proc.returncode != 0 and "Nothing was written into output file" not in proc.stderr:
        require(False, f"Scene extraction failed: {proc.stderr[-1500:]}")

    pts_list = [
        t_start + float(m.group(1))
        for line in proc.stderr.splitlines()
        if "showinfo" in line and (m := re.search(r"pts_time:([0-9]+(?:\.[0-9]+)?)", line))
    ]
    files = sorted(out_dir.glob("scene-*.jpg"))
    if not files:
        span = t_end - t_start
        fallback_count = min(6, max_frames)
        results = []
        for idx in range(fallback_count):
            ts = t_start + span * (idx + 0.5) / fallback_count
            p = out_dir / f"scene-{idx + 1:04d}.jpg"
            run_cmd([*FFMPEG_FORCE, "-ss", f"{ts:.3f}", "-i", archive, "-map", "0:v:0", "-frames:v", "1", "-q:v", "2", p], log=log)
            results.append({"path": str(p), "timestamp": round(ts, 3), "hms": stamp_ms(int(round(ts * 1000)))[:8]})
        return results

    return [
        {
            "path": str(fpath),
            "timestamp": round(pts_list[idx] if idx < len(pts_list) else t_start, 3),
            "hms": stamp_ms(int(round((pts_list[idx] if idx < len(pts_list) else t_start) * 1000)))[:8],
        }
        for idx, fpath in enumerate(files)
    ]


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
    duration = _probe_duration(archive)
    t_start = 0.0 if start is None else start
    t_end = duration if end is None else min(end, duration)
    require(0.0 <= t_start < t_end, "Invalid montage window")

    tiles_dir = out_dir / "_tiles"
    if tiles_dir.is_dir():
        shutil.rmtree(tiles_dir)
    _clear_glob(out_dir, "montage-*.jpg")
    tiles_dir.mkdir(parents=True, exist_ok=True)

    sample_end = t_end - 0.25 if (t_end - t_start) > 0.5 else t_end
    times: list[float] = []
    t = t_start
    while t < sample_end:
        times.append(t)
        t += interval
    if not times:
        times = [t_start]

    has_magick = bool(shutil.which("magick"))
    font = _find_font()
    tile_paths: list[Path] = []
    for idx, ts in enumerate(times, 1):
        raw_tile = tiles_dir / f"tile-{idx:04d}.jpg"
        label = stamp_ms(int(round(ts * 1000)))[:8]
        run_cmd(
            [*FFMPEG_FORCE, "-ss", f"{ts:.3f}", "-i", archive, "-map", "0:v:0", "-frames:v", "1", "-vf", f"scale={tile_width}:-2", "-q:v", "3", raw_tile],
            log=log,
        )
        if has_magick and font:
            labeled = tiles_dir / f"labeled-{idx:04d}.jpg"
            run_cmd(
                ["magick", raw_tile, "-font", font, "-gravity", "SouthWest", "-fill", "white", "-undercolor", "#000000B0", "-pointsize", "20", "-annotate", "+6+6", label, labeled],
                log=log,
            )
            tile_paths.append(labeled)
        else:
            tile_paths.append(raw_tile)

    per_sheet = max(1, cols * rows)
    sheets: list[Path] = []
    for sheet_idx, offset in enumerate(range(0, len(tile_paths), per_sheet), 1):
        batch = tile_paths[offset : offset + per_sheet]
        sheet_path = safe_path(out_dir / f"montage-{sheet_idx:02d}.jpg")
        if has_magick and font:
            run_cmd(
                ["magick", "montage", "-font", font, *batch, "-tile", f"{cols}x", "-geometry", f"{tile_width}x+4+4", "-background", "#111111", "-quality", "85", sheet_path],
                log=log,
            )
        else:
            cols_eff = min(cols, len(batch))
            batch_rows = (len(batch) + cols_eff - 1) // cols_eff
            inputs: list[object] = []
            for tile in batch:
                inputs.extend(["-i", str(tile)])
            filter_in = "".join(f"[{i}:v]" for i in range(len(batch)))
            run_cmd(
                [*FFMPEG_FORCE, *inputs, "-filter_complex", f"{filter_in}concat=n={len(batch)}:v=1:a=0,tile={cols_eff}x{batch_rows}:padding=4:margin=4,format=yuvj420p", "-q:v", "3", sheet_path],
                log=log,
            )
        sheets.append(sheet_path)
    return sheets


def _apply_dest_mode(tmp_path: Path, dest: Path) -> None:
    if dest.exists():
        mode = stat.S_IMODE(dest.stat().st_mode)
    else:
        u = os.umask(0o022)
        os.umask(u)
        mode = 0o666 & ~u
    os.chmod(tmp_path, mode)


def crop_region(
    src_img: Path,
    dest_img: Path,
    *,
    box: str,
    max_width: int = 1280,
    log: Path | None = None,
) -> Path:
    """Crop an x,y,w,h pixel region, strip metadata, and atomically write dest_img."""
    match = re.fullmatch(r"\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*", box)
    require(match is not None, "Invalid --box; expected x,y,w,h in pixels")
    assert match is not None
    x, y, w, h = (int(g) for g in match.groups())
    require(w > 0 and h > 0, "Crop width and height must be positive")
    src = safe_path(src_img)
    require(src.is_file(), f"Source image not found: {src}")
    dest = safe_path(dest_img)
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=".tmp-crop-", suffix=dest.suffix)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        if shutil.which("magick"):
            run_cmd(["magick", src, "-crop", f"{w}x{h}+{x}+{y}", "+repage", "-strip", "-resize", f"{max_width}x>", tmp_path], log=log)
        else:
            run_cmd([*FFMPEG_FORCE, "-i", src, "-vf", f"crop={w}:{h}:{x}:{y},scale='min({max_width},iw)':-2", tmp_path], log=log)
        require(tmp_path.is_file() and tmp_path.stat().st_size > 0, f"Crop failed: {dest}")
        _apply_dest_mode(tmp_path, dest)
        os.replace(tmp_path, dest)
    finally:
        tmp_path.unlink(missing_ok=True)
    return dest


def optimize_images(
    inputs: list[Path],
    out_dir: Path,
    *,
    names: list[str] | None = None,
    max_width: int = 1280,
    quality: int = 85,
    log: Path | None = None,
) -> list[Path]:
    """Strip metadata and resize selected images into out_dir."""
    require(inputs, "No input images provided")
    if names is not None:
        require(len(names) == len(inputs), "--names count must match input image count")
    plan: list[tuple[Path, Path]] = []
    used_lower: set[str] = set()
    for idx, src in enumerate(inputs):
        src_path = safe_path(src)
        require(src_path.is_file(), f"Image not found: {src_path}")
        if names is not None:
            dest_name = names[idx]
            if not Path(dest_name).suffix:
                dest_name += src_path.suffix or ".jpg"
            require(bool(re.fullmatch(r"[A-Za-z0-9._-]+", dest_name)) and dest_name not in (".", ".."), f"Invalid output image name: {dest_name}")
            require(dest_name.lower() not in used_lower, f"Duplicate output image name: {dest_name}")
        else:
            raw_suffix = src_path.suffix.lower()
            safe_suffix = raw_suffix if re.fullmatch(r"\.[a-z0-9]+", raw_suffix) else ".jpg"
            clean_stem = re.sub(r"[^A-Za-z0-9_-]+", "-", src_path.stem).strip("._-")
            if clean_stem != src_path.stem:
                stem = f"{clean_stem}-{sha256_text(src_path.name, 6)}" if clean_stem else f"image-{sha256_text(src_path.name, 6)}"
            else:
                stem = clean_stem
            dest_name = f"{stem}{safe_suffix}"
            n = 2
            while dest_name.lower() in used_lower:
                dest_name = f"{stem}-{n}{safe_suffix}"
                n += 1
        dest = contained_path(out_dir, dest_name)
        used_lower.add(dest_name.lower())
        plan.append((src_path, dest))
    for src_path, dest in plan:
        if dest.exists():
            for other_src, _ in plan:
                try:
                    if os.path.samefile(dest, other_src) and not os.path.samefile(src_path, other_src):
                        require(False, f"Output path would overwrite another input image: {dest}")
                except OSError:
                    pass
    for i, (_, d1) in enumerate(plan):
        if not d1.exists():
            continue
        for _, d2 in plan[i + 1 :]:
            if d2.exists():
                try:
                    require(not os.path.samefile(d1, d2), f"Multiple outputs resolve to the same existing file: {d1}")
                except OSError:
                    pass
    out_dir.mkdir(parents=True, exist_ok=True)
    has_magick = bool(shutil.which("magick"))
    outputs: list[Path] = []
    for src_path, dest in plan:
        fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=".tmp-opt-", suffix=dest.suffix)
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            if has_magick:
                run_cmd(["magick", src_path, "-strip", "-quality", str(quality), "-resize", f"{max_width}x>", tmp_path], log=log)
            else:
                run_cmd([*FFMPEG_FORCE, "-i", src_path, "-vf", f"scale='min({max_width},iw)':-2", "-q:v", "2", tmp_path], log=log)
            require(tmp_path.is_file() and tmp_path.stat().st_size > 0, f"Failed optimizing image: {dest}")
            _apply_dest_mode(tmp_path, dest)
            os.replace(tmp_path, dest)
        finally:
            tmp_path.unlink(missing_ok=True)
        outputs.append(dest)
    return outputs
