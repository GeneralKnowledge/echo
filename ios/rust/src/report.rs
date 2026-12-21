//! Checks a recording against the clock: did it capture the whole time?

use crate::{CaptureEvent, Chunk, Recording};

/// Shorter gaps are the clock's jitter, not lost audio.
const SMALLEST_GAP_MS: i64 = 500;

#[derive(uniffi::Enum, Clone, Copy, Debug, PartialEq, Eq)]
pub enum GapReason {
    /// The person paused.
    Paused,
    /// iOS took the microphone, for example for a call.
    Interrupted,
    /// Nothing explains it: audio that should be there is missing.
    Unexplained,
}

#[derive(uniffi::Record, Clone, Debug, PartialEq, Eq)]
pub struct Gap {
    /// Where it falls in the recording, for playback.
    pub position_ms: i64,
    /// Unix milliseconds.
    pub started_at_ms: i64,
    pub length_ms: i64,
    pub reason: GapReason,
}

#[derive(uniffi::Record, Clone, Debug, PartialEq, Eq)]
pub struct RecordingReport {
    /// From the first sample to the last, by the clock.
    pub span_ms: i64,
    pub recorded_ms: i64,
    pub gaps: Vec<Gap>,
    /// How much of the span the phone was locked for.
    pub locked_ms: i64,
    /// Audio recorded while the phone was locked.
    pub recorded_while_locked_ms: i64,
}

pub fn report(
    recording: &Recording,
    chunks: &[Chunk],
    events: &[(i64, CaptureEvent)],
) -> RecordingReport {
    let rate = i64::from(recording.sample_rate);
    let end = |chunk: &Chunk| chunk.captured_at_ms + chunk.samples as i64 * 1000 / rate;
    let (Some(first), Some(last)) = (chunks.first(), chunks.last()) else {
        return RecordingReport {
            span_ms: 0,
            recorded_ms: 0,
            gaps: Vec::new(),
            locked_ms: 0,
            recorded_while_locked_ms: 0,
        };
    };
    let span = (first.captured_at_ms, end(last));

    let gaps = chunks
        .windows(2)
        .filter_map(|pair| {
            let from = end(&pair[0]);
            let to = pair[1].captured_at_ms;
            (to - from >= SMALLEST_GAP_MS).then(|| Gap {
                position_ms: pair[1].start_sample as i64 * 1000 / rate,
                started_at_ms: from,
                length_ms: to - from,
                reason: reason(events, from, to),
            })
        })
        .collect();

    let locked = locked_periods(events, span);
    let recorded_while_locked_ms = locked
        .iter()
        .flat_map(|period| {
            chunks
                .iter()
                .map(move |chunk| overlap(*period, (chunk.captured_at_ms, end(chunk))))
        })
        .sum();

    RecordingReport {
        span_ms: span.1 - span.0,
        recorded_ms: recording.duration_ms,
        gaps,
        locked_ms: locked.iter().map(|(from, to)| to - from).sum(),
        recorded_while_locked_ms,
    }
}

fn reason(events: &[(i64, CaptureEvent)], from: i64, to: i64) -> GapReason {
    // The event is noted a moment after or before the audio stops.
    let near = |wanted| {
        events
            .iter()
            .any(|(at, event)| *event == wanted && (from - 1_000..=to).contains(at))
    };
    if near(CaptureEvent::Paused) {
        GapReason::Paused
    } else if near(CaptureEvent::Interrupted) {
        GapReason::Interrupted
    } else {
        GapReason::Unexplained
    }
}

fn locked_periods(events: &[(i64, CaptureEvent)], span: (i64, i64)) -> Vec<(i64, i64)> {
    let mut periods = Vec::new();
    let mut since = None;
    for (at, event) in events {
        match event {
            CaptureEvent::PhoneLocked => since = since.or(Some(*at)),
            CaptureEvent::PhoneUnlocked => {
                if let Some(from) = since.take() {
                    periods.push((from, *at));
                }
            }
            _ => {}
        }
    }
    periods.extend(since.map(|from| (from, span.1)));
    periods
        .into_iter()
        .map(|(from, to)| (from.max(span.0), to.min(span.1)))
        .filter(|(from, to)| from < to)
        .collect()
}

fn overlap(a: (i64, i64), b: (i64, i64)) -> i64 {
    (a.1.min(b.1) - a.0.max(b.0)).max(0)
}
