@preconcurrency import EchoFFI
import Foundation

/// Writes samples into chunk files, following the rules in Echo Core
/// (rust/src/lib.rs). Not thread-safe: `CaptureSink` owns one on its queue.
final class ChunkWriter {
    /// Audio this far from where it should be, by the clock, means some is
    /// missing. The chunk ends there, so its time stays true.
    static let toleranceMs: Int64 = 500

    private let directory: URL
    private let bytesPerChunk: Int
    private let bytesPerFrame: Int
    private let sampleRate: Int64
    private var sequence: UInt32 = 0
    private var open: (file: FileHandle, names: ChunkFile, startedAtMs: Int64, bytes: Int)?

    private(set) var frames: Int64 = 0

    init(target: CaptureTarget, sampleRate: UInt32, channels: UInt32) {
        directory = URL(fileURLWithPath: target.directory, isDirectory: true)
        bytesPerFrame = 2 * Int(channels)
        bytesPerChunk = Int(target.chunkSamples) * bytesPerFrame
        self.sampleRate = Int64(sampleRate)
    }

    /// Returns whether a chunk was closed.
    func append(_ samples: Data, capturedAtMs: Int64) throws -> Bool {
        var closed = false
        if let open, abs(capturedAtMs - time(after: open.bytes, from: open.startedAtMs)) > Self.toleranceMs {
            try close()
            closed = true
        }
        var offset = 0
        while offset < samples.count {
            if open == nil {
                try begin(at: time(after: offset, from: capturedAtMs))
            }
            guard var chunk = open else { break }
            let count = min(samples.count - offset, bytesPerChunk - chunk.bytes)
            let start = samples.startIndex + offset
            try chunk.file.write(contentsOf: samples[start..<start + count])
            chunk.bytes += count
            open = chunk
            offset += count
            frames += Int64(count / bytesPerFrame)
            if chunk.bytes == bytesPerChunk {
                try close()
                closed = true
            }
        }
        return closed
    }

    func close() throws {
        guard let chunk = open else { return }
        open = nil
        try chunk.file.close()
        try FileManager.default.moveItem(
            at: directory.appendingPathComponent(chunk.names.part),
            to: directory.appendingPathComponent(chunk.names.closed))
    }

    private func begin(at ms: Int64) throws {
        let names = chunkFile(sequence: sequence, capturedAtMs: ms)
        let url = directory.appendingPathComponent(names.part)
        try Data().write(to: url, options: .withoutOverwriting)
        open = (try FileHandle(forWritingTo: url), names, ms, 0)
        sequence += 1
    }

    private func time(after bytes: Int, from ms: Int64) -> Int64 {
        ms + Int64(bytes / bytesPerFrame) * 1000 / sampleRate
    }
}
