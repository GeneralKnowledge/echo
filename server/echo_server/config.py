"""Loads the settings in echo.toml."""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = ROOT / "echo.toml"

WORKSPACES = ("work", "personal", "unclassified")


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class TranscriptionConfig:
    enabled: bool
    engine: str
    live_model: str
    final_model: str
    language: str
    device: str
    compute_type: str
    live_update_seconds: float
    gpu_libraries: str
    model_folders: dict[str, str]
    gpu_memory_mb: dict[str, int]


@dataclass(frozen=True)
class Config:
    recordings_dir: Path
    default_device: str
    default_workspace: str
    audio_extensions: frozenset[str]
    state_dir: Path
    host: str
    port: int
    setup_port: int
    transcription: TranscriptionConfig


def load(path: Path = DEFAULT_CONFIG) -> Config:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        library, importing, server = data["library"], data["import"], data["server"]
        config = Config(
            recordings_dir=(ROOT / Path(library["recordings_dir"]).expanduser()).resolve(),
            default_device=importing["default_device"],
            default_workspace=importing["default_workspace"],
            audio_extensions=frozenset(
                e.lower().lstrip(".") for e in importing["audio_extensions"]
            ),
            state_dir=(ROOT / Path(server["state_dir"]).expanduser()).resolve(),
            host=server["host"],
            port=server["port"],
            setup_port=server["setup_port"],
            transcription=TranscriptionConfig(**data["transcription"]),
        )
    except OSError as e:
        raise ConfigError(f"cannot read {path}: {e.strerror}") from e
    except KeyError as e:
        raise ConfigError(f"{path} is missing the setting {e}") from e
    except TypeError as e:
        raise ConfigError(f"the settings in {path} are not right: {e}") from e
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path} is not valid TOML: {e}") from e
    if config.default_workspace not in WORKSPACES:
        raise ConfigError(
            f"default_workspace must be one of {', '.join(WORKSPACES)}, "
            f"not {config.default_workspace!r}"
        )
    return config
