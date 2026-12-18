import Foundation

/// The daemon's local control API (docs/CONTROL_API.md).
///
/// `HTTPControlClient` talks to the real daemon; `MockControlAPI` serves built-in sample
/// data for `--mock` and `--render-snapshots`. The app only ever sees this protocol.
protocol ControlAPI: Sendable {
    /// `GET /api/status`
    func status() async throws -> StatusResponse
    /// `POST /api/policy` with any subset of `Policy`.
    func updatePolicy(_ patch: PolicyPatch) async throws -> Policy
    /// `POST /api/vms/{uuid}/agent` with any subset of `VmAgent`.
    func updateAgent(vm: String, _ patch: VmAgentPatch) async throws -> VmAgent
    /// `POST /api/vms/{uuid}/power`
    func power(vm: String, action: PowerAction) async throws -> ActionResult
    /// `GET /api/vms/{uuid}/screen` — image bytes. Throws `.conflict` when the VM is not running.
    func screen(vm: String, maxWidth: Int, format: ScreenFormat) async throws -> Data
    /// `GET /api/vms/{uuid}/snapshots`
    func snapshots(vm: String) async throws -> [VMSnapshot]
    /// `POST /api/vms/{uuid}/snapshots`
    func createSnapshot(vm: String, name: String, description: String?) async throws -> ActionResult
    /// `POST /api/vms/{uuid}/snapshots/{id}/revert`
    func revertSnapshot(vm: String, id: String) async throws -> ActionResult
    /// `DELETE /api/vms/{uuid}/snapshots/{id}`
    func deleteSnapshot(vm: String, id: String) async throws -> ActionResult
    /// `GET /api/vms/{uuid}/inside`
    func inside(vm: String) async throws -> InsideInfo
    /// `POST /api/vms/{uuid}/inside/rotate`
    func rotateInsideToken(vm: String) async throws -> InsideInfo
    /// `POST /api/vms/{uuid}/inside/setup`
    func setUpInside(vm: String, agent: String) async throws -> SetupResult
    /// `GET /api/vms/{uuid}/password`
    func password(vm: String) async throws -> PasswordInfo
    /// `POST /api/vms/{uuid}/password`
    func setPassword(vm: String, user: String, password: String) async throws -> PasswordInfo
    /// `DELETE /api/vms/{uuid}/password`
    func removePassword(vm: String) async throws -> PasswordInfo
    /// `GET /api/activity` — events oldest first.
    func activity(limit: Int?, vm: String?, after: String?) async throws -> [ActivityEvent]
    /// `GET /api/agents`
    func agents() async throws -> [AgentInfo]
    /// `POST /api/agents/{id}/connect`
    func connectAgent(id: String) async throws -> ActionResult
    /// `POST /api/agents/{id}/disconnect`
    func disconnectAgent(id: String) async throws -> ActionResult
    /// `GET /api/doctor`
    func doctor(vm: String?) async throws -> DoctorReport
}

/// Everything that can go wrong talking to the daemon, phrased for people.
enum ControlAPIError: LocalizedError, Equatable, Sendable {
    /// Transport failure: the daemon is not listening, or the connection dropped.
    case unreachable(String)
    /// 401/403: the token was refused (the daemon probably restarted with a new one).
    case unauthorized(String?)
    /// 404: the endpoint or the VM does not exist.
    case notFound(String?)
    /// 409: e.g. the screen of a VM that is not running.
    case conflict(String?)
    /// Any other 4xx/5xx, with the daemon's `{"error"}` message when it sent one.
    case server(status: Int, message: String?)
    /// A 2xx response the app could not read.
    case badResponse(String)
    /// The daemon answered `{"ok": false, "message": …}`.
    case actionFailed(String?)

    var errorDescription: String? {
        switch self {
        case .unreachable(let detail):
            return "Couldn’t reach the VMBridge daemon. \(detail)"
        case .unauthorized(let message):
            return message ?? "The daemon didn’t accept this app’s access token. It may have restarted."
        case .notFound(let message):
            return message ?? "The daemon doesn’t know that item. It may have been removed."
        case .conflict(let message):
            return message ?? "That can’t be done in the VM’s current state."
        case .server(let status, let message):
            return message ?? "The daemon reported an error (HTTP \(status))."
        case .badResponse(let detail):
            return "The daemon sent a response this app couldn’t read (\(detail))."
        case .actionFailed(let message):
            return message ?? "The daemon couldn’t complete that action."
        }
    }

    /// True for failures that mean "the daemon is gone", as opposed to a refused request.
    var isConnectionFailure: Bool {
        switch self {
        case .unreachable, .unauthorized: return true
        default: return false
        }
    }
}

extension Error {
    /// True when the error only reports that the surrounding task was cancelled.
    var isCancellation: Bool {
        if self is CancellationError { return true }
        if let urlError = self as? URLError, urlError.code == .cancelled { return true }
        return false
    }

    /// The text to show for this error in the UI.
    var displayMessage: String {
        if let apiError = self as? ControlAPIError {
            return apiError.errorDescription ?? "Something went wrong."
        }
        return localizedDescription
    }
}
