import dataclasses
import hashlib
import uuid
import wave
from datetime import datetime
from unittest import mock

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("av")

from fastapi.testclient import TestClient
from tone_engine import speech, spoken

from echo_server import config, engine, live, transcriber, transcripts
from echo_server.api import create_app
from echo_server.engine import EngineUnavailable
from echo_server.importing import import_recordings
from echo_server.transcriber import Transcriber
from echo_server.transcripts import FINAL, LIVE, Word

RATE = 48000
WORDS_PER_SECOND = 2


@pytest.fixture
def settings():
    return dataclasses.replace(
        config.load().transcription, engine="tone_engine:ToneEngine", gpu_memory_mb={}
    )


@pytest.fixture
def make(library, settings, tmp_path):
    return lambda: Transcriber(library, settings, tmp_path)


class Phone:
    def __init__(self, library):
        self.library = library
        self.chunks = self.samples = 0
        self.id = live.start(
            library, client_id=str(uuid.uuid4()), sample_rate=RATE, channels=1,
            started_at=datetime.now().astimezone(), device="iPhone", workspace="work",
        )

    def speak(self, seconds, silent=False):
        for _ in range(seconds):
            data = speech(WORDS_PER_SECOND, RATE, start=self.chunks * WORDS_PER_SECOND)
            data = bytes(len(data)) if silent else data
            live.add_chunk(
                self.library, self.id, self.chunks, start_sample=self.samples,
                captured_at_ms=self.chunks * 1000, data=data,
                sha256=hashlib.sha256(data).hexdigest(),
            )
            self.chunks += 1
            self.samples += len(data) // 2

    def finish(self):
        return live.finish(self.library, self.id, chunks=self.chunks, samples=self.samples)


def run(transcriber, limit=2000):
    """Work until there is nothing left to do."""
    for _ in range(limit):
        if not transcriber.step():
            return
    raise AssertionError("the transcriber never settled")


def check(library, recording_id, kind, seconds, first=0):
    transcript = transcripts.load(library, recording_id, kind)
    words = [word for segment in transcript.segments for word in segment["words"]]
    expected = spoken((seconds - first) * WORDS_PER_SECOND, start=first * WORDS_PER_SECOND)
    assert [w[2].strip() for w in words] == expected
    for i, (start, end, _, _) in enumerate(words):
        assert start == pytest.approx(first + i * 0.5, abs=0.06)
        assert end == pytest.approx(first + i * 0.5 + 0.4, abs=0.06)
    return transcript


def test_words_appear_while_recording_and_settle(library, make):
    phone, worker = Phone(library), make()
    texts = []
    for _ in range(60):
        phone.speak(1)
        run(worker)
        transcript = transcripts.load(library, phone.id, LIVE)
        settled = " ".join(s["text"] for s in transcript.segments)
        assert " ".join(texts[-1:]) in settled  # What has settled never changes.
        texts.append(settled)
        everything = f"{settled} {transcript.unsettled}".split()
        assert len(everything) >= phone.chunks * WORDS_PER_SECOND - 1
    # The model is never given more than it can take in one pass.
    assert max(worker.engine.windows) <= transcriber.LONGEST_WINDOW + 2

    phone.finish()
    run(worker)
    assert check(library, phone.id, LIVE, 60).complete
    final = check(library, phone.id, FINAL, 60)
    assert final.complete and final.model == "large-v3-turbo"
    assert library.load(phone.id)["processing"]["transcription"]["status"] == "done"
    assert transcripts.best(library, phone.id).kind == FINAL
    assert worker.engine is None  # The GPU is free for other programs.


def test_catches_up_after_a_long_gap_in_the_connection(library, make):
    phone, worker = Phone(library), make()
    phone.speak(150)
    run(worker)
    assert max(worker.engine.windows) <= transcriber.CATCH_UP_WINDOW + 1
    phone.speak(5)
    run(worker)
    phone.finish()
    run(worker)
    check(library, phone.id, LIVE, 155)


def test_restart_carries_on(library, make):
    phone = Phone(library)
    phone.speak(25)
    run(make())
    phone.speak(20)
    worker = make()
    run(worker)
    phone.finish()
    run(worker)
    check(library, phone.id, LIVE, 45)
    check(library, phone.id, FINAL, 45)


def test_last_word_is_kept_when_nothing_follows(library, make):
    phone, worker = Phone(library), make()
    phone.speak(4)
    run(worker)
    phone.finish()
    run(worker)
    check(library, phone.id, LIVE, 4)


def test_pause_settles_the_last_words(library, make, monkeypatch):
    phone, worker = Phone(library), make()
    phone.speak(5)
    run(worker)
    assert transcripts.load(library, phone.id, LIVE).unsettled
    monkeypatch.setattr(transcriber, "IDLE_SECONDS", 0)
    run(worker)
    assert transcripts.load(library, phone.id, LIVE).unsettled == ""
    monkeypatch.undo()
    phone.speak(5)
    phone.finish()
    run(worker)
    check(library, phone.id, LIVE, 10)


def test_long_silence_does_not_stall(library, make):
    phone, worker = Phone(library), make()
    for _ in range(40):
        phone.speak(1, silent=True)
        run(worker)
    phone.speak(10)
    phone.finish()
    run(worker)
    check(library, phone.id, LIVE, 50, first=40)
    check(library, phone.id, FINAL, 50, first=40)


def test_missing_chunk_holds_up_only_what_follows(library, make):
    phone, worker = Phone(library), make()
    phone.speak(6)
    [late] = (library.live / phone.id).glob("00000003-*.pcm")
    data = late.read_bytes()
    late.unlink()
    run(worker)
    assert transcripts.load(library, phone.id, LIVE).transcribed_until <= 3
    late.write_bytes(data)
    run(worker)
    phone.finish()
    run(worker)
    check(library, phone.id, LIVE, 6)


def test_model_failure_does_not_touch_the_recording(library, make, tmp_path, monkeypatch):
    phone, worker = Phone(library), make()
    monkeypatch.setenv("TONE_ENGINE_BROKEN", "1")
    phone.speak(5)
    assert not worker.step()
    assert "Waiting for the GPU" in (tmp_path / "transcription-status.json").read_text()
    phone.finish()
    assert not worker.step()

    monkeypatch.delenv("TONE_ENGINE_BROKEN")
    worker.unavailable_until.clear()
    run(worker)
    check(library, phone.id, FINAL, 5)


def test_final_blocks_join_without_a_seam(library, make, monkeypatch, recorder):
    monkeypatch.setattr(transcriber, "FINAL_BLOCK_SECONDS", 40)
    with wave.open(str(recorder / "meeting.wav"), "wb") as f:
        f.setparams((1, 2, RATE, 0, "NONE", None))
        f.writeframes(speech(150 * WORDS_PER_SECOND, RATE))
    with library.import_lock():
        [result] = import_recordings(
            library, recorder, extensions={"wav"}, device="recorder", workspace="work"
        )
    run(make())
    check(library, result.manifest["recording_id"], FINAL, 150)


def test_new_recording_interrupts_a_final_transcript(library, make, monkeypatch):
    first = Phone(library)
    first.speak(30)
    first.finish()
    second = Phone(library)
    second.speak(3)
    worker = make()
    run(worker)
    assert transcripts.load(library, first.id, FINAL) is None
    assert transcripts.load(library, second.id, LIVE).unsettled
    # A phone that went away does not block it for ever.
    monkeypatch.setattr(transcriber, "INACTIVE_SECONDS", 0)
    run(worker)
    check(library, first.id, FINAL, 30)


def test_unreadable_recording_does_not_block_others(library, make, recorder):
    (recorder / "bad.wav").write_bytes(b"not audio" * 1000)
    with library.import_lock():
        [bad] = import_recordings(
            library, recorder, extensions={"wav"}, device="recorder", workspace="work"
        )
    phone = Phone(library)
    phone.speak(5)
    phone.finish()
    run(make())
    stage = library.load(bad.manifest["recording_id"])["processing"]["transcription"]
    assert stage["status"] == "failed" and stage["error"]
    check(library, phone.id, FINAL, 5)


def test_api(library, make, tmp_path):
    phone, worker = Phone(library), make()
    for _ in range(12):
        phone.speak(1)
        run(worker)
    http = TestClient(
        create_app(library, "secret", tmp_path), headers={"Authorization": "Bearer secret"}
    )
    path = f"/v1/recordings/{phone.id}/transcript"
    answer = http.get(path).json()
    assert (answer["recording"], answer["kind"], answer["complete"]) == ("receiving", LIVE, False)
    assert answer["transcription"]["state"] == "ready"
    rest = http.get(path, params={"after": answer["count"] - 1}).json()
    assert rest["segments"] == answer["segments"][-1:]

    phone.finish()
    run(worker)
    answer = http.get(path).json()
    assert (answer["recording"], answer["stage"], answer["kind"]) == ("saved", "done", FINAL)
    [listed] = http.get("/v1/recordings").json()["recordings"]
    assert (listed["recording_id"], listed["transcription"]) == (phone.id, "done")
    assert http.get("/v1/recordings/2020-01-01-001/transcript").status_code == 404
    http.headers.clear()
    assert http.get(path).status_code == 401


def test_unseen_words_after_the_model_changes_its_timing():
    def words(text, start):
        return [Word(start + i, start + i + 0.8, f" {w}", 0.9) for i, w in enumerate(text.split())]

    settled = words("we should call the", 10)
    # The same words again, a second later than before, and then a new one.
    again = words("should call The, supplier", 12)
    assert [w.text for w in transcriber.unseen(settled, again)] == [" supplier"]
    # Nothing matches, so the times decide.
    assert [w.text for w in transcriber.unseen(settled, words("a b c d e", 11))] == [" d", " e"]


# --- faster-whisper, with its model replaced, because the models are not in the repository


@pytest.fixture
def whisper(settings, monkeypatch):
    faster_whisper = pytest.importorskip("faster_whisper")
    model = mock.create_autospec(faster_whisper.WhisperModel)
    monkeypatch.setattr(faster_whisper, "WhisperModel", model)
    return model, settings


def whisper_segment(text, compression=1.0):
    from faster_whisper.transcribe import Segment as WhisperSegment
    from faster_whisper.transcribe import Word as WhisperWord

    return WhisperSegment(
        id=0, seek=0, start=0.0, end=1.0, text=text, tokens=[], avg_logprob=-0.2,
        compression_ratio=compression, no_speech_prob=0.1, temperature=0.0,
        words=[WhisperWord(start=0.0, end=1.0, word=text, probability=0.8)],
    )


def test_faster_whisper_is_called_as_measured(whisper):
    model, settings = whisper
    loaded = engine.FasterWhisper(
        dataclasses.replace(settings, model_folders={"small.en": "/models/small"}), "small.en"
    )
    assert model.call_args.args == ("/models/small",)
    assert model.call_args.kwargs["compute_type"] == "int8"
    assert model.call_args.kwargs["local_files_only"]

    looping = [whisper_segment(" hello"), whisper_segment(" the name of the", compression=3.0)]
    model.return_value.transcribe.return_value = (looping, None)
    [segment] = loaded.live(np.zeros(16000, np.float32), "before")
    assert segment.to_json()["text"] == "hello"
    options = model.return_value.transcribe.call_args.kwargs
    assert (options["beam_size"], options["temperature"], options["vad_filter"]) == (1, 0.0, True)
    assert options["initial_prompt"] == "before" and not options["condition_on_previous_text"]

    assert len(list(loaded.full(np.zeros(16000, np.float32), ""))) == 2
    options = model.return_value.transcribe.call_args.kwargs
    assert (options["beam_size"], options["vad_filter"]) == (5, False)


def test_gpu_problems_are_explained(whisper, monkeypatch):
    model, settings = whisper
    model.side_effect = RuntimeError("CUDA failed with error out of memory")
    with pytest.raises(EngineUnavailable, match="out of memory"):
        engine.FasterWhisper(settings, "small.en")
    model.side_effect = RuntimeError("Library libcublas.so.12 is not found or cannot be loaded")
    with pytest.raises(EngineUnavailable, match="libcublas"):
        engine.FasterWhisper(settings, "small.en")

    # It does not even try when another program has the memory.
    model.reset_mock()
    monkeypatch.setattr(engine, "free_gpu_memory_mb", lambda: 500)
    needy = dataclasses.replace(settings, gpu_memory_mb={"small.en": 900})
    with pytest.raises(EngineUnavailable, match="needs 900 MB and 500 MB is free"):
        engine.FasterWhisper(needy, "small.en")
    model.assert_not_called()


def test_missing_model_says_what_to_run(settings, monkeypatch, tmp_path):
    pytest.importorskip("faster_whisper")
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    with pytest.raises(EngineUnavailable, match="get-models"):
        engine.FasterWhisper(dataclasses.replace(settings, device="cpu"), "small.en")


def test_gpu_libraries_are_found(settings, tmp_path, monkeypatch):
    for name in ("cublas", "cudnn"):
        (tmp_path / name / "lib").mkdir(parents=True)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/existing")
    chosen = dataclasses.replace(settings, gpu_libraries=str(tmp_path))
    path = engine.process_environment(chosen)["LD_LIBRARY_PATH"]
    assert path == f"{tmp_path}/cublas/lib:{tmp_path}/cudnn/lib:/existing"
