#if os(iOS)
    import ForgeAppKit
    import ForgeNative
    import ForgeUI
    import SwiftUI

    struct RecordView: View {
        @Bindable var model: RecorderModel

        var body: some View {
            NavigationStack {
                VStack(spacing: 24) {
                    Spacer()
                    status
                    Text(clockTime(model.elapsed))
                        .font(.system(.largeTitle, design: .rounded, weight: .semibold))
                        .monospacedDigit()
                        .accessibilityLabel("Recorded")
                        .accessibilityValue(spokenTime(model.elapsed))
                        .accessibilityIdentifier("record.elapsed")
                    LevelMeter(level: model.state == .recording ? model.level : 0)
                        .frame(height: 12)
                        .padding(.horizontal, 48)
                    Spacer()
                    controls
                    Text("Only record people who have agreed to it.")
                        .font(.footnote)
                        .foregroundStyle(.secondary)
                        .multilineTextAlignment(.center)
                }
                .padding()
                .frame(maxWidth: .infinity)
                .navigationTitle("Echo")
            }
            .forgeAlert($model.alert) { action in
                switch action {
                case .openSettings: ForgePermissions.openSettings()
                }
            }
            .sensoryFeedback(.impact, trigger: model.isActive)
        }

        @ViewBuilder private var status: some View {
            switch model.state {
            case .idle, .starting:
                Label("Ready to Record", systemImage: "mic")
                    .foregroundStyle(.secondary)
                    .accessibilityIdentifier("record.status")
            case .recording:
                Label("Recording", systemImage: "record.circle.fill")
                    .foregroundStyle(.red)
                    .symbolEffect(.pulse)
                    .font(.headline)
                    .accessibilityIdentifier("record.status")
            case .paused:
                Label("Paused", systemImage: "pause.circle.fill")
                    .font(.headline)
                    .accessibilityIdentifier("record.status")
            case .interrupted:
                VStack(spacing: 4) {
                    Label("Not Recording", systemImage: "exclamationmark.triangle.fill")
                        .foregroundStyle(.orange)
                        .font(.headline)
                    Text("Something else is using the microphone. Echo carries on when it's free.")
                        .font(.subheadline)
                        .foregroundStyle(.secondary)
                        .multilineTextAlignment(.center)
                }
                .accessibilityElement(children: .combine)
                .accessibilityIdentifier("record.status")
            case .stopping:
                Label("Saving", systemImage: "tray.and.arrow.down")
                    .foregroundStyle(.secondary)
                    .accessibilityIdentifier("record.status")
            }
        }

        @ViewBuilder private var controls: some View {
            if model.isActive, model.state != .starting {
                VStack(spacing: 12) {
                    if model.state == .recording {
                        Button("Pause") { Task { await model.pause() } }
                            .buttonStyle(.forge(.secondary, expands: true))
                            .accessibilityIdentifier("record.pause")
                    } else {
                        Button("Resume") { Task { await model.resume() } }
                            .buttonStyle(.forge(.secondary, expands: true))
                            .accessibilityIdentifier("record.resume")
                    }
                    Button("Stop") { Task { await model.stop() } }
                        .buttonStyle(.forge(.destructive, expands: true))
                        .accessibilityIdentifier("record.stop")
                }
                .disabled(model.state == .stopping)
            } else {
                Button("Record") { Task { await model.start() } }
                    .buttonStyle(.forge(.primary, expands: true))
                    .disabled(model.state == .starting)
                    .accessibilityIdentifier("record.start")
            }
        }
    }

    private struct LevelMeter: View {
        let level: Float

        var body: some View {
            GeometryReader { space in
                Capsule()
                    .fill(.quaternary)
                    .overlay(alignment: .leading) {
                        Capsule()
                            .fill(.red)
                            .frame(width: space.size.width * CGFloat(level))
                    }
                    .clipShape(Capsule())
            }
            .animation(.linear(duration: 0.1), value: level)
            .accessibilityHidden(true)
        }
    }
#endif
