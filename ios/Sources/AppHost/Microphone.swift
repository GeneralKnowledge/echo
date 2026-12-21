#if os(iOS)
    import AVFAudio
    import UIKit

    /// The iPhone's microphone, set up to keep recording with the screen
    /// locked or another app open (with the `audio` background mode in
    /// forge.toml).
    @MainActor
    public final class Microphone: AudioSource {
        public let sampleRate: UInt32 = 48_000
        public let channels: UInt32 = 1
        public var onEvent: ((AudioSourceEvent) -> Void)?

        private var engine: AVAudioEngine?
        private var observers: [NSObjectProtocol] = []

        public init() {
            observe()
        }

        public func requestAccess() async -> Bool {
            await AVAudioApplication.requestRecordPermission()
        }

        public func start(deliver: @escaping @Sendable (Data, Int64) -> Void) throws {
            stop(releasing: false)
            let session = AVAudioSession.sharedInstance()
            // Mixing lets other apps play sound without ending the recording,
            // and lets Echo take the microphone back from the background.
            try session.setCategory(
                .playAndRecord, mode: .default,
                options: [.mixWithOthers, .defaultToSpeaker, .allowBluetoothA2DP])
            try? session.setPreferredSampleRate(Double(sampleRate))
            // A ringing phone shows a banner and doesn't stop the recording.
            // Answering does.
            try? session.setPrefersNoInterruptionsFromSystemAlerts(true)
            try session.setActive(true)

            // A new engine each time: an old one keeps the format of a
            // microphone that may have gone.
            let engine = AVAudioEngine()
            try Self.tap(engine, sampleRate: Double(sampleRate), channels: channels, deliver: deliver)
            engine.prepare()
            try engine.start()
            self.engine = engine
        }

        public func stop(releasing: Bool) {
            if let engine {
                engine.inputNode.removeTap(onBus: 0)
                engine.stop()
            }
            engine = nil
            if releasing {
                try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
            }
        }

        /// Not on the main actor, because the tap runs on an audio thread and
        /// a closure made on the main actor would trap there.
        private nonisolated static func tap(
            _ engine: AVAudioEngine, sampleRate: Double, channels: UInt32,
            deliver: @escaping @Sendable (Data, Int64) -> Void
        ) throws {
            let input = engine.inputNode
            let format = input.outputFormat(forBus: 0)
            let converter = try SampleConverter(from: format, sampleRate: sampleRate, channels: channels)
            input.installTap(onBus: 0, bufferSize: 4_800, format: format) { buffer, time in
                guard let samples = converter.convert(buffer) else { return }
                deliver(samples, unixMs(of: time, frames: buffer.frameLength, rate: format.sampleRate))
            }
        }

        private nonisolated static func unixMs(
            of time: AVAudioTime, frames: AVAudioFrameCount, rate: Double
        ) -> Int64 {
            let age = time.isHostTimeValid
                ? AVAudioTime.seconds(forHostTime: mach_absolute_time()) - AVAudioTime.seconds(forHostTime: time.hostTime)
                : Double(frames) / rate
            return Int64(((Date().timeIntervalSince1970 - age) * 1000).rounded())
        }

        // MARK: What iOS reports

        private func observe() {
            on(AVAudioSession.interruptionNotification) { note in
                let info = note.userInfo ?? [:]
                switch (info[AVAudioSessionInterruptionTypeKey] as? UInt)
                    .flatMap(AVAudioSession.InterruptionType.init(rawValue:))
                {
                case .began: return .interrupted
                // Resume whatever iOS advises: the person asked for a
                // recording and hasn't stopped it.
                case .ended: return .interruptionEnded
                default: return nil
                }
            }
            on(.AVAudioEngineConfigurationChange) { note in
                // iOS stops the engine when it has to be set up again.
                (note.object as? AVAudioEngine)?.isRunning == false ? .needsRestart : nil
            }
            on(AVAudioSession.mediaServicesWereResetNotification) { _ in .needsRestart }
            // Posted when a phone with a passcode locks, about ten seconds
            // after the screen goes off.
            on(UIApplication.protectedDataWillBecomeUnavailableNotification) { _ in .phoneLocked }
            on(UIApplication.protectedDataDidBecomeAvailableNotification) { _ in .phoneUnlocked }
        }

        private func on(
            _ name: Notification.Name, _ event: @escaping @Sendable (Notification) -> AudioSourceEvent?
        ) {
            observers.append(NotificationCenter.default.addObserver(forName: name, object: nil, queue: .main) {
                [weak self] note in
                // Another engine in the app can post this too.
                let engine = (note.object as? AVAudioEngine).map(ObjectIdentifier.init)
                guard let event = event(note) else { return }
                MainActor.assumeIsolated {
                    guard let self else { return }
                    if let engine, engine != self.engine.map(ObjectIdentifier.init) { return }
                    self.onEvent?(event)
                }
            })
        }
    }

    /// Turns whatever the microphone gives into signed 16-bit samples at one
    /// rate. Used by one tap at a time.
    private final class SampleConverter: @unchecked Sendable {
        struct Unsupported: Error {}

        private let converter: AVAudioConverter
        private let output: AVAudioFormat

        init(from input: AVAudioFormat, sampleRate: Double, channels: UInt32) throws {
            // The rate is 0 when there is no microphone to use.
            guard input.sampleRate > 0, input.channelCount > 0,
                let output = AVAudioFormat(
                    commonFormat: .pcmFormatInt16, sampleRate: sampleRate, channels: channels, interleaved: true),
                let converter = AVAudioConverter(from: input, to: output)
            else { throw Unsupported() }
            converter.downmix = true
            self.converter = converter
            self.output = output
        }

        func convert(_ buffer: AVAudioPCMBuffer) -> Data? {
            let ratio = output.sampleRate / buffer.format.sampleRate
            let capacity = AVAudioFrameCount((Double(buffer.frameLength) * ratio).rounded(.up)) + 64
            guard let converted = AVAudioPCMBuffer(pcmFormat: output, frameCapacity: capacity) else { return nil }
            nonisolated(unsafe) var pending: AVAudioPCMBuffer? = buffer
            var error: NSError?
            let status = converter.convert(to: converted, error: &error) { _, inputStatus in
                // One buffer in, then "no more for now", which keeps the
                // converter ready for the next one.
                defer { pending = nil }
                inputStatus.pointee = pending == nil ? .noDataNow : .haveData
                return pending
            }
            guard status != .error, converted.frameLength > 0, let samples = converted.int16ChannelData else {
                return nil
            }
            // iPhones are little-endian, as the files are.
            return Data(
                bytes: samples[0],
                count: Int(converted.frameLength) * Int(output.streamDescription.pointee.mBytesPerFrame))
        }
    }
#endif
