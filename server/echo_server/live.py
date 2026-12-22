"""Recordings that arrive from a phone in small chunks.

Each chunk is on disk before it is acknowledged. A recording in progress is
live/<recording id>/, holding recording.json and one file per chunk. When every
chunk has arrived they are joined into a WAV file, checked, and moved to the
originals. Nothing is kept in memory between requests, so restarting the server
loses nothing.

Chunks are raw samples, not compressed audio. Any one of them can be read
without the others, and its start_sample fixes its place in the recording.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import struct
import tempfile
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from echo_server.library import (
    Library,
    LibraryError,
    hash_file,
    is_recording_id,
    new_manifest,
    sync_folder,
    write_json,
)

BYTES_PER_SAMPLE = 2
# A pause shorter than this is clock jitter, not a gap in the recording.
GAP_SECONDS = 1.0
_RECORDING = "recording.json"
_CHUNK_NAME = re.compile(r"(\d{8})-(\d+)-(\d+)\.pcm")
_SILENCE = bytes(1024 * 1024)
_RF64_HEADER_BYTES = 80


class LiveError(Exception):
    """A request that cannot be carried out. code is part of the upload interface."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Chunk:
    sequence: int
    start_sample: int
    captured_at_ms: int
    samples: int
    path: Path

    @property
    def end_sample(self) -> int:
        return self.start_sample + self.samples


def start(
    library: Library,
    *,
    client_id: str,
    started_at: datetime,
    sample_rate: int,
    channels: int,
    device: str,
    workspace: str,
) -> str:
    """Create a recording, or return the ID it already has if this is a retry."""
    details = {
        "client_id": client_id,
        "started_at": started_at.isoformat(),
        "sample_rate": sample_rate,
        "channels": channels,
        "device": device,
        "workspace": workspace,
    }
    with library.id_lock():
        existing = _find_client_id(library, client_id)
        if existing:
            return existing
        recording_id = library.next_id(started_at.astimezone().date())
        staged = Path(tempfile.mkdtemp(prefix=".new-", dir=library.live))
        try:
            write_json(staged / _RECORDING, details)
            os.rename(staged, library.live / recording_id)
        except BaseException:
            shutil.rmtree(staged, ignore_errors=True)
            raise
        sync_folder(library.live)
        return recording_id


def add_chunk(
    library: Library,
    recording_id: str,
    sequence: int,
    *,
    start_sample: int,
    captured_at_ms: int,
    sha256: str,
    data: bytes,
) -> None:
    """Store a chunk durably. Sending the same chunk again changes nothing."""
    if hashlib.sha256(data).hexdigest() != sha256.lower():
        raise LiveError("checksum_mismatch", "the chunk was damaged on the way")
    with _open(library, recording_id) as folder:
        details = _details(folder)
        frame = BYTES_PER_SAMPLE * details["channels"]
        if not data or len(data) % frame:
            raise LiveError("invalid_chunk", f"the chunk must be a multiple of {frame} bytes")

        chunks = {c.sequence: c for c in _chunks(folder, frame)}
        chunk = Chunk(
            sequence, start_sample, captured_at_ms, len(data) // frame,
            folder / f"{sequence:08d}-{start_sample}-{captured_at_ms}.pcm",
        )
        stored = chunks.get(sequence)
        if stored:
            if stored.path.name == chunk.path.name and hash_file(stored.path) == sha256.lower():
                return
            raise LiveError("chunk_conflict", f"chunk {sequence} already has other contents")

        before, after = chunks.get(sequence - 1), chunks.get(sequence + 1)
        if (
            (sequence == 0 and start_sample != 0)
            or (before and before.end_sample != start_sample)
            or (after and after.start_sample != chunk.end_sample)
        ):
            raise LiveError("chunk_misplaced", f"chunk {sequence} does not line up with the next")

        temporary = chunk.path.with_suffix(".tmp")
        with open(temporary, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.rename(temporary, chunk.path)
        sync_folder(folder)


def finish(library: Library, recording_id: str, *, chunks: int, samples: int) -> dict:
    """Save the recording if every chunk is here, or say which are missing."""
    try:
        with _open(library, recording_id) as folder:
            details = _details(folder)
            stored = _chunks(folder, BYTES_PER_SAMPLE * details["channels"])
            if stored and stored[-1].sequence >= chunks:
                raise LiveError(
                    "too_many_chunks", f"chunk {stored[-1].sequence} is past the stated end"
                )
            missing = _missing({c.sequence for c in stored}, chunks)
            if missing:
                return {"state": "receiving", "recording_id": recording_id, "missing": missing}
            if stored[-1].end_sample != samples:
                raise LiveError(
                    "sample_count_mismatch",
                    f"the chunks hold {stored[-1].end_sample} samples, not {samples}",
                )
            manifest = _save(library, recording_id, folder, details, stored)
    except LiveError as e:
        if e.code != "already_saved":
            raise
        manifest = library.load(recording_id)
    return _saved(manifest)


def finish_without_phone(library: Library, recording_id: str) -> dict:
    """Save what arrived. Missing stretches become silence so that times stay right."""
    with _open(library, recording_id) as folder:
        details = _details(folder)
        stored = _chunks(folder, BYTES_PER_SAMPLE * details["channels"])
        if not stored:
            raise LiveError("no_audio", f"no audio has arrived for {recording_id}")
        return _save(library, recording_id, folder, details, stored, complete=False)


def status(library: Library, recording_id: str) -> dict:
    """Enough for a phone that lost its place to work out what to send."""
    try:
        with _open(library, recording_id) as folder:
            details = _details(folder)
            stored = _chunks(folder, BYTES_PER_SAMPLE * details["channels"])
            return {
                "state": "receiving",
                "recording_id": recording_id,
                "chunks": len(stored),
                "missing": _missing(
                    {c.sequence for c in stored}, stored[-1].sequence + 1 if stored else 0
                ),
            }
    except LiveError as e:
        if e.code != "already_saved":
            raise
        return _saved(library.load(recording_id))


def summary(library: Library, recording_id: str) -> dict:
    """What a list of recordings shows, whether it is saved or still arriving."""
    if not is_recording_id(recording_id):
        raise LiveError("not_found", f"there is no recording {recording_id}")
    if (library.originals / recording_id).is_dir():
        manifest = library.load(recording_id)
        return {
            "recording_id": recording_id,
            "state": "saved",
            "recorded_at": manifest["recorded_at"],
            "duration_seconds": manifest["duration_seconds"],
            "workspace": manifest["workspace"],
            "transcription": manifest["processing"]["transcription"]["status"],
        }
    try:
        details = _details(library.live / recording_id)
    except LibraryError as e:
        raise LiveError("not_found", f"there is no recording {recording_id}") from e
    return {
        "recording_id": recording_id,
        "state": "receiving",
        "recorded_at": details["started_at"],
        "duration_seconds": None,
        "workspace": details["workspace"],
        "transcription": "running",
    }


def recent(library: Library, limit: int) -> list[dict]:
    """The newest recordings, newest first."""
    found = []
    for recording_id in sorted({*library.ids(), *library.live_ids()}, reverse=True)[:limit]:
        # One may be damaged, or be saved at this very moment.
        with contextlib.suppress(LibraryError, LiveError):
            found.append(summary(library, recording_id))
    return found


def _saved(manifest: dict) -> dict:
    return {
        "state": "saved",
        "recording_id": manifest["recording_id"],
        "samples": manifest["source"].get("received_samples"),
        "duration_seconds": manifest["duration_seconds"],
    }


class Reader:
    """Follows a recording as it grows, and on into the saved file when it is finished.

    It takes no locks, so it never holds up the phone.
    """

    # The most to hand over at once, so that a long backlog does not fill the memory.
    LARGEST_READ_SECONDS = 60

    def __init__(
        self, library: Library, recording_id: str, start: float, largest_remainder: float
    ):
        self.library = library
        self.recording_id = recording_id
        self.folder = library.live / recording_id
        details = _details(self.folder)
        self.sample_rate: int = details["sample_rate"]
        self.channels: int = details["channels"]
        self.frame = BYTES_PER_SAMPLE * self.channels
        self.position = round(start * self.sample_rate)
        self.largest_remainder = largest_remainder
        self.more = False
        self.finished = False
        # Seconds of the finished recording that were too much to be worth reading.
        self.left_out: float | None = None
        self._changed = 0
        self._stored: list[Chunk] = []

    @property
    def saved(self) -> bool:
        return (self.library.originals / self.recording_id).is_dir()

    def new_audio(self) -> list[bytes]:
        if self.finished:
            return []
        # Look before reading: the chunks are deleted once the recording is saved.
        if self.saved:
            return self._rest_of_file()
        limit = self.position + self.LARGEST_READ_SECONDS * self.sample_rate
        found = []
        self.more = False
        try:
            changed = self.folder.stat().st_mtime_ns
            if changed != self._changed:
                self._stored = _chunks(self.folder, self.frame)
                self._changed = changed
            for chunk in self._stored:
                if chunk.end_sample <= self.position:
                    continue
                if chunk.start_sample > self.position:
                    break  # One has not arrived yet.
                if self.position >= limit:
                    self.more = True
                    break
                skip = (self.position - chunk.start_sample) * self.frame
                found.append(chunk.path.read_bytes()[skip:])
                self.position = chunk.end_sample
        except FileNotFoundError:
            pass  # It has just been saved. The next call reads the file.
        return found

    def _rest_of_file(self) -> list[bytes]:
        self.finished = True
        self.more = False
        manifest = self.library.load(self.recording_id)
        with open(self.library.audio_path(manifest), "rb") as f:
            header = len(wav_header(0, 1, 1)) if f.read(4) == b"RIFF" else _RF64_HEADER_BYTES
            total = (manifest["size_bytes"] - header) // self.frame
            remaining = (total - self.position) / self.sample_rate
            if remaining > self.largest_remainder:
                self.left_out = remaining
                return []
            f.seek(header + self.position * self.frame)
            self.position = total
            data = f.read()
            return [data] if data else []


@contextlib.contextmanager
def _open(library: Library, recording_id: str) -> Iterator[Path]:
    """Lock a recording in progress against other requests and commands."""
    not_found = LiveError("not_found", f"there is no recording {recording_id}")
    if not is_recording_id(recording_id):
        raise not_found
    folder = library.live / recording_id
    saved = library.originals / recording_id
    fd = None
    try:
        with contextlib.suppress(FileNotFoundError):
            fd = os.open(folder, os.O_RDONLY)
            fcntl.flock(fd, fcntl.LOCK_EX)
        # Look only once locked: another request may have just saved it.
        if saved.is_dir():
            shutil.rmtree(folder, ignore_errors=True)
            raise LiveError("already_saved", f"{recording_id} is already saved")
        if fd is None:
            raise not_found
        yield folder
    finally:
        if fd is not None:
            os.close(fd)


def _details(folder: Path) -> dict:
    try:
        return json.loads((folder / _RECORDING).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise LibraryError(f"cannot read {folder / _RECORDING}: {e}") from e


def _chunks(folder: Path, frame: int) -> list[Chunk]:
    found = []
    with os.scandir(folder) as entries:
        for entry in entries:
            match = _CHUNK_NAME.fullmatch(entry.name)
            if match:
                sequence, start_sample, captured = map(int, match.groups())
                samples = entry.stat().st_size // frame
                found.append(Chunk(sequence, start_sample, captured, samples, Path(entry.path)))
    return sorted(found, key=lambda c: c.sequence)


def _missing(have: set[int], count: int) -> list[list[int]]:
    """Missing sequence numbers as inclusive [first, last] ranges."""
    ranges: list[list[int]] = []
    for sequence in range(count):
        if sequence in have:
            continue
        if ranges and ranges[-1][1] == sequence - 1:
            ranges[-1][1] = sequence
        else:
            ranges.append([sequence, sequence])
    return ranges


def _find_client_id(library: Library, client_id: str) -> str | None:
    for recording_id in library.live_ids():
        with contextlib.suppress(LibraryError):
            if _details(library.live / recording_id)["client_id"] == client_id:
                return recording_id
    for recording_id in library.ids():
        # One damaged manifest must not stop new recordings.
        with contextlib.suppress(LibraryError):
            if library.load(recording_id)["source"].get("client_id") == client_id:
                return recording_id
    return None


def _save(
    library: Library,
    recording_id: str,
    folder: Path,
    details: dict,
    chunks: list[Chunk],
    complete: bool = True,
) -> dict:
    rate, channels = details["sample_rate"], details["channels"]
    frame = BYTES_PER_SAMPLE * channels
    total = chunks[-1].end_sample

    staged = folder / "assembled"
    shutil.rmtree(staged, ignore_errors=True)
    staged.mkdir()
    audio = staged / "original.wav"
    digest = hashlib.sha256()
    lost = []
    with open(audio, "wb") as f:

        def write(data: bytes) -> None:
            digest.update(data)
            f.write(data)

        write(wav_header(total * frame, rate, channels))
        position = 0
        for chunk in chunks:
            if chunk.start_sample < position:
                raise LiveError("chunk_misplaced", f"chunk {chunk.sequence} overlaps the last")
            if chunk.start_sample > position:
                lost.append([position / rate, chunk.start_sample / rate])
                for part in _silence((chunk.start_sample - position) * frame):
                    write(part)
            write(chunk.path.read_bytes())
            position = chunk.end_sample
        f.flush()
        os.fsync(f.fileno())
        os.posix_fadvise(f.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
    if hash_file(audio) != digest.hexdigest():
        raise LibraryError(f"the saved copy of {recording_id} does not match what was received")
    audio.chmod(0o400)

    warnings = []
    if not complete:
        warnings.append("Saved without the phone, so the end may be missing")
    if lost:
        warnings.append("Some audio never arrived and was replaced with silence")

    manifest = new_manifest(
        recording_id=recording_id,
        file=audio.name,
        sha256=digest.hexdigest(),
        size_bytes=audio.stat().st_size,
        recorded_at=datetime.fromisoformat(details["started_at"]).astimezone(),
        recorded_at_source="phone",
        duration_seconds=round(total / rate, 3),
        workspace=details["workspace"],
        source={
            "kind": "phone",
            "device": details["device"],
            "client_id": details["client_id"],
            "received_samples": sum(c.samples for c in chunks),
            # Where recording was paused or interrupted: no audio was captured.
            "gaps": _gaps(chunks, rate),
            # Audio that was captured but never arrived, as [start, end] seconds.
            "lost": lost,
        },
        audio={
            "container": "wav",
            "codec": "pcm_s16le",
            "sample_rate": rate,
            "channels": channels,
            "bit_rate": rate * frame * 8,
        },
        warnings=warnings,
    )
    library.commit(staged, manifest)
    shutil.rmtree(folder, ignore_errors=True)
    return manifest


def _gaps(chunks: list[Chunk], rate: int) -> list[dict]:
    gaps = []
    for before, after in zip(chunks, chunks[1:]):
        elapsed = (after.captured_at_ms - before.captured_at_ms) / 1000
        recorded = (after.start_sample - before.start_sample) / rate
        if elapsed - recorded > GAP_SECONDS:
            gaps.append({
                "at_seconds": round(after.start_sample / rate, 3),
                "length_seconds": round(elapsed - recorded, 3),
            })
    return gaps


def _silence(length: int) -> Iterable[bytes]:
    while length > 0:
        yield _SILENCE[:length]
        length -= len(_SILENCE)


def wav_header(data_bytes: int, rate: int, channels: int) -> bytes:
    """A WAV header, or RF64 when the audio is too long for WAV's 4 GB limit."""
    frame = BYTES_PER_SAMPLE * channels
    fmt = struct.pack(
        "<4sIHHIIHH", b"fmt ", 16, 1, channels, rate, rate * frame, frame, 8 * BYTES_PER_SAMPLE
    )
    if data_bytes + 36 <= 0xFFFFFFFF:
        return (
            struct.pack("<4sI4s", b"RIFF", data_bytes + 36, b"WAVE")
            + fmt
            + struct.pack("<4sI", b"data", data_bytes)
        )
    return (
        struct.pack("<4sI4s", b"RF64", 0xFFFFFFFF, b"WAVE")
        + struct.pack("<4sIQQQI", b"ds64", 28, data_bytes + 72, data_bytes, data_bytes // frame, 0)
        + fmt
        + struct.pack("<4sI", b"data", 0xFFFFFFFF)
    )
