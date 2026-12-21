//! Joins a recording's chunks into one WAV file, for playing and sharing.

use std::fs::{self, File};
use std::io::{BufWriter, Write};
use std::path::Path;

use forge_app::ErrorKind;

use crate::library::{read_error, write_error};
use crate::{Chunk, EchoError, Recording};

const HEADER: u64 = 44;

pub fn write(
    path: &Path,
    recording: &Recording,
    chunks: &[Chunk],
    cancelled: &dyn Fn() -> bool,
) -> Result<(), EchoError> {
    let frame = 2 * recording.channels;
    let data: u64 = chunks.iter().map(|c| c.samples * u64::from(frame)).sum();
    let Ok(riff) = u32::try_from(data + HEADER - 8) else {
        return Err(EchoError::TooLongToExport);
    };
    if fs::metadata(path).is_ok_and(|m| m.len() == data + HEADER) {
        return Ok(());
    }
    if let Some(folder) = path.parent() {
        fs::create_dir_all(folder).map_err(write_error("create the export folder"))?;
    }
    let partial = path.with_extension("wav.partial");
    let written = write_to(&partial, recording, chunks, riff, frame, cancelled)
        .and_then(|()| fs::rename(&partial, path).map_err(write_error("save the WAV file")));
    if written.is_err() {
        let _ = fs::remove_file(&partial);
    }
    written
}

fn write_to(
    path: &Path,
    recording: &Recording,
    chunks: &[Chunk],
    riff: u32,
    frame: u32,
    cancelled: &dyn Fn() -> bool,
) -> Result<(), EchoError> {
    let failed = write_error("write the WAV file");
    let mut out = BufWriter::new(File::create(path).map_err(&failed)?);
    let mut header = Vec::with_capacity(HEADER as usize);
    header.extend(b"RIFF");
    header.extend(riff.to_le_bytes());
    header.extend(b"WAVEfmt ");
    header.extend(16u32.to_le_bytes());
    header.extend(1u16.to_le_bytes()); // PCM
    header.extend((recording.channels as u16).to_le_bytes());
    header.extend(recording.sample_rate.to_le_bytes());
    header.extend((recording.sample_rate * frame).to_le_bytes());
    header.extend((frame as u16).to_le_bytes());
    header.extend(16u16.to_le_bytes());
    header.extend(b"data");
    header.extend((riff + 8 - HEADER as u32).to_le_bytes());
    out.write_all(&header).map_err(&failed)?;
    for chunk in chunks {
        if cancelled() {
            return Err(EchoError::Stopped {
                kind: ErrorKind::Cancelled,
            });
        }
        let bytes = fs::read(&chunk.path).map_err(read_error("read a chunk"))?;
        if bytes.len() as u64 != chunk.samples * u64::from(frame) {
            return Err(EchoError::Corrupt {
                reason: format!("chunk {} has changed", chunk.index),
            });
        }
        out.write_all(&bytes).map_err(&failed)?;
    }
    out.flush().map_err(&failed)
}
