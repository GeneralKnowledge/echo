@preconcurrency import EchoFFI
import ForgeAppKit
@preconcurrency import ForgeKit
import Foundation
import Observation

private let log = ForgeLog("Recorder")

/// Tells the person that recording stopped when they can't see the app.
public struct RecorderAlerts: Sendable {
    public var prepare: @MainActor () async -> Void
    public var recordingStopped: @MainActor () async -> Void
    public var clear: @MainActor () -> Void

    public init(
        prepare: @escaping @MainActor () async -> Void,
        recordingStopped: @escaping @MainActor () async -> Void,
        clear: @escaping @MainActor () -> Void
    ) {
        self.prepare = prepare
        self.recordingStopped = recordingStopped
        self.clear = clear
    }

    public static let none = RecorderAlerts(prepare: {}, recordingStopped: {}, clear: {})
}

/// Runs one recording at a time: starts and stops the source, keeps the
/// chunks flowing into Echo Core, and gets recording going again after iOS
/// interrupts it.
@Observable
@MainActor
public final class RecorderModel {
    public enum State: Equatable, Sendable {
        case idle
        case starting
        case recording
        case paused
        /// iOS took the microphone. Recording carries on when it can.
        case interrupted
        case stopping
    }

    public enum Action: Equatable, Sendable {
        case openSettings
    }

    public struct Timing: Sendable {
        /// How long a source may go quiet before it is restarted.
        public var stall: TimeInterval = 5
        /// How often, and how many times, to ask for the microphone back.
        public var retryDelay: Duration = .seconds(1)
        public var retries = 20

        public init() {}
    }

    public private(set) var state: State = .idle
    public private(set) var elapsed: TimeInterval = 0
    /// The microphone's loudness now, 0 to 1.
    public private(set) var level: Float = 0
    public var alert: ForgeAlert<Action>?

    public var isActive: Bool { state != .idle }

    private let core: EchoCore
    private let source: any AudioSource
    private let alerts: RecorderAlerts
    private let timing: Timing
    @ObservationIgnored private var capture: Capture?
    @ObservationIgnored private var ticker: Task<Void, Never>?
    @ObservationIgnored private var retry: Task<Void, Never>?
    @ObservationIgnored private var isOnScreen = true

    private struct Capture {
        let id: String
        let sink: CaptureSink
        let ingest: Task<Void, Never>
        var startedSource = Date()
    }

    public init(
        core: EchoCore, source: any AudioSource, alerts: RecorderAlerts = .none, timing: Timing = Timing()
    ) {
        self.core = core
        self.source = source
        self.alerts = alerts
        self.timing = timing
        source.onEvent = { [weak self] event in self?.handle(event) }
    }

    /// Follows the app on and off the screen.
    public func follow(_ host: ForgeHost<EchoCore>) {
        host.onBackground(self) { [weak self] in self?.isOnScreen = false }
        host.onResume(self) { [weak self] _ in
            guard let self else { return }
            isOnScreen = true
            // iOS doesn't promise to say when an interruption ends.
            if state == .interrupted { resumeAfterInterruption() }
        }
    }

    // MARK: What the person does

    public func start() async {
        guard state == .idle else { return }
        state = .starting
        guard await source.requestAccess() else {
            state = .idle
            alert = ForgeAlert(
                title: "Microphone Access Is Off",
                message: "Echo needs the microphone to record. You can turn it on in Settings.",
                buttons: [
                    ForgeAlertButton("Open Settings", action: .openSettings, identifier: "record.openSettings"),
                    .ok,
                ])
            return
        }
        do {
            let now = Date()
            let target = try await core.beginRecording(new: NewRecording(
                sampleRate: source.sampleRate,
                channels: source.channels,
                device: "iPhone",
                startedAtMs: now.unixMs,
                utcOffsetMinutes: Int32(TimeZone.current.secondsFromGMT(for: now) / 60)))
            capture = makeCapture(target)
        } catch {
            state = .idle
            show(error)
            return
        }
        elapsed = 0
        do {
            try startSource()
        } catch {
            log.error("the microphone did not start: \(error)")
            await finish()
            alert = .failure(ForgeFailure(
                title: "Couldn't Start Recording",
                message: "Another app may be using the microphone. Try again."))
            return
        }
        state = .recording
        startTicker()
        await alerts.prepare()
    }

    public func pause() async {
        guard state == .recording || state == .interrupted, let capture else { return }
        cancelRetry()
        state = .paused
        source.stop(releasing: true)
        await note(.paused)
        await capture.sink.flush()
        refresh()
    }

    /// Carries on after a pause, or asks for the microphone back at once
    /// after an interruption.
    public func resume() async {
        guard state == .paused || state == .interrupted else { return }
        let was = state
        cancelRetry()
        do {
            try startSource()
            state = .recording
            await note(was == .paused ? .resumed : .interruptionEnded)
        } catch {
            log.warn("the microphone did not come back: \(error)")
            alert = .failure(ForgeFailure(
                title: "Couldn't Resume",
                message: "Something else is using the microphone. Everything recorded so far is saved."))
        }
    }

    public func stop() async {
        guard state == .recording || state == .paused || state == .interrupted else { return }
        await finish()
    }

    // MARK: What iOS does

    private func handle(_ event: AudioSourceEvent) {
        switch event {
        case .phoneLocked:
            if capture != nil { Task { await note(.phoneLocked) } }
        case .phoneUnlocked:
            if capture != nil { Task { await note(.phoneUnlocked) } }
        case .interrupted:
            if state == .recording { interrupted() }
        case .interruptionEnded:
            if state == .interrupted { resumeAfterInterruption() }
        case .needsRestart:
            if state == .recording { restart() }
        }
    }

    private func interrupted() {
        guard let capture else { return }
        state = .interrupted
        source.stop(releasing: false)
        log.warn("interrupted")
        let atMs = Date().unixMs
        Task {
            await note(.interrupted, atMs: atMs)
            await capture.sink.flush()
            if !isOnScreen { await alerts.recordingStopped() }
        }
    }

    /// The microphone can take a few seconds to come free after a call.
    private func resumeAfterInterruption() {
        cancelRetry()
        retry = Task { [weak self, timing] in
            for attempt in 1...timing.retries {
                guard let self, !Task.isCancelled, state == .interrupted else { return }
                do {
                    try startSource()
                    state = .recording
                    log.info("recording again after \(attempt) attempts")
                    alerts.clear()
                    await note(.interruptionEnded)
                    return
                } catch {
                    log.warn("attempt \(attempt) to resume failed: \(error)")
                }
                try? await Task.sleep(for: timing.retryDelay)
            }
        }
    }

    /// The source stopped without an interruption.
    private func restart() {
        source.stop(releasing: false)
        do {
            try startSource()
            log.info("restarted the microphone")
            Task { await note(.restarted) }
        } catch {
            log.warn("the microphone did not restart: \(error)")
            interrupted()
            resumeAfterInterruption()
        }
    }

    // MARK: Private

    private func makeCapture(_ target: CaptureTarget) -> Capture {
        let sink = CaptureSink(target: target, sampleRate: source.sampleRate, channels: source.channels)
        let core = core
        let id = target.recordingId
        let ingest = Task {
            for await _ in sink.closedChunks {
                do {
                    _ = try await core.ingest(recordingId: id)
                } catch {
                    // The file is safe where it is. The next call takes it in.
                    log.error("a chunk was not taken in yet: \(error)")
                }
            }
        }
        return Capture(id: id, sink: sink, ingest: ingest)
    }

    private func startSource() throws {
        guard let sink = capture?.sink else { return }
        try source.start { samples, ms in sink.deliver(samples, capturedAtMs: ms) }
        capture?.startedSource = Date()
    }

    private func finish() async {
        guard let capture, state != .stopping else { return }
        cancelRetry()
        state = .stopping
        ticker?.cancel()
        ticker = nil
        source.stop(releasing: true)
        alerts.clear()
        await capture.sink.flush(ending: true)
        await capture.ingest.value
        do {
            _ = try await core.finishRecording(recordingId: capture.id)
        } catch {
            log.error("could not finish the recording: \(error)")
            alert = .failure(ForgeFailure(
                title: "Recording Not Finished",
                message: "The audio is still on this iPhone. Close Echo and open it again to finish saving it."))
        }
        self.capture = nil
        level = 0
        state = .idle
    }

    private func startTicker() {
        ticker?.cancel()
        ticker = Task { [weak self] in
            while !Task.isCancelled {
                guard let self else { return }
                tick()
                // Nobody sees the meter while the phone is locked.
                try? await Task.sleep(for: isOnScreen ? .milliseconds(100) : .seconds(1))
            }
        }
    }

    private func tick() {
        guard state == .recording, let capture else { return }
        let now = refresh()
        if now.failure != nil {
            log.error("could not write audio: \(now.failure ?? "")")
            Task {
                await finish()
                alert = .failure(ForgeFailure(
                    title: "Recording Stopped",
                    message: "Echo couldn't save any more audio. The iPhone may be out of space. Everything before that is saved."))
                if !isOnScreen { await alerts.recordingStopped() }
            }
            return
        }
        let heard = max(now.lastDelivery ?? .distantPast, capture.startedSource)
        if Date().timeIntervalSince(heard) > timing.stall { restart() }
    }

    @discardableResult
    private func refresh() -> CaptureSink.Snapshot {
        let now = capture?.sink.snapshot ?? CaptureSink.Snapshot()
        elapsed = TimeInterval(now.frames) / TimeInterval(source.sampleRate)
        level = now.level
        return now
    }

    private func note(_ event: CaptureEvent, atMs: Int64 = Date().unixMs) async {
        guard let id = capture?.id else { return }
        do {
            try await core.noteEvent(recordingId: id, event: event, atMs: atMs)
        } catch {
            log.warn("could not note \(event): \(error)")
        }
    }

    private func cancelRetry() {
        retry?.cancel()
        retry = nil
    }

    private func show(_ error: Error) {
        log.warn("\(error)")
        alert = .failure(error)
    }
}

extension Date {
    var unixMs: Int64 { Int64((timeIntervalSince1970 * 1000).rounded()) }
}
