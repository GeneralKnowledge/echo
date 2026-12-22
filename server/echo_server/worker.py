"""Keeps the transcription process running beside the server."""

from __future__ import annotations

import subprocess
import sys
import threading
from pathlib import Path

from echo_server.config import Config
from echo_server.engine import process_environment
from echo_server.library import write_json

STATUS_FILE = "transcription-status.json"
RESTART_SECONDS = 10


class Worker:
    def __init__(self, config: Config, config_path: Path):
        self.config = config
        self.command = [
            sys.executable, "-m", "echo_server", "--config", str(config_path), "transcriber",
        ]
        self.stopping = threading.Event()
        self.process: subprocess.Popen | None = None
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.stopping.set()
        if self.process:
            self.process.terminate()
        self.thread.join(timeout=10)

    def _run(self) -> None:
        environment = process_environment(self.config.transcription)
        while not self.stopping.is_set():
            self.process = subprocess.Popen(self.command, env=environment)
            self.process.wait()
            if self.stopping.is_set():
                return
            write_json(self.config.state_dir / STATUS_FILE, {
                "state": "unavailable",
                "message": "Transcription stopped unexpectedly and is starting again. "
                "The laptop's terminal shows why.",
            })
            self.stopping.wait(RESTART_SECONDS)
