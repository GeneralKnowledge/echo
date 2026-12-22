import os
import shutil
import stat
from collections import Counter
from datetime import datetime

import pytest

from echo_server import importing
from echo_server.importing import ImportFailure, import_recordings
from echo_server.library import LibraryError, hash_file


def run(library, source, **options):
    options = {"extensions": {"wav", "mp3"}, "device": "test", "workspace": "work", **options}
    with library.import_lock():
        return list(import_recordings(library, source, **options))


def outcomes(results):
    return Counter(r.outcome for r in results)


def set_modified(path, text):
    moment = datetime.fromisoformat(text).timestamp()
    os.utime(path, (moment, moment))


def test_import_preserves_the_original(library, recorder, tone):
    source = tone(recorder / "DCIM" / "REC 001.WAV")
    set_modified(source, "2026-05-04 09:00:02")
    before = (hash_file(source), source.stat().st_mtime_ns)

    [result] = run(library, recorder)

    manifest = result.manifest
    assert manifest["recording_id"] == "2026-05-04-001"
    assert manifest["duration_seconds"] == pytest.approx(2)
    assert manifest["workspace"] == "work"
    assert manifest["source"]["path"] == "DCIM/REC 001.WAV"
    assert datetime.fromisoformat(manifest["recorded_at"]).hour == 9
    assert manifest["processing"]["transcription"]["status"] == "pending"
    assert library.load("2026-05-04-001") == manifest

    stored = library.audio_path(manifest)
    assert hash_file(stored) == before[0] == manifest["sha256"]
    assert not stored.stat().st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH)
    assert (hash_file(source), source.stat().st_mtime_ns) == before


def test_duplicates_are_found_by_content(library, recorder, tone):
    first = tone(recorder / "a.wav")
    assert outcomes(run(library, recorder)) == {"imported": 1}
    shutil.copy(first, recorder / "renamed.wav")
    tone(recorder / "same_size.wav", pitch=880)
    assert outcomes(run(library, recorder)) == {"imported": 1, "duplicate": 2}
    # The recorder was cleared and used the same name again.
    tone(first, pitch=220)
    assert outcomes(run(library, recorder)) == {"imported": 1, "duplicate": 2}
    assert len(library.ids()) == 3


def test_numbers_follow_recording_order(library, recorder, tone):
    set_modified(tone(recorder / "a.wav"), "2026-05-04 15:00")
    set_modified(tone(recorder / "b.wav", pitch=880), "2026-05-04 09:00")
    run(library, recorder)
    assert library.load("2026-05-04-001")["source"]["path"] == "b.wav"
    assert library.load("2026-05-04-002")["source"]["path"] == "a.wav"


def test_everything_not_imported_is_reported(library, recorder, tone):
    tone(recorder / "good.wav")
    (recorder / "empty.wav").touch()
    (recorder / "notes.txt").write_text("hello")
    (recorder / "._good.wav").write_bytes(b"macos")
    tone(recorder / ".Trashes" / "deleted.wav", pitch=880)
    assert outcomes(run(library, recorder)) == {"imported": 1, "failed": 1, "skipped": 2}


def test_damaged_audio_is_kept_with_a_warning(library, recorder):
    (recorder / "bad.wav").write_bytes(b"not audio" * 100)
    [result] = run(library, recorder)
    assert result.outcome == "imported"
    assert "could not be read" in result.manifest["warnings"][0]


def test_failed_copy_leaves_nothing_behind(library, recorder, tone, monkeypatch):
    tone(recorder / "a.wav")
    real = importing.copy_and_hash

    def interrupted(source, target):
        target.write_bytes(source.read_bytes()[:100])
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(importing, "copy_and_hash", interrupted)
    [result] = run(library, recorder)
    assert (result.outcome, result.detail) == ("failed", "Input/output error")
    assert library.ids() == [] and list(library.incoming.iterdir()) == []

    monkeypatch.setattr(importing, "copy_and_hash", real)
    assert outcomes(run(library, recorder)) == {"imported": 1}


def test_corrupted_copy_is_rejected(library, recorder, tone, monkeypatch):
    tone(recorder / "a.wav")
    real = importing.copy_and_hash

    def corrupting(source, target):
        digest = real(source, target)
        data = bytearray(target.read_bytes())
        data[-1] ^= 1
        target.write_bytes(data)
        return digest

    monkeypatch.setattr(importing, "copy_and_hash", corrupting)
    [result] = run(library, recorder)
    assert result.detail == "the copy does not match the original"


def test_leftovers_are_cleared_and_only_one_import_runs(library, recorder, tone):
    (library.incoming / "old").mkdir(parents=True)
    with library.import_lock():
        assert list(library.incoming.iterdir()) == []
        with pytest.raises(LibraryError, match="already running"):
            with library.import_lock():
                pass


def test_dry_run_changes_nothing(library, recorder, tone):
    tone(recorder / "a.wav")
    assert outcomes(run(library, recorder, dry_run=True)) == {"new": 1}
    assert library.ids() == []


def test_source_inside_library_is_refused(library, tmp_path):
    for source in (library.originals, tmp_path):
        with pytest.raises(ImportFailure):
            run(library, source)


def test_verify_finds_changes(library, recorder, tone):
    tone(recorder / "a.wav")
    [result] = run(library, recorder)
    recording_id = result.manifest["recording_id"]
    assert list(library.verify()) == [(recording_id, None)]
    audio = library.audio_path(result.manifest)
    audio.chmod(0o600)
    audio.write_bytes(audio.read_bytes()[:-1])
    [(_, problem)] = library.verify()
    assert "changed" in problem
