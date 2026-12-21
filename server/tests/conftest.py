import subprocess

import pytest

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
