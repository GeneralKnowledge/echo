import hashlib
import json
import struct
import subprocess
import uuid
import wave

import pytest
from fastapi.testclient import TestClient

from echo_server import live
from echo_server.api import MAX_CHUNK_BYTES, create_app
from echo_server.library import hash_file

RATE = 8000
SAMPLES = 2 * RATE
START_MS = 1_799_051_400_000


class Phone:
    def __init__(self, library, count=4):
        self.http = TestClient(
            create_app(library, "secret"), headers={"Authorization": "Bearer secret"}
        )
        self.client_id = str(uuid.uuid4())
        self.chunks = [
            struct.pack("<h", i + 1) * SAMPLES for i in range(count)
        ]
        self.captured = [START_MS + i * 2000 for i in range(count)]

    def start(self, **changes):
        body = {
            "client_id": self.client_id, "started_at": "2027-01-04T08:30:00+00:00",
            "sample_rate": RATE, "device": "iPhone", "workspace": "personal", **changes,
        }
        response = self.http.post("/v1/recordings", json=body)
        if response.status_code == 200:
            self.id = response.json()["recording_id"]
        return response

    def send(self, sequence, data=None, start=None, sha256=None):
        data = self.chunks[sequence] if data is None else data
        return self.http.put(
            f"/v1/recordings/{self.id}/chunks/{sequence}",
            content=data,
            headers={
                "Echo-Start-Sample": str(sequence * SAMPLES if start is None else start),
                "Echo-Captured-At": str(self.captured[sequence]),
                "Echo-SHA256": sha256 or hashlib.sha256(data).hexdigest(),
            },
        )

    def finish(self, chunks=None, samples=None):
        return self.http.post(f"/v1/recordings/{self.id}/finish", json={
            "chunks": chunks or len(self.chunks),
            "samples": samples or len(self.chunks) * SAMPLES,
        })


@pytest.fixture
def phone(library):
    phone = Phone(library)
    phone.start()
    return phone


def error(response):
    return response.status_code, response.json()["error"]


def test_whole_recording(library, phone):
    for i in range(4):
        assert phone.send(i).status_code == 200
    result = phone.finish().json()
    assert result == {
        "state": "saved", "recording_id": phone.id, "samples": 4 * SAMPLES, "duration_seconds": 8,
    }

    manifest = library.load(phone.id)
    assert manifest["workspace"] == "personal"
    assert manifest["source"]["kind"] == "phone"
    assert manifest["source"]["gaps"] == manifest["source"]["lost"] == manifest["warnings"] == []
    audio = library.audio_path(manifest)
    assert hash_file(audio) == manifest["sha256"]
    with wave.open(str(audio)) as f:
        assert (f.getframerate(), f.getnchannels()) == (RATE, 1)
        assert f.readframes(f.getnframes()) == b"".join(phone.chunks)
    assert library.live_ids() == []
    assert phone.finish().json() == result
    assert phone.http.get(f"/v1/recordings/{phone.id}").json() == result


def test_any_order_retries_and_a_restarted_server(library, phone):
    assert phone.send(3).status_code == 200
    assert phone.send(0).status_code == 200
    phone.http = Phone(library).http
    assert phone.start().json()["recording_id"] == phone.id
    assert phone.send(0).status_code == 200
    assert phone.http.get(f"/v1/recordings/{phone.id}").json()["missing"] == [[1, 2]]
    assert phone.finish().json() == {
        "state": "receiving", "recording_id": phone.id, "missing": [[1, 2]],
    }
    phone.send(2)
    phone.send(1)
    assert phone.finish().json()["state"] == "saved"
    assert phone.start().json()["recording_id"] == phone.id


def test_bad_chunks_are_refused(library, phone):
    assert error(phone.send(0, sha256="0" * 64)) == (422, "checksum_mismatch")
    assert error(phone.send(0, data=b"abc")) == (422, "invalid_chunk")
    assert error(phone.send(0, data=b"")) == (422, "invalid_chunk")
    assert error(phone.send(0, data=bytes(MAX_CHUNK_BYTES + 2))) == (413, "chunk_too_large")
    assert error(phone.send(0, start=5)) == (422, "chunk_misplaced")
    phone.send(0)
    assert error(phone.send(1, start=5)) == (422, "chunk_misplaced")
    assert error(phone.send(0, data=phone.chunks[1])) == (409, "chunk_conflict")


def test_finish_checks_the_totals(library, phone):
    for i in range(4):
        phone.send(i)
    assert error(phone.finish(chunks=3)) == (422, "too_many_chunks")
    assert error(phone.finish(samples=5)) == (422, "sample_count_mismatch")
    assert phone.finish().json()["state"] == "saved"
    assert error(phone.send(0)) == (409, "already_saved")


def test_pause_is_recorded(library, phone):
    phone.captured = [START_MS, START_MS + 2000, START_MS + 64_000, START_MS + 66_000]
    for i in range(4):
        phone.send(i)
    phone.finish()
    gaps = library.load(phone.id)["source"]["gaps"]
    assert gaps == [{"at_seconds": 4, "length_seconds": 60}]


def test_finish_without_the_phone(library, phone):
    phone.send(0)
    phone.send(2)
    manifest = live.finish_without_phone(library, phone.id)
    assert manifest["source"]["lost"] == [[2, 4]]
    assert len(manifest["warnings"]) == 2
    with wave.open(str(library.audio_path(manifest))) as f:
        everything = f.readframes(f.getnframes())
    assert everything == phone.chunks[0] + bytes(2 * SAMPLES) + phone.chunks[2]
    # The phone can tell that this is not everything it recorded.
    assert phone.finish().json()["samples"] == 2 * SAMPLES


def test_interrupted_save_can_be_repeated(library, phone, monkeypatch):
    for i in range(4):
        phone.send(i)

    def broken(*args):
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(library, "commit", broken)
        assert error(phone.finish()) == (507, "disk_full")
    assert library.ids() == []
    assert phone.finish().json()["state"] == "saved"


def test_ids_are_shared_with_imports(library, phone):
    assert phone.id == "2027-01-04-001"
    second = Phone(library)
    assert second.start().json()["recording_id"] == "2027-01-04-002"


def test_requests_without_the_key_are_refused(library, phone):
    for header in ("", "Bearer wrong", "secret"):
        phone.http.headers["Authorization"] = header
        assert error(phone.http.get("/v1/status")) == (401, "unauthorized")
        assert error(phone.start()) == (401, "unauthorized")


def test_invalid_requests(library, phone):
    assert error(phone.start(sample_rate=1)) == (422, "invalid_request")
    assert error(phone.start(started_at="2027-01-04T08:30:00")) == (422, "invalid_request")
    for name in ("2027-01-04-999", "..", "%2e%2e%2foriginals"):
        assert phone.http.get(f"/v1/recordings/{name}").status_code == 404


def test_files_past_4_gb_have_a_readable_header(tmp_path):
    path = tmp_path / "long.wav"
    data_bytes = 5 * 1024**3
    header = live.wav_header(data_bytes, 48000, 1)
    with open(path, "wb") as f:
        f.write(header)
        f.truncate(len(header) + data_bytes)
    output = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", str(path)],
        capture_output=True, check=True,
    ).stdout
    duration = float(json.loads(output)["format"]["duration"])
    assert duration == pytest.approx(data_bytes / 96000, abs=0.01)
