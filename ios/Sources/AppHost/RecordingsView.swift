#if os(iOS)
    @preconcurrency import EchoFFI
    import ForgeAppKit
    import ForgeUI
    import SwiftUI

    struct RecordingsView: View {
        @Bindable var model: LibraryModel
        let isRecording: Bool

        var body: some View {
            NavigationStack {
                List(model.recordings) { recording in
                    NavigationLink(value: recording.id) {
                        RecordingRow(recording: recording)
                    }
                    .accessibilityIdentifier("recordings.row")
                    .swipeActions {
                        Button("Delete", systemImage: "trash", role: .destructive) {
                            model.askToDelete(recording)
                        }
                        .accessibilityIdentifier("recordings.delete")
                    }
                }
                .overlay {
                    if model.recordings.isEmpty {
                        ForgeStateView.empty(
                            "No Recordings", systemImage: "waveform",
                            description: "Recordings you make are kept on this iPhone.")
                    }
                }
                .navigationTitle("Recordings")
                .navigationDestination(for: String.self) { id in
                    RecordingDetailView(model: model, id: id, isRecording: isRecording)
                }
            }
            .forgeAlert($model.alert) { action in Task { await model.handle(action) } }
        }
    }

    private struct RecordingRow: View {
        let recording: Recording

        var body: some View {
            VStack(alignment: .leading, spacing: 2) {
                Text(recording.startedAt, format: .dateTime.weekday().day().month().hour().minute())
                    .font(.headline)
                HStack {
                    Text(clockTime(recording.duration))
                        .monospacedDigit()
                        .accessibilityLabel(spokenTime(recording.duration))
                    if recording.state == .recovered {
                        Label("Recovered", systemImage: "arrow.counterclockwise")
                    }
                }
                .font(.subheadline)
                .foregroundStyle(.secondary)
            }
            .accessibilityElement(children: .combine)
        }
    }

    struct RecordingDetailView: View {
        let model: LibraryModel
        let id: String
        /// Playing would take the audio session from a recording.
        let isRecording: Bool

        @State private var player = Player()
        @State private var report: RecordingReport?
        @State private var file: URL?
        @State private var isPreparing = false
        @State private var failure: ForgeFailure?

        var body: some View {
            if let recording = model.recordings.first(where: { $0.id == id }) {
                detail(recording)
            } else {
                ForgeStateView.empty("Recording Deleted", systemImage: "trash")
            }
        }

        private func detail(_ recording: Recording) -> some View {
            List {
                Section { playback(recording) } footer: {
                    if isRecording { Text("Stop recording to play this.") }
                }
                if recording.state == .recovered {
                    Section {
                        Label(
                            "Echo closed while this was recording. Everything up to then was kept.",
                            systemImage: "arrow.counterclockwise")
                    }
                }
                if let report { completeness(report) }
            }
            .navigationTitle(Text(recording.startedAt, format: .dateTime.day().month().hour().minute()))
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                if let file {
                    ShareLink(item: file)
                        .accessibilityIdentifier("recording.share")
                }
            }
            .task { report = await model.report(id) }
            .onChange(of: isRecording) { _, recording in if recording { player.close() } }
            .onDisappear { player.close() }
            .forgeAlert(failure: $failure)
        }

        private func playback(_ recording: Recording) -> some View {
            VStack(spacing: 12) {
                Slider(
                    value: Binding(get: { player.position }, set: { player.seek(to: $0) }),
                    in: 0...max(recording.duration, 1)
                )
                .disabled(!player.isLoaded)
                .accessibilityLabel("Position")
                .accessibilityValue(spokenTime(player.position))
                .accessibilityIdentifier("recording.position")
                HStack {
                    Text(clockTime(player.position))
                    Spacer()
                    Text(clockTime(recording.duration))
                }
                .font(.caption)
                .monospacedDigit()
                .foregroundStyle(.secondary)
                .accessibilityHidden(true)
                ForgeButton(player.isPlaying ? "Pause" : "Play", isWorking: isPreparing) {
                    Task { await toggle() }
                }
                .buttonStyle(.forge(.primary, expands: true))
                .disabled(isRecording)
                .accessibilityIdentifier("recording.play")
            }
            .padding(.vertical, 8)
        }

        private func completeness(_ report: RecordingReport) -> some View {
            Section("Check") {
                Text(report.summary)
                    .accessibilityIdentifier("recording.summary")
                LabeledContent("Recorded", value: milliseconds(report.recordedMs))
                    .accessibilityIdentifier("recording.recorded")
                LabeledContent("Start to end", value: milliseconds(report.spanMs))
                    .accessibilityIdentifier("recording.span")
                LabeledContent("Recorded while locked", value: milliseconds(report.recordedWhileLockedMs))
                    .accessibilityIdentifier("recording.locked")
                ForEach(report.gaps, id: \.startedAtMs) { gap in
                    LabeledContent(
                        "\(gap.reason.label) at \(clockTime(TimeInterval(gap.positionMs) / 1000))",
                        value: milliseconds(gap.lengthMs))
                }
            }
        }

        private func milliseconds(_ ms: Int64) -> String { spokenTime(TimeInterval(ms) / 1000) }

        private func toggle() async {
            if player.isPlaying { return player.pause() }
            do {
                if !player.isLoaded {
                    isPreparing = true
                    defer { isPreparing = false }
                    guard let url = await model.audioFile(id) else { return }
                    file = url
                    try player.load(url)
                }
                try player.play()
            } catch {
                ForgeLog("Player").warn("could not play: \(error)")
                failure = ForgeFailure(title: "Couldn't Play", message: "This recording couldn't be played.")
            }
        }
    }
#endif
