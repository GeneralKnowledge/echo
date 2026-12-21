# Echo for iPhone

Records conversations and keeps them on the phone. Made with [ixOS](https://github.com/GeneralKnowledge/ixOS): SwiftUI for the screens and the microphone, Rust for everything that decides what is saved.

## Run it

On a Linux machine set up for ixOS, from this folder:

```bash
forge doctor     # is the toolchain ready?
forge run ios    # build, sign and install on the connected iPhone
```

Tests, with no phone or iOS SDK:

```bash
cargo test --manifest-path rust/Cargo.toml   # Echo Core
forge check swift                            # the recorder against the real core, needs Swift 6.2
```

After changing what Rust exports, run `forge bindings generate` and commit `Generated/`.

## How recording works

1. `Microphone` delivers 48 kHz mono 16-bit samples, about ten times a second.
2. `CaptureSink` writes them to a chunk file on its own queue. Chunks are 2 seconds long.
3. Echo Core takes in each closed chunk: syncs it to storage, hashes it, numbers it and records it in SQLite.

An hour takes about 346 MB. Chunk files never change after they are closed. They match what Echo Server's upload interface expects, so sending them needs no conversion.

| What happens | What Echo does |
|---|---|
| The screen locks, or another app opens | Keeps recording, with the `audio` background mode |
| A call or another app takes the microphone | Closes the chunk, sends a notification, and tries to start again when iOS says the call is over or Echo is opened |
| The microphone changes or goes quiet for 5 seconds | Restarts it |
| Echo is closed or crashes while recording | Finishes the recording at the next launch, including the chunk being written |
| The phone loses power | As above, but the last 2 seconds or so can be lost |
| Storage fills up | Stops and says so. Everything before that is kept |

Recordings are left out of iCloud and computer backups, so deleting Echo deletes them.

## The locked-phone test

Not run yet. It decides whether the rest of Echo can rely on background recording, so nothing should claim it passed until this has been done on a real iPhone:

1. Tap **Record** and allow the microphone and notifications.
2. Lock the phone. Leave it for 30 minutes with someone talking or a radio on nearby.
3. Unlock it, open Echo and tap **Stop**.
4. Open the recording under **Recordings** and look at **Check**.

It passes if **Recorded** is within a second of **Start to end**, **Recorded while locked** is close to 30 minutes, and playback sounds right at the start, middle and end. The phone needs a passcode, because iOS reports locking only when there is one, about ten seconds late.

Then repeat with a phone call answered part way through. The check should show one break the length of the call.

## Where things are

| Path | What |
|---|---|
| `rust/src/lib.rs` | Echo Core's API, and the rules for any audio source |
| `rust/src/library.rs` | Files, SQLite and recovery |
| `rust/src/report.rs` | Finds and explains gaps |
| `Sources/AppHost/Microphone.swift` | The audio session and engine |
| `Sources/AppHost/RecorderModel.swift` | Start, pause, stop, interruptions |
| `Sources/AppHost/*View.swift` | Screens |
| `Tests/AppHostTests/` | The recorder with a pretend microphone and the real core |
| `forge.toml` | Name, permissions, background mode. `Info.plist` and `xtool.yml` are made from it |
| `Generated/` | Swift bindings. Don't edit |
