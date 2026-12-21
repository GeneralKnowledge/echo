@testable import EchoApp
@preconcurrency import EchoFFI
import ForgeKit
import Foundation
import XCTest

/// Audio the test hands over by itself.
@MainActor
private final class FakeSource: AudioSource {
    let sampleRate: UInt32 = 8_000
    let channels: UInt32 = 1
    var onEvent: ((AudioSourceEvent) -> Void)?
    var allowed = true
    /// How many more starts fail.
    var failures = 0
    private(set) var starts = 0
    private var deliver: (@Sendable (Data, Int64) -> Void)?

    struct Busy: Error {}

    func requestAccess() async -> Bool { allowed }

    func start(deliver: @escaping @Sendable (Data, Int64) -> Void) throws {
        starts += 1
        if failures > 0 {
            failures -= 1
            throw Busy()
        }
        self.deliver = deliver
    }

    func stop(releasing: Bool) { deliver = nil }

    func hear(seconds: Double, at ms: Int64) {
        deliver?(Data(repeating: 1, count: Int(seconds * 8_000) * 2), ms)
    }
}

/// Drives the recorder against the real Rust core (`forge check swift`).
final class CaptureTests: XCTestCase {
    private let start: Int64 = 1_799_051_400_000

    @MainActor
    private func open() async throws -> (ForgeHost<EchoCore>, EchoCore) {
        let environment = try ForgeEnvironment.temporary()
        let host = ForgeHost<EchoCore>(environment: { environment }) {
            try EchoCore(storageDirectory: $0.dataDirectory)
        }
        await host.start()
        return (host, try XCTUnwrap(host.core))
    }

    @MainActor
    private func eventually(_ what: String, _ condition: () -> Bool) async throws {
        let deadline = Date().addingTimeInterval(5)
        while !condition(), Date() < deadline { try await Task.sleep(for: .milliseconds(10)) }
        XCTAssertTrue(condition(), "timed out waiting for \(what)")
    }

    @MainActor
    func testARecordingWithAPauseIsWholeAndExplained() async throws {
        let (host, core) = try await open()
        let source = FakeSource()
        let recorder = RecorderModel(core: core, source: source)
        await recorder.start()
        XCTAssertEqual(recorder.state, .recording)
        source.hear(seconds: 5, at: start)
        await recorder.pause()
        XCTAssertEqual(recorder.state, .paused)
        XCTAssertEqual(recorder.elapsed, 5)
        source.hear(seconds: 9, at: start + 5_000)  // nobody is listening
        await recorder.resume()
        source.hear(seconds: 1, at: start + 60_000)
        await recorder.stop()
        XCTAssertEqual(recorder.state, .idle)

        let saved = try XCTUnwrap(core.recordings().first)
        XCTAssertEqual(saved.state, .finished)
        XCTAssertEqual(saved.durationMs, 6_000)
        let chunks = try await core.chunks(recordingId: saved.id, fromIndex: 0)
        XCTAssertEqual(chunks.map(\.samples), [16_000, 16_000, 8_000, 8_000])
        XCTAssertEqual(chunks.map(\.startSample), [0, 16_000, 32_000, 40_000])
        XCTAssertEqual(chunks.map(\.capturedAtMs), [start, start + 2_000, start + 4_000, start + 60_000])
        host.close()
    }

    @MainActor
    func testRecordingComesBackAfterACall() async throws {
        let (host, core) = try await open()
        let source = FakeSource()
        var timing = RecorderModel.Timing()
        timing.retryDelay = .milliseconds(10)
        let recorder = RecorderModel(core: core, source: source, timing: timing)
        await recorder.start()
        source.hear(seconds: 2, at: start)
        source.onEvent?(.interrupted)
        XCTAssertEqual(recorder.state, .interrupted)
        // The call has ended, but the microphone takes a moment to come free.
        source.failures = 3
        source.onEvent?(.interruptionEnded)
        try await eventually("recording again") { recorder.state == .recording }
        XCTAssertEqual(source.starts, 5)
        source.hear(seconds: 2, at: start + 30_000)
        await recorder.stop()

        let saved = try XCTUnwrap(core.recordings().first)
        XCTAssertEqual(saved.durationMs, 4_000)
        let report = try await core.report(recordingId: saved.id)
        XCTAssertEqual(report.gaps.map(\.lengthMs), [28_000])
        host.close()
    }

    @MainActor
    func testASilentSourceIsRestarted() async throws {
        let (host, core) = try await open()
        let source = FakeSource()
        var timing = RecorderModel.Timing()
        timing.stall = 0.2
        let recorder = RecorderModel(core: core, source: source, timing: timing)
        await recorder.start()
        try await eventually("a restart") { source.starts > 1 }
        XCTAssertEqual(recorder.state, .recording)
        await recorder.stop()
        XCTAssertEqual(core.recordings(), [], "nothing was heard, so nothing is kept")
        host.close()
    }

    @MainActor
    func testNoAccessAndABusyMicrophoneAreExplained() async throws {
        let (host, core) = try await open()
        let source = FakeSource()
        let recorder = RecorderModel(core: core, source: source)
        source.allowed = false
        await recorder.start()
        XCTAssertEqual(recorder.state, .idle)
        XCTAssertEqual(recorder.alert?.action(for: "Open Settings"), .openSettings)

        source.allowed = true
        source.failures = 1
        await recorder.start()
        XCTAssertEqual(recorder.state, .idle)
        XCTAssertEqual(recorder.alert?.title, "Couldn't Start Recording")
        XCTAssertEqual(core.recordings(), [])
        host.close()
    }

    @MainActor
    func testStorageFailingStopsTheRecordingAndKeepsWhatWasSaved() async throws {
        let (host, core) = try await open()
        let source = FakeSource()
        let recorder = RecorderModel(core: core, source: source)
        await recorder.start()
        source.hear(seconds: 2, at: start)
        try await eventually("the first chunk") { core.recordings().first?.chunks == 1 }
        // The next chunk's file can't be created.
        let id = try XCTUnwrap(core.recordings().first?.id)
        let chunk = try await core.chunks(recordingId: id, fromIndex: 0)[0]
        let blocked = URL(fileURLWithPath: chunk.path).deletingLastPathComponent()
            .appendingPathComponent(chunkFile(sequence: 1, capturedAtMs: start + 2_000).part)
        try FileManager.default.createDirectory(at: blocked, withIntermediateDirectories: false)
        source.hear(seconds: 2, at: start + 2_000)
        try await eventually("the alert") { recorder.alert != nil }
        try await eventually("idle") { recorder.state == .idle }
        XCTAssertEqual(core.recordings().first?.durationMs, 2_000)
        host.close()
    }

    func testAChunkEndsWhereAudioGoesMissing() throws {
        let folder = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: folder) }
        let target = CaptureTarget(recordingId: "x", directory: folder.path, chunkSamples: 16_000)
        let writer = ChunkWriter(target: target, sampleRate: 8_000, channels: 1)
        let tenth = Data(repeating: 0, count: 1_600)
        XCTAssertFalse(try writer.append(tenth, capturedAtMs: 1_000))
        XCTAssertFalse(try writer.append(tenth, capturedAtMs: 1_130))  // jitter
        XCTAssertTrue(try writer.append(tenth, capturedAtMs: 5_000))
        try writer.close()
        XCTAssertEqual(
            try FileManager.default.contentsOfDirectory(atPath: folder.path).sorted(),
            ["00000000-1000.pcm", "00000001-5000.pcm"])
    }

    func testLoudness() {
        XCTAssertEqual(CaptureSink.level(of: Data(count: 200)), 0)
        let loud = Data((0..<100).flatMap { _ in [0xFF, 0x7F] as [UInt8] })
        XCTAssertEqual(CaptureSink.level(of: loud), 1, accuracy: 0.01)
    }

    func testTimesReadWell() {
        XCTAssertEqual(clockTime(65), "1:05")
        XCTAssertEqual(clockTime(3_845), "1:04:05")
    }
}
