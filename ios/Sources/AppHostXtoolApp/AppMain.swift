import EchoApp
import SwiftUI
import ForgeUI

// The xtool entry point. AppHostLauncher is the same app for `swift run` and the Xcode project.
@main
struct ForgeAppXtool: App {
    /// Owns the Rust core for the life of the process (EchoApp.swift).
    @State private var host = makeAppHost()

    init() {
        // Keychain, directories, notifications, permissions and deep links
        // for the Rust core (docs/native-services.md).
        AppServices.install()
        // Reports the application lifecycle to Rust: on-screen work stops in
        // the background, and the screens re-read on the way back.
        #if canImport(UIKit)
        ForgeLifecycle.attach(host)
        #endif
    }

    var body: some Scene {
        WindowGroup {
            ContentView(host: host)
                .receivesDeepLinks()
                .forgeLaunchAppearance()
        }
    }
}
