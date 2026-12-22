"""Transcripts on disk, one folder per recording in recordings/transcripts/.

live.json is written while the recording is still going. final.json is made
afterwards from the whole recording with a more accurate model, and is the one
to use once it exists. Both can be made again from the original audio.

Every time in a transcript is in seconds from the start of the original audio.
"""

from __future__ import annotations

import contextlib
import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from echo_server.library import Library, write_json

SCHEMA_VERSION = 1
LIVE, FINAL = "live", "final"

# Live words arrive without sentences, so these decide where a new segment starts.
_SENTENCE_END = (".", "?", "!")
_PAUSE_SECONDS = 1.5
_LONGEST_SEGMENT_SECONDS = 20


@dataclass(frozen=True)
class Word:
    start: float
    end: float
    text: str  # With the space before it, as the model gives it.
    probability: float


@dataclass(frozen=True)
class Segment:
    words: list[Word]
    # The model's own signs of doubt. None for live segments, which are built from words.
    average_log_probability: float | None = None
    no_speech_probability: float | None = None

    @property
    def start(self) -> float:
        return self.words[0].start

    @property
    def end(self) -> float:
        return self.words[-1].end

    def to_json(self) -> dict:
        return {
            "start": round(self.start, 2),
            "end": round(self.end, 2),
            "text": "".join(w.text for w in self.words).strip(),
            "speaker": None,
            "confidence": round(sum(w.probability for w in self.words) / len(self.words), 3),
            "average_log_probability": self.average_log_probability,
            "no_speech_probability": self.no_speech_probability,
            "words": [
                [round(w.start, 2), round(w.end, 2), w.text, round(w.probability, 3)]
                for w in self.words
            ],
        }


@dataclass
class Transcript:
    recording_id: str
    kind: str
    model: str
    complete: bool = False
    transcribed_until: float = 0.0
    segments: list[dict] = field(default_factory=list)
    # Live words that may still change.
    unsettled: str = ""

    def add_words(self, words: list[Word]) -> None:
        """Add settled live words, continuing the last segment where that makes sense."""
        for word in words:
            last = self.segments[-1] if self.segments else None
            if (
                last is None
                or last["text"].endswith(_SENTENCE_END)
                or word.start - last["end"] > _PAUSE_SECONDS
                or word.end - last["start"] > _LONGEST_SEGMENT_SECONDS
            ):
                self.segments.append(Segment([word]).to_json())
                continue
            joined = [Word(*w) for w in last["words"]] + [word]
            self.segments[-1] = Segment(joined).to_json()

    def last_words(self, count: int) -> list[Word]:
        words: list[Word] = []
        for segment in reversed(self.segments):
            words = [Word(*w) for w in segment["words"]] + words
            if len(words) >= count:
                break
        return words[-count:]

    def recent_text(self, before: float, length: int) -> str:
        """The settled words that end by a time, for use as context."""
        text = ""
        for segment in reversed(self.segments):
            for _, end, word, _ in reversed(segment["words"]):
                if end <= before:
                    text = word + text
                    if len(text) >= length:
                        return text[-length:].strip()
        return text.strip()


def folder(library: Library, recording_id: str) -> Path:
    return library.root / "transcripts" / recording_id


def load(library: Library, recording_id: str, kind: str) -> Transcript | None:
    """Return a saved transcript. An unreadable one counts as missing and is made again."""
    path = folder(library, recording_id) / f"{kind}.json"
    with contextlib.suppress(OSError, ValueError, TypeError, KeyError):
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.pop("schema_version") == SCHEMA_VERSION:
            data.pop("updated_at")
            return Transcript(**data)
    return None


def save(library: Library, transcript: Transcript) -> None:
    target = folder(library, transcript.recording_id)
    target.mkdir(parents=True, exist_ok=True, mode=0o700)
    write_json(target / f"{transcript.kind}.json", {
        "schema_version": SCHEMA_VERSION,
        **vars(transcript),
        "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    })


def best(library: Library, recording_id: str) -> Transcript | None:
    final = load(library, recording_id, FINAL)
    if final and final.complete:
        return final
    # A final transcript in progress covers less than the live one it will replace.
    return load(library, recording_id, LIVE) or final
