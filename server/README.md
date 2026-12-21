# Echo Server

Echo Server runs on the laptop. It receives recordings from the phone, imports them from files, and keeps every original unchanged.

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
| `serve` | Receive recordings from the phone. |
| `pair` | Show the QR code that connects the phone. |
| `finish <id>` | Save an unfinished recording when the phone cannot send the rest. |
| `import <folder or file>` | Import new recordings from a recorder or a folder. |
| `list` | List recordings and their processing status. |
| `verify` | Re-read every original and check that it is unchanged. |

## Receiving from the phone

`serve` listens on port 8440, which the laptop's firewall must allow. The connection is encrypted, and the phone needs the key in the pairing code.

The pairing code contains the laptop's address. Install `avahi-daemon` to use `<hostname>.local`, which keeps working when the address changes. Otherwise, give the laptop a fixed address in your router, or set `host` in `echo.toml`.

Each chunk of audio is on the laptop's disk before the phone is told that it arrived, so stopping either side does not lose it. While a recording is arriving, it is in `recordings/live/<ID>/`. When it is complete, it becomes a WAV file among the originals.

The app is described in [the upload interface](../docs/upload-interface.md).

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

## Privacy

Git ignores the recordings, keys, audio files and databases. The recordings are not encrypted on disk yet, so keep them on an encrypted disk. To disconnect every phone, delete `state/access-key`, restart `serve`, and pair again.

## Tests

```
.venv/bin/pip install -e '.[dev]'
.venv/bin/python -m pytest
```
