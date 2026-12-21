@preconcurrency import EchoFFI
import ForgeAppKit
@preconcurrency import ForgeKit
import ForgeUI
import SwiftUI

/// The app's root. `ForgeRoot` waits for the Rust core to open, or shows a
/// recovery screen.
public struct ContentView: View {
    private let host: ForgeHost<EchoCore>

    public init(host: ForgeHost<EchoCore>) {
        self.host = host
    }

    public var body: some View {
        ForgeRoot(host) { core in
            EchoTabs(core: core, host: host)
        }
        .forgeTheme(.standard)
    }
}

/// Owns the models for as long as the core is open.
private struct EchoTabs: View {
    let host: ForgeHost<EchoCore>
    #if os(iOS)
        @State private var recorder: RecorderModel
    #endif
    @State private var library: LibraryModel

    init(core: EchoCore, host: ForgeHost<EchoCore>) {
        self.host = host
        _library = State(initialValue: LibraryModel(core: core))
        #if os(iOS)
            _recorder = State(initialValue: SharedRecorder.model(core: core, host: host))
        #endif
    }

    var body: some View {
        #if os(iOS)
            TabView {
                RecordView(model: recorder)
                    .tabItem { Label("Record", systemImage: "mic") }
                RecordingsView(model: library, isRecording: recorder.isActive)
                    .tabItem { Label("Recordings", systemImage: "list.bullet") }
                    .badge(recorder.isActive ? Text("Rec") : nil)
            }
            .onChange(of: host.changes) { library.reload() }
        #else
            ForgeStateView.empty("Echo Records on iPhone", systemImage: "iphone")
        #endif
    }
}

#if os(iOS)
    /// One recorder for the life of the process, so SwiftUI rebuilding a view
    /// can never make a second one or end a recording.
    @MainActor
    private enum SharedRecorder {
        private static var current: (core: EchoCore, model: RecorderModel)?

        static func model(core: EchoCore, host: ForgeHost<EchoCore>) -> RecorderModel {
            if let current, current.core === core { return current.model }
            let model = RecorderModel(core: core, source: Microphone(), alerts: .notifications)
            model.follow(host)
            current = (core, model)
            return model
        }
    }
#endif
