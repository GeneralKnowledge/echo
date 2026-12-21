@preconcurrency import EchoFFI
import ForgeAppKit
@preconcurrency import ForgeKit
import Foundation
import Observation

private let log = ForgeLog("Library")

/// The saved recordings, as Echo Core last reported them.
@Observable
@MainActor
public final class LibraryModel {
    public enum Action: Equatable, Sendable {
        case delete(String)
    }

    public private(set) var recordings: [Recording] = []
    public var alert: ForgeAlert<Action>?

    private let core: EchoCore

    public init(core: EchoCore) {
        self.core = core
        reload()
    }

    public func reload() {
        // The one being recorded is on the Record screen.
        let saved = core.recordings().filter { $0.state != .recording }
        // Echo Core reports a change every two seconds while recording.
        if saved != recordings { recordings = saved }
    }

    public func askToDelete(_ recording: Recording) {
        alert = .confirm(
            "Delete this recording?",
            message: "The audio is removed from this iPhone. This can't be undone.",
            confirm: "Delete Recording",
            action: .delete(recording.id),
            identifier: "recordings.delete",
            destructive: true)
    }

    public func handle(_ action: Action) async {
        switch action {
        case .delete(let id):
            await perform { try await self.core.deleteRecording(recordingId: id) }
        }
    }

    public func report(_ id: String) async -> RecordingReport? {
        do {
            return try await core.report(recordingId: id)
        } catch {
            log.warn("no report: \(error)")
            return nil
        }
    }

    /// One WAV file holding the whole recording, for playing or sharing.
    public func audioFile(_ id: String) async -> URL? {
        do {
            let path = try await withRustCancellation { cancellation in
                try await self.core.exportWav(
                    recordingId: id, directory: playbackDirectory.path, cancellation: cancellation)
            }
            return URL(fileURLWithPath: path)
        } catch {
            log.warn("could not join the recording: \(error)")
            alert = .failure(error)
            return nil
        }
    }

    private func perform(_ command: () async throws -> Void) async {
        do {
            try await command()
        } catch {
            log.warn("command failed: \(error)")
            alert = .failure(error)
        }
        reload()
    }
}
