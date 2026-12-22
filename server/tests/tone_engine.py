"""A stand-in for speech recognition. Each half second of tone is a word.

The pitch gives the word, so a test can check that every word comes out once,
in order and at the right time, using real audio and no model.
"""

import os

import numpy as np

from echo_server.engine import SAMPLE_RATE, EngineUnavailable
from echo_server.transcripts import Segment, Word

WORD_SECONDS = 0.5
GAP_SECONDS = 0.1  # Silence at the end of each word.
WORDS = [
    "alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel", "india", "juliet",
    "kilo", "lima", "mike",
]


def spoken(count, start=0):
    """The word that belongs in each half second, which does not repeat for a long time."""
    return [WORDS[(i * i + i // len(WORDS)) % len(WORDS)] for i in range(start, start + count)]


def speech(count, rate, start=0):
    """The audio for spoken(count, start), as 16-bit samples."""
    length = int(rate * (WORD_SECONDS - GAP_SECONDS))
    parts = []
    for word in spoken(count, start):
        pitch = 400 + 100 * WORDS.index(word)
        tone = 0.5 * np.sin(2 * np.pi * pitch * np.arange(length) / rate)
        parts += [tone, np.zeros(int(rate * WORD_SECONDS) - length)]
    return (np.concatenate(parts) * 32767).astype("<i2").tobytes()


class ToneEngine:
    def __init__(self, config, model):
        if os.environ.get("TONE_ENGINE_BROKEN"):
            raise EngineUnavailable("Waiting for the GPU.")
        self.model = model
        self.windows = []

    def live(self, audio, context):
        self.windows.append(len(audio) / SAMPLE_RATE)
        return list(self._hear(audio))

    def full(self, audio, context):
        return self._hear(audio)

    def _hear(self, audio):
        step = SAMPLE_RATE // 100
        frames = audio[: len(audio) // step * step].reshape(-1, step)
        loud = np.concatenate([[False], np.abs(frames).max(axis=1) > 0.2, [False]])
        edges = np.flatnonzero(np.diff(loud.astype(int)))
        words = []
        for first, last in edges.reshape(-1, 2):
            tone = audio[first * step : last * step]
            spectrum = np.abs(np.fft.rfft(tone * np.hanning(len(tone)), 16000))
            index = round((np.argmax(spectrum) - 400) / 100)
            if 0 <= index < len(WORDS):
                words.append(Word(first / 100, last / 100, " " + WORDS[index], 0.9))
        for i in range(0, len(words), 10):
            yield Segment(words[i : i + 10], -0.1, 0.0)
