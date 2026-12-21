@preconcurrency import EchoFFI
import Foundation

extension Recording: Identifiable {}

extension Recording {
    public var startedAt: Date { Date(timeIntervalSince1970: TimeInterval(startedAtMs) / 1000) }
    public var duration: TimeInterval { TimeInterval(durationMs) / 1000 }
}

/// "4:05", or "1:04:05" from an hour on.
public func clockTime(_ seconds: TimeInterval) -> String {
    let total = Int(max(0, seconds))
    let (hours, minutes, rest) = (total / 3600, total / 60 % 60, total % 60)
    let padded = rest < 10 ? "0\(rest)" : "\(rest)"
    guard hours > 0 else { return "\(minutes):\(padded)" }
    return "\(hours):\(minutes < 10 ? "0" : "")\(minutes):\(padded)"
}

/// A length in words, such as "2 min, 5 sec", for a sentence or VoiceOver.
public func spokenTime(_ seconds: TimeInterval) -> String {
    Duration.seconds(Int(max(0, seconds).rounded()))
        .formatted(.units(allowed: [.hours, .minutes, .seconds], width: .abbreviated))
}

extension RecordingReport {
    /// Audio that is missing for no known reason.
    public var unexplainedMs: Int64 {
        gaps.filter { $0.reason == .unexplained }.map(\.lengthMs).reduce(0, +)
    }

    /// One sentence on whether the recording is whole.
    public var summary: String {
        if gaps.isEmpty { return "Nothing is missing." }
        if unexplainedMs > 0 {
            return "\(spokenTime(TimeInterval(unexplainedMs) / 1000)) of audio is missing for an unknown reason."
        }
        return gaps.count == 1
            ? "Complete apart from one break."
            : "Complete apart from \(gaps.count) breaks."
    }
}

extension GapReason {
    public var label: String {
        switch self {
        case .paused: "Paused"
        case .interrupted: "Microphone in use elsewhere"
        case .unexplained: "Missing audio"
        }
    }
}
