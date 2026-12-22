import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from echo_server import config
from echo_server.library import Library


@pytest.fixture
def library(tmp_path):
    library = Library(tmp_path / "recordings")
    library.create()
    return library


@pytest.fixture
def recorder(tmp_path):
    folder = tmp_path / "recorder"
    folder.mkdir()
    return folder


@pytest.fixture
def tone():
    """Create a real audio file. A different pitch gives different contents."""

    def make(path, seconds=2, pitch=440, metadata=()):
        path.parent.mkdir(parents=True, exist_ok=True)
        options = [part for item in metadata for part in ("-metadata", item)]
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-f", "lavfi",
             "-i", f"sine=frequency={pitch}:duration={seconds}", *options, str(path)],
            check=True,
        )
        return path

    return make


@pytest.fixture
def server(tmp_path):
    """The real server, which a test can start, kill and start again."""
    with socket.socket() as one, socket.socket() as two:
        one.bind(("127.0.0.1", 0))
        two.bind(("127.0.0.1", 0))
        port, setup_port = one.getsockname()[1], two.getsockname()[1]
    settings = tmp_path / "echo.toml"
    settings.write_text(f"""
[library]
recordings_dir = "{tmp_path}/recordings"
[server]
port = {port}
setup_port = {setup_port}
host = "127.0.0.1"
state_dir = "{tmp_path}/state"
[import]
default_device = "unknown"
default_workspace = "unclassified"
audio_extensions = ["wav"]
[transcription]
enabled = true
engine = "tone_engine:ToneEngine"
live_model = "small.en"
final_model = "large-v3-turbo"
language = "en"
device = "cpu"
compute_type = "int8"
live_update_seconds = 1
gpu_libraries = ""
model_folders = {{}}
gpu_memory_mb = {{}}
""")
    command = [sys.executable, "-m", "echo_server", "--config", str(settings)]
    running = []
    # So that the transcription process finds tone_engine.
    environment = {**os.environ, "PYTHONPATH": str(Path(__file__).parent)}

    def start():
        process = subprocess.Popen([*command, "serve"], env=environment)
        running.append(process)
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                return process
            except OSError:
                time.sleep(0.1)
        raise AssertionError("the server did not start")

    yield SimpleNamespace(
        start=start,
        command=command,
        config=config.load(settings),
        setup_url=f"http://127.0.0.1:{setup_port}",
    )
    for process in running:
        process.kill()
        process.wait()
