"""Local ASR and speaker diarization adapters (whisper-cli, mlx-whisper, sherpa-onnx, tinydiarize)."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile

from .config import Config
from .core import FFMPEG_FORCE, download_url, require, run_cmd, safe_path, sha256_file
from .subtitles import Cue, parse_srt

SHERPA_SEG_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-segmentation-models/"
    "sherpa-onnx-pyannote-segmentation-3-0.tar.bz2"
)
SHERPA_EMB_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/"
    "3dspeaker_speech_eres2net_base_sv_zh-cn_3dspeaker_16k.onnx"
)


@dataclass(frozen=True)
class DiarizeSegment:
    """One speaker turn interval from diarization."""

    start_ms: int
    end_ms: int
    speaker: str


def extract_wav(
    archive: Path,
    out_wav: Path,
    *,
    start: float | None = None,
    duration: float | None = None,
    log: Path | None = None,
) -> Path:
    """Extract a 16 kHz mono PCM WAV slice suitable for Whisper and sherpa-onnx."""
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    cmd: list[object] = [*FFMPEG_FORCE]
    if start is not None and start > 0:
        cmd.extend(["-ss", f"{start:.3f}"])
    if duration is not None:
        cmd.extend(["-t", f"{duration:.3f}"])
    cmd.extend(["-i", archive, "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", out_wav])
    run_cmd(cmd, log=log)
    require(out_wav.is_file() and out_wav.stat().st_size > 0, f"Failed extracting WAV: {out_wav}")
    return out_wav


def find_diarize_models(models_dir: Path) -> tuple[Path | None, Path | None]:
    """Locate Pyannote segmentation and 3D-Speaker embedding ONNX models."""
    diarize_dir = models_dir / "diarize"
    if not diarize_dir.is_dir():
        return None, None
    seg_candidates = [
        diarize_dir / "sherpa-onnx-pyannote-segmentation-3-0" / "model.int8.onnx",
        diarize_dir / "sherpa-onnx-pyannote-segmentation-3-0" / "model.onnx",
        diarize_dir / "model.int8.onnx",
        diarize_dir / "model.onnx",
    ]
    seg_model = next((p for p in seg_candidates if p.is_file() and p.stat().st_size > 0), None)
    emb_candidates = [
        diarize_dir / "3dspeaker_speech_eres2net_base_sv_zh-cn_3dspeaker_16k.onnx",
        *sorted(p for p in diarize_dir.glob("*3dspeaker*.onnx") if p.is_file()),
        *sorted(p for p in diarize_dir.glob("*embedding*.onnx") if p.is_file()),
    ]
    emb_model = next((p for p in emb_candidates if p.is_file() and p.stat().st_size > 0), None)
    return seg_model, emb_model


def models_status(config: Config) -> dict:
    """Report availability of local Whisper and diarization runtimes/models."""
    seg, emb = find_diarize_models(config.models_dir)
    has_sherpa_pkg = False
    try:
        import sherpa_onnx  # noqa: F401
        has_sherpa_pkg = True
    except ImportError:
        pass
    return {
        "status": "ok",
        "models_dir": str(config.models_dir),
        "whisper_cli": shutil.which("whisper-cli"),
        "mlx_whisper": shutil.which("mlx_whisper"),
        "whisper_model": str(config.whisper_model),
        "whisper_model_present": config.whisper_model.is_file() and config.whisper_model.stat().st_size > 0,
        "diarize_dir": str(config.models_dir / "diarize"),
        "segmentation_model": str(seg) if seg else None,
        "embedding_model": str(emb) if emb else None,
        "diarize_models_present": bool(seg and emb),
        "sherpa_onnx_installed": has_sherpa_pkg,
    }


def fetch_diarize_models(config: Config, *, force: bool = False) -> dict:
    """Download official sherpa-onnx diarization models safely over HTTP(S)."""
    diarize_dir = safe_path(config.models_dir / "diarize")
    diarize_dir.mkdir(parents=True, exist_ok=True)
    seg, emb = find_diarize_models(config.models_dir)

    if force or seg is None:
        with tempfile.TemporaryDirectory(prefix="sherpa-seg-", dir=diarize_dir) as tmp:
            archive_path = Path(tmp) / "seg.tar.bz2"
            download_url(SHERPA_SEG_URL, archive_path, timeout=300, max_bytes=200 * 1024 * 1024)
            with tarfile.open(archive_path, "r:bz2") as tar:
                tar.extractall(diarize_dir, filter="data")

    if force or emb is None:
        target_emb = diarize_dir / Path(SHERPA_EMB_URL).name
        download_url(SHERPA_EMB_URL, target_emb, timeout=300, max_bytes=300 * 1024 * 1024)

    seg, emb = find_diarize_models(config.models_dir)
    require(seg is not None and emb is not None, "Failed to install sherpa-onnx diarization models")
    return {"status": "ok", "segmentation_model": str(seg), "embedding_model": str(emb)}


def transcribe_audio(
    wav_path: Path,
    srt_out: Path,
    config: Config,
    *,
    language: str = "en",
    model_path: Path | None = None,
    tinydiarize: bool = False,
    log: Path | None = None,
) -> tuple[list[Cue], dict]:
    """Transcribe 16 kHz mono WAV via whisper-cli (with mlx_whisper fallback)."""
    srt_out.parent.mkdir(parents=True, exist_ok=True)
    model = safe_path(model_path or config.whisper_model)
    if shutil.which("whisper-cli") and model.is_file() and model.stat().st_size > 0:
        cmd = [
            "whisper-cli",
            "-m", str(model),
            "-f", str(wav_path),
            "-l", language,
            "-t", "8",
            "-osrt",
            "-of", str(srt_out.with_suffix("")),
        ]
        if tinydiarize or "tdrz" in model.name.lower():
            cmd.append("-tdrz")
        run_cmd(cmd, log=log)
        require(srt_out.is_file() and srt_out.stat().st_size > 0, f"ASR produced empty output: {srt_out}")
        return parse_srt(srt_out.read_text(encoding="utf-8-sig")), {
            "backend": "whisper-cli",
            "asr_model": model.name,
            "model_sha256": sha256_file(model),
        }

    if shutil.which("mlx_whisper"):
        out_dir = srt_out.parent
        run_cmd(
            ["mlx_whisper", str(wav_path), "--language", language, "--output-format", "srt", "--output-dir", str(out_dir)],
            log=log,
        )
        generated = out_dir / f"{wav_path.stem}.srt"
        require(generated.is_file(), f"mlx_whisper did not produce {generated}")
        if generated != srt_out:
            os.replace(generated, srt_out)
        return parse_srt(srt_out.read_text(encoding="utf-8-sig")), {"backend": "mlx_whisper"}

    require(model.is_file() and model.stat().st_size > 0, f"Whisper model unavailable: {model}; provide --model or source subtitles")
    require(False, "whisper-cli unavailable; install whisper-cpp or mlx_whisper, or supply source subtitles")
    raise AssertionError("unreachable")


def parse_tinydiarize_cues(cues: list[Cue]) -> list[Cue]:
    """Convert Whisper [SPEAKER_TURN] markers into alternating SPEAKER_00/SPEAKER_01 cues."""
    if not any("[SPEAKER_TURN]" in c.text for c in cues):
        return cues
    speaker_idx = 0
    labeled: list[Cue] = []
    for cue in cues:
        text = cue.text
        if "[SPEAKER_TURN]" in text:
            text = re.sub(r"\[SPEAKER_TURN\]\s*", "", text).strip()
            speaker_idx = 1 - speaker_idx
        if text:
            labeled.append(Cue(cue.start_ms, cue.end_ms, text, f"SPEAKER_{speaker_idx:02d}"))
    return labeled


def _run_sherpa(
    wav_path: Path,
    seg_model: Path,
    emb_model: Path,
    *,
    num_speakers: int | None,
    threshold: float,
) -> list[DiarizeSegment]:
    script = """
import json, sys
import sherpa_onnx

wav_path, seg_path, emb_path, num_spk_s, thresh_s = sys.argv[1:6]
cfg = sherpa_onnx.OfflineSpeakerDiarizationConfig(
    segmentation=sherpa_onnx.OfflineSpeakerSegmentationModelConfig(
        pyannote=sherpa_onnx.OfflineSpeakerSegmentationPyannoteModelConfig(model=seg_path),
        num_threads=4,
        provider="cpu",
    ),
    embedding=sherpa_onnx.SpeakerEmbeddingExtractorConfig(
        model=emb_path,
        num_threads=4,
        provider="cpu",
    ),
    clustering=sherpa_onnx.FastClusteringConfig(
        num_clusters=int(num_spk_s),
        threshold=float(thresh_s),
    ),
    min_duration_on=0.3,
    min_duration_off=0.5,
)
sd = sherpa_onnx.OfflineSpeakerDiarization(cfg)
samples, sample_rate = sherpa_onnx.read_wave(wav_path)
if sample_rate != sd.sample_rate:
    raise SystemExit(f"Expected {sd.sample_rate}Hz WAV, got {sample_rate}Hz")
result = sd.process(samples).sort_by_start_time()
print(json.dumps([
    {"start_ms": int(round(s.start * 1000)), "end_ms": int(round(s.end * 1000)), "speaker": f"SPEAKER_{int(s.speaker):02d}"}
    for s in result
]))
"""
    num_spk = num_speakers if (num_speakers and num_speakers > 0) else -1
    args = [str(wav_path), str(seg_model), str(emb_model), str(num_spk), str(threshold)]
    try:
        import sherpa_onnx  # noqa: F401
        cmd = [sys.executable, "-P", "-c", script, *args]
    except ImportError:
        require(shutil.which("uv"), "sherpa-onnx not installed; install the [diarize] extra or ensure `uv` is available")
        cmd = ["uv", "--no-config", "run", "--no-project", "--python", ">=3.11", "--with", "sherpa-onnx>=1.10,<2", "python", "-P", "-c", script, *args]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    require(proc.returncode == 0, f"sherpa-onnx diarization failed: {proc.stderr[-1500:]}")
    raw = json.loads(proc.stdout)
    return [DiarizeSegment(int(s["start_ms"]), int(s["end_ms"]), str(s["speaker"])) for s in raw]


def diarize_audio(
    wav_path: Path,
    config: Config,
    *,
    backend: str = "auto",
    num_speakers: int | None = None,
    threshold: float = 0.5,
    log: Path | None = None,
) -> list[DiarizeSegment]:
    """Run local speaker diarization on a 16 kHz mono WAV."""
    if backend == "off":
        return []
    override = os.environ.get("SUMMARIZER_DIARIZE_CMD")
    if override:
        cmd = [*shlex.split(override), str(wav_path)]
        if num_speakers is not None:
            cmd.extend(["--num-speakers", str(num_speakers)])
        raw = json.loads(run_cmd(cmd, log=log).decode("utf-8"))
        return [DiarizeSegment(int(s["start_ms"]), int(s["end_ms"]), str(s["speaker"])) for s in raw]

    seg_model, emb_model = find_diarize_models(config.models_dir)
    if seg_model is None or emb_model is None:
        if backend == "auto":
            return []
        require(False, "Diarization models missing; run `summarizer models fetch diarize` or pass --diarize off")
    assert seg_model is not None and emb_model is not None
    return _run_sherpa(wav_path, seg_model, emb_model, num_speakers=num_speakers, threshold=threshold)


def align_speakers(cues: list[Cue], segments: list[DiarizeSegment], *, max_gap_ms: int = 2000) -> list[Cue]:
    """Assign speaker labels using overlap maximization, nearest-neighbor fallback, and flip smoothing."""
    if not cues or not segments:
        return cues
    assigned: list[str | None] = []
    for cue in cues:
        best_spk: str | None = None
        best_overlap = 0
        for seg in segments:
            overlap = min(cue.end_ms, seg.end_ms) - max(cue.start_ms, seg.start_ms)
            if overlap > best_overlap:
                best_overlap, best_spk = overlap, seg.speaker
        if best_spk is None:
            mid = (cue.start_ms + cue.end_ms) // 2
            nearest = min(
                segments,
                key=lambda s: 0 if s.start_ms <= mid <= s.end_ms else min(abs(mid - s.start_ms), abs(mid - s.end_ms)),
            )
            dist = 0 if nearest.start_ms <= mid <= nearest.end_ms else min(abs(mid - nearest.start_ms), abs(mid - nearest.end_ms))
            if dist <= max_gap_ms:
                best_spk = nearest.speaker
        assigned.append(best_spk)

    for i in range(1, len(assigned) - 1):
        if (
            assigned[i] is not None
            and assigned[i - 1]
            and assigned[i - 1] == assigned[i + 1]
            and assigned[i] != assigned[i - 1]
            and cues[i].end_ms - cues[i].start_ms <= 1500
            and cues[i].start_ms - cues[i - 1].end_ms <= max_gap_ms
            and cues[i + 1].start_ms - cues[i].end_ms <= max_gap_ms
        ):
            assigned[i] = assigned[i - 1]

    return [Cue(c.start_ms, c.end_ms, c.text, assigned[i] or c.speaker) for i, c in enumerate(cues)]
