use std::fs;
use std::path::Path;
use std::sync::Arc;

use forge_runtime::block_on;
use sha2::{Digest, Sha256};

use super::*;

const RATE: u32 = 16_000;
const START: i64 = 1_799_051_400_000;

fn open(dir: &Path) -> Arc<EchoCore> {
    EchoCore::new(dir.to_string_lossy().into_owned()).unwrap()
}

fn begin(core: &EchoCore) -> CaptureTarget {
    block_on(core.begin_recording(NewRecording {
        sample_rate: RATE,
        channels: 1,
        device: "iPhone".into(),
        started_at_ms: START,
        utc_offset_minutes: 0,
    }))
    .unwrap()
}

fn pcm(samples: usize, value: i16) -> Vec<u8> {
    value.to_le_bytes().repeat(samples)
}

/// Writes a chunk the way a source does.
fn write_closed(target: &CaptureTarget, sequence: u32, at: i64, bytes: &[u8]) {
    let folder = Path::new(&target.directory);
    let names = chunk_file(sequence, at);
    fs::write(folder.join(&names.part), bytes).unwrap();
    fs::rename(folder.join(&names.part), folder.join(&names.closed)).unwrap();
}

fn write_part(target: &CaptureTarget, sequence: u32, at: i64, bytes: &[u8]) {
    let folder = Path::new(&target.directory);
    fs::write(folder.join(chunk_file(sequence, at).part), bytes).unwrap();
}

/// Ends the core without finishing anything, as iOS does.
fn kill(core: Arc<EchoCore>) {
    core.shutdown();
    drop(core);
}

#[test]
fn chunks_are_numbered_placed_and_hashed_for_the_server() {
    let dir = tempfile::tempdir().unwrap();
    let core = open(dir.path());
    let target = begin(&core);
    assert_eq!(target.chunk_samples, 2 * RATE);

    let one = pcm(32_000, 1);
    write_closed(&target, 0, START, &one);
    let after = block_on(core.ingest(target.recording_id.clone())).unwrap();
    assert_eq!((after.chunks, after.duration_ms), (1, 2_000));

    write_closed(&target, 1, START + 2_000, &pcm(32_000, 2));
    write_closed(&target, 2, START + 4_000, &pcm(8_000, 3));
    // Still being written: not taken in.
    write_part(&target, 3, START + 4_500, &pcm(100, 4));
    block_on(core.ingest(target.recording_id.clone())).unwrap();
    // Nothing new: nothing changes.
    let after = block_on(core.ingest(target.recording_id.clone())).unwrap();
    assert_eq!((after.chunks, after.samples), (3, 72_000));

    let chunks = block_on(core.chunks(target.recording_id.clone(), 0)).unwrap();
    let placed: Vec<_> = chunks
        .iter()
        .map(|c| (c.index, c.start_sample, c.samples, c.captured_at_ms))
        .collect();
    assert_eq!(
        placed,
        [
            (0, 0, 32_000, START),
            (1, 32_000, 32_000, START + 2_000),
            (2, 64_000, 8_000, START + 4_000)
        ]
    );
    let expected: String = Sha256::digest(&one)
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect();
    assert_eq!(chunks[0].sha256, expected);
    assert_eq!(fs::read(&chunks[0].path).unwrap(), one);
    let later = block_on(core.chunks(target.recording_id, 2)).unwrap();
    assert_eq!(later, chunks[2..]);
}

#[test]
fn a_recording_cut_off_by_the_app_ending_is_kept() {
    let dir = tempfile::tempdir().unwrap();
    let core = open(dir.path());
    let target = begin(&core);
    write_closed(&target, 0, START, &pcm(32_000, 1));
    block_on(core.ingest(target.recording_id.clone())).unwrap();
    // Closed but never taken in, and one still open that ends half way
    // through a sample.
    write_closed(&target, 1, START + 2_000, &pcm(32_000, 2));
    let mut torn = pcm(1_600, 3);
    torn.push(9);
    write_part(&target, 2, START + 4_000, &torn);
    kill(core);

    let core = open(dir.path());
    let recordings = core.recordings();
    assert_eq!(recordings.len(), 1);
    assert_eq!(recordings[0].id, target.recording_id);
    assert_eq!(recordings[0].state, RecordingState::Recovered);
    assert_eq!(recordings[0].samples, 65_600);
    assert_eq!(recordings[0].chunks, 3);
    // And a new recording can start.
    begin(&core);
}

#[test]
fn recordings_survive_losing_the_database() {
    let dir = tempfile::tempdir().unwrap();
    let core = open(dir.path());
    let target = begin(&core);
    write_closed(&target, 0, START, &pcm(32_000, 1));
    block_on(core.finish_recording(target.recording_id.clone())).unwrap();
    let before = block_on(core.chunks(target.recording_id.clone(), 0)).unwrap();
    kill(core);
    for name in ["echo.db", "echo.db-wal", "echo.db-shm"] {
        let _ = fs::remove_file(dir.path().join(name));
    }

    let core = open(dir.path());
    let after = block_on(core.chunks(target.recording_id.clone(), 0)).unwrap();
    assert_eq!(after, before);
    assert_eq!(core.recordings()[0].started_at_ms, START);
}

#[test]
fn a_recording_with_no_audio_leaves_nothing_behind() {
    let dir = tempfile::tempdir().unwrap();
    let core = open(dir.path());
    let target = begin(&core);
    write_part(&target, 0, START, &[]);
    let finished = block_on(core.finish_recording(target.recording_id.clone())).unwrap();
    assert_eq!(finished, None);
    assert!(core.recordings().is_empty());
    assert!(!Path::new(&target.directory).exists());
}

#[test]
fn one_recording_at_a_time_and_a_running_one_cannot_be_deleted() {
    let dir = tempfile::tempdir().unwrap();
    let core = open(dir.path());
    let target = begin(&core);
    write_closed(&target, 0, START, &pcm(32_000, 1));
    let id = target.recording_id.clone();
    let again = block_on(core.begin_recording(NewRecording {
        sample_rate: RATE,
        channels: 1,
        device: "iPhone".into(),
        started_at_ms: START,
        utc_offset_minutes: 0,
    }));
    assert_eq!(again, Err(EchoError::AlreadyRecording));
    assert_eq!(
        block_on(core.delete_recording(id.clone())),
        Err(EchoError::AlreadyRecording)
    );

    block_on(core.finish_recording(id.clone())).unwrap();
    // Finishing twice is harmless.
    block_on(core.finish_recording(id.clone())).unwrap();
    block_on(core.delete_recording(id.clone())).unwrap();
    assert!(core.recordings().is_empty());
    assert!(!Path::new(&target.directory).exists());
    assert_eq!(
        block_on(core.delete_recording(id)),
        Err(EchoError::NotFound)
    );
}

#[test]
fn a_deletion_cut_off_part_way_is_finished_at_launch() {
    let dir = tempfile::tempdir().unwrap();
    let core = open(dir.path());
    let target = begin(&core);
    write_closed(&target, 0, START, &pcm(32_000, 1));
    block_on(core.finish_recording(target.recording_id.clone())).unwrap();
    kill(core);
    let doomed = dir
        .path()
        .join(format!("recordings/.deleted-{}", target.recording_id));
    fs::rename(&target.directory, &doomed).unwrap();

    let core = open(dir.path());
    assert!(core.recordings().is_empty());
    assert!(!doomed.exists());
}

#[test]
fn the_report_finds_gaps_and_explains_them() {
    let dir = tempfile::tempdir().unwrap();
    let core = open(dir.path());
    let target = begin(&core);
    let id = target.recording_id.clone();
    let note = |event, at| block_on(core.note_event(id.clone(), event, at)).unwrap();
    let two_seconds = pcm(32_000, 1);
    write_closed(&target, 0, START, &two_seconds);
    // 40 ms late: jitter.
    write_closed(&target, 1, START + 2_040, &two_seconds);
    note(CaptureEvent::Paused, START + 4_050);
    note(CaptureEvent::Resumed, START + 9_990);
    write_closed(&target, 2, START + 10_000, &two_seconds);
    note(CaptureEvent::PhoneLocked, START + 11_000);
    note(CaptureEvent::Interrupted, START + 12_100);
    note(CaptureEvent::InterruptionEnded, START + 20_000);
    write_closed(&target, 3, START + 20_000, &two_seconds);
    write_closed(&target, 4, START + 25_000, &two_seconds);
    note(CaptureEvent::PhoneUnlocked, START + 26_000);
    block_on(core.finish_recording(id.clone())).unwrap();

    let report = block_on(core.report(id)).unwrap();
    assert_eq!(report.span_ms, 27_000);
    assert_eq!(report.recorded_ms, 10_000);
    let gaps: Vec<_> = report
        .gaps
        .iter()
        .map(|g| (g.position_ms, g.length_ms, g.reason))
        .collect();
    assert_eq!(
        gaps,
        [
            (4_000, 5_960, GapReason::Paused),
            (6_000, 8_000, GapReason::Interrupted),
            (8_000, 3_000, GapReason::Unexplained)
        ]
    );
    assert_eq!(report.locked_ms, 15_000);
    assert_eq!(report.recorded_while_locked_ms, 1_000 + 2_000 + 1_000);
}

#[test]
fn the_wav_holds_every_sample_in_order() {
    let dir = tempfile::tempdir().unwrap();
    let core = open(dir.path());
    let target = begin(&core);
    write_closed(&target, 0, START, &pcm(32_000, 1));
    write_closed(&target, 1, START + 2_000, &pcm(10, -2));
    block_on(core.finish_recording(target.recording_id.clone())).unwrap();

    let exports = dir.path().join("exports").to_string_lossy().into_owned();
    let path =
        block_on(core.export_wav(target.recording_id.clone(), exports.clone(), None)).unwrap();
    let wav = fs::read(&path).unwrap();
    assert_eq!(&wav[0..4], b"RIFF");
    assert_eq!(
        u32::from_le_bytes(wav[4..8].try_into().unwrap()) as usize,
        wav.len() - 8
    );
    assert_eq!(u32::from_le_bytes(wav[24..28].try_into().unwrap()), RATE);
    assert_eq!(
        u32::from_le_bytes(wav[40..44].try_into().unwrap()) as usize,
        wav.len() - 44
    );
    assert_eq!(wav[44..], [pcm(32_000, 1), pcm(10, -2)].concat());

    let cancelled = Cancellation::new();
    cancelled.cancel();
    let other = dir.path().join("other").to_string_lossy().into_owned();
    let result = block_on(core.export_wav(target.recording_id, other, Some(cancelled)));
    assert!(matches!(result, Err(EchoError::Stopped { .. })));
}

#[test]
fn input_the_server_would_refuse_is_refused() {
    let dir = tempfile::tempdir().unwrap();
    let core = open(dir.path());
    for (sample_rate, channels) in [(7_999, 1), (96_001, 1), (48_000, 0), (48_000, 3)] {
        let result = block_on(core.begin_recording(NewRecording {
            sample_rate,
            channels,
            device: "iPhone".into(),
            started_at_ms: START,
            utc_offset_minutes: 0,
        }));
        assert!(matches!(result, Err(EchoError::InvalidInput { .. })));
    }
    assert!(core.recordings().is_empty());
}
