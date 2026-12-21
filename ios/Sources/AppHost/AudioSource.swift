import Foundation

/// Somewhere audio comes from while Echo records. `Microphone` is the real
/// one; tests use their own.
@MainActor
public protocol AudioSource: AnyObject {
    /// Every buffer has this rate and channel count, whatever the hardware does.
    var sampleRate: UInt32 { get }
    var channels: UInt32 { get }

    /// Called on the main actor when the system does something to the audio.
    var onEvent: ((AudioSourceEvent) -> Void)? { get set }

    /// Asks for access the first time. False means the person said no.
    func requestAccess() async -> Bool

    /// Starts, or starts again after an interruption. `deliver` gets signed
    /// 16-bit little-endian samples and the time of the first one, in Unix
    /// milliseconds, on any thread.
    func start(deliver: @escaping @Sendable (Data, Int64) -> Void) throws

    /// `releasing` also gives the audio system back to other apps. An
    /// interruption has already taken it.
    func stop(releasing: Bool)
}

public enum AudioSourceEvent: Equatable, Sendable {
    /// A call, Siri or another app took the microphone.
    case interrupted
    /// The microphone may be available again.
    case interruptionEnded
    /// The audio system changed under the source, which has to be restarted.
    case needsRestart
    case phoneLocked
    case phoneUnlocked
}
