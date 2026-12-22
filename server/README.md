# Echo Server

Echo Server runs on the laptop. It serves the page that records on the phone, receives those recordings, imports them from files, and keeps every original unchanged.

## Setup

Echo Server needs Linux, Python 3.10 or later, and FFmpeg.

```
sudo apt install ffmpeg
cd server
python3 -m venv .venv
.venv/bin/pip install -e .
```

Run the commands below from this folder, as `.venv/bin/python -m echo_server <command>`.

| Command | What it does |
|---|---|
| `serve` | Run Echo, so that the phone can record and send audio. |
| `pair` | Show the QR codes that connect a phone. |
| `get-models` | Download the transcription models. |
| `transcribe-again <id>` | Make a new transcript, for example with a better model. |
| `finish <id>` | Save an unfinished recording when the phone cannot send the rest. |
| `import <folder or file>` | Import new recordings from a recorder or a folder. |
| `list` | List recordings and their processing status. |
| `verify` | Re-read every original and check that it is unchanged. |

## Recording on the phone

1. Run `serve` and leave it running. If the laptop has a firewall, allow ports 8440 and 8441.
2. In another terminal, run `pair`. It shows two QR codes.
3. The first time only, scan the first code and follow the steps. They install a certificate, because Safari allows the microphone only on a page that the phone trusts.
4. Scan the second code to open Echo, and bookmark it. Use it in Safari itself: the microphone has been reported to fail in pages added to the Home Screen.

**Keep Echo open and the phone unlocked while you record.** An iPhone stops a page's microphone when it locks, when you switch apps, or during a call. Echo shows when that happens and starts again when it can. The break is noted in the recording's manifest.

Echo stores audio on the phone first, then sends it to the laptop every second. If the laptop is out of reach, recording carries on and the rest is sent when both are connected and Echo is open. The page also opens without the laptop, once it has been opened with it.

The phone keeps its copy until you remove it, or until it is full. Then Echo removes the oldest copies that the laptop has confirmed. An hour is about 346 MB at the 48 kHz that most iPhones use. Safari may delete a site's data after 7 days of use without visiting that site, so do not leave unsent audio on the phone for long.

### A steady address

Install `avahi-daemon` before you pair, so that the phone uses `<hostname>.local`. Without it, the phone uses the laptop's current address. If that changes, you have to pair again, and unsent audio stays with the page at the old address. You can also set `host` in `echo.toml`.

### How a recording is stored

Each chunk is on the laptop's disk before the phone is told that it arrived, so stopping either side does not lose it. While a recording is arriving, it is in `recordings/live/<ID>/`. When it is complete, it becomes a WAV file among the originals. The details are in [the upload interface](../docs/upload-interface.md).

## Transcription

Echo makes two transcripts of each recording, both on the laptop:

- **Live words** appear on the phone while you record. Grey words may still change. Another device that is connected to Echo shows them too.
- **The final transcript** replaces them after recording. It is made from the original audio with a larger, more accurate model. Imported files get one too.

Transcription runs in its own process beside `serve`, so if it fails, recording carries on. It does one thing at a time: a new recording interrupts a final transcript, which is picked up again later.

### Setting it up

```
.venv/bin/pip install -e '.[transcription]'
.venv/bin/python -m echo_server get-models
```

This needs an NVIDIA GPU, and about 4 GB of disk space: 1.6 GB for NVIDIA's libraries, 2.1 GB for the models, and some for the rest. If another project on the laptop already has cuBLAS 12 and cuDNN 9.10, leave those out and set `gpu_libraries` in `echo.toml` to that copy:

```
.venv/bin/pip install -e . faster-whisper==1.2.1 ctranslate2==4.9.4
```

Echo only reads that copy, but stops transcribing if the other project removes or upgrades it. Models that are already on the laptop can be named under `model_folders` in the same way.

`get-models` is the only command that downloads anything.

### Changing the models

Set `live_model` and `final_model` in `echo.toml`, run `get-models`, and restart `serve`. Recordings that already have a transcript keep it. Use `transcribe-again` to replace one.

The defaults, and the rules for when a live word counts as settled, come from a benchmark on the laptop. Neither transcript uses noise reduction, which made errors worse. The final one does not use speech detection either, because that lost people who were far from the microphone.

### When another program uses the GPU

Echo waits until enough GPU memory is free (`gpu_memory_mb` in `echo.toml`), and the page says that it is waiting. Final transcripts are made once there is room. Echo gives the memory back when it has nothing to do.

## Importing files

```
.venv/bin/python -m echo_server import /media/recorder --device my-recorder --workspace personal
```

Echo looks through every subfolder and imports only the audio that it does not already have. It never changes or deletes anything on the recorder. `--dry-run` shows what is new.

Two files are the same recording when their contents match, whatever they are called. A damaged file is still imported, with a warning, so that it can be repaired later.

Import straight from the recorder when you can. If you copy the files somewhere first, use `cp -p`, because a plain `cp` replaces the file's date.

## What is stored

Every recording, from the phone or a file, gets an ID such as `2027-01-04-001` and a folder at `recordings/originals/<ID>/`:

- `original.<ext>` is the audio. It is checked after it is written and then made read-only.
- `manifest.json` holds the date, duration, source, workspace, SHA-256 checksum, audio format, warnings, and the status of each later stage.

`recorded_at_source` in the manifest says where the start time came from: `phone`, `metadata`, `filename`, `filename_date` (the time of day is unknown), `file_modified` (the file's date minus its duration), `import_time` (no usable date was found) or `user`.

For a phone recording, `source.gaps` lists the pauses and interruptions, and `source.lost` lists audio that never arrived. Lost audio is replaced with silence, so times in the recording stay right.

Transcripts are in `recordings/transcripts/<ID>/`, as `live.json` and `final.json`. Every segment has its times in the original audio, and every word has its own. They can be made again from the originals.

## Privacy

Git ignores the recordings, keys, audio files and databases. The recordings are not encrypted on disk yet, so keep them on an encrypted disk.

The certificate that you install on the phone is limited to `.local` names and private addresses. Its key is in `state/`, which must stay private.

To disconnect every phone, delete `state/access-key`, restart `serve`, and pair again. To also replace the certificate, delete all of `state/`, and remove the old certificate from the phone.

## Tests

```
.venv/bin/pip install -e '.[dev]'
.venv/bin/python -m pytest
```

The transcription tests use a stand-in for the speech model, and are skipped unless `faster-whisper` is installed.

The tests of the recording page need a browser, and are skipped without one:

```
.venv/bin/pip install -e '.[dev,browser-tests]'
.venv/bin/playwright install chromium
```
