"""The server's certificate and the phone's access key.

The certificate is self-signed. The phone learns its fingerprint from the
pairing code and trusts only that one, so no certificate authority is involved
and the laptop's address can change.
"""

from __future__ import annotations

import hashlib
import os
import secrets
import socket
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from echo_server.config import Config


@dataclass(frozen=True)
class Identity:
    certificate_file: Path
    key_file: Path
    access_key: str
    fingerprint: str


def load_or_create(state_dir: Path) -> Identity:
    state_dir.mkdir(parents=True, exist_ok=True)
    state_dir.chmod(0o700)
    certificate_file = state_dir / "certificate.pem"
    key_file = state_dir / "private-key.pem"
    access_file = state_dir / "access-key"
    # The certificate is written last, so a pair is either complete or made again.
    if not certificate_file.exists():
        _create_certificate(certificate_file, key_file)
    if not access_file.exists():
        _write_private(access_file, secrets.token_urlsafe(32).encode())
    certificate = x509.load_pem_x509_certificate(certificate_file.read_bytes())
    return Identity(
        certificate_file=certificate_file,
        key_file=key_file,
        access_key=access_file.read_text().strip(),
        fingerprint=certificate.fingerprint(hashes.SHA256()).hex(),
    )


def pairing_link(config: Config, identity: Identity) -> str:
    return "echo://pair?" + urlencode(
        {"url": server_url(config), "key": identity.access_key, "cert": identity.fingerprint}
    )


def server_url(config: Config) -> str:
    return f"https://{config.host or _detect_host()}:{config.port}"


def key_matches(given: str, expected: str) -> bool:
    return secrets.compare_digest(
        hashlib.sha256(given.encode()).digest(), hashlib.sha256(expected.encode()).digest()
    )


def _detect_host() -> str:
    # Avahi makes <hostname>.local work, which survives a change of address.
    if Path("/run/avahi-daemon/pid").exists():
        return f"{socket.gethostname().split('.')[0]}.local"
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            # Picks the outgoing network interface. A UDP connect sends nothing.
            s.connect(("192.0.2.1", 9))
            return s.getsockname()[0]
        except OSError:
            return "127.0.0.1"


def _create_certificate(certificate_file: Path, key_file: Path) -> None:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Echo Server")])
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=3650))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("echo-server")]), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    _write_private(
        key_file,
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
    )
    _write_private(certificate_file, certificate.public_bytes(serialization.Encoding.PEM))


def _write_private(path: Path, data: bytes) -> None:
    temporary = path.with_name(path.name + ".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with open(fd, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temporary, path)
