"""The page that installs Echo's certificate on a phone.

It is plain HTTP, because the phone does not trust the laptop's HTTPS yet. It
serves only instructions and the public certificate, never a key or a recording.
"""

from __future__ import annotations

import html
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import serialization

_TEMPLATE = Path(__file__).parent / "setup.html"


def start(port: int, authority_file: Path, server_url: str) -> ThreadingHTTPServer:
    authority = x509.load_pem_x509_certificate(authority_file.read_bytes())
    name = authority.subject.rfc4514_string().removeprefix("CN=")
    page = (
        _TEMPLATE.read_text(encoding="utf-8")
        .replace("{{name}}", html.escape(name))
        .replace("{{url}}", html.escape(server_url))
        .encode()
    )
    responses = {
        "/": ("text/html; charset=utf-8", page),
        "/echo.cer": (
            "application/x-x509-ca-cert",
            authority.public_bytes(serialization.Encoding.DER),
        ),
    }

    class Handler(BaseHTTPRequestHandler):
        timeout = 10

        def do_GET(self) -> None:
            found = responses.get(self.path)
            if not found:
                self.send_error(404)
                return
            content_type, body = found
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args) -> None:
            pass

    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
