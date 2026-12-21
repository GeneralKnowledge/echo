//! The recordings on disk, and the SQLite records that describe them.
//!
//! ```text
//! echo.db                      recordings, chunks, events
//! recordings/<id>/
//!   recording.json             enough to rebuild the record without echo.db
//!   00000000-1799051400000.pcm a closed chunk: <sequence>-<captured at>
//!   00000001-1799051402000.part the chunk being written
//! ```
//!
//! The files come first: a chunk is synced to storage before its record is
//! saved, and a file with no record is taken in, never thrown away.

use std::fs::{self, File, OpenOptions};
use std::path::{Path, PathBuf};
use std::sync::Arc;

use forge_app::Published;
use forge_runtime::logging::{info, warn};
use forge_storage::{write_atomic, Database, Opened, Reader, StorageError};
use rusqlite::{params, Connection, OptionalExtension, Row};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

use crate::{
    CaptureEvent, CaptureTarget, Chunk, EchoError, NewRecording, Recording, RecordingState,
};

/// Short enough for live transcription, and the most a power cut can cost.
const CHUNK_SECONDS: u32 = 2;
const MANIFEST: &str = "recording.json";
/// A folder with this prefix is being deleted.
const DELETED: &str = ".deleted-";

const MIGRATIONS: &[&str] = &["
CREATE TABLE recordings (
    id TEXT PRIMARY KEY,
    started_at_ms INTEGER NOT NULL,
    utc_offset_minutes INTEGER NOT NULL,
    device TEXT NOT NULL,
    sample_rate INTEGER NOT NULL,
    channels INTEGER NOT NULL,
    state TEXT NOT NULL,
    chunks INTEGER NOT NULL DEFAULT 0,
    samples INTEGER NOT NULL DEFAULT 0
) STRICT;
CREATE TABLE chunks (
    recording_id TEXT NOT NULL REFERENCES recordings(id) ON DELETE CASCADE,
    idx INTEGER NOT NULL,
    file TEXT NOT NULL,
    start_sample INTEGER NOT NULL,
    samples INTEGER NOT NULL,
    captured_at_ms INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    PRIMARY KEY (recording_id, idx)
) STRICT;
CREATE TABLE events (
    id INTEGER PRIMARY KEY,
    recording_id TEXT NOT NULL REFERENCES recordings(id) ON DELETE CASCADE,
    at_ms INTEGER NOT NULL,
    kind TEXT NOT NULL
) STRICT;
CREATE INDEX events_by_recording ON events(recording_id, at_ms);
"];

/// The two names a chunk's file has.
#[derive(uniffi::Record, Clone, Debug, PartialEq, Eq)]
pub struct ChunkFile {
    /// While it is being written.
    pub part: String,
    /// Once it is complete.
    pub closed: String,
}

/// The names for a recording's chunk number `sequence` (from 0, counting up
/// for as long as the recording lasts), whose first sample was captured at
/// `captured_at_ms`.
#[uniffi::export]
pub fn chunk_file(sequence: u32, captured_at_ms: i64) -> ChunkFile {
    let stem = format!("{sequence:08}-{captured_at_ms}");
    ChunkFile {
        part: format!("{stem}.part"),
        closed: format!("{stem}.pcm"),
    }
}

/// `(sequence, captured_at_ms)` from a closed chunk's name.
fn parse_closed(name: &str) -> Option<(u32, i64)> {
    let (sequence, captured) = name.strip_suffix(".pcm")?.split_once('-')?;
    Some((sequence.parse().ok()?, captured.parse().ok()?))
}

/// The limits Echo Server sets.
pub fn validate(new: &NewRecording) -> Result<(), EchoError> {
    if !(8_000..=96_000).contains(&new.sample_rate) {
        return Err(EchoError::InvalidInput {
            reason: format!("sample rate {}", new.sample_rate),
        });
    }
    if !(1..=2).contains(&new.channels) {
        return Err(EchoError::InvalidInput {
            reason: format!("{} channels", new.channels),
        });
    }
    Ok(())
}

#[derive(Serialize, Deserialize)]
struct Manifest {
    id: String,
    started_at_ms: i64,
    utc_offset_minutes: i32,
    device: String,
    sample_rate: u32,
    channels: u32,
}

pub fn recordings_folder(data: &Path) -> PathBuf {
    data.join("recordings")
}

pub struct Library {
    db: Database,
    root: PathBuf,
    active: Option<String>,
    published: Arc<Published<Vec<Recording>>>,
}

impl Library {
    pub fn open(data: &Path) -> Result<Self, EchoError> {
        let root = recordings_folder(data);
        fs::create_dir_all(&root).map_err(write_error("create the recordings folder"))?;
        let (db, opened) = Database::open(data.join("echo.db"), MIGRATIONS)?;
        if let Opened::Recovered { reason, .. } = opened {
            warn!("echo.db was damaged and set aside, rebuilding it from the recordings: {reason}");
        }
        let mut library = Self {
            db,
            root,
            active: None,
            published: Arc::new(Published::new(Vec::new())),
        };
        library.recover()?;
        library.publish()?;
        info!("opened with {} recordings", library.published.get().len());
        Ok(library)
    }

    pub fn published(&self) -> Arc<Published<Vec<Recording>>> {
        Arc::clone(&self.published)
    }

    pub fn reader(&self) -> Result<Reader, EchoError> {
        Ok(self.db.reader()?)
    }

    pub fn begin(&mut self, new: NewRecording) -> Result<CaptureTarget, EchoError> {
        if self.active.is_some() {
            return Err(EchoError::AlreadyRecording);
        }
        let manifest = Manifest {
            id: uuid::Uuid::new_v4().to_string(),
            started_at_ms: new.started_at_ms,
            utc_offset_minutes: new.utc_offset_minutes,
            device: new.device,
            sample_rate: new.sample_rate,
            channels: new.channels,
        };
        let folder = self.root.join(&manifest.id);
        fs::create_dir(&folder).map_err(write_error("create a recording's folder"))?;
        let json = serde_json::to_vec_pretty(&manifest).map_err(write_error("write a manifest"))?;
        let saved = write_atomic(&folder.join(MANIFEST), &json)
            .map_err(EchoError::from)
            .and_then(|()| sync_folder(&self.root))
            .and_then(|()| self.insert(&manifest));
        if let Err(error) = saved {
            let _ = fs::remove_dir_all(&folder);
            return Err(error);
        }
        self.active = Some(manifest.id.clone());
        self.publish()?;
        Ok(CaptureTarget {
            directory: folder.to_string_lossy().into_owned(),
            chunk_samples: manifest.sample_rate * CHUNK_SECONDS,
            recording_id: manifest.id,
        })
    }

    pub fn ingest(&mut self, id: &str) -> Result<Recording, EchoError> {
        let taken = self.take_in(id);
        self.publish()?;
        taken?;
        self.get(id)
    }

    pub fn finish(
        &mut self,
        id: &str,
        state: RecordingState,
    ) -> Result<Option<Recording>, EchoError> {
        if self.get(id)?.state != RecordingState::Recording {
            return Ok(Some(self.get(id)?));
        }
        // The source has stopped, so a chunk still named `.part` is one it
        // could not close.
        self.close_parts(id)?;
        self.take_in(id)?;
        if self.active.as_deref() == Some(id) {
            self.active = None;
        }
        let recording = if self.get(id)?.samples == 0 {
            self.remove(id)?;
            None
        } else {
            self.db
                .connection()
                .execute(
                    "UPDATE recordings SET state = ?2 WHERE id = ?1",
                    params![id, state_name(state)],
                )
                .map_err(write_error("finish a recording"))?;
            Some(self.get(id)?)
        };
        self.publish()?;
        Ok(recording)
    }

    pub fn note(&mut self, id: &str, event: CaptureEvent, at_ms: i64) -> Result<(), EchoError> {
        self.get(id)?;
        self.db
            .connection()
            .execute(
                "INSERT INTO events (recording_id, at_ms, kind) VALUES (?1, ?2, ?3)",
                params![id, at_ms, event_name(event)],
            )
            .map_err(write_error("save an event"))?;
        Ok(())
    }

    pub fn delete(&mut self, id: &str) -> Result<(), EchoError> {
        if self.active.as_deref() == Some(id) {
            return Err(EchoError::AlreadyRecording);
        }
        self.get(id)?;
        self.remove(id)?;
        self.publish()
    }

    /// Renames the folder first. If the app ends part way, the next launch
    /// sees the name and finishes the job.
    fn remove(&mut self, id: &str) -> Result<(), EchoError> {
        let doomed = self.root.join(format!("{DELETED}{id}"));
        match fs::rename(self.root.join(id), &doomed) {
            Ok(()) => {}
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
            Err(error) => return Err(write_error("delete a recording")(error)),
        }
        self.finish_removing(id)
    }

    fn finish_removing(&mut self, id: &str) -> Result<(), EchoError> {
        self.db
            .transaction(|tx| {
                for sql in [
                    "DELETE FROM chunks WHERE recording_id = ?1",
                    "DELETE FROM events WHERE recording_id = ?1",
                    "DELETE FROM recordings WHERE id = ?1",
                ] {
                    tx.execute(sql, [id])
                        .map_err(|e| StorageError::write("delete a recording", e))?;
                }
                Ok::<_, StorageError>(())
            })
            .map_err(EchoError::from)?;
        // What can't be removed now is tried again at the next launch.
        if let Err(error) = fs::remove_dir_all(self.root.join(format!("{DELETED}{id}"))) {
            if error.kind() != std::io::ErrorKind::NotFound {
                warn!("a deleted recording's files are still there: {error}");
            }
        }
        Ok(())
    }

    /// Finishes what the last run left: half-done deletions, recordings that
    /// were running, and recordings with no record because echo.db was lost.
    fn recover(&mut self) -> Result<(), EchoError> {
        let entries = fs::read_dir(&self.root).map_err(read_error("list the recordings"))?;
        for entry in entries {
            let entry = entry.map_err(read_error("list the recordings"))?;
            let name = entry.file_name().to_string_lossy().into_owned();
            if let Some(id) = name.strip_prefix(DELETED) {
                self.finish_removing(id)?;
            } else if entry.path().is_dir() && self.find(&name)?.is_none() {
                match read_manifest(&entry.path()) {
                    Ok(manifest) if manifest.id == name => self.insert(&manifest)?,
                    _ => warn!("a recording folder has no usable manifest; left as it is"),
                }
            }
        }
        let running: Vec<String> = list(self.db.connection())?
            .into_iter()
            .filter(|r| r.state == RecordingState::Recording)
            .map(|r| r.id)
            .collect();
        for id in running {
            // One recording that can't be finished must not lock the person
            // out of the others. It is tried again at the next launch.
            match self.finish(&id, RecordingState::Recovered) {
                Ok(Some(r)) => info!("recovered a recording of {} ms", r.duration_ms),
                Ok(None) => info!("removed a recording that never got any audio"),
                Err(error) => warn!("could not recover a recording: {error}"),
            }
        }
        Ok(())
    }

    fn insert(&mut self, m: &Manifest) -> Result<(), EchoError> {
        self.db
            .connection()
            .execute(
                "INSERT INTO recordings
                 (id, started_at_ms, utc_offset_minutes, device, sample_rate, channels, state)
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6, 'recording')",
                params![
                    m.id,
                    m.started_at_ms,
                    m.utc_offset_minutes,
                    m.device,
                    m.sample_rate,
                    m.channels
                ],
            )
            .map_err(write_error("save a recording"))?;
        Ok(())
    }

    /// Renames every `.part` to its closed name, dropping a sample that was
    /// only half written.
    fn close_parts(&self, id: &str) -> Result<(), EchoError> {
        let frame = 2 * u64::from(self.get(id)?.channels);
        let folder = self.root.join(id);
        for name in file_names(&folder)? {
            let Some(stem) = name.strip_suffix(".part") else {
                continue;
            };
            let part = folder.join(&name);
            let closing = || -> std::io::Result<()> {
                let file = OpenOptions::new().write(true).open(&part)?;
                let length = file.metadata()?.len();
                if !length.is_multiple_of(frame) {
                    file.set_len(length - length % frame)?;
                }
                fs::rename(&part, folder.join(format!("{stem}.pcm")))
            };
            closing().map_err(write_error("close a chunk"))?;
        }
        Ok(())
    }

    /// Records every closed chunk that has no record yet, in order.
    fn take_in(&mut self, id: &str) -> Result<(), EchoError> {
        let recording = self.get(id)?;
        let frame = 2 * u64::from(recording.channels);
        let last: Option<String> = self
            .db
            .connection()
            .query_row(
                "SELECT file FROM chunks WHERE recording_id = ?1 ORDER BY idx DESC LIMIT 1",
                [id],
                |row| row.get(0),
            )
            .optional()
            .map_err(read_error("read the last chunk"))?;
        let last = last.as_deref().and_then(parse_closed).map(|(n, _)| n);
        let folder = self.root.join(id);
        let mut new: Vec<(u32, i64, String)> = file_names(&folder)?
            .into_iter()
            .filter_map(|name| parse_closed(&name).map(|(n, at)| (n, at, name)))
            .filter(|(n, _, _)| last.is_none_or(|last| *n > last))
            .collect();
        if new.is_empty() {
            return Ok(());
        }
        new.sort();

        let mut index = recording.chunks;
        let mut start = recording.samples;
        let mut rows = Vec::with_capacity(new.len());
        for (_, captured_at_ms, name) in new {
            let path = folder.join(&name);
            let bytes = fs::read(&path).map_err(read_error("read a chunk"))?;
            let samples = bytes.len() as u64 / frame;
            if samples == 0 {
                fs::remove_file(&path).map_err(write_error("remove an empty chunk"))?;
                continue;
            }
            if !(bytes.len() as u64).is_multiple_of(frame) {
                return Err(EchoError::Corrupt {
                    reason: "a closed chunk ends in the middle of a sample".into(),
                });
            }
            File::open(&path)
                .and_then(|file| file.sync_all())
                .map_err(write_error("sync a chunk"))?;
            rows.push((index, name, start, samples, captured_at_ms, hex(&bytes)));
            index += 1;
            start += samples;
        }
        sync_folder(&folder)?;
        self.db
            .transaction(|tx| {
                for (index, name, start, samples, captured_at_ms, sha256) in &rows {
                    tx.execute(
                        "INSERT INTO chunks
                         (recording_id, idx, file, start_sample, samples, captured_at_ms, sha256)
                         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7)",
                        params![
                            id,
                            *index as i64,
                            name,
                            *start as i64,
                            *samples as i64,
                            captured_at_ms,
                            sha256
                        ],
                    )
                    .map_err(|e| StorageError::write("save a chunk", e))?;
                }
                tx.execute(
                    "UPDATE recordings SET chunks = ?2, samples = ?3 WHERE id = ?1",
                    params![id, index as i64, start as i64],
                )
                .map_err(|e| StorageError::write("save chunks", e))
            })
            .map_err(EchoError::from)?;
        Ok(())
    }

    fn find(&self, id: &str) -> Result<Option<Recording>, EchoError> {
        self.db
            .connection()
            .query_row(&format!("{SELECT} WHERE id = ?1"), [id], recording)
            .optional()
            .map_err(read_error("read a recording"))
    }

    fn get(&self, id: &str) -> Result<Recording, EchoError> {
        self.find(id)?.ok_or(EchoError::NotFound)
    }

    fn publish(&self) -> Result<(), EchoError> {
        self.published.set(list(self.db.connection())?);
        Ok(())
    }
}

const SELECT: &str = "SELECT id, started_at_ms, utc_offset_minutes, device, sample_rate,
    channels, state, chunks, samples FROM recordings";

fn list(connection: &Connection) -> Result<Vec<Recording>, EchoError> {
    let read = || -> rusqlite::Result<Vec<Recording>> {
        connection
            .prepare(&format!("{SELECT} ORDER BY started_at_ms DESC, id"))?
            .query_map([], recording)?
            .collect()
    };
    read().map_err(read_error("list the recordings"))
}

fn recording(row: &Row<'_>) -> rusqlite::Result<Recording> {
    let sample_rate: u32 = row.get(4)?;
    let samples = row.get::<_, i64>(8)?;
    let state: String = row.get(6)?;
    Ok(Recording {
        id: row.get(0)?,
        started_at_ms: row.get(1)?,
        utc_offset_minutes: row.get(2)?,
        device: row.get(3)?,
        sample_rate,
        channels: row.get(5)?,
        state: match state.as_str() {
            "finished" => RecordingState::Finished,
            "recovered" => RecordingState::Recovered,
            _ => RecordingState::Recording,
        },
        chunks: row.get::<_, i64>(7)? as u64,
        samples: samples as u64,
        duration_ms: samples * 1000 / i64::from(sample_rate),
    })
}

pub fn chunks(
    reader: &Reader,
    root: &Path,
    id: &str,
    from_index: u64,
) -> Result<Vec<Chunk>, EchoError> {
    let folder = root.join(id);
    let read = |connection: &Connection| -> rusqlite::Result<Vec<Chunk>> {
        connection
            .prepare(
                "SELECT idx, file, start_sample, samples, captured_at_ms, sha256
                 FROM chunks WHERE recording_id = ?1 AND idx >= ?2 ORDER BY idx",
            )?
            .query_map(params![id, from_index as i64], |row| {
                Ok(Chunk {
                    index: row.get::<_, i64>(0)? as u64,
                    path: folder
                        .join(row.get::<_, String>(1)?)
                        .to_string_lossy()
                        .into_owned(),
                    start_sample: row.get::<_, i64>(2)? as u64,
                    samples: row.get::<_, i64>(3)? as u64,
                    captured_at_ms: row.get(4)?,
                    sha256: row.get(5)?,
                })
            })?
            .collect()
    };
    reader.read(read).map_err(read_error("read the chunks"))
}

pub fn events(reader: &Reader, id: &str) -> Result<Vec<(i64, CaptureEvent)>, EchoError> {
    let read = |connection: &Connection| -> rusqlite::Result<Vec<(i64, String)>> {
        connection
            .prepare("SELECT at_ms, kind FROM events WHERE recording_id = ?1 ORDER BY at_ms, id")?
            .query_map([id], |row| Ok((row.get(0)?, row.get(1)?)))?
            .collect()
    };
    let rows = reader.read(read).map_err(read_error("read the events"))?;
    Ok(rows
        .into_iter()
        .filter_map(|(at, kind)| Some((at, event_named(&kind)?)))
        .collect())
}

fn state_name(state: RecordingState) -> &'static str {
    match state {
        RecordingState::Recording => "recording",
        RecordingState::Finished => "finished",
        RecordingState::Recovered => "recovered",
    }
}

const EVENTS: [(CaptureEvent, &str); 7] = [
    (CaptureEvent::Paused, "paused"),
    (CaptureEvent::Resumed, "resumed"),
    (CaptureEvent::Interrupted, "interrupted"),
    (CaptureEvent::InterruptionEnded, "interruption_ended"),
    (CaptureEvent::Restarted, "restarted"),
    (CaptureEvent::PhoneLocked, "phone_locked"),
    (CaptureEvent::PhoneUnlocked, "phone_unlocked"),
];

fn event_name(event: CaptureEvent) -> &'static str {
    EVENTS
        .iter()
        .find(|(e, _)| *e == event)
        .map_or("unknown", |(_, name)| name)
}

fn event_named(name: &str) -> Option<CaptureEvent> {
    EVENTS.iter().find(|(_, n)| *n == name).map(|(e, _)| *e)
}

fn read_manifest(folder: &Path) -> Result<Manifest, EchoError> {
    let bytes = fs::read(folder.join(MANIFEST)).map_err(read_error("read a manifest"))?;
    serde_json::from_slice(&bytes).map_err(read_error("read a manifest"))
}

fn file_names(folder: &Path) -> Result<Vec<String>, EchoError> {
    let read = || -> std::io::Result<Vec<String>> {
        fs::read_dir(folder)?
            .map(|entry| Ok(entry?.file_name().to_string_lossy().into_owned()))
            .collect()
    };
    read().map_err(read_error("list a recording's files"))
}

/// Makes renames and new files in `folder` survive a power cut.
fn sync_folder(folder: &Path) -> Result<(), EchoError> {
    File::open(folder)
        .and_then(|folder| folder.sync_all())
        .map_err(write_error("sync a folder"))
}

fn hex(bytes: &[u8]) -> String {
    Sha256::digest(bytes)
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect()
}

pub fn write_error<E: std::fmt::Display>(context: &'static str) -> impl Fn(E) -> EchoError {
    move |error| StorageError::write(context, error).into()
}

pub fn read_error<E: std::fmt::Display>(context: &'static str) -> impl Fn(E) -> EchoError {
    move |error| StorageError::read(context, error).into()
}
