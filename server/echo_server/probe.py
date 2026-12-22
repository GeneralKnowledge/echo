"""Reads audio properties with ffprobe."""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

TIMEOUT_SECONDS = 120


class ProbeError(Exception):
    pass


@dataclass(frozen=True)
class AudioInfo:
    duration_seconds: float | None
    container: str | None
    codec: str | None
    sample_rate: int | None
    channels: int | None
    bit_rate: int | None
    duration_estimated: bool = False
    tags: dict[str, str] = field(default_factory=dict)


def ffprobe_available() -> bool:
    return shutil.which("ffprobe") is not None


def probe(path: Path) -> AudioInfo:
    command = [
        "ffprobe", "-hide_banner", "-v", "warning", "-of", "json",
        "-show_format", "-show_streams", "-select_streams", "a",
        f"file:{path.resolve()}",
    ]
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, errors="replace",
            timeout=TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as e:
        raise ProbeError("ffprobe timed out") from e
    if result.returncode != 0:
        lines = result.stderr.strip().splitlines()
        reason = lines[-1].replace(f"file:{path.resolve()}: ", "") if lines else "unknown error"
        raise ProbeError(reason)

    data = json.loads(result.stdout)
    streams = data.get("streams") or []
    if not streams:
        raise ProbeError("no audio stream found")
    stream, container = streams[0], data.get("format", {})
    tags = {**stream.get("tags", {}), **container.get("tags", {})}
    return AudioInfo(
        duration_seconds=_number(container.get("duration") or stream.get("duration"), float),
        container=container.get("format_name"),
        codec=stream.get("codec_name"),
        sample_rate=_number(stream.get("sample_rate"), int),
        channels=_number(stream.get("channels"), int),
        bit_rate=_number(stream.get("bit_rate") or container.get("bit_rate"), int),
        duration_estimated="Estimating duration from bitrate" in result.stderr,
        tags={k.lower(): v for k, v in tags.items()},
    )


def _number(value, kind):
    try:
        return kind(value)
    except (TypeError, ValueError):
        return None
