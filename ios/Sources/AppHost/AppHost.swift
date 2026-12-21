@_exported import ForgeKit
@preconcurrency import EchoFFI
import ForgeAppKit
import Foundation

extension EchoCore: ForgeCore {}

extension EchoError: ForgeKindedError {
    public var forgeKind: ErrorKind { echoErrorKind(error: self) }
}

extension EchoError: ForgeDescribedError {
    /// `reason` fields go to the log, not the screen.
    public var failure: ForgeFailure {
        switch self {
        case .InvalidInput:
            ForgeFailure(title: "Couldn't Record", message: "The microphone gave audio that Echo can't use.")
        case .NotFound:
            ForgeFailure(title: "Recording Not Found", message: "This recording no longer exists.")
        case .AlreadyRecording:
            ForgeFailure(title: "Recording in Progress", message: "Stop the recording first.")
        case .TooLongToExport:
            ForgeFailure(
                title: "Too Long to Play",
                message: "The recording is safe, but it's too long to join into one file on the phone.")
        case .InUse:
            ForgeFailure(title: "Echo Is Already Open", message: "Close the other copy of Echo, then try again.")
        case .Corrupt:
            ForgeFailure(title: "Couldn't Read the Recording", message: "Part of the saved data is damaged. Echo left it as it is.")
        case .NewerData:
            ForgeFailure(title: "Update Echo", message: "This data was saved by a newer version of Echo.")
        case .Storage:
            ForgeFailure(
                title: "Storage Problem",
                message: "Echo couldn't read or save its files. Check that the iPhone has free space.",
                isRetryable: true)
        case .Stopped:
            ForgeFailure(title: "Stopped", message: "Echo was closing. Try again.", isRetryable: true)
        }
    }

    public var isCancellation: Bool { self == .Stopped(kind: .cancelled) }
}

/// The host for Echo's Rust core. Make it once, in the `App`.
@MainActor
public func makeAppHost() -> ForgeHost<EchoCore> {
    ForgeHost(app: "Echo") { environment in
        keepOutOfBackups(environment.dataDirectory)
        // Copies made for playback. The recordings themselves are data.
        try? FileManager.default.removeItem(at: playbackDirectory)
        return try EchoCore(storageDirectory: environment.dataDirectory)
    }
}

/// Where recordings are joined into one file for playing and sharing.
let playbackDirectory = FileManager.default.urls(for: .cachesDirectory, in: .userDomainMask)[0]
    .appendingPathComponent("Echo/playback", isDirectory: true)

/// Conversations stay on the phone: iCloud and computer backups skip them.
private func keepOutOfBackups(_ path: String) {
    #if canImport(Darwin)
        var url = URL(fileURLWithPath: path, isDirectory: true)
        var values = URLResourceValues()
        values.isExcludedFromBackup = true
        do {
            try url.setResourceValues(values)
        } catch {
            ForgeLog("Storage").error("recordings may be backed up: \(error)")
        }
    #endif
}
