//! Echo Core: what the app knows about recordings, and the rules that keep
//! them safe. Everything the SwiftUI app can call is in this file's
//! `#[uniffi::export]` blocks.
//!
//! **Audio ingestion.** An audio source (the phone's microphone today, an
//! external recorder later) writes raw samples into files and never sends
//! them through this API:
//!
//! 1. [`EchoCore::begin_recording`] returns the folder to write in.
//! 2. The source writes each chunk to the `part` name from [`chunk_file`],
//!    then renames it to `closed`. A closed chunk never changes.
//! 3. [`EchoCore::ingest`] takes in every closed chunk that is new: it syncs
//!    the file to storage, hashes it, numbers it and records it.
//! 4. [`EchoCore::finish_recording`] closes the recording.
//!
//! The file names alone are enough to pick up after the app was ended part
//! way, which [`EchoCore::new`] does. The chunks match what Echo Server's
//! upload interface expects (docs/upload-interface.md), so
//! [`EchoCore::chunks`] is what an uploader reads.

mod library;
mod report;
mod wav;

use std::path::PathBuf;
use std::sync::Arc;

use forge_app::{Cancellation, DataDirectory, ErrorKind, Published, Runtime};
use forge_storage::Reader;

use library::Library;
pub use library::{chunk_file, ChunkFile};
pub use report::{Gap, GapReason, RecordingReport};

uniffi::setup_scaffolding!();

// Native services the host implements; Echo uses notifications.
pub use forge_native as native;

// `forge_log` for the host: Swift's `ForgeLog` writes into the same log.
forge_runtime::log_export!();

/// `reason` fields are for the log, not the screen.
#[derive(uniffi::Error, thiserror::Error, Clone, Debug, PartialEq, Eq)]
pub enum EchoError {
    #[error("invalid input: {reason}")]
    InvalidInput { reason: String },
    #[error("no such recording")]
    NotFound,
    /// One recording at a time.
    #[error("a recording is already running")]
    AlreadyRecording,
    /// A WAV file cannot hold more than 4 GiB.
    #[error("the recording is too long for one WAV file")]
    TooLongToExport,
    #[error("Echo's data is open in another copy of the app")]
    InUse,
    #[error("the saved data can't be read: {reason}")]
    Corrupt { reason: String },
    #[error("the data was saved by a newer version of the app")]
    NewerData,
    #[error("storage error: {reason}")]
    Storage { reason: String },
    #[error("stopped ({kind:?})")]
    Stopped { kind: ErrorKind },
}

forge_app::app_error_conversions!(EchoError: Stopped, OpenError, StorageError);

/// The framework kind of an error, so ForgeKit can present it.
#[uniffi::export]
pub fn echo_error_kind(error: EchoError) -> ErrorKind {
    match error {
        EchoError::InvalidInput { .. } | EchoError::TooLongToExport => ErrorKind::Invalid,
        EchoError::NotFound => ErrorKind::NotFound,
        EchoError::AlreadyRecording | EchoError::InUse => ErrorKind::Unavailable,
        EchoError::Corrupt { .. } => ErrorKind::Corrupt,
        EchoError::NewerData => ErrorKind::NewerData,
        EchoError::Storage { .. } => ErrorKind::Internal,
        EchoError::Stopped { kind } => kind,
    }
}

/// What a source says about the audio it is about to deliver. Samples are
/// signed 16-bit little-endian, interleaved when there are two channels.
/// Both numbers stay the same for the whole recording.
#[derive(uniffi::Record, Clone, Debug, PartialEq, Eq)]
pub struct NewRecording {
    pub sample_rate: u32,
    pub channels: u32,
    /// What recorded it, such as "iPhone".
    pub device: String,
    /// Unix milliseconds.
    pub started_at_ms: i64,
    /// Minutes ahead of UTC where the recording was made.
    pub utc_offset_minutes: i32,
}

/// Where a source writes its chunks.
#[derive(uniffi::Record, Clone, Debug, PartialEq, Eq)]
pub struct CaptureTarget {
    pub recording_id: String,
    pub directory: String,
    /// How many samples (for each channel) to put in a chunk. One may be
    /// shorter: close it early when recording pauses or stops.
    pub chunk_samples: u32,
}

#[derive(uniffi::Enum, Clone, Copy, Debug, PartialEq, Eq)]
pub enum RecordingState {
    Recording,
    /// Stopped by the person.
    Finished,
    /// The app was ended while recording. Everything it had written was kept.
    Recovered,
}

#[derive(uniffi::Record, Clone, Debug, PartialEq, Eq)]
pub struct Recording {
    /// A UUID. Echo Server knows it as `client_id`.
    pub id: String,
    pub started_at_ms: i64,
    pub utc_offset_minutes: i32,
    pub device: String,
    pub sample_rate: u32,
    pub channels: u32,
    pub state: RecordingState,
    pub chunks: u64,
    /// Samples recorded for each channel. Pauses don't count.
    pub samples: u64,
    pub duration_ms: i64,
}

/// One saved piece of a recording.
#[derive(uniffi::Record, Clone, Debug, PartialEq, Eq)]
pub struct Chunk {
    /// From 0, with no gaps.
    pub index: u64,
    pub path: String,
    /// Samples recorded before this chunk.
    pub start_sample: u64,
    pub samples: u64,
    /// The clock at the first sample, in Unix milliseconds.
    pub captured_at_ms: i64,
    /// SHA-256 of the file, in lowercase hex.
    pub sha256: String,
}

/// Something that happened while recording, kept to explain gaps.
#[derive(uniffi::Enum, Clone, Copy, Debug, PartialEq, Eq)]
pub enum CaptureEvent {
    /// The person paused or resumed.
    Paused,
    Resumed,
    /// iOS took the microphone (a call, Siri), and recording came back.
    Interrupted,
    InterruptionEnded,
    /// The audio system changed or stalled, and recording was restarted.
    Restarted,
    PhoneLocked,
    PhoneUnlocked,
}

/// The app instance. ForgeKit's `ForgeHost` opens one per process.
#[derive(uniffi::Object)]
pub struct EchoCore {
    rt: Runtime<Library>,
    recordings: Arc<Published<Vec<Recording>>>,
    reader: Arc<Reader>,
}

#[uniffi::export]
impl EchoCore {
    /// Opens Echo's data, and finishes any recording that the app was ended
    /// in the middle of.
    #[uniffi::constructor]
    pub fn new(storage_directory: String) -> Result<Arc<Self>, EchoError> {
        forge_runtime::logging::init();
        if storage_directory.is_empty() {
            return Err(EchoError::InvalidInput {
                reason: "storage directory must not be empty".into(),
            });
        }
        let directory = DataDirectory::open(PathBuf::from(storage_directory))?;
        let library = Library::open(directory.path())?;
        let recordings = library.published();
        let reader = Arc::new(library.reader()?);
        Ok(Arc::new(Self {
            rt: Runtime::with_directory("echo-core", directory, library),
            recordings,
            reader,
        }))
    }

    /// Every recording, newest first, including one in progress.
    pub fn recordings(&self) -> Vec<Recording> {
        self.recordings.get().as_ref().clone()
    }

    pub async fn begin_recording(&self, new: NewRecording) -> Result<CaptureTarget, EchoError> {
        library::validate(&new)?;
        self.rt
            .command("begin-recording", move |library| library.begin(new))
            .await
    }

    /// Takes in every chunk closed since the last call. Safe to repeat: a
    /// chunk that couldn't be taken in is tried again next time.
    pub async fn ingest(&self, recording_id: String) -> Result<Recording, EchoError> {
        self.rt
            .command("ingest", move |library| library.ingest(&recording_id))
            .await
    }

    /// Takes in what is left and closes the recording. Returns nothing if no
    /// audio was captured, and then the recording is removed.
    pub async fn finish_recording(
        &self,
        recording_id: String,
    ) -> Result<Option<Recording>, EchoError> {
        self.rt
            .command("finish-recording", move |library| {
                library.finish(&recording_id, RecordingState::Finished)
            })
            .await
    }

    pub async fn note_event(
        &self,
        recording_id: String,
        event: CaptureEvent,
        at_ms: i64,
    ) -> Result<(), EchoError> {
        self.rt
            .command("note-event", move |library| {
                library.note(&recording_id, event, at_ms)
            })
            .await
    }

    /// Deletes a finished recording and its audio for good.
    pub async fn delete_recording(&self, recording_id: String) -> Result<(), EchoError> {
        self.rt
            .command("delete-recording", move |library| {
                library.delete(&recording_id)
            })
            .await
    }

    /// The recording's saved chunks from `from_index` on, in order.
    pub async fn chunks(
        &self,
        recording_id: String,
        from_index: u64,
    ) -> Result<Vec<Chunk>, EchoError> {
        let reader = Arc::clone(&self.reader);
        let root = self.root();
        self.rt
            .run("chunks", self.rt.lifetime(None), move |_| {
                library::chunks(&reader, &root, &recording_id, from_index)
            })
            .await
    }

    /// Whether anything is missing from the recording, and why.
    pub async fn report(&self, recording_id: String) -> Result<RecordingReport, EchoError> {
        let recording = self.find(&recording_id)?;
        let reader = Arc::clone(&self.reader);
        let root = self.root();
        self.rt
            .run("report", self.rt.lifetime(None), move |_| {
                let chunks = library::chunks(&reader, &root, &recording_id, 0)?;
                let events = library::events(&reader, &recording_id)?;
                Ok(report::report(&recording, &chunks, &events))
            })
            .await
    }

    /// Joins the recording into one WAV file in `directory` and returns its
    /// path. The chunks stay as they are. A file made earlier is reused.
    pub async fn export_wav(
        &self,
        recording_id: String,
        directory: String,
        cancellation: Option<Arc<Cancellation>>,
    ) -> Result<String, EchoError> {
        let recording = self.find(&recording_id)?;
        let reader = Arc::clone(&self.reader);
        let root = self.root();
        self.rt
            .run(
                "export-wav",
                self.rt.lifetime(cancellation.as_deref()),
                move |cancel| {
                    let chunks = library::chunks(&reader, &root, &recording_id, 0)?;
                    let path = PathBuf::from(directory).join(format!("{recording_id}.wav"));
                    wav::write(&path, &recording, &chunks, &|| cancel.is_cancelled())?;
                    Ok(path.to_string_lossy().into_owned())
                },
            )
            .await
    }
}

impl EchoCore {
    fn find(&self, id: &str) -> Result<Recording, EchoError> {
        self.recordings
            .get()
            .iter()
            .find(|r| r.id == id)
            .cloned()
            .ok_or(EchoError::NotFound)
    }

    fn root(&self) -> PathBuf {
        self.rt
            .directory()
            .map(library::recordings_folder)
            .unwrap_or_default()
    }
}

// `events()`, `set_phase(phase)`, `phase()`, `revision()` and `shutdown()`.
forge_app::export_runtime!(EchoCore, rt);

#[cfg(test)]
mod tests;
