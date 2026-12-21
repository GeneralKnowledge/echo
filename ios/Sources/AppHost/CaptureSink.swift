@preconcurrency import EchoFFI
import Foundation

/// Takes audio from the source's thread to storage, off the main thread, so
/// a busy screen never delays recording.
final class CaptureSink: @unchecked Sendable {
    struct Snapshot: Sendable {
        var frames: Int64 = 0
        /// The loudness of the latest buffer, 0 to 1.
        var level: Float = 0
        var lastDelivery: Date?
        /// Writing failed, and nothing after this was saved.
        var failure: String?
    }

    /// Fires when there is at least one closed chunk to take in.
    let closedChunks: AsyncStream<Void>

    private let continuation: AsyncStream<Void>.Continuation
    private let queue = DispatchQueue(label: "echo.capture", qos: .userInitiated)
    private let writer: ChunkWriter  // on `queue`
    private var ended = false  // on `queue`
    private let lock = NSLock()
    private var state = Snapshot()  // under `lock`

    init(target: CaptureTarget, sampleRate: UInt32, channels: UInt32) {
        writer = ChunkWriter(target: target, sampleRate: sampleRate, channels: channels)
        (closedChunks, continuation) = AsyncStream.makeStream(bufferingPolicy: .bufferingNewest(1))
    }

    var snapshot: Snapshot { lock.withLock { state } }

    func deliver(_ samples: Data, capturedAtMs: Int64) {
        queue.async { [self] in
            guard !ended, snapshot.failure == nil else { return }
            do {
                if try writer.append(samples, capturedAtMs: capturedAtMs) { continuation.yield() }
                let level = Self.level(of: samples)
                lock.withLock {
                    state.frames = writer.frames
                    state.level = level
                    state.lastDelivery = Date()
                }
            } catch {
                lock.withLock { state.failure = "\(error)" }
            }
        }
    }

    /// Closes the current chunk once everything delivered so far is written.
    /// With `ending`, ignores anything delivered later.
    func flush(ending: Bool = false) async {
        await withCheckedContinuation { (done: CheckedContinuation<Void, Never>) in
            queue.async { [self] in
                if ending { ended = true }
                do {
                    try writer.close()
                } catch {
                    lock.withLock { state.failure = "\(error)" }
                }
                lock.withLock { state.level = 0 }
                continuation.yield()
                if ending { continuation.finish() }
                done.resume()
            }
        }
    }

    /// Average loudness from -50 dB (0) to full scale (1).
    static func level(of samples: Data) -> Float {
        let count = samples.count / 2
        guard count > 0 else { return 0 }
        let sum = samples.withUnsafeBytes { bytes in
            stride(from: 0, to: count * 2, by: 2).reduce(Float(0)) { total, offset in
                let value = Int16(littleEndian: bytes.loadUnaligned(fromByteOffset: offset, as: Int16.self))
                let scaled = Float(value) / 32768
                return total + scaled * scaled
            }
        }
        let decibels = 10 * log10(max(sum / Float(count), 1e-10))
        return max(0, min(1, (decibels + 50) / 50))
    }
}
