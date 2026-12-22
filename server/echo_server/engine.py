"""Speech recognition engines.

An engine is anything with this shape, so another one can be used by naming it
in echo.toml as "module:function". The function is given the TranscriptionConfig
and a model name.
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from echo_server.config import TranscriptionConfig
from echo_server.transcripts import Segment, Word

if TYPE_CHECKING:
    import numpy as np

SAMPLE_RATE = 16000
# Text this repetitive means that Whisper is stuck in a loop.
LIVE_COMPRESSION_LIMIT = 2.2


class EngineUnavailable(Exception):
    """Transcription cannot run at the moment. The message is shown to the person."""


class Engine(Protocol):
    def live(self, audio: np.ndarray, context: str) -> list[Segment]:
        """Transcribe a short window quickly. Times are from the start of the window."""

    def full(self, audio: np.ndarray, context: str) -> Iterator[Segment]:
        """Transcribe carefully, giving each segment as soon as it is ready."""


def factory(name: str) -> Callable[[TranscriptionConfig, str], Engine]:
    module, _, function = name.partition(":")
    return getattr(importlib.import_module(module), function)


class FasterWhisper:
    def __init__(self, config: TranscriptionConfig, model: str):
        try:
            from faster_whisper import WhisperModel
        except ImportError as e:
            raise EngineUnavailable(
                "faster-whisper is not installed. See “Transcription” in server/README.md."
            ) from e
        needed = config.gpu_memory_mb.get(model)
        if config.device == "cuda" and needed:
            free = free_gpu_memory_mb()
            if free is not None and free < needed:
                raise EngineUnavailable(
                    f"Waiting for the GPU. {model} needs {needed} MB and {free} MB is free."
                )
        with _explained(model):
            self.model = WhisperModel(
                model_path(config, model),
                device=config.device,
                compute_type=config.compute_type,
                cpu_threads=2,  # The laptop's processor overheats easily.
                # Models are fetched only by the get-models command.
                local_files_only=True,
            )
        self.name = model
        self.language = config.language or None

    def live(self, audio: np.ndarray, context: str) -> list[Segment]:
        # One quick attempt: a better one would come later than the next update.
        # Speech detection prevents invented words in silence. It can miss people far
        # from the phone, but the full pass does not use it and picks them up.
        return list(
            self._run(
                audio, context, LIVE_COMPRESSION_LIMIT,
                beam_size=1, temperature=0.0, vad_filter=True,
            )
        )

    def full(self, audio: np.ndarray, context: str) -> Iterator[Segment]:
        return self._run(audio, context, beam_size=5, vad_filter=False)

    def _run(
        self,
        audio: np.ndarray,
        context: str,
        compression_limit: float = float("inf"),
        **options,
    ) -> Iterator[Segment]:
        with _explained(self.name):
            segments, _ = self.model.transcribe(
                audio,
                language=self.language,
                initial_prompt=context or None,
                word_timestamps=True,
                # Following its own earlier text is what sends Whisper into loops.
                condition_on_previous_text=False,
                **options,
            )
            for segment in segments:
                words = [
                    Word(w.start, max(w.start, w.end), w.word, w.probability)
                    for w in segment.words or []
                ]
                if words and segment.compression_ratio <= compression_limit:
                    yield Segment(
                        words, round(segment.avg_logprob, 3), round(segment.no_speech_prob, 3)
                    )


class _explained:
    """Turns the errors that a person can act on into EngineUnavailable."""

    def __init__(self, model: str):
        self.model = model

    def __enter__(self) -> None:
        pass

    def __exit__(self, kind, error, trace) -> None:
        text = str(error).lower()
        if error is None or isinstance(error, EngineUnavailable):
            return
        if type(error).__name__ == "LocalEntryNotFoundError":
            message = f"The model {self.model} is missing. Run: python -m echo_server get-models"
        elif "out of memory" in text:
            message = "Waiting for the GPU, which is out of memory."
        elif "library lib" in text or "cuda" in text or "cudnn" in text:
            message = f"The GPU could not be used: {error}"
        else:
            return
        raise EngineUnavailable(message) from error


def model_path(config: TranscriptionConfig, model: str) -> str:
    """The model's own folder if echo.toml gives one, or else its name."""
    return config.model_folders.get(model, model)


def get_models(config: TranscriptionConfig) -> None:
    from faster_whisper import download_model

    for model in dict.fromkeys([config.live_model, config.final_model]):
        folder = config.model_folders.get(model)
        if folder is None:
            print(f"Getting {model}", flush=True)
            folder = download_model(model)
        elif not (Path(folder) / "model.bin").exists():
            raise EngineUnavailable(f"There is no model in {folder}")
        print(f"{model} is in {folder}")


def free_gpu_memory_mb() -> int | None:
    try:
        output = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10, check=True,
        ).stdout
        return int(output.split()[0])
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None


def process_environment(config: TranscriptionConfig) -> dict[str, str]:
    """The environment for the transcription process, which must be set before it starts."""
    environment = {**os.environ, "OMP_NUM_THREADS": "2", "OPENBLAS_NUM_THREADS": "2"}
    if config.gpu_libraries:
        roots = [config.gpu_libraries]
    else:
        spec = importlib.util.find_spec("nvidia")
        roots = list(spec.submodule_search_locations or []) if spec else []
    folders = [str(path) for root in roots for path in sorted(Path(root).glob("*/lib"))]
    if existing := environment.get("LD_LIBRARY_PATH"):
        folders.append(existing)
    if folders:
        environment["LD_LIBRARY_PATH"] = ":".join(folders)
    return environment
