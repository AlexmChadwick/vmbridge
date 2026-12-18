import Foundation

/// `ControlAPI` over HTTP to the daemon on `127.0.0.1:<port>/api`, authenticated with
/// the `control_token` from daemon.json.
final class HTTPControlClient: ControlAPI {
    let port: Int
    private let token: String
    private let session: URLSession

    /// Quick reads (status, activity, lists).
    static let shortTimeout: TimeInterval = 15
    /// Screen frames are polled every second; a stale request should give up quickly.
    static let screenTimeout: TimeInterval = 8
    /// Power, snapshots, guest setup and diagnostics can legitimately take minutes.
    static let longTimeout: TimeInterval = 600

    init(port: Int, token: String, session: URLSession = HTTPControlClient.makeSession()) {
        self.port = port
        self.token = token
        self.session = session
    }

    static func makeSession(configuration: URLSessionConfiguration = .ephemeral) -> URLSession {
        let configuration = configuration
        configuration.timeoutIntervalForRequest = shortTimeout
        configuration.timeoutIntervalForResource = longTimeout
        configuration.requestCachePolicy = .reloadIgnoringLocalCacheData
        configuration.urlCache = nil
        configuration.httpCookieStorage = nil
        configuration.httpShouldSetCookies = false
        configuration.waitsForConnectivity = false
        // Loopback only: never send the control token through a configured proxy.
        configuration.connectionProxyDictionary = [
            kCFNetworkProxiesHTTPEnable as String: false,
            kCFNetworkProxiesHTTPSEnable as String: false,
        ]
        return URLSession(configuration: configuration)
    }

    // MARK: ControlAPI

    func status() async throws -> StatusResponse {
        try await json(.get, ["status"])
    }

    func updatePolicy(_ patch: PolicyPatch) async throws -> Policy {
        try await json(.post, ["policy"], body: patch)
    }

    func updateAgent(vm: String, _ patch: VmAgentPatch) async throws -> VmAgent {
        try await json(.post, ["vms", vm, "agent"], body: patch)
    }

    func power(vm: String, action: PowerAction) async throws -> ActionResult {
        try checked(await json(.post, ["vms", vm, "power"], body: ["action": action.rawValue], timeout: Self.longTimeout))
    }

    func screen(vm: String, maxWidth: Int, format: ScreenFormat) async throws -> Data {
        let request = makeRequest(
            .get, ["vms", vm, "screen"],
            query: [("max_width", String(maxWidth)), ("format", format.rawValue)],
            accept: "image/*",
            timeout: Self.screenTimeout
        )
        let (data, response) = try await send(request)
        let type = response.value(forHTTPHeaderField: "Content-Type")?.lowercased() ?? ""
        guard type.isEmpty || type.hasPrefix("image/") || type.hasPrefix("application/octet-stream") else {
            throw ControlAPIError.badResponse("expected an image, got \(type)")
        }
        return data
    }

    func snapshots(vm: String) async throws -> [VMSnapshot] {
        let list: LossyArray<VMSnapshot> = try await json(.get, ["vms", vm, "snapshots"])
        return list.elements
    }

    func createSnapshot(vm: String, name: String, description: String?) async throws -> ActionResult {
        var body = ["name": name]
        if let description, !description.isEmpty { body["description"] = description }
        return try checked(await json(.post, ["vms", vm, "snapshots"], body: body, timeout: Self.longTimeout))
    }

    func revertSnapshot(vm: String, id: String) async throws -> ActionResult {
        try checked(await json(.post, ["vms", vm, "snapshots", id, "revert"], body: EmptyBody(), timeout: Self.longTimeout))
    }

    func deleteSnapshot(vm: String, id: String) async throws -> ActionResult {
        try checked(await json(.delete, ["vms", vm, "snapshots", id], timeout: Self.longTimeout))
    }

    func inside(vm: String) async throws -> InsideInfo {
        try await json(.get, ["vms", vm, "inside"])
    }

    func rotateInsideToken(vm: String) async throws -> InsideInfo {
        try await json(.post, ["vms", vm, "inside", "rotate"], body: EmptyBody())
    }

    func setUpInside(vm: String, agent: String) async throws -> SetupResult {
        let body = try JSONEncoder().encode(["agent": agent])
        let request = makeRequest(.post, ["vms", vm, "inside", "setup"], body: body, timeout: Self.longTimeout)
        do {
            return try decode(SetupResult.self, from: try await sendAllowingFailure(request).0)
        } catch let failure as HTTPFailure {
            // A failed setup answers 500 with the same {ok, message, log} body; keep its log.
            if let result = try? JSONDecoder().decode(SetupResult.self, from: failure.body),
               result.message != nil || result.log != nil {
                return result
            }
            throw failure.apiError
        }
    }

    func password(vm: String) async throws -> PasswordInfo {
        try await json(.get, ["vms", vm, "password"])
    }

    func setPassword(vm: String, user: String, password: String) async throws -> PasswordInfo {
        try await json(.post, ["vms", vm, "password"], body: ["user": user, "password": password])
    }

    func removePassword(vm: String) async throws -> PasswordInfo {
        try await json(.delete, ["vms", vm, "password"])
    }

    func activity(limit: Int?, vm: String?, after: String?) async throws -> [ActivityEvent] {
        var query: [(String, String)] = []
        if let limit { query.append(("limit", String(limit))) }
        if let vm { query.append(("vm", vm)) }
        if let after { query.append(("after", after)) }
        let response: ActivityResponse = try await json(.get, ["activity"], query: query)
        return response.events
    }

    func agents() async throws -> [AgentInfo] {
        let list: LossyArray<AgentInfo> = try await json(.get, ["agents"])
        return list.elements
    }

    func connectAgent(id: String) async throws -> ActionResult {
        try checked(await json(.post, ["agents", id, "connect"], body: EmptyBody(), timeout: Self.longTimeout))
    }

    func disconnectAgent(id: String) async throws -> ActionResult {
        try checked(await json(.post, ["agents", id, "disconnect"], body: EmptyBody(), timeout: Self.longTimeout))
    }

    func doctor(vm: String?) async throws -> DoctorReport {
        var query: [(String, String)] = []
        if let vm { query.append(("vm", vm)) }
        return try await json(.get, ["doctor"], query: query, timeout: Self.longTimeout)
    }

    // MARK: Plumbing

    enum Method: String {
        case get = "GET", post = "POST", delete = "DELETE"
    }

    private struct EmptyBody: Encodable {}

    /// Builds the request for `/api/<segments…>`. Each segment is percent-encoded on its own,
    /// so UUIDs with `{}` braces or other reserved characters survive intact.
    func makeRequest(
        _ method: Method,
        _ segments: [String],
        query: [(String, String)] = [],
        body: Data? = nil,
        accept: String = "application/json",
        timeout: TimeInterval? = nil
    ) -> URLRequest {
        var components = URLComponents()
        components.scheme = "http"
        components.host = "127.0.0.1"
        components.port = port
        components.percentEncodedPath = "/api/" + segments.map(Self.percentEncode).joined(separator: "/")
        if !query.isEmpty {
            components.percentEncodedQuery = query
                .map { Self.percentEncode($0.0) + "=" + Self.percentEncode($0.1) }
                .joined(separator: "&")
        }
        var request = URLRequest(url: components.url!)
        request.httpMethod = method.rawValue
        request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        request.setValue(accept, forHTTPHeaderField: "Accept")
        if let body {
            request.httpBody = body
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        }
        request.timeoutInterval = timeout ?? Self.shortTimeout
        return request
    }

    /// RFC 3986 unreserved characters pass through; everything else is %-encoded
    /// (including `+`, which some servers would otherwise read as a space).
    static func percentEncode(_ value: String) -> String {
        var allowed = CharacterSet(charactersIn: "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
        allowed.insert(charactersIn: "-._~")
        return value.addingPercentEncoding(withAllowedCharacters: allowed) ?? value
    }

    private func json<Response: Decodable>(
        _ method: Method,
        _ segments: [String],
        query: [(String, String)] = [],
        timeout: TimeInterval? = nil
    ) async throws -> Response {
        let request = makeRequest(method, segments, query: query, timeout: timeout)
        return try decode(Response.self, from: try await send(request).0)
    }

    private func json<Body: Encodable, Response: Decodable>(
        _ method: Method,
        _ segments: [String],
        query: [(String, String)] = [],
        body: Body,
        timeout: TimeInterval? = nil
    ) async throws -> Response {
        let data: Data
        do {
            data = try JSONEncoder().encode(body)
        } catch {
            throw ControlAPIError.badResponse("could not encode the request: \(error.localizedDescription)")
        }
        let request = makeRequest(method, segments, query: query, body: data, timeout: timeout)
        return try decode(Response.self, from: try await send(request).0)
    }

    private func checked(_ result: ActionResult) throws -> ActionResult {
        guard result.ok else { throw ControlAPIError.actionFailed(result.message) }
        return result
    }

    private func decode<T: Decodable>(_ type: T.Type, from data: Data) throws -> T {
        do {
            return try JSONDecoder().decode(T.self, from: data)
        } catch let error as DecodingError {
            throw ControlAPIError.badResponse(Self.describe(error))
        } catch {
            throw ControlAPIError.badResponse(error.localizedDescription)
        }
    }

    /// A non-2xx answer, with its body for endpoints that put a result in it.
    struct HTTPFailure: Error {
        let status: Int
        let body: Data

        var apiError: ControlAPIError {
            let message = (try? JSONDecoder().decode(APIErrorBody.self, from: body))?.error
            switch status {
            case 401, 403: return .unauthorized(message)
            case 404: return .notFound(message)
            case 409: return .conflict(message)
            default: return .server(status: status, message: message)
            }
        }
    }

    private func send(_ request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        do {
            return try await sendAllowingFailure(request)
        } catch let failure as HTTPFailure {
            throw failure.apiError
        }
    }

    /// Like `send`, but non-2xx statuses throw `HTTPFailure` (with the body) for the caller to map.
    private func sendAllowingFailure(_ request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        let method = request.httpMethod ?? "GET"
        let path = request.url?.path ?? "?"
        if method == "GET" {
            AppLog.http.debug("GET \(path, privacy: .public)")
        } else {
            AppLog.http.notice("\(method, privacy: .public) \(path, privacy: .public)")
        }
        let data: Data
        let response: URLResponse
        do {
            (data, response) = try await session.data(for: request)
        } catch {
            if error.isCancellation { throw CancellationError() }
            if let urlError = error as? URLError {
                throw ControlAPIError.unreachable(Self.describe(urlError))
            }
            throw ControlAPIError.unreachable(error.localizedDescription)
        }
        guard let http = response as? HTTPURLResponse else {
            throw ControlAPIError.badResponse("not an HTTP response")
        }
        guard (200..<300).contains(http.statusCode) else {
            throw HTTPFailure(status: http.statusCode, body: data)
        }
        return (data, http)
    }

    private static func describe(_ error: URLError) -> String {
        switch error.code {
        case .cannotConnectToHost, .cannotFindHost:
            return "Nothing is listening on the daemon’s port."
        case .timedOut:
            return "The request timed out."
        case .networkConnectionLost:
            return "The connection was dropped."
        default:
            return error.localizedDescription
        }
    }

    private static func describe(_ error: DecodingError) -> String {
        func path(_ context: DecodingError.Context) -> String {
            let keys = context.codingPath.map { $0.intValue.map { "[\($0)]" } ?? $0.stringValue }
            return keys.isEmpty ? "top level" : keys.joined(separator: ".")
        }
        switch error {
        case .keyNotFound(let key, let context):
            return "missing “\(key.stringValue)” at \(path(context))"
        case .typeMismatch(_, let context), .valueNotFound(_, let context):
            return "unexpected value at \(path(context))"
        case .dataCorrupted(let context):
            return context.debugDescription
        @unknown default:
            return "unreadable JSON"
        }
    }
}
