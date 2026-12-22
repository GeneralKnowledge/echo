"""Records in a real browser with a test tone in place of the microphone.

Needs Playwright for Python. Set ECHO_CHROMIUM to use a browser that is already
installed. Chromium is not Safari, so this does not replace trying a phone.
"""

import os
import subprocess
import time
import wave

import pytest

from echo_server import security, transcripts
from echo_server.library import Library

np = pytest.importorskip("numpy")
playwright = pytest.importorskip("playwright.sync_api")

from tone_engine import speech, spoken  # noqa: E402  It needs numpy.

TONE = 440


@pytest.fixture
def microphone(tmp_path):
    """The sound that the browser's microphone hears, over and over."""
    path = tmp_path / "microphone.wav"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"sine=frequency={TONE}:duration=60",
         "-ar", "48000", str(path)],
        check=True,
    )
    return path


@pytest.fixture
def browser(tmp_path, microphone):
    with playwright.sync_playwright() as p:
        # A folder on disk, so that storage survives closing the page.
        context = p.chromium.launch_persistent_context(
            tmp_path / "profile",
            executable_path=os.environ.get("ECHO_CHROMIUM"),
            args=[
                "--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream",
                f"--use-file-for-fake-audio-capture={microphone}", "--ignore-certificate-errors",
            ],
        )
        context.set_default_timeout(20_000)
        yield context
        context.close()


@pytest.fixture
def library(tmp_path):
    return Library(tmp_path / "recordings")


def open_page(browser, server):
    page = browser.new_page()
    page.errors = []
    page.on("pageerror", lambda e: page.errors.append(str(e)))
    page.goto(security.page_link(server.config, security.load_or_create(server.config)))
    return page


def expect_text(page, selector, text):
    playwright.expect(page.locator(selector)).to_contain_text(text, timeout=40_000)


def state(page):
    return page.evaluate("document.body.dataset.state")


def use_steady_tone(browser):
    """Replace the sound, but not the microphone, with one that has no breaks.

    Chromium's simulated microphone skips now and then, which would hide or
    imitate a fault in Echo.
    """
    browser.add_init_script(f"""
        AudioContext.prototype.createMediaStreamSource = function () {{
            const tone = new OscillatorNode(this, {{ frequency: {TONE} }});
            tone.start();
            return tone;
        }};
    """)


def saved_audio(library, recording_id):
    manifest = library.load(recording_id)
    with wave.open(str(library.audio_path(manifest))) as f:
        samples = np.frombuffer(f.readframes(f.getnframes()), dtype="<i2").astype(float)
        return manifest, samples, f.getframerate()


def assert_clean_tone(samples, rate):
    """A dropped or repeated stretch breaks the phase of a steady tone."""
    seconds = np.arange(len(samples)) / rate
    mixed = samples * np.exp(-2j * np.pi * TONE * seconds)
    step = rate // 20
    blocks = mixed[: len(mixed) // step * step].reshape(-1, step).mean(axis=1)[1:-1]
    assert np.abs(blocks).min() > 0.9 * np.abs(blocks).max()
    assert np.abs(np.diff(np.unwrap(np.angle(blocks)))).max() < 0.05


def test_record_and_save(browser, server, library):
    use_steady_tone(browser)
    server.start()
    page = open_page(browser, server)
    assert "key" not in page.url
    expect_text(page, "#connection", "Connected")
    page.check("[value=personal]", force=True)
    page.click("#start")
    expect_text(page, "#state", "Recording")
    page.wait_for_timeout(7000)
    assert page.evaluate("level.style.transform") not in ("", "scaleX(0)")
    page.click("#stop")
    expect_text(page, "#recordings .detail", "Saved on the laptop")

    [recording_id] = library.ids()
    manifest, samples, rate = saved_audio(library, recording_id)
    assert manifest["workspace"] == "personal"
    assert manifest["duration_seconds"] == pytest.approx(7, abs=1)
    assert manifest["source"]["gaps"] == []
    assert_clean_tone(samples, rate)

    page.click(".remove")
    page.click(".remove")
    playwright.expect(page.locator("#empty")).to_be_visible()
    assert page.errors == []


def test_laptop_goes_away_while_recording(browser, server, library):
    use_steady_tone(browser)
    process = server.start()
    page = open_page(browser, server)
    page.click("#start")
    expect_text(page, "#state", "Recording")
    page.wait_for_timeout(5000)
    process.kill()
    process.wait()
    page.wait_for_timeout(6000)
    expect_text(page, "#connection", "Can’t reach the laptop")
    assert state(page) == "recording"
    server.start()
    page.wait_for_timeout(3000)
    page.click("#stop")
    expect_text(page, "#recordings .detail", "Saved on the laptop")

    manifest, samples, rate = saved_audio(library, library.ids()[0])
    assert manifest["duration_seconds"] > 13
    assert manifest["source"]["gaps"] == manifest["source"]["lost"] == []
    assert_clean_tone(samples, rate)


def test_page_closed_while_offline(browser, server, library):
    process = server.start()
    page = open_page(browser, server)
    page.click("#start")
    expect_text(page, "#state", "Recording")
    process.kill()
    process.wait()
    page.wait_for_timeout(7000)
    page.close()

    # The page opens, and can record, while the laptop is still away.
    page = open_page(browser, server)
    expect_text(page, "#connection", "Can’t reach the laptop")
    page.click("#start")
    expect_text(page, "#state", "Recording")
    page.wait_for_timeout(3000)
    page.click("#stop")
    playwright.expect(page.locator("#recordings li")).to_have_count(2)

    server.start()
    expect_text(page, "#recordings li:nth-child(1) .detail", "Saved on the laptop")
    expect_text(page, "#recordings li:nth-child(2) .detail", "Saved on the laptop")
    lengths = [library.load(i)["duration_seconds"] for i in library.ids()]
    assert lengths[0] >= 6 and lengths[1] == pytest.approx(3, abs=1)


def test_pause_turns_the_microphone_off(browser, server, library):
    server.start()
    browser.add_init_script("""
        const open = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
        window.tracks = [];
        navigator.mediaDevices.getUserMedia = async (options) => {
            if (window.taken) throw new DOMException("In use", "NotReadableError");
            const stream = await open(options);
            tracks.push(...stream.getTracks());
            return stream;
        };
    """)
    page = open_page(browser, server)
    page.click("#start")
    expect_text(page, "#state", "Recording")
    page.wait_for_timeout(3000)
    page.click("#pause")
    expect_text(page, "#state", "Paused")
    page.wait_for_timeout(5000)
    assert page.evaluate("tracks.every((t) => t.readyState === 'ended')")
    assert state(page) == "paused"
    page.click("#resume")
    expect_text(page, "#state", "Recording")
    page.wait_for_timeout(3000)

    # The phone takes the microphone away, as it does for a call.
    page.evaluate("window.taken = true; tracks.at(-1).stop()")
    expect_text(page, "#state", "Interrupted")
    page.wait_for_timeout(3000)
    assert state(page) == "interrupted"
    page.evaluate("window.taken = false")
    expect_text(page, "#state", "Recording")
    page.wait_for_timeout(2500)
    page.click("#stop")
    expect_text(page, "#recordings .detail", "Saved on the laptop")
    assert page.evaluate("tracks.every((t) => t.readyState === 'ended')")

    manifest = library.load(library.ids()[0])
    pause, call = manifest["source"]["gaps"]
    assert pause["length_seconds"] == pytest.approx(5, abs=1.5)
    assert call["length_seconds"] == pytest.approx(4, abs=2)
    assert manifest["duration_seconds"] == pytest.approx(8.5, abs=2)


def test_second_tab_does_not_record(browser, server):
    server.start()
    open_page(browser, server)
    second = open_page(browser, server)
    expect_text(second, "#alert", "already open in another tab")
    playwright.expect(second.locator("#start")).to_be_disabled()


def test_wrong_key_keeps_audio_on_the_phone(browser, server, library):
    server.start()
    page = open_page(browser, server)
    page.evaluate("localStorage.setItem('key', 'wrong')")
    page.reload()
    expect_text(page, "#connection", "Not connected")
    page.click("#start")
    expect_text(page, "#state", "Recording")
    page.wait_for_timeout(2500)
    page.click("#stop")
    expect_text(page, "#recordings .detail", "0% on the laptop")
    with page.expect_download() as download:
        page.click(".export")
    with wave.open(str(download.value.path())) as f:
        assert f.getnframes() / f.getframerate() == pytest.approx(2.5, abs=1)
    page.close()
    page = open_page(browser, server)
    expect_text(page, "#recordings .detail", "Saved on the laptop")


def test_long_recording_catches_up(browser, server, library):
    """An hour recorded away from home, sent when the laptop is back."""
    server.start()
    page = open_page(browser, server)
    expect_text(page, "#connection", "Connected")
    page.evaluate("""async () => {
        const store = await import('./store.js');
        const clientId = crypto.randomUUID();
        await store.create({
            clientId, startedAt: '2027-01-04T08:30:00Z', sampleRate: 48000,
            workspace: 'work', device: 'iPhone',
        });
        const data = new Int16Array(96000).buffer;
        for (let i = 0; i < 1800; i++) await store.addChunk(clientId, data, 1799051400000 + i * 2000);
        await store.update(clientId, { stopped: true });
    }""")
    began = time.monotonic()
    page.reload()
    playwright.expect(page.locator("#recordings .detail")).to_contain_text("Saved", timeout=180_000)
    print(f"sent an hour in {time.monotonic() - began:.0f} s")
    assert library.load("2027-01-04-001")["duration_seconds"] == 3600


def test_words_appear_while_recording(browser, server, library, microphone):
    with wave.open(str(microphone), "wb") as f:
        f.setparams((1, 2, 48000, 0, "NONE", None))
        f.writeframes(speech(120, 48000))
    server.start()
    page = open_page(browser, server)
    expect_text(page, "#transcript", "Words will appear here")
    page.click("#start")
    expect_text(page, "#transcript .words", " ".join(spoken(3)))
    assert state(page) == "recording"
    page.wait_for_timeout(14_000)
    page.screenshot(path=os.environ.get("ECHO_SCREENSHOT", str(microphone.with_suffix(".png"))))
    page.click("#stop")

    expect_text(page, "#saved .detail", "Transcript ready")
    playwright.expect(page.locator("#transcript .quiet")).to_be_hidden(timeout=15_000)
    page.click("#saved .open")
    expect_text(page, "#saved .words", " ".join(spoken(3)))
    [recording_id] = library.ids()
    final = transcripts.load(library, recording_id, transcripts.FINAL)
    assert len(final.segments[0]["words"]) == 10
    shown = page.locator("#saved .words p:not(.unsettled) span").all_text_contents()
    assert shown == [s["text"] for s in final.segments]
    assert page.errors == []
