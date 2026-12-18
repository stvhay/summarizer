"""Local ASR and speaker diarization adapters (whisper-cli, mlx-whisper, sherpa-onnx, tinydiarize)."""

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request

from .config import Config
from .core import atomic_write_json, require, run_cmd, safe_path, sha256_file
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


def find_diarize_models(models_dir: Path) -> tuple[Path | None, Path | None]:
    """Locate segmentation and speaker-embedding ONNX models under models_dir/diarize."""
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
    """Inspect availability of local Whisper and diarization models/runtimes."""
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
    """Download official sherpa-onnx Pyannote segmentation and 3D-Speaker embedding models."""
    diarize_dir = safe_path(config.models_dir / "diarize")
    diarize_dir.mkdir(parents=True, exist_ok=True)
    seg, emb = find_diarize_models(config.models_dir)

    if force or seg is None:
        with tempfile.TemporaryDirectory(prefix="sherpa-seg-", dir=diarize_dir) as tmp:
            archive_path = Path(tmp) / "seg.tar.bz2"
            urllib.request.urlretrieve(SHERPA_SEG_URL, archive_path)
            with tarfile.open(archive_path, "r:bz2") as tar:
                tar.extractall(diarize_dir, filter="data")

    if force or emb is None:
        target_emb = diarize_dir / Path(SHERPA_EMB_URL).name
        with tempfile.NamedTemporaryFile(dir=diarize_dir, prefix=".tmp-emb-", delete=False) as tmp:
            tmp_path = Path(tmp.name)
        try:
            urllib.request.urlretrieve(SHERPA_EMB_URL, tmp_path)
            os.replace(tmp_path, target_emb)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

    seg, emb = find_diarize_models(config.models_dir)
    require(seg is not None and emb is not None, "Failed to install sherpa-onnx diarization models")
    return {"status": "ok", "segmentation_model": str(seg), "embedding_model": str(emb)}


def run_asr(
    wav_path: Path,
    srt_out: Path,
    config: Config,
    *,
    language: str = "en",
    model_path: Path | None = None,
    tinydiarize: bool = False,
    log: Path | None = None,
) -> tuple[list[Cue], dict]:
    """Transcribe 16 kHz mono WAV via whisper-cli (or mlx_whisper fallback) into validated Cue objects."""
    model = safe_path(model_path or config.whisper_model)
    if shutil.which("whisper-cli") and model.is_file() and model.stat().st_size > 0:
        cmd = [
            "whisper-cli",
            "-m",
            str(model),
            "-f",
            str(wav_path),
            "-l",
            language,
            "-t",
            "8",
            "-osrt",
            "-of",
            str(srt_out.with_suffix("")),
        ]
        if tinydiarize or "tdrz" in model.name.lower():
            cmd.append("-tdrz")
        run_cmd(cmd, log=log)
        require(srt_out.is_file() and srt_out.stat().st_size > 0, f"ASR produced empty output: {srt_out}")
        cues = parse_srt(srt_out.read_text(encoding="utf-8-sig"))
        return cues, {"backend": "whisper-cli", "asr_model": str(model), "model_sha256": sha256_file(model)}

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
        cues = parse_srt(srt_out.read_text(encoding="utf-8-sig"))
        return cues, {"backend": "mlx_whisper"}

    require(model.is_file() and model.stat().st_size > 0, f"Whisper model unavailable: {model}; provide --model or source subtitles")
    require(False, "whisper-cli unavailable; install whisper-cpp or mlx_whisper, or supply source subtitles")
    raise AssertionError("unreachable")


def parse_tinydiarize_cues(cues: list[Cue]) -> list[Cue]:
    """Convert whisper.cpp [SPEAKER_TURN] markers into alternating SPEAKER_00/SPEAKER_01 labels."""
    if not any("[SPEAKER_TURN]" in c.text for c in cues):
        return cues
    speaker_idx = 0
    labeled: list[Cue] = []
    for cue in cues:
        text = cue.text
        if "[SPEAKER_TURN]" in text:
            text = re.sub(r"\[SPEAKER_TURN\]\s*", "", text).strip()
            speaker_idx = 1 - speaker_idx
        if not text:
            continue
        labeled.append(Cue(cue.start_ms, cue.end_ms, text, f"SPEAKER_{speaker_idx:02d}"))
    return labeled


def _run_sherpa_helper(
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
config = sherpa_onnx.OfflineSpeakerDiarizationConfig(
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
sd = sherpa_onnx.OfflineSpeakerDiarization(config)
samples, sample_rate = sherpa_onnx.read_wave(wav_path)
if sample_rate != sd.sample_rate:
    raise SystemExit(f"Expected {sd.sample_rate}Hz WAV, got {sample_rate}Hz")
result = sd.process(samples).sort_by_start_time()
out = [
    {"start_ms": int(round(seg.start * 1000)), "end_ms": int(round(seg.end * 1000)), "speaker": f"SPEAKER_{int(seg.speaker):02d}"}
    for seg in result
]
print(json.dumps(out))
"""
    num_spk = num_speakers if (num_speakers and num_speakers > 0) else -1
    cmd_args = [str(wav_path), str(seg_model), str(emb_model), str(num_spk), str(threshold)]
    try:
        import sherpa_onnx  # noqa: F401
        proc = subprocess.run([sys.executable, "-c", script, *cmd_args], capture_output=True, text=True)
    except ImportError:
        require(shutil.which("uv"), "sherpa-onnx not installed; install `pip install sherpa-onnx` or ensure `uv` is available")
        proc = subprocess.run(
            ["uv", "run", "--no-project", "--with", "sherpa-onnx", "python", "-c", script, *cmd_args],
            capture_output=True,
            text=True,
        )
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
    """Run local speaker diarization on a 16 kHz mono WAV and return sorted segments."""
    if backend == "off":
        return []

    override = os.environ.get("SUMMARIZER_DIARIZE_CMD")
    if override:
        import shlex
        cmd = [*shlex.split(override), str(wav_path)]
        if num_speakers is not None:
            cmd.extend(["--num-speakers", str(num_speakers)])
        out = run_cmd(cmd, log=log)
        raw = json.loads(out.decode("utf-8"))
        return [DiarizeSegment(int(s["start_ms"]), int(s["end_ms"]), str(s["speaker"])) for s in raw]

    seg_model, emb_model = find_diarize_models(config.models_dir)
    if seg_model is None or emb_model is None:
        if backend == "auto":
            return []
        require(
            False,
            "Diarization models not found; run `summarizer models fetch diarize` or pass --diarize off",
        )
    assert seg_model is not None and emb_model is not None
    return _run_sherpa_helper(
        wav_path,
        seg_model,
        emb_model,
        num_speakers=num_speakers,
        threshold=threshold,
    )


def align_speakers(cues: list[Cue], segments: list[DiarizeSegment], *, max_gap_ms: int = 2000) -> list[Cue]:
    """Assign speaker labels to transcript cues using overlap maximization + nearest-neighbor fallback."""
    if not cues or not segments:
        return cues

    assigned: list[str | None] = []
    for cue in cues:
        best_spk: str | None = None
        best_overlap = 0
        for seg in segments:
            overlap = min(cue.end_ms, seg.end_ms) - max(cue.start_ms, seg.start_ms)
            if overlap > best_overlap:
                best_overlap = overlap
                best_spk = seg.speaker
        if best_spk is None:
            mid = (cue.start_ms + cue.end_ms) // 2
            nearest = min(segments, key=lambda s: 0 if s.start_ms <= mid <= s.end_ms else min(abs(mid - s.start_ms), abs(mid - s.end_ms)))
            dist = 0 if nearest.start_ms <= mid <= nearest.end_ms else min(abs(mid - nearest.start_ms), abs(mid - nearest.end_ms))
            if dist <= max_gap_ms:
                best_spk = nearest.speaker
        assigned.append(best_spk)

    # Smooth isolated single-cue flip sandwiched between identical speakers on short segments.
    for i in range(1, len(assigned) - 1):
        if assigned[i - 1] and assigned[i - 1] == assigned[i + 1] and assigned[i] != assigned[i - 1]:
            if cues[i].end_ms - cues[i].start_ms <= 1500:
                assigned[i] = assigned[i - 1]

    return [
        Cue(c.start_ms, c.end_ms, c.text, assigned[idx] or c.speaker)
        for idx, c in enumerate(cues)
    ]


def save_diarization_segments(path: Path, segments: list[DiarizeSegment]) -> None:
    """Persist speaker segments as JSON."""
    atomic_write_json(
        path,
        [{"start_ms": s.start_ms, "end_ms": s.end_ms, "speaker": s.speaker} for s in segments],
    )
