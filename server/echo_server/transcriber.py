"""Turns recordings into transcripts, in a process of its own.

It reads what live.py and the importer have stored and writes transcripts, so a
crash, a missing model or a busy GPU cannot affect recording. After a restart it
carries on from the transcripts on disk.

It does one thing at a time. A recording in progress always comes first, and the
two models are never loaded together.
"""

from __future__ import annotations

import gc
import os
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from echo_server import live, transcripts
from echo_server.config import TranscriptionConfig
from echo_server.engine import SAMPLE_RATE, Engine, EngineUnavailable, factory
from echo_server.library import Library, LibraryError, write_json
from echo_server.transcripts import FINAL, LIVE, Segment, Transcript, Word
from echo_server.worker import STATUS_FILE

# The rules for live words, and these numbers, were tuned on meeting recordings
# on the laptop that Echo runs on. Change them only with a measurement.
SHORTEST_WINDOW = 0.5
SHORTEST_WORD = 0.01
HALF_SPOKEN = 0.25  # A word this close to the end of the audio may not be finished,
LONG_WORD = 1.5  # unless it is already this long.
TRIM_AFTER = 9.0
LONGEST_WINDOW = 15.0
STALLED_AFTER = 12.0
CONTEXT_CHARACTERS = 200

# When there is too much audio to go over twice, it is taken in pieces this long.
CATCH_UP_WINDOW = 28.0
CATCH_UP_EDGE = 2.0

# With no new audio for this long, settle the words that are still waiting.
IDLE_SECONDS = 3
# Live transcription stops if a finished recording has more than this left. The
# final transcript covers it.
LARGEST_REMAINDER = 60
# A recording with nothing new for this long does not hold up final transcripts.
INACTIVE_SECONDS = 30

FINAL_BLOCK_SECONDS = 300
# Digital silence, on which Whisper invents words. Far quieter than a quiet room.
SILENCE_LEVEL = 0.0005
RETRY_SECONDS = 15


class AudioError(Exception):
    """The audio cannot be read, so trying again will not help."""


# --- Live words


@dataclass
class LiveSession:
    """Transcribes a sliding window. A word is settled once two passes agree on it."""

    transcript: Transcript
    reader: live.Reader
    resample: Callable[[bytes], np.ndarray]
    window_start: float
    window: np.ndarray = field(default_factory=lambda: np.zeros(0, np.float32))
    waiting: list[np.ndarray] = field(default_factory=list)
    provisional: list[Word] = field(default_factory=list)
    fresh: float = 0.0  # Seconds in the window that no pass has covered.
    held_back: bool = False  # The last pass left out words at the very end.
    last_audio: float = field(default_factory=time.monotonic)

    @property
    def window_end(self) -> float:
        return self.window_start + len(self.window) / SAMPLE_RATE

    @property
    def behind(self) -> bool:
        return bool(self.waiting) or self.reader.more

    @property
    def ending(self) -> bool:
        """No more audio is coming, at least for now."""
        idle = time.monotonic() - self.last_audio > IDLE_SECONDS
        return not self.behind and (self.reader.finished or idle)

    def read(self) -> None:
        if not self.waiting:
            for data in self.reader.new_audio():
                self.waiting.append(self.resample(data))
                self.last_audio = time.monotonic()
        limit = CATCH_UP_WINDOW if self.behind else LONGEST_WINDOW + CATCH_UP_EDGE
        room = int(limit * SAMPLE_RATE) - len(self.window)
        parts = [self.window]
        while self.waiting and room > 0:
            part = self.waiting.pop(0)
            if len(part) > room:
                self.waiting.insert(0, part[room:])
                part = part[:room]
            parts.append(part)
            room -= len(part)
            self.fresh += len(part) / SAMPLE_RATE
        self.window = np.concatenate(parts)

    def due(self, update_seconds: float) -> bool:
        if self.ending:
            return bool(self.fresh or self.provisional or self.held_back)
        # Converting the audio holds back a few milliseconds, so a chunk of one second
        # comes out slightly shorter. Do not wait for the next one because of that.
        return self.fresh >= 0.9 * update_seconds and len(self.window) >= SHORTEST_WINDOW * SAMPLE_RATE

    def update(self, engine: Engine) -> None:
        ending, behind = self.ending, self.behind
        context = self.transcript.recent_text(self.window_start + 0.1, CONTEXT_CHARACTERS)
        words = [
            Word(w.start + self.window_start, w.end + self.window_start, w.text, w.probability)
            for segment in engine.live(self.window, context)
            for w in segment.words
            if w.end - w.start > SHORTEST_WORD
        ]
        self.fresh = 0.0
        self.held_back = False
        if not ending:
            edge = self.window_end - (CATCH_UP_EDGE if behind else HALF_SPOKEN)
            whole = [w for w in words if w.end < edge or w.end - w.start > LONG_WORD]
            self.held_back = len(whole) < len(words)
            words = whole
        words = unseen(self.transcript.last_words(30), words)
        settled = len(words) if ending or behind else agreement(self.provisional, words)
        self._settle(words[:settled])
        self._set_provisional(words[settled:])
        self._trim(behind)

    def _settle(self, words: list[Word]) -> None:
        if words:
            self.transcript.add_words(words)
            self.transcript.transcribed_until = words[-1].end

    def _set_provisional(self, words: list[Word]) -> None:
        self.provisional = words
        self.transcript.unsettled = "".join(w.text for w in words).strip()

    def _trim(self, behind: bool) -> None:
        now, settled = self.window_end, self.transcript.transcribed_until
        if behind or now - self.window_start > LONGEST_WINDOW:
            if self.provisional and now - max(settled, self.window_start) > STALLED_AFTER:
                self._settle(self.provisional)
                self._set_provisional([])
                settled = self.transcript.transcribed_until
            if settled > self.window_start:
                start = max(self.window_start + 1, self._cut(settled))
            else:
                start = now - 1  # Nothing was said.
        elif settled - self.window_start > TRIM_AFTER:
            start = self._cut(settled)
        else:
            return
        drop = max(0, min(len(self.window), int((start - self.window_start) * SAMPLE_RATE)))
        self.window = self.window[drop:]
        self.window_start += drop / SAMPLE_RATE

    def _cut(self, settled: float) -> float:
        """Just before a settled word a few seconds back, after the widest pause there."""
        words = self.transcript.last_words(30)
        starts = [
            (after.start - before.end, after.start)
            for before, after in zip(words, words[1:])
            if settled - 5 < after.start < settled - 1.5
        ]
        start = max(starts)[1] - 0.1 if starts else settled - 2
        return max(self.window_start, start)


def unseen(settled: list[Word], words: list[Word]) -> list[Word]:
    """Leave out the words that are already settled, which the window still holds.

    Matches the last settled words by their text, because times move a little
    between passes, and falls back to the times.
    """
    if not settled:
        return words
    end = settled[-1].end
    texts = [_plain(w.text) for w in words]
    for count in (4, 3, 2, 1):
        tail = [_plain(w.text) for w in settled[-count:]]
        allowed = 1.5 if count > 1 else 0.5
        distances = [
            (abs(words[i + count - 1].end - end), i + count)
            for i in range(len(words) - count + 1)
            if texts[i : i + count] == tail
        ]
        if len(tail) == count and distances and min(distances)[0] < allowed:
            return words[min(distances)[1] :]
    return [w for w in words if (w.start + w.end) / 2 > end]


def agreement(before: list[Word], now: list[Word]) -> int:
    """How many words from the first one on are the same in both passes."""
    count = 0
    for a, b in zip(before, now):
        if _plain(a.text) != _plain(b.text):
            break
        count += 1
    return count


def _plain(text: str) -> str:
    return "".join(c for c in text.lower() if c.isalnum())


def resampler(rate: int, channels: int) -> Callable[[bytes], np.ndarray]:
    """Converts consecutive pieces of audio without a seam between them."""
    import av

    convert = av.AudioResampler(format="flt", layout="mono", rate=SAMPLE_RATE)

    def resample(data: bytes) -> np.ndarray:
        samples = np.frombuffer(data, dtype="<i2").reshape(1, -1)
        frame = av.AudioFrame.from_ndarray(
            samples, format="s16", layout="mono" if channels == 1 else "stereo"
        )
        frame.sample_rate = rate
        parts = [f.to_ndarray().reshape(-1) for f in convert.resample(frame)]
        return np.concatenate(parts) if parts else np.zeros(0, np.float32)

    return resample


# --- The process


class Transcriber:
    def __init__(self, library: Library, config: TranscriptionConfig, state_dir: Path):
        self.library = library
        self.config = config
        self.status_path = state_dir / STATUS_FILE
        self.status: dict | None = None
        self.engine: Engine | None = None
        self.model = ""  # The one loaded, or last tried.
        self.sessions: dict[str, LiveSession] = {}
        self.unavailable_until: dict[str, float] = {}

    def run(self) -> None:
        parent = os.getppid()
        while os.getppid() == parent:  # Do not outlive the server.
            if not self.step():
                time.sleep(0.1 if self.sessions else 0.5)

    def step(self) -> bool:
        """Do one piece of work. False if there was nothing to do."""
        try:
            return self._live_step() or self._final_step()
        except EngineUnavailable as e:
            self.unavailable_until[self.model] = time.monotonic() + RETRY_SECONDS
            self._release()
            self._report("unavailable", str(e))
            return False

    # Live

    def _live_step(self) -> bool:
        worked = False
        for recording_id in self.library.live_ids():
            if recording_id not in self.sessions:
                session = self._open_session(recording_id)
                if session:
                    self.sessions[recording_id] = session
        for recording_id, session in list(self.sessions.items()):
            if not self._ready(self.config.live_model):
                if session.reader.saved:
                    del self.sessions[recording_id]  # The final transcript covers it.
                continue
            session.read()
            if session.due(self.config.live_update_seconds):
                session.update(self._load(self.config.live_model))
                transcripts.save(self.library, session.transcript)
                worked = True
            elif session.reader.finished and not session.behind:
                session.transcript.complete = session.reader.left_out is None
                session.transcript.unsettled = ""
                transcripts.save(self.library, session.transcript)
                del self.sessions[recording_id]
                worked = True
        return worked

    def _open_session(self, recording_id: str) -> LiveSession | None:
        transcript = transcripts.load(self.library, recording_id, LIVE)
        if transcript is None:
            transcript = Transcript(recording_id, LIVE, self.config.live_model)
        try:
            reader = live.Reader(
                self.library, recording_id, transcript.transcribed_until, LARGEST_REMAINDER
            )
        except (live.LiveError, LibraryError, OSError):
            return None  # It was saved in the meantime.
        transcript.unsettled = ""
        return LiveSession(
            transcript=transcript,
            reader=reader,
            resample=resampler(reader.sample_rate, reader.channels),
            window_start=transcript.transcribed_until,
        )

    def _recording_now(self) -> bool:
        """Whether audio is arriving. A phone that went away does not count."""
        now = time.time()
        for recording_id in self.library.live_ids():
            try:
                changed = (self.library.live / recording_id).stat().st_mtime
            except OSError:
                continue
            if now - changed < INACTIVE_SECONDS:
                return True
        return False

    # Final

    def _final_step(self) -> bool:
        if self._recording_now() or not self._ready(self.config.final_model):
            return False
        manifest = self._next_unfinished()
        if manifest is None:
            self._release()  # Leave the GPU to other programs.
            self._report("ready", "")
            return False
        recording_id = manifest["recording_id"]
        engine = self._load(self.config.final_model)
        if manifest["processing"]["transcription"]["status"] != "running":
            self.library.set_stage(recording_id, "transcription", "running")
        try:
            if self._final_block(engine, manifest):
                self.library.set_stage(recording_id, "transcription", "done")
        except EngineUnavailable:
            raise
        except Exception as e:
            # Record it and move on, or one bad recording would block the rest.
            self.library.set_stage(recording_id, "transcription", "failed", str(e))
        return True

    def _next_unfinished(self) -> dict | None:
        for recording_id in reversed(self.library.ids()):
            try:
                manifest = self.library.load(recording_id)
            except LibraryError:
                continue
            if manifest["processing"]["transcription"]["status"] in ("pending", "running"):
                return manifest
        return None

    def _final_block(self, engine: Engine, manifest: dict) -> bool:
        """Transcribe the next few minutes. True once the recording is complete."""
        recording_id = manifest["recording_id"]
        transcript = transcripts.load(self.library, recording_id, FINAL)
        if transcript is None or transcript.model != self.config.final_model:
            transcript = Transcript(recording_id, FINAL, self.config.final_model)
        if transcript.complete:
            return True

        offset = transcript.transcribed_until
        audio = decode(self.library.audio_path(manifest), offset, FINAL_BLOCK_SECONDS)
        length = len(audio) / SAMPLE_RATE
        last = length < FINAL_BLOCK_SECONDS - 0.5
        segments = []
        if len(audio) and np.abs(audio).max() >= SILENCE_LEVEL:
            context = transcript.recent_text(offset, CONTEXT_CHARACTERS)
            for segment in engine.full(audio, context):
                segments.append(segment)
                if self._recording_now():
                    return False  # Someone started recording. Do this block again later.

        until = length
        if not last and len(segments) > 1 and segments[-1].end > length - 30:
            # The end of the block may cut a sentence, so the next block repeats it.
            until = segments.pop().start
        transcript.segments += [_shifted(s, offset).to_json() for s in segments]
        transcript.transcribed_until = offset + until
        transcript.complete = last
        transcripts.save(self.library, transcript)
        return last

    # Models

    def _ready(self, model: str) -> bool:
        return time.monotonic() >= self.unavailable_until.get(model, 0)

    def _load(self, model: str) -> Engine:
        if self.engine is None or self.model != model:
            self._release()
            self._report("loading", f"Loading {model}")
            self.model = model
            self.engine = factory(self.config.engine)(self.config, model)
        self._report("ready", "")
        return self.engine

    def _release(self) -> None:
        if self.engine is not None:
            self.engine = None
            gc.collect()

    def _report(self, state: str, message: str) -> None:
        status = {"state": state, "message": message}
        if status != self.status:
            write_json(self.status_path, status)
            self.status = status


def _shifted(segment: Segment, by: float) -> Segment:
    return Segment(
        [Word(w.start + by, w.end + by, w.text, w.probability) for w in segment.words],
        segment.average_log_probability,
        segment.no_speech_probability,
    )


def decode(path: Path, start: float, seconds: float) -> np.ndarray:
    result = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{start:.3f}", "-t", str(seconds),
         "-i", f"file:{path}", "-map", "0:a:0", "-ac", "1", "-ar", str(SAMPLE_RATE),
         "-f", "f32le", "-"],
        capture_output=True,
    )
    if result.returncode != 0 and not result.stdout:
        lines = result.stderr.decode(errors="replace").strip().splitlines()
        raise AudioError(lines[-1] if lines else "FFmpeg could not read the audio")
    return np.frombuffer(result.stdout, dtype="<f4")
