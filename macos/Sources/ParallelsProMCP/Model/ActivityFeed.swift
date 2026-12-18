import Foundation

/// The live activity feed: events in arrival order (oldest first), de-duplicated,
/// with detection of agent sessions that start using a VM.
struct ActivityFeed: Equatable, Sendable {
    /// Oldest first, like `GET /api/activity`.
    private(set) var events: [ActivityEvent] = []
    /// `ts` of the newest event, for `?after=`.
    private(set) var lastTimestamp: String?
    /// True once the first batch (history) has been loaded.
    private(set) var hasLoadedHistory = false
    /// True when the history request came back full, so older events may exist.
    private(set) var historyMayBeTruncated = false

    private var ids: Set<String> = []
    private var knownSessions: Set<String> = []
    let capacity: Int

    init(capacity: Int = 5000) {
        self.capacity = capacity
    }

    /// Adds a batch from the daemon. Returns the events that are the first appearance of a
    /// (session, VM) pair for an agent; those are what the app notifies about. The history
    /// batch (`isHistory`) seeds the known pairs without reporting any.
    @discardableResult
    mutating func ingest(_ batch: [ActivityEvent], isHistory: Bool, requestedLimit: Int? = nil) -> [ActivityEvent] {
        if isHistory {
            hasLoadedHistory = true
            if let requestedLimit, batch.count >= requestedLimit { historyMayBeTruncated = true }
        }
        var newSessions: [ActivityEvent] = []
        var occurrences: [String: Int] = [:]
        for var event in batch {
            // Two genuinely identical events in one batch both stay; a batch the daemon
            // repeats (overlapping `after`) maps to the same ids and is dropped.
            let key = event.contentKey
            let seen = occurrences[key, default: 0]
            occurrences[key] = seen + 1
            event.id = seen == 0 ? key : key + "#\(seen + 1)"
            guard ids.insert(event.id).inserted else { continue }
            events.append(event)
            if let pair = Self.sessionKey(event), knownSessions.insert(pair).inserted, !isHistory {
                newSessions.append(event)
            }
        }
        if let last = batch.last, !last.ts.isEmpty {
            if let current = lastTimestamp, let currentDate = APIDates.parse(current), let lastDate = last.date {
                if lastDate >= currentDate { lastTimestamp = last.ts }
            } else {
                lastTimestamp = last.ts
            }
        }
        if events.count > capacity {
            events.removeFirst(events.count - capacity)
            ids = Set(events.map(\.id))
        }
        return newSessions
    }

    /// "session|vm" for agent events that name a VM; nil for people and VM-less events.
    static func sessionKey(_ event: ActivityEvent) -> String? {
        guard event.isAgent, let vm = event.vm, !vm.isEmpty else { return nil }
        return event.session + "|" + VMKey.normalize(vm)
    }

    /// Newest first.
    var newestFirst: [ActivityEvent] { events.reversed() }

    /// Events for one VM, newest first.
    func events(forVM uuid: String, limit: Int) -> [ActivityEvent] {
        let key = VMKey.normalize(uuid)
        var result: [ActivityEvent] = []
        for event in events.reversed() where event.vm.map(VMKey.normalize) == key {
            result.append(event)
            if result.count == limit { break }
        }
        return result
    }

    /// VMs (normalized keys) an agent acted on at or after `cutoff`.
    func vmsWithAgentActivity(since cutoff: Date) -> Set<String> {
        var result = Set<String>()
        for event in events.reversed() {
            guard let date = event.date else { continue }
            if date < cutoff { break }
            if event.isAgent, let vm = event.vm { result.insert(VMKey.normalize(vm)) }
        }
        return result
    }

    /// True when an agent event happened at or after `cutoff`, ignoring events on
    /// `excludedVMs` (normalized keys; VM-less events always count).
    func hasAgentActivity(since cutoff: Date, excludingVMs excludedVMs: Set<String> = []) -> Bool {
        for event in events.reversed() {
            guard let date = event.date else { continue }
            if date < cutoff { return false }
            guard event.isAgent else { continue }
            if let vm = event.vm, excludedVMs.contains(VMKey.normalize(vm)) { continue }
            return true
        }
        return false
    }

    /// Agent actions since `start` (e.g. midnight).
    func agentActionCount(since start: Date) -> Int {
        var count = 0
        for event in events.reversed() {
            guard let date = event.date else { continue }
            if date < start { break }
            if event.isAgent { count += 1 }
        }
        return count
    }

    /// True when the loaded history might not reach back to `start`.
    func countMayBeIncomplete(since start: Date) -> Bool {
        guard historyMayBeTruncated, let oldest = events.first?.date else { return false }
        return oldest > start
    }
}

/// VM identifiers compare without braces and case, like the daemon's policy keys.
enum VMKey {
    static func normalize(_ uuid: String) -> String {
        uuid.trimmingCharacters(in: CharacterSet(charactersIn: "{} \n\t")).lowercased()
    }
}

extension ActivityEvent {
    /// Agents act through the Mac or from inside a VM; "user" (this app) and "cli"
    /// (someone at a terminal) are people.
    var isAgent: Bool {
        source != "user" && source != "cli"
    }

    var isInsideVM: Bool { source.hasPrefix("inside:") }
}
