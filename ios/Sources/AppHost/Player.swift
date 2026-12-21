#if os(iOS)
    import AVFAudio
    import EchoFFI
    import Foundation
    import Observation

    /// Plays one file.
    @Observable
    @MainActor
    final class Player {
        private(set) var isPlaying = false
        private(set) var position: TimeInterval = 0
        private(set) var duration: TimeInterval = 0
        var isLoaded: Bool { duration > 0 }

        @ObservationIgnored private var player: AVAudioPlayer?
        @ObservationIgnored private var ticker: Task<Void, Never>?

        func load(_ url: URL) throws {
            let player = try AVAudioPlayer(contentsOf: url)
            player.prepareToPlay()
            self.player = player
            duration = player.duration
        }

        func play() throws {
            guard let player else { return }
            try ForgeAudioSession.activate(.playback)
            isPlaying = player.play()
            ticker?.cancel()
            ticker = Task { [weak self] in
                while !Task.isCancelled {
                    try? await Task.sleep(for: .milliseconds(200))
                    guard let self, let player = self.player else { return }
                    position = player.currentTime
                    // The end, a call or unplugged headphones stop it.
                    if !player.isPlaying {
                        isPlaying = false
                        return
                    }
                }
            }
        }

        func pause() {
            player?.pause()
            position = player?.currentTime ?? 0
            isPlaying = false
            ticker?.cancel()
        }

        func seek(to seconds: TimeInterval) {
            player?.currentTime = min(max(0, seconds), duration)
            position = player?.currentTime ?? 0
        }

        func close() {
            guard player != nil else { return }
            ticker?.cancel()
            player?.stop()
            player = nil
            isPlaying = false
            position = 0
            duration = 0
            ForgeAudioSession.deactivate()
        }
    }
#endif
