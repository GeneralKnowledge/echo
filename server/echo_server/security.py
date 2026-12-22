"""The server's certificates and the phone's access key.

A phone's browser allows the microphone only on an HTTPS page that it trusts.
No public authority can vouch for a laptop on a home network, so Echo has its
own certificate authority, which is installed on the phone once. It is limited
to local names and private addresses: even with a stolen key, it could not be
used to impersonate a public website.

The authority issues the server's certificate, which is replaced automatically
when it nears its end or the laptop's address changes.
"""

from __future__ import annotations

import hashlib
import ipaddress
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
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from echo_server.config import Config, ConfigError

LOCAL_DOMAIN = "local"
PRIVATE_NETWORKS = [
    ipaddress.ip_network(n)
    for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8")
]
# Apple rejects server certificates that last longer than 825 days.
SERVER_CERTIFICATE_LIFE = timedelta(days=397)
RENEW_BEFORE = timedelta(days=60)


@dataclass(frozen=True)
class Identity:
    authority_file: Path
    certificate_file: Path
    key_file: Path
    access_key: str
    fingerprint: str  # of the authority


def load_or_create(config: Config) -> Identity:
    state = config.state_dir
    state.mkdir(parents=True, exist_ok=True)
    state.chmod(0o700)
    names = _names(config)

    authority_file, authority_key_file = state / "authority.pem", state / "authority-key.pem"
    # Each certificate is written after its key, so a pair is complete or made again.
    if not authority_file.exists():
        _create_authority(authority_file, authority_key_file)
    authority = x509.load_pem_x509_certificate(authority_file.read_bytes())

    certificate_file, key_file = state / "server.pem", state / "server-key.pem"
    if not _still_good(certificate_file, authority, names):
        _create_server_certificate(
            certificate_file, key_file, authority, authority_key_file, names
        )

    access_file = state / "access-key"
    if not access_file.exists():
        _write_private(access_file, secrets.token_urlsafe(32).encode())
    return Identity(
        authority_file=authority_file,
        certificate_file=certificate_file,
        key_file=key_file,
        access_key=access_file.read_text().strip(),
        fingerprint=authority.fingerprint(hashes.SHA256()).hex(),
    )


def server_host(config: Config) -> str:
    return config.host or _detect_host()


def server_url(config: Config) -> str:
    return f"https://{server_host(config)}:{config.port}"


def setup_url(config: Config) -> str:
    return f"http://{server_host(config)}:{config.setup_port}"


def page_link(config: Config, identity: Identity) -> str:
    """The key is after the #, so browsers never send it or put it in a log."""
    return f"{server_url(config)}/#" + urlencode({"key": identity.access_key})


def app_link(config: Config, identity: Identity) -> str:
    return "echo://pair?" + urlencode(
        {"url": server_url(config), "key": identity.access_key, "ca": identity.fingerprint}
    )


def key_matches(given: str, expected: str) -> bool:
    return secrets.compare_digest(
        hashlib.sha256(given.encode()).digest(), hashlib.sha256(expected.encode()).digest()
    )


def is_address(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def _detect_host() -> str:
    # Avahi makes <hostname>.local work, which survives a change of address.
    if Path("/run/avahi-daemon/pid").exists():
        return f"{socket.gethostname().split('.')[0].lower()}.{LOCAL_DOMAIN}"
    return _local_address()


def _local_address() -> str:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            # Picks the outgoing network interface. A UDP connect sends nothing.
            s.connect(("192.0.2.1", 9))
            return s.getsockname()[0]
        except OSError:
            return "127.0.0.1"


def _names(config: Config) -> list[x509.GeneralName]:
    host = server_host(config)
    if not _is_local(host):
        raise ConfigError(
            f"host must be a private address or end in .{LOCAL_DOMAIN}, not {host!r}"
        )
    hosts = dict.fromkeys([host, "127.0.0.1"])
    return [
        x509.IPAddress(ipaddress.ip_address(h)) if is_address(h) else x509.DNSName(h)
        for h in hosts
    ]


def _is_local(host: str) -> bool:
    if is_address(host):
        return any(ipaddress.ip_address(host) in network for network in PRIVATE_NETWORKS)
    return host.lower().endswith(f".{LOCAL_DOMAIN}")


def _still_good(
    certificate_file: Path, authority: x509.Certificate, names: list[x509.GeneralName]
) -> bool:
    if not certificate_file.exists():
        return False
    certificate = x509.load_pem_x509_certificate(certificate_file.read_bytes())
    try:
        certificate.verify_directly_issued_by(authority)
    except Exception:  # The authority was replaced.
        return False
    covered = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    remaining = certificate.not_valid_after_utc - datetime.now(timezone.utc)
    return remaining > RENEW_BEFORE and set(names) <= set(covered)


def _create_authority(certificate_file: Path, key_file: Path) -> None:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, f"Echo on {socket.gethostname()}"[:64])]
    )
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(_key_usage(key_cert_sign=True, crl_sign=True), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(
            x509.NameConstraints(
                permitted_subtrees=[
                    x509.DNSName(LOCAL_DOMAIN),
                    *(x509.IPAddress(network) for network in PRIVATE_NETWORKS),
                ],
                excluded_subtrees=None,
            ),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )
    _write_private(key_file, _key_bytes(key))
    _write_private(certificate_file, certificate.public_bytes(serialization.Encoding.PEM))


def _create_server_certificate(
    certificate_file: Path,
    key_file: Path,
    authority: x509.Certificate,
    authority_key_file: Path,
    names: list[x509.GeneralName],
) -> None:
    authority_key = serialization.load_pem_private_key(authority_key_file.read_bytes(), None)
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Echo Server")]))
        .issuer_name(authority.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + SERVER_CERTIFICATE_LIFE)
        .add_extension(x509.SubjectAlternativeName(names), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(_key_usage(digital_signature=True), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(authority_key.public_key()),
            critical=False,
        )
        .sign(authority_key, hashes.SHA256())
    )
    # Remove the old certificate first, so that it is never paired with the new key.
    certificate_file.unlink(missing_ok=True)
    _write_private(key_file, _key_bytes(key))
    _write_private(
        certificate_file,
        certificate.public_bytes(serialization.Encoding.PEM)
        + authority.public_bytes(serialization.Encoding.PEM),
    )


def _key_usage(**used: bool) -> x509.KeyUsage:
    every = (
        "digital_signature", "content_commitment", "key_encipherment", "data_encipherment",
        "key_agreement", "key_cert_sign", "crl_sign", "encipher_only", "decipher_only",
    )
    return x509.KeyUsage(**{usage: used.get(usage, False) for usage in every})


def _key_bytes(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


def _write_private(path: Path, data: bytes) -> None:
    temporary = path.with_name(path.name + ".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with open(fd, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temporary, path)
