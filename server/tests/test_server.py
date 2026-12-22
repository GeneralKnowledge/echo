"""Runs the real server over HTTPS, and kills it part way through a recording."""

import dataclasses
import hashlib
import ipaddress
import json
import ssl
import subprocess
import urllib.request
from urllib.parse import parse_qs, urlsplit

import pytest
from cryptography import x509

from echo_server import security
from echo_server.config import ConfigError
from echo_server.library import Library, hash_file


def test_recording_survives_a_killed_server(server, tmp_path):
    process = server.start()
    output = subprocess.run(
        [*server.command, "pair", "--app"], capture_output=True, text=True, check=True
    ).stdout
    link = next(line for line in output.splitlines() if line.startswith("echo://"))
    pairing = {k: v[0] for k, v in parse_qs(urlsplit(link).query).items()}

    # The setup page gives the authority that the pairing code names.
    with urllib.request.urlopen(f"{server.setup_url}/echo.cer") as response:
        authority = response.read()
    assert hashlib.sha256(authority).hexdigest() == pairing["ca"]
    context = ssl.create_default_context(cadata=authority)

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
    server.start()
    for sequence in range(5, 10):
        send(sequence)
    totals = json.dumps({"chunks": 10, "samples": 160000}).encode()
    result = call("POST", f"/v1/recordings/{recording_id}/finish", totals, **as_json)
    assert (result["state"], result["duration_seconds"]) == ("saved", 10)
    assert list(Library(tmp_path / "recordings").verify()) == [(recording_id, None)]


def test_authority_cannot_vouch_for_public_names(server, tmp_path):
    """Checked with OpenSSL, because phones enforce the same constraint."""
    identity = security.load_or_create(server.config)
    authority = x509.load_pem_x509_certificate(identity.authority_file.read_bytes())

    def accepted(name):
        certificate, key = tmp_path / "test.pem", tmp_path / "test-key.pem"
        security._create_server_certificate(
            certificate, key, authority, server.config.state_dir / "authority-key.pem", [name]
        )
        return subprocess.run(
            ["openssl", "verify", "-x509_strict", "-purpose", "sslserver",
             "-CAfile", identity.authority_file, certificate],
            capture_output=True,
        ).returncode == 0

    assert accepted(x509.DNSName("laptop.local"))
    assert accepted(x509.IPAddress(ipaddress.ip_address("192.168.1.20")))
    assert not accepted(x509.DNSName("example.com"))
    assert not accepted(x509.IPAddress(ipaddress.ip_address("8.8.8.8")))
    assert not accepted(x509.IPAddress(ipaddress.ip_address("2001:db8::1")))


def test_certificate_follows_the_address(server):
    first = security.load_or_create(server.config)
    before = hash_file(first.certificate_file)
    assert hash_file(security.load_or_create(server.config).certificate_file) == before

    moved = dataclasses.replace(server.config, host="192.168.1.99")
    second = security.load_or_create(moved)
    assert hash_file(second.certificate_file) != before
    assert (second.fingerprint, second.access_key) == (first.fingerprint, first.access_key)

    with pytest.raises(ConfigError):
        security.load_or_create(dataclasses.replace(server.config, host="example.com"))
