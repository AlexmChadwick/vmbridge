import Foundation
import Testing
@testable import ParallelsProMCP

@Suite("Activity feed")
struct ActivityFeedTests {
    private func event(
        _ ts: String, session: String = "s1", source: String = "mac", client: String? = "claude-code",
        vm: String? = "vm-a", action: String = "vm_click", summary: String = "Clicked", ok: Bool = true
    ) -> ActivityEvent {
        ActivityEvent(ts: ts, session: session, pid: 10, source: source, client: client, vm: vm, vmName: vm.map { "VM \($0)" },
                      action: action, summary: summary, ok: ok)
    }

    @Test("History seeds known sessions without reporting them")
    func historyIsQuiet() {
        var feed = ActivityFeed()
        let fresh = feed.ingest([event("2026-10-11T20:00:00.000Z"), event("2026-10-11T20:00:01.000Z", vm: "vm-b")], isHistory: true)
        #expect(fresh.isEmpty)
        #expect(feed.hasLoadedHistory)
        #expect(feed.events.count == 2)
        #expect(feed.lastTimestamp == "2026-10-11T20:00:01.000Z")

        // The same session on a VM it already used: nothing new.
        let again = feed.ingest([event("2026-10-11T20:00:02.000Z")], isHistory: false)
        #expect(again.isEmpty)
    }

    @Test("A new (session, VM) pair is reported once; people never are")
    func newSessions() {
        var feed = ActivityFeed()
        feed.ingest([], isHistory: true)
        let first = feed.ingest([
            event("2026-10-11T20:00:00.000Z", session: "s2"),
            event("2026-10-11T20:00:01.000Z", session: "s2"),
            event("2026-10-11T20:00:02.000Z", session: "s2", vm: "VM-B"),
            event("2026-10-11T20:00:03.000Z", session: "u1", source: "user", client: "app"),
            event("2026-10-11T20:00:04.000Z", session: "c1", source: "cli", client: nil),
            event("2026-10-11T20:00:05.000Z", session: "s3", vm: nil),
        ], isHistory: false)
        #expect(first.map(\.ts) == ["2026-10-11T20:00:00.000Z", "2026-10-11T20:00:02.000Z"])

        // Braces and case don't make a VM new.
        let second = feed.ingest([event("2026-10-11T20:00:06.000Z", session: "s2", vm: "{vm-b}")], isHistory: false)
        #expect(second.isEmpty)

        // An agent inside a VM is an agent.
        let inside = feed.ingest([event("2026-10-11T20:00:07.000Z", session: "s9", source: "inside:vm-a", client: "codex")], isHistory: false)
        #expect(inside.count == 1)
    }

    @Test("Overlapping batches are de-duplicated; identical twins in one batch both stay")
    func dedupe() {
        var feed = ActivityFeed()
        let batch = [event("2026-10-11T20:00:00.000Z"), event("2026-10-11T20:00:01.000Z")]
        feed.ingest(batch, isHistory: true)
        feed.ingest(batch + [event("2026-10-11T20:00:02.000Z")], isHistory: false) // daemon repeated the tail
        #expect(feed.events.count == 3)

        var twins = ActivityFeed()
        let twin = event("2026-10-11T20:00:00.000Z")
        twins.ingest([twin, twin], isHistory: true)
        #expect(twins.events.count == 2)
        #expect(Set(twins.events.map(\.id)).count == 2)
        twins.ingest([twin, twin], isHistory: false) // a repeat of the same two
        #expect(twins.events.count == 2)
    }

    @Test("lastTimestamp never moves backwards")
    func cursor() {
        var feed = ActivityFeed()
        feed.ingest([event("2026-10-11T20:00:05.000Z")], isHistory: true)
        feed.ingest([event("2026-10-11T20:00:01.000Z", summary: "late")], isHistory: false)
        #expect(feed.lastTimestamp == "2026-10-11T20:00:05.000Z")
        feed.ingest([event("2026-10-11T20:00:09.000Z")], isHistory: false)
        #expect(feed.lastTimestamp == "2026-10-11T20:00:09.000Z")
    }

    @Test("Capacity trims the oldest")
    func capacity() {
        var feed = ActivityFeed(capacity: 3)
        feed.ingest((0..<5).map { event("2026-10-11T20:00:0\($0).000Z", summary: "n\($0)") }, isHistory: true)
        #expect(feed.events.map(\.summary) == ["n2", "n3", "n4"])
        // Trimmed events can come back without duplicating the kept ones.
        feed.ingest([event("2026-10-11T20:00:04.000Z", summary: "n4")], isHistory: false)
        #expect(feed.events.count == 3)
    }

    @Test("Recency, per-VM lookups and today's count")
    func queries() {
        let now = Date()
        func ts(_ secondsAgo: TimeInterval) -> String { APIDates.string(from: now.addingTimeInterval(-secondsAgo)) }
        var feed = ActivityFeed()
        feed.ingest([
            event(ts(3600), vm: "vm-old"),
            event(ts(30), source: "user", client: "app", vm: "vm-user"),
            event(ts(8), vm: "{VM-A}"),
            event(ts(2), source: "cli", client: nil, vm: "vm-cli"),
        ], isHistory: true, requestedLimit: 500)
        let cutoff = now.addingTimeInterval(-10)
        #expect(feed.vmsWithAgentActivity(since: cutoff) == ["vm-a"])
        #expect(feed.hasAgentActivity(since: cutoff))
        #expect(!feed.hasAgentActivity(since: cutoff, excludingVMs: ["vm-a"]))
        #expect(feed.events(forVM: "vm-a", limit: 5).count == 1)
        #expect(feed.agentActionCount(since: now.addingTimeInterval(-7200)) == 2)
        #expect(!feed.historyMayBeTruncated)

        var full = ActivityFeed()
        full.ingest([event(ts(5))], isHistory: true, requestedLimit: 1)
        #expect(full.historyMayBeTruncated)
        #expect(full.countMayBeIncomplete(since: now.addingTimeInterval(-60)))
    }
}

@Suite("Dates")
struct DateTests {
    @Test("Every timestamp shape the daemon and Parallels produce")
    func parsing() throws {
        let expected = try #require(ISO8601DateFormatter().date(from: "2026-10-11T21:40:00Z"))
        #expect(APIDates.parse("2026-10-11T21:40:00.000Z") == expected)
        #expect(APIDates.parse("2026-10-11T21:40:00Z") == expected)
        #expect(APIDates.parse("2026-10-11T21:40:00+00:00") == expected)
        let micro = try #require(APIDates.parse("2026-10-11T21:40:00.123456+00:00"))
        #expect(abs(micro.timeIntervalSince(expected) - 0.123) < 0.01)
        #expect(APIDates.parse("2026-10-11 14:22:03") != nil) // Parallels snapshot dates, local time
        #expect(APIDates.parse("not a date") == nil)
        #expect(APIDates.parse("") == nil)
        #expect(APIDates.parse(nil) == nil)
    }

    @Test("Round trip in the daemon's format")
    func formatting() throws {
        let date = try #require(APIDates.parse("2026-10-11T21:40:00.250Z"))
        #expect(APIDates.string(from: date) == "2026-10-11T21:40:00.250Z")
    }
}
