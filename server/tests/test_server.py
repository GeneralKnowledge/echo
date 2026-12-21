"""Runs the real server over HTTPS, and kills it part way through a recording."""

import hashlib
import json
import socket
import ssl
import subprocess
import sys
import time
import urllib.request
from urllib.parse import parse_qs, urlsplit

import pytest

from echo_server.library import Library


@pytest.fixture
def server(tmp_path):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    config = tmp_path / "echo.toml"
    config.write_text(f"""
[library]
recordings_dir = "{tmp_path}/recordings"
[server]
port = {port}
host = "127.0.0.1"
state_dir = "{tmp_path}/state"
[import]
default_device = "unknown"
default_workspace = "unclassified"
audio_extensions = ["wav"]
""")
    command = [sys.executable, "-m", "echo_server", "--config", str(config)]
    running = []

    def start():
        process = subprocess.Popen([*command, "serve"])
        running.append(process)
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                return process
            except OSError:
                time.sleep(0.1)
        raise AssertionError("the server did not start")

    yield start, command
    for process in running:
        process.kill()
        process.wait()


def test_recording_survives_a_killed_server(server, tmp_path):
    start, command = server
    process = start()
    link = subprocess.run([*command, "pair"], capture_output=True, text=True, check=True).stdout
    link = next(line for line in link.splitlines() if line.startswith("echo://"))
    pairing = {k: v[0] for k, v in parse_qs(urlsplit(link).query).items()}

    # Trust only the certificate named by the pairing code, as the app must.
    address = urlsplit(pairing["url"])
    pem = ssl.get_server_certificate((address.hostname, address.port))
    der = ssl.PEM_cert_to_DER_cert(pem)
    assert hashlib.sha256(der).hexdigest() == pairing["cert"]
    context = ssl.create_default_context(cadata=pem)
    context.check_hostname = False

    def call(method, path, data, **headers):
        request = urllib.request.Request(
            pairing["url"] + path, data=data, method=method,
            headers={"Authorization": f"Bearer {pairing['key']}", **headers},
        )
        with urllib.request.urlopen(request, context=context, timeout=30) as response:
            return json.load(response)

    def send(sequence):
        data = bytes([sequence + 1, 0]) * 16000
        call("PUT", f"/v1/recordings/{recording_id}/chunks/{sequence}", data, **{
            "Echo-Start-Sample": str(sequence * 16000),
            "Echo-Captured-At": str(1_799_051_400_000 + sequence * 1000),
            "Echo-SHA256": hashlib.sha256(data).hexdigest(),
        })

    body = {
        "client_id": "6f1f7a52-0c1c-4a53-9a55-2f4f6f0f1c11",
        "started_at": "2027-01-04T08:30:00Z", "sample_rate": 16000,
    }
    as_json = {"Content-Type": "application/json"}
    recording_id = call("POST", "/v1/recordings", json.dumps(body).encode(), **as_json)[
        "recording_id"
    ]
    for sequence in range(5):
        send(sequence)
    process.kill()
    process.wait()
    start()
    for sequence in range(5, 10):
        send(sequence)
    totals = json.dumps({"chunks": 10, "samples": 160000}).encode()
    result = call("POST", f"/v1/recordings/{recording_id}/finish", totals, **as_json)
    assert (result["state"], result["duration_seconds"]) == ("saved", 10)
    assert list(Library(tmp_path / "recordings").verify()) == [(recording_id, None)]
