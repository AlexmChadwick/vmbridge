import Foundation
import Testing
@testable import ParallelsProMCP

/// Intercepts the client's requests, records them, and answers with canned responses.
final class StubProtocol: URLProtocol, @unchecked Sendable {
    struct Recorded: Sendable {
        var method: String
        var path: String
        var query: String?
        var headers: [String: String]
        var body: Data?

        var json: [String: Any]? {
            body.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }
        }
    }

    struct Reply: Sendable {
        var status = 200
        var body = Data("{}".utf8)
        var contentType = "application/json"
    }

    private static let lock = NSLock()
    nonisolated(unsafe) private static var recorded: [Recorded] = []
    nonisolated(unsafe) private static var reply = Reply()

    static func prepare(_ reply: Reply) {
        lock.withLock {
            recorded = []
            self.reply = reply
        }
    }

    static var last: Recorded? { lock.withLock { recorded.last } }

    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    override func startLoading() {
        var body = request.httpBody
        if body == nil, let stream = request.httpBodyStream {
            stream.open()
            var data = Data()
            var buffer = [UInt8](repeating: 0, count: 4096)
            while stream.hasBytesAvailable {
                let count = stream.read(&buffer, maxLength: buffer.count)
                if count <= 0 { break }
                data.append(buffer, count: count)
            }
            stream.close()
            body = data
        }
        let url = request.url!
        let components = URLComponents(url: url, resolvingAgainstBaseURL: false)
        let entry = Recorded(
            method: request.httpMethod ?? "GET",
            path: components?.percentEncodedPath ?? url.path,
            query: components?.percentEncodedQuery,
            headers: request.allHTTPHeaderFields ?? [:],
            body: body
        )
        let reply = Self.lock.withLock {
            Self.recorded.append(entry)
            return Self.reply
        }
        let response = HTTPURLResponse(url: url, statusCode: reply.status, httpVersion: "HTTP/1.1",
                                       headerFields: ["Content-Type": reply.contentType])!
        client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: reply.body)
        client?.urlProtocolDidFinishLoading(self)
    }

    override func stopLoading() {}
}

/// Every endpoint against docs/CONTROL_API.md: method, path, query, auth and body.
@Suite("HTTP client", .serialized)
struct HTTPClientTests {
    let client: HTTPControlClient

    init() {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [StubProtocol.self]
        client = HTTPControlClient(port: 7865, token: "pmcpc_test", session: HTTPControlClient.makeSession(configuration: configuration))
    }

    private func reply(_ json: String, status: Int = 200) {
        StubProtocol.prepare(.init(status: status, body: Data(json.utf8)))
    }

    private var last: StubProtocol.Recorded { StubProtocol.last! }

    @Test("Status: GET /api/status with the bearer token")
    func status() async throws {
        reply(Fixtures.status)
        let status = try await client.status()
        #expect(status.vms.count == 3)
        #expect(last.method == "GET")
        #expect(last.path == "/api/status")
        #expect(last.headers["Authorization"] == "Bearer pmcpc_test")
        #expect(last.headers["Accept"] == "application/json")
    }

    @Test("Policy and per-VM agent settings")
    func settings() async throws {
        reply(#"{"agents_paused": true}"#)
        let policy = try await client.updatePolicy(PolicyPatch(agentsPaused: true))
        #expect(policy.agentsPaused)
        #expect(last.method == "POST")
        #expect(last.path == "/api/policy")
        #expect(last.headers["Content-Type"] == "application/json")
        #expect(last.json?.count == 1)
        #expect(last.json?["agents_paused"] as? Bool == true)

        reply(#"{"agent_control": false, "paused": false, "has_password": true, "signin_user": "alex"}"#)
        let agent = try await client.updateAgent(vm: "979cb31a", VmAgentPatch(agentControl: false))
        #expect(!agent.agentControl && agent.hasPassword && agent.signinUser == "alex")
        #expect(last.path == "/api/vms/979cb31a/agent")
        #expect(last.json?.keys.sorted() == ["agent_control"])
    }

    @Test("Power: POST {action}; ok:false and server errors surface their message")
    func power() async throws {
        reply(#"{"ok": true, "message": "Started"}"#)
        let result = try await client.power(vm: "vm1", action: .start)
        #expect(result.message == "Started")
        #expect(last.path == "/api/vms/vm1/power")
        #expect(last.json?["action"] as? String == "start")

        for action in PowerAction.allCases {
            reply(#"{"ok": true, "message": "x"}"#)
            _ = try await client.power(vm: "vm1", action: action)
            #expect(last.json?["action"] as? String == action.rawValue)
        }

        reply(#"{"ok": false, "message": "VM is locked"}"#)
        await #expect(throws: ControlAPIError.actionFailed("VM is locked")) { try await client.power(vm: "vm1", action: .stop) }

        reply(#"{"error": "prlctl failed"}"#, status: 500)
        await #expect(throws: ControlAPIError.server(status: 500, message: "prlctl failed")) {
            try await client.power(vm: "vm1", action: .stop)
        }
    }

    @Test("Screen: query parameters, image bytes, 409 when not running")
    func screen() async throws {
        StubProtocol.prepare(.init(status: 200, body: Data([0xFF, 0xD8, 0xFF]), contentType: "image/jpeg"))
        let data = try await client.screen(vm: "vm1", maxWidth: 960, format: .jpeg)
        #expect(data == Data([0xFF, 0xD8, 0xFF]))
        #expect(last.path == "/api/vms/vm1/screen")
        #expect(last.query == "max_width=960&format=jpeg")
        #expect(last.headers["Accept"] == "image/*")

        reply(#"{"error": "VM is stopped"}"#, status: 409)
        await #expect(throws: ControlAPIError.conflict("VM is stopped")) { try await client.screen(vm: "vm1", maxWidth: 960, format: .jpeg) }
    }

    @Test("Snapshots: list, take, revert, delete")
    func snapshots() async throws {
        reply(#"[{"id": "a", "name": "One", "date": "2026-10-01 10:00:00", "current": true, "parent_id": null}]"#)
        let list = try await client.snapshots(vm: "vm1")
        #expect(list.map(\.name) == ["One"])
        #expect(last.method == "GET" && last.path == "/api/vms/vm1/snapshots")

        reply(#"{"ok": true, "message": "Done", "snapshot_id": "b"}"#)
        _ = try await client.createSnapshot(vm: "vm1", name: "Before update", description: "notes")
        #expect(last.method == "POST" && last.path == "/api/vms/vm1/snapshots")
        #expect(last.json?["name"] as? String == "Before update")
        #expect(last.json?["description"] as? String == "notes")

        reply(#"{"ok": true, "message": "Done"}"#)
        _ = try await client.createSnapshot(vm: "vm1", name: "No notes", description: nil)
        #expect(last.json?.keys.sorted() == ["name"])

        reply(#"{"ok": true, "message": "Reverted"}"#)
        _ = try await client.revertSnapshot(vm: "vm1", id: "a")
        #expect(last.method == "POST" && last.path == "/api/vms/vm1/snapshots/a/revert")

        reply(#"{"ok": true, "message": "Deleted"}"#)
        _ = try await client.deleteSnapshot(vm: "vm1", id: "a")
        #expect(last.method == "DELETE" && last.path == "/api/vms/vm1/snapshots/a")
        #expect(last.body == nil || last.body?.isEmpty == true)
    }

    @Test("Inside agent: get, rotate, setup (a failed setup keeps its log)")
    func inside() async throws {
        let payload = #"{"enabled": true, "token": "pmcp_t", "urls": ["http://10.211.55.2:7865/mcp"], "snippets": {"codex": "x"}}"#
        reply(payload)
        let info = try await client.inside(vm: "vm1")
        #expect(info.token == "pmcp_t")
        #expect(last.method == "GET" && last.path == "/api/vms/vm1/inside")

        reply(payload)
        _ = try await client.rotateInsideToken(vm: "vm1")
        #expect(last.method == "POST" && last.path == "/api/vms/vm1/inside/rotate")

        reply(#"{"ok": true, "message": "Set up", "log": "wrote ~/.claude.json"}"#)
        let ok = try await client.setUpInside(vm: "vm1", agent: "claude-code")
        #expect(ok.ok && ok.log == "wrote ~/.claude.json")
        #expect(last.path == "/api/vms/vm1/inside/setup")
        #expect(last.json?["agent"] as? String == "claude-code")

        reply(#"{"ok": false, "message": "Claude Code isn't installed in the guest", "log": "which claude: not found"}"#, status: 500)
        let failed = try await client.setUpInside(vm: "vm1", agent: "claude-code")
        #expect(!failed.ok)
        #expect(failed.log == "which claude: not found")

        reply(#"{"error": "No VM named 'vm1'"}"#, status: 404)
        await #expect(throws: ControlAPIError.notFound("No VM named 'vm1'")) { try await client.setUpInside(vm: "vm1", agent: "codex") }
    }

    @Test("Password: get, set, remove")
    func password() async throws {
        reply(#"{"user": null, "has_password": false}"#)
        _ = try await client.password(vm: "vm1")
        #expect(last.method == "GET" && last.path == "/api/vms/vm1/password")

        reply(#"{"user": "alex", "has_password": true}"#)
        let set = try await client.setPassword(vm: "vm1", user: "alex", password: "s3cret!")
        #expect(set.hasPassword)
        #expect(last.method == "POST")
        #expect(last.json?["user"] as? String == "alex")
        #expect(last.json?["password"] as? String == "s3cret!")

        reply(#"{"user": null, "has_password": false}"#)
        _ = try await client.removePassword(vm: "vm1")
        #expect(last.method == "DELETE" && last.path == "/api/vms/vm1/password")
    }

    @Test("Activity: limit, vm and after, with + and : percent-encoded")
    func activity() async throws {
        reply(Fixtures.activity)
        let events = try await client.activity(limit: 200, vm: "vm1", after: "2026-10-11T21:40:00.123+00:00")
        #expect(events.count == 3)
        #expect(last.path == "/api/activity")
        #expect(last.query == "limit=200&vm=vm1&after=2026-10-11T21%3A40%3A00.123%2B00%3A00")

        reply(#"{"events": []}"#)
        _ = try await client.activity(limit: nil, vm: nil, after: nil)
        #expect(last.query == nil)
    }

    @Test("Agents and doctor")
    func agentsAndDoctor() async throws {
        reply(#"[{"id": "codex", "name": "Codex", "detected": true, "configured": false, "supports_inside": true, "notes": null}]"#)
        let agents = try await client.agents()
        #expect(agents.map(\.id) == ["codex"])
        #expect(last.path == "/api/agents")

        reply(#"{"ok": true, "message": "Added"}"#)
        _ = try await client.connectAgent(id: "codex")
        #expect(last.method == "POST" && last.path == "/api/agents/codex/connect")
        #expect(last.json?.isEmpty == true)

        reply(#"{"ok": true, "message": "Removed"}"#)
        _ = try await client.disconnectAgent(id: "codex")
        #expect(last.path == "/api/agents/codex/disconnect")

        reply(#"{"ok": false, "message": "Codex config is read-only"}"#, status: 500)
        await #expect(throws: ControlAPIError.server(status: 500, message: "Codex config is read-only")) {
            try await client.connectAgent(id: "codex")
        }

        reply(#"{"all_ok": true, "host_checks": [], "guest_checks": []}"#)
        _ = try await client.doctor(vm: nil)
        #expect(last.path == "/api/doctor" && last.query == nil)
        reply(#"{"all_ok": true, "host_checks": [], "guest_checks": []}"#)
        _ = try await client.doctor(vm: "vm1")
        #expect(last.query == "vm=vm1")
    }

    @Test("Path segments are percent-encoded on their own")
    func encoding() async throws {
        reply("[]")
        _ = try await client.snapshots(vm: "{5D4C-AB}")
        #expect(last.path == "/api/vms/%7B5D4C-AB%7D/snapshots")
        reply(#"{"ok": true}"#)
        _ = try await client.revertSnapshot(vm: "vm 1", id: "a/b")
        #expect(last.path == "/api/vms/vm%201/snapshots/a%2Fb/revert")
    }

    @Test("Errors map to readable cases")
    func errors() async throws {
        reply(#"{"error": "Missing or wrong control token (see daemon.json)."}"#, status: 401)
        await #expect(throws: ControlAPIError.unauthorized("Missing or wrong control token (see daemon.json).")) { try await client.status() }

        reply("not json", status: 200)
        do {
            _ = try await client.status()
            Issue.record("expected a decoding error")
        } catch let error as ControlAPIError {
            guard case .badResponse = error else { Issue.record("unexpected \(error)"); return }
        }

        reply("<html>oops</html>", status: 502)
        await #expect(throws: ControlAPIError.server(status: 502, message: nil)) { try await client.agents() }
    }

    @Test("Nothing listening → unreachable")
    func unreachable() async throws {
        // A real session on a port nobody listens on.
        let offline = HTTPControlClient(port: 1, token: "x")
        do {
            _ = try await offline.status()
            Issue.record("expected a connection failure")
        } catch let error as ControlAPIError {
            guard case .unreachable = error else { Issue.record("unexpected \(error)"); return }
        }
    }
}
