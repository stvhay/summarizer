"""Configuration resolution and TOML persistence."""

from __future__ import annotations

from dataclasses import dataclass, replace
import os
from pathlib import Path
import tomllib

from .core import atomic_write_text, require

ALLOWED_KEYS: dict[str, type] = {
    "workspace": str,
    "vault": str,
    "models_dir": str,
    "whisper_model": str,
    "ytdlp_ttl_hours": int,
    "diarize_backend": str,
    "language": str,
}

VALID_DIARIZE_BACKENDS = ("auto", "sherpa-onnx", "tinydiarize", "off")


@dataclass(frozen=True)
class Config:
    """Resolved runtime configuration."""

    workspace: Path
    vault: Path
    models_dir: Path
    whisper_model: Path
    cache_dir: Path
    config_path: Path
    ytdlp_ttl_hours: int = 24
    diarize_backend: str = "auto"
    language: str = "en"

    def with_workspace(self, workspace: Path, *, language: str | None = None) -> Config:
        """Return a derived Config targeting a different workspace root."""
        return replace(self, workspace=workspace, language=language or self.language)

    def to_dict(self) -> dict[str, object]:
        return {
            "config_path": str(self.config_path),
            "workspace": str(self.workspace),
            "vault": str(self.vault),
            "models_dir": str(self.models_dir),
            "whisper_model": str(self.whisper_model),
            "cache_dir": str(self.cache_dir),
            "ytdlp_ttl_hours": self.ytdlp_ttl_hours,
            "diarize_backend": self.diarize_backend,
            "language": self.language,
        }


def default_config_path() -> Path:
    """Return active TOML configuration path."""
    env_cfg = os.environ.get("SUMMARIZER_CONFIG")
    return Path(env_cfg).expanduser() if env_cfg else Path.home() / ".config" / "summarizer" / "config.toml"


def _read_toml(path: Path) -> dict:
    if not path.is_file():
        return {}
    return tomllib.loads(path.read_text(encoding="utf-8"))


def _default_workspace(cwd: Path | None = None) -> Path:
    base = cwd or Path.cwd()
    if (base / "local").is_dir() or (base / "pyproject.toml").is_file():
        return base / "local"
    return Path.home() / ".local" / "share" / "summarizer"


def load_config(
    *,
    workspace: str | Path | None = None,
    vault: str | Path | None = None,
    models_dir: str | Path | None = None,
    whisper_model: str | Path | None = None,
    ytdlp_ttl_hours: int | None = None,
    diarize_backend: str | None = None,
    language: str | None = None,
    config_path: Path | None = None,
) -> Config:
    """Resolve config from CLI overrides, environment variables, TOML file, and defaults."""
    cfg_path = config_path or default_config_path()
    raw = _read_toml(cfg_path)

    ws_val = workspace or os.environ.get("SUMMARIZER_WORKSPACE") or raw.get("workspace")
    ws_path = Path(os.path.abspath(Path(ws_val).expanduser())) if ws_val else Path(os.path.abspath(_default_workspace()))

    vault_val = vault or os.environ.get("SUMMARIZER_VAULT") or raw.get("vault")
    vault_path = Path(os.path.abspath(Path(vault_val).expanduser())) if vault_val else (ws_path / "vault")

    models_val = models_dir or os.environ.get("SUMMARIZER_MODELS_DIR") or raw.get("models_dir")
    models_path = Path(os.path.abspath(Path(models_val).expanduser())) if models_val else (ws_path / "models")

    model_val = whisper_model or os.environ.get("SUMMARIZER_WHISPER_MODEL") or raw.get("whisper_model")
    model_path = (
        Path(os.path.abspath(Path(model_val).expanduser()))
        if model_val
        else (models_path / "ggml-large-v3-turbo.bin")
    )

    ttl_env = os.environ.get("SUMMARIZER_YTDLP_TTL_HOURS")
    if ytdlp_ttl_hours is not None:
        ttl = int(ytdlp_ttl_hours)
    elif ttl_env is not None:
        ttl = int(ttl_env)
    else:
        ttl = int(raw.get("ytdlp_ttl_hours", 24))

    backend = diarize_backend or os.environ.get("SUMMARIZER_DIARIZE_BACKEND") or str(raw.get("diarize_backend", "auto"))
    require(backend in VALID_DIARIZE_BACKENDS, f"Invalid diarize_backend '{backend}'; expected {', '.join(VALID_DIARIZE_BACKENDS)}")
    lang = language or str(raw.get("language", "en"))

    cache_val = os.environ.get("SUMMARIZER_CACHE_DIR")
    cache_path = Path(cache_val).expanduser().resolve() if cache_val else (Path.home() / ".cache" / "summarizer").resolve()

    return Config(
        workspace=ws_path,
        vault=vault_path,
        models_dir=models_path,
        whisper_model=model_path,
        cache_dir=cache_path,
        config_path=cfg_path,
        ytdlp_ttl_hours=ttl,
        diarize_backend=backend,
        language=lang,
    )


def _format_toml_value(value: object) -> str:
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    text = str(value)
    require(not any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text), f"Control characters not allowed in config value: {text!r}")
    escaped = text.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def set_config_value(key: str, value: str, config_path: Path | None = None) -> Config:
    """Persist one validated setting into config.toml and verify TOML parses cleanly."""
    require(key in ALLOWED_KEYS, f"Unknown config key '{key}'; expected one of {', '.join(sorted(ALLOWED_KEYS))}")
    cfg_path = config_path or default_config_path()
    data = _read_toml(cfg_path)
    if ALLOWED_KEYS[key] is int:
        try:
            parsed: object = int(value)
        except ValueError as exc:
            raise ValueError(f"Invalid integer for '{key}': {value}") from exc
    else:
        if key == "diarize_backend":
            require(value in VALID_DIARIZE_BACKENDS, f"Invalid diarize_backend: {value}")
        require(not any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value), f"Control characters not allowed in '{key}'")
        parsed = str(value)
    data[key] = parsed
    lines = [f"{k} = {_format_toml_value(v)}" for k, v in sorted(data.items()) if k in ALLOWED_KEYS]
    rendered = "\n".join(lines) + "\n"
    tomllib.loads(rendered)
    atomic_write_text(cfg_path, rendered)
    return load_config(config_path=cfg_path)
