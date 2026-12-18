import AppKit
import UserNotifications

/// Posts "Claude Code is using “Ubuntu”" notifications. Authorization is requested the
/// first time a notification is actually needed, never at launch.
@MainActor
final class NotificationService: NSObject {
    /// UNUserNotificationCenter needs a real app bundle; it traps in a bare executable.
    let isAvailable: Bool
    private(set) var authorization: UNAuthorizationStatus = .notDetermined

    /// Called with the VM uuid when the user clicks a notification.
    var onOpenVM: ((String?) -> Void)?

    override init() {
        isAvailable = Bundle.main.bundleIdentifier != nil && Bundle.main.bundleURL.pathExtension == "app"
            && !LaunchOptions.current.suppressNotifications
        super.init()
    }

    func install() {
        guard isAvailable else { return }
        UNUserNotificationCenter.current().delegate = self
        Task { await refreshAuthorization() }
    }

    func refreshAuthorization() async {
        guard isAvailable else { return }
        let settings = await UNUserNotificationCenter.current().notificationSettings()
        authorization = settings.authorizationStatus
    }

    /// Notifies that an agent session started using a VM.
    func notifyAgentStarted(_ event: ActivityEvent, vmName: String, agents: [AgentInfo]) async {
        guard isAvailable, event.isAgent else { return }
        let center = UNUserNotificationCenter.current()
        await refreshAuthorization()
        if authorization == .notDetermined {
            let granted = (try? await center.requestAuthorization(options: [.alert, .sound])) ?? false
            await refreshAuthorization()
            guard granted else { return }
        }
        guard authorization == .authorized || authorization == .provisional else { return }

        let content = UNMutableNotificationContent()
        content.title = Self.title(for: event, vmName: vmName, agents: agents)
        content.body = Self.body(for: event, agents: agents)
        if let vm = event.vm {
            content.threadIdentifier = VMKey.normalize(vm)
            content.userInfo = ["vm": vm]
        }
        let identifier = "agent-start." + event.session + "." + VMKey.normalize(event.vm ?? "none")
        try? await center.add(UNNotificationRequest(identifier: identifier, content: content, trigger: nil))
    }

    /// "Claude Code is using “Ubuntu”", "An agent is using “Ubuntu”",
    /// or "The agent inside “Ubuntu” started working".
    nonisolated static func title(for event: ActivityEvent, vmName: String, agents: [AgentInfo]) -> String {
        if event.isInsideVM {
            return "The agent inside “\(vmName)” started working"
        }
        let who = event.clientName(agents: agents) ?? "An agent"
        return "\(who) is using “\(vmName)”"
    }

    /// The first thing it did; for an agent inside the VM, prefixed with which agent it is.
    nonisolated static func body(for event: ActivityEvent, agents: [AgentInfo]) -> String {
        let what = event.summary.isEmpty ? event.action : event.summary
        if event.isInsideVM, let name = event.clientName(agents: agents) {
            return "\(name): \(what)"
        }
        return what
    }

    /// Opens System Settings › Notifications for this app.
    static func openSystemSettings() {
        let bundleID = Bundle.main.bundleIdentifier ?? ""
        let candidates = [
            "x-apple.systempreferences:com.apple.Notifications-Settings.extension?id=\(bundleID)",
            "x-apple.systempreferences:com.apple.preference.notifications",
        ]
        for candidate in candidates {
            if let url = URL(string: candidate), NSWorkspace.shared.open(url) { return }
        }
    }
}

extension NotificationService: UNUserNotificationCenterDelegate {
    nonisolated func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        willPresent notification: UNNotification
    ) async -> UNNotificationPresentationOptions {
        [.banner, .list]
    }

    nonisolated func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        didReceive response: UNNotificationResponse
    ) async {
        let vm = response.notification.request.content.userInfo["vm"] as? String
        await MainActor.run {
            self.onOpenVM?(vm)
        }
    }
}
