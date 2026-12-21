"""The store of original recordings and their manifests.

Each recording is one folder, originals/<recording id>/, holding the untouched
audio and manifest.json. A recording is assembled elsewhere on the same disk and
moved into place with a single rename, so a crash or a lost connection can never
leave half a recording among the originals.

Recordings still arriving from a phone are in live/ (see live.py).
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import tempfile
from collections.abc import Iterator
from datetime import date, datetime
from pathlib import Path

MANIFEST = "manifest.json"
SCHEMA_VERSION = 1
STAGES = ("transcription", "speakers", "extraction", "knowledge")
STATUSES = ("pending", "running", "done", "failed")

_CHUNK = 4 * 1024 * 1024
_ID = re.compile(r"(\d{4}-\d\d-\d\d)-(\d{3,})")


class LibraryError(Exception):
    pass


class Library:
    def __init__(self, recordings_dir: Path):
        self.root = recordings_dir
        self.originals = recordings_dir / "originals"
        self.live = recordings_dir / "live"
        self.incoming = self.originals / ".incoming"

    def create(self) -> None:
        for folder in (self.root, self.originals, self.live):
            folder.mkdir(parents=True, exist_ok=True)
            folder.chmod(0o700)

    @contextlib.contextmanager
    def import_lock(self) -> Iterator[None]:
        """Allow one import at a time, and clear what an interrupted one left."""
        with open(self.originals / ".lock", "w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as e:
                raise LibraryError("another import is already running") from e
            shutil.rmtree(self.incoming, ignore_errors=True)
            self.incoming.mkdir()
            yield

    @contextlib.contextmanager
    def staging(self) -> Iterator[Path]:
        folder = Path(tempfile.mkdtemp(dir=self.incoming))
        try:
            yield folder
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    @contextlib.contextmanager
    def id_lock(self) -> Iterator[None]:
        """Hold while choosing an ID and creating its folder. Keep it short."""
        with open(self.root / ".id-lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def ids(self) -> list[str]:
        return _ids_in(self.originals)

    def live_ids(self) -> list[str]:
        return _ids_in(self.live)

    def next_id(self, day: date) -> str:
        """Choose an unused ID. The caller must hold id_lock."""
        used = [
            _sort_key(i)[1]
            for i in self.ids() + self.live_ids()
            if i.startswith(day.isoformat())
        ]
        return f"{day.isoformat()}-{max(used, default=0) + 1:03d}"

    def load(self, recording_id: str) -> dict:
        path = self.originals / recording_id / MANIFEST
        try:
            manifest = json.loads(path.read_text(encoding="utf-8"))
            if manifest["schema_version"] != SCHEMA_VERSION:
                raise LibraryError(f"{path} has an unsupported schema version")
            return manifest
        except (OSError, ValueError, KeyError, TypeError) as e:
            raise LibraryError(f"cannot read the manifest {path}: {e}") from e

    def load_all(self) -> list[dict]:
        return [self.load(i) for i in self.ids()]

    def audio_path(self, manifest: dict) -> Path:
        return self.originals / manifest["recording_id"] / manifest["file"]

    def commit(self, staged: Path, manifest: dict) -> None:
        """Move an assembled recording into place. Never replaces an existing one."""
        write_json(staged / MANIFEST, manifest)
        os.rename(staged, self.originals / manifest["recording_id"])
        sync_folder(self.originals)

    def set_stage(
        self, recording_id: str, stage: str, status: str, error: str | None = None
    ) -> dict:
        """Record the progress of a later pipeline stage."""
        if stage not in STAGES:
            raise ValueError(f"unknown stage {stage!r}")
        if status not in STATUSES:
            raise ValueError(f"unknown status {status!r}")
        folder = self.originals / recording_id
        try:
            fd = os.open(folder, os.O_RDONLY)
        except OSError as e:
            raise LibraryError(f"no recording {recording_id}") from e
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            manifest = self.load(recording_id)
            manifest["processing"][stage] = {
                "status": status,
                "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "error": error,
            }
            write_json(folder / MANIFEST, manifest)
            return manifest
        finally:
            os.close(fd)

    def verify(self) -> Iterator[tuple[str, str | None]]:
        """Re-read every original. Yields each ID with a problem, or None if intact."""
        for recording_id in self.ids():
            try:
                manifest = self.load(recording_id)
                digest = hash_file(self.audio_path(manifest))
            except LibraryError as e:
                yield recording_id, str(e)
            except OSError as e:
                yield recording_id, f"cannot read the original: {e.strerror}"
            else:
                intact = digest == manifest["sha256"]
                yield recording_id, None if intact else "the original has changed since import"


def copy_and_hash(source: Path, target: Path) -> str:
    """Copy to disk and return the SHA-256 of the bytes that were read."""
    digest = hashlib.sha256()
    with open(source, "rb") as src, open(target, "xb") as dst:
        while chunk := src.read(_CHUNK):
            digest.update(chunk)
            dst.write(chunk)
        dst.flush()
        os.fsync(dst.fileno())
        # Drop the cached pages so a check of the copy reads the disk itself.
        os.posix_fadvise(dst.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
    return digest.hexdigest()


def hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def write_json(path: Path, data: dict) -> None:
    temporary = path.with_name(path.name + ".tmp")
    with open(temporary, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(temporary, path)
    sync_folder(path.parent)


def is_recording_id(value: str) -> bool:
    return _ID.fullmatch(value) is not None


def new_manifest(
    *,
    recording_id: str,
    file: str,
    sha256: str,
    size_bytes: int,
    recorded_at: datetime,
    recorded_at_source: str,
    duration_seconds: float | None,
    workspace: str,
    source: dict,
    audio: dict | None,
    warnings: list[str],
) -> dict:
    """The one manifest format, whatever the recording came from."""
    return {
        "schema_version": SCHEMA_VERSION,
        "recording_id": recording_id,
        "file": file,
        "sha256": sha256,
        "size_bytes": size_bytes,
        "recorded_at": recorded_at.isoformat(timespec="seconds"),
        "recorded_at_source": recorded_at_source,
        "duration_seconds": duration_seconds,
        "workspace": workspace,
        "source": source,
        "imported_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "audio": audio,
        "warnings": warnings,
        "processing": {
            stage: {"status": "pending", "updated_at": None, "error": None}
            for stage in STAGES
        },
    }


def sync_folder(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _ids_in(folder: Path) -> list[str]:
    if not folder.is_dir():
        return []
    return sorted((p.name for p in folder.iterdir() if is_recording_id(p.name)), key=_sort_key)


def _sort_key(recording_id: str) -> tuple[str, int]:
    day, number = _ID.fullmatch(recording_id).groups()
    return day, int(number)
