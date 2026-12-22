# Upload interface, version 1

How the recording page, or a native app, sends audio to Echo Server. Both are called the app here. The app records to its own storage first and uploads from there, so recording never waits for the network.

## Pairing

The recording page is served by Echo Server itself, and gets its key from the link in the second code that `python -m echo_server pair` shows. A native app uses the code from `pair --app`, which holds this link:

```
echo://pair?url=https%3A%2F%2F192.168.1.20%3A8440&key=<access key>&ca=<fingerprint>
```

- `url` is the server's address.
- `key` is sent with every request as `Authorization: Bearer <key>`. Keep it in the Keychain.
- `ca` is the SHA-256 of Echo's certificate authority in DER form, as lowercase hex.

The server sends its own certificate followed by the authority's. A native app must find the authority with the fingerprint `ca`, and then check the server's certificate and address in the normal way with that as the only trusted authority. The server's certificate is replaced from time to time, and the authority stays the same.

## Audio format

Chunks are raw signed 16-bit little-endian samples (`pcm_s16le`), with no header. Stereo samples are interleaved. The sample rate and the number of channels stay the same for the whole recording.

A chunk can be any length up to 4 MiB. 1 second suits live transcription, because words cannot appear before their chunk arrives. At 48 kHz mono, an hour is about 346 MB. At 16 kHz it is about 115 MB.

A "sample" below means one sample for every channel, so a stereo sample is 4 bytes.

## Sending a recording

### 1. Start

```
POST /v1/recordings
{
  "client_id": "6f1f7a52-0c1c-4a53-9a55-2f4f6f0f1c11",
  "started_at": "2027-01-04T08:30:00+00:00",
  "sample_rate": 48000,
  "channels": 1,
  "encoding": "pcm_s16le",
  "device": "iPhone",
  "workspace": "unclassified"
}

{"recording_id": "2027-01-04-001"}
```

`client_id` is a UUID that the app makes when recording begins. Sending the same one again returns the same `recording_id`. This request can wait until there is a connection.

`started_at` needs a UTC offset. `sample_rate` is 8000 to 96000. `channels` is 1 or 2, and 1 if left out. `workspace` is `work`, `personal` or `unclassified`, and `unclassified` if left out.

### 2. Send chunks

```
PUT /v1/recordings/2027-01-04-001/chunks/0
Echo-Start-Sample: 0
Echo-Captured-At: 1799051400000
Echo-SHA256: <SHA-256 of the body, in hex>

<raw samples>

{"stored": 0}
```

- Chunks are numbered from 0 with no gaps in the numbering.
- `Echo-Start-Sample` is the number of samples recorded before this chunk. Time spent paused does not count, so each chunk starts exactly where the one before it ended.
- `Echo-Captured-At` is the phone's clock at the chunk's first sample, in milliseconds since 1970. The server uses it to find pauses. End the current chunk when recording pauses or is interrupted, and start a new one when it resumes.

A `200` means that the chunk is on the laptop's disk. Chunks can be sent in any order and sent again safely. Sending them in order makes live transcription possible.

### 3. Finish

```
POST /v1/recordings/2027-01-04-001/finish
{"chunks": 900, "samples": 86400000}
```

If chunks are missing, the reply gives their numbers as inclusive ranges. Send them, then finish again:

```
{"state": "receiving", "recording_id": "2027-01-04-001", "missing": [[12, 14], [20, 20]]}
```

Otherwise the recording is saved:

```
{"state": "saved", "recording_id": "2027-01-04-001", "samples": 86400000, "duration_seconds": 1800.0}
```

Joining a long recording takes time, so allow at least 2 minutes before giving up. Finishing again is safe.

**Keep the phone's copy until `state` is `saved` and `samples` equals the number that the app recorded.** `samples` is lower if someone saved an incomplete recording on the laptop with the `finish` command.

## Picking up again

After a restart, the app can ask what has arrived:

```
GET /v1/recordings/2027-01-04-001

{"state": "receiving", "recording_id": "2027-01-04-001", "chunks": 40, "missing": [[12, 14]]}
```

`missing` covers only the numbers below the highest chunk received. Once the recording is saved, the reply is the same as for finish.

`GET /v1/status` returns `{"server": "echo", "interface": 1}`. Use it to test the connection and the key.

## Errors

Errors have the form `{"error": "<code>", "message": "<explanation>"}`. Retry when there is no reply, and on `507` or any other `5xx`, waiting longer each time. The `4xx` errors need the action below.

| Status | Code | What to do |
|---|---|---|
| 401 | `unauthorized` | Ask the person to pair again. |
| 404 | `not_found` | Send the start request again with the same `client_id`, and use the ID it returns. |
| 409 | `already_saved` | Stop sending chunks. Finish again and compare `samples`. |
| 409 | `chunk_conflict` | A chunk with this number has other contents. Keep the phone's copy and report it. |
| 413 | `chunk_too_large` | Send smaller chunks. |
| 422 | `checksum_mismatch` | Send the chunk again. |
| 422 | `invalid_request`, `invalid_chunk`, `chunk_misplaced`, `too_many_chunks`, `sample_count_mismatch` | The app has a bug. Keep the phone's copy and report it. |
| 507 | `disk_full` | Tell the person, and retry later. |

## Recordings and transcripts

```
GET /v1/recordings?limit=20
```

This returns the newest recordings first, including any that are still arriving. For each one it gives `recording_id`, `state` (`receiving` or `saved`), `recorded_at`, `duration_seconds`, `workspace`, and `transcription` (`pending`, `running`, `done` or `failed`).

```
GET /v1/recordings/2027-01-04-001/transcript?after=0

{
  "recording_id": "2027-01-04-001",
  "recording": "receiving",
  "stage": "running",
  "kind": "live",
  "model": "small.en",
  "complete": false,
  "count": 1,
  "segments": [{"start": 0.4, "end": 3.1, "text": "Can you call the supplier?", "speaker": null, "confidence": 0.91, ...}],
  "unsettled": "I think they",
  "transcription": {"state": "ready", "message": ""}
}
```

- Times are in seconds from the start of the original audio.
- `kind` is `live` while recording and `final` once the more accurate transcript is complete. It is `null` before there is any text. When `kind` or `model` changes, discard what you have and fetch from 0.
- `unsettled` holds the newest words, which may still change.
- `after` leaves out the segments before that number, and `count` is how many there are in total. The last segment can still grow, so ask for `count - 1` to follow along.
- `transcription.state` is `ready`, `loading`, `unavailable` or `off`, and `message` explains it in words for the person. Recording is not affected.
