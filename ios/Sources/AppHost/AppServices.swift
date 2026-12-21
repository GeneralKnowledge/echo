@preconcurrency import EchoFFI
@preconcurrency import ForgeNative
import SwiftUI

/// The native services Echo uses. The app's entry point installs them once.
public enum AppServices {
    @MainActor
    public static func install() {
        ForgeServices.install()
    }
}

extension RecorderAlerts {
    private static let id = "recording-stopped"

    /// Local notifications, for when the app isn't on screen.
    static let notifications = RecorderAlerts(
        prepare: {
            #if os(iOS)
                _ = await ForgePermissions.shared.request(permission: .notifications)
            #endif
        },
        recordingStopped: {
            #if os(iOS)
                let notification = LocalNotification(
                    id: id, title: "Echo stopped recording",
                    body: "Something else is using the microphone, or the iPhone is full. Open Echo to carry on.",
                    subtitle: nil, threadId: nil, deepLink: nil, trigger: .now, category: nil)
                do {
                    try await UserNotificationsNotifier.shared.schedule(notification: notification)
                } catch {
                    ForgeLog("Recorder").warn("could not notify: \(error)")
                }
            #endif
        },
        clear: {
            #if os(iOS)
                UserNotificationsNotifier.shared.cancel(id: id)
            #endif
        })
}
