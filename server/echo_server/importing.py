"""Finds new recordings on a recorder or in a folder and imports them.

The source is only ever read. Nothing on the recorder is changed or deleted.
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from echo_server.library import Library, copy_and_hash, hash_file, new_manifest
from echo_server.probe import AudioInfo, ProbeError, probe
from echo_server.timestamps import recording_start

# Space to leave free on the laptop's disk after a copy.
SPARE_BYTES = 500 * 1024 * 1024
SYSTEM_FOLDERS = {"system volume information", "$recycle.bin", "recycler", "lost+found"}


class ImportFailure(Exception):
    pass


@dataclass(frozen=True)
class Result:
    path: Path
    outcome: str  # imported, new (dry run), duplicate, skipped or failed
    detail: str = ""
    manifest: dict | None = None


def import_recordings(
    library: Library,
    source: Path,
    *,
    extensions: Iterable[str],
    device: str,
    workspace: str,
    recorded_at: datetime | None = None,
    dry_run: bool = False,
    on_start: Callable[[Path], None] = lambda path: None,
) -> Iterator[Result]:
    """Import every new recording under source, yielding a result for each file."""
    source = source.resolve()
    if source.is_relative_to(library.root) or library.root.is_relative_to(source):
        raise ImportFailure("the source and the recordings folder must not contain each other")

    files, others = _find(source, frozenset(extensions))
    yield from others

    known = library.load_all()
    for path in files:
        on_start(path)
        try:
            duplicate = _find_duplicate(path, known)
            if duplicate:
                yield Result(path, "duplicate", f"already imported as {duplicate}")
            elif dry_run:
                yield Result(path, "new")
            else:
                manifest = _import_one(library, path, source, device, workspace, recorded_at)
                known.append(manifest)
                yield Result(path, "imported", manifest["recording_id"], manifest)
        except ImportFailure as e:
            yield Result(path, "failed", str(e))
        except OSError as e:
            yield Result(path, "failed", e.strerror or str(e))


def _find(source: Path, extensions: frozenset[str]) -> tuple[list[Path], list[Result]]:
    if source.is_file():
        return [source], []

    files: list[tuple[float, Path]] = []
    others: list[Result] = []

    def unreadable(error: OSError) -> None:
        others.append(Result(Path(error.filename), "failed", error.strerror or str(error)))

    for folder, subfolders, names in os.walk(source, onerror=unreadable):
        # Hidden and system folders include the recycle bin, whose recordings were deleted.
        subfolders[:] = [
            s for s in subfolders if not s.startswith(".") and s.lower() not in SYSTEM_FOLDERS
        ]
        for name in names:
            path = Path(folder, name)
            if name.startswith("."):
                others.append(Result(path, "skipped", "hidden file"))
            elif path.is_symlink():
                others.append(Result(path, "skipped", "symbolic link"))
            elif path.suffix.lower().lstrip(".") not in extensions:
                others.append(Result(path, "skipped", "not an audio file type"))
            else:
                try:
                    files.append((path.stat().st_mtime, path))
                except OSError as e:
                    unreadable(e)
    # Oldest first, so that numbers within a day follow the order of recording.
    return [path for _, path in sorted(files)], others


def _find_duplicate(path: Path, known: list[dict]) -> str | None:
    """Compare contents, not names: recorders reuse names after they are cleared."""
    size = path.stat().st_size
    if size == 0:
        raise ImportFailure("the file is empty")
    same_size = {m["sha256"]: m["recording_id"] for m in known if m["size_bytes"] == size}
    return same_size.get(hash_file(path)) if same_size else None


def _import_one(
    library: Library,
    path: Path,
    source: Path,
    device: str,
    workspace: str,
    recorded_at: datetime | None,
) -> dict:
    before = path.stat()
    if shutil.disk_usage(library.originals).free < before.st_size + SPARE_BYTES:
        raise ImportFailure("not enough free disk space")

    with library.staging() as staged:
        audio = staged / f"original{path.suffix.lower()}"
        digest = copy_and_hash(path, audio)
        after = path.stat()
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise ImportFailure("the file changed while it was being copied")
        if audio.stat().st_size != before.st_size or hash_file(audio) != digest:
            raise ImportFailure("the copy does not match the original")
        os.utime(audio, ns=(before.st_atime_ns, before.st_mtime_ns))
        audio.chmod(0o400)

        now = datetime.now().astimezone()
        modified = datetime.fromtimestamp(before.st_mtime).astimezone()
        warnings = []
        info: AudioInfo | None = None
        try:
            info = probe(audio)
            if info.duration_seconds is None:
                warnings.append("Duration is unknown")
            elif info.duration_estimated:
                warnings.append("Duration is an estimate based on the bit rate")
        except ProbeError as e:
            # Keep it anyway. A damaged recording may still be repairable.
            warnings.append(f"Audio could not be read: {e}")

        if recorded_at:
            started, started_source = recorded_at, "user"
        else:
            started, started_source, date_warnings = recording_start(
                path.name, modified, info, now
            )
            warnings += date_warnings

        with library.id_lock():
            manifest = new_manifest(
                recording_id=library.next_id(started.date()),
                file=audio.name,
                sha256=digest,
                size_bytes=before.st_size,
                recorded_at=started,
                recorded_at_source=started_source,
                duration_seconds=info and info.duration_seconds,
                workspace=workspace,
                source={
                    "kind": "file",
                    "device": device,
                    "path": path.name if path == source else str(path.relative_to(source)),
                    "modified_at": modified.isoformat(timespec="seconds"),
                },
                audio=info
                and {
                    "container": info.container,
                    "codec": info.codec,
                    "sample_rate": info.sample_rate,
                    "channels": info.channels,
                    "bit_rate": info.bit_rate,
                },
                warnings=warnings,
            )
            library.commit(staged, manifest)
        return manifest
