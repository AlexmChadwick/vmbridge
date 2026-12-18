import Foundation

/// Parses and produces the timestamps the daemon uses.
///
/// The control API sends ISO-8601 UTC strings (`2026-10-11T21:40:00.000Z`). Python may
/// also produce `+00:00` offsets or microseconds, and Parallels reports snapshot dates
/// as local `yyyy-MM-dd HH:mm:ss`. All of those parse here.
enum APIDates {
    // ISO8601DateFormatter and DateFormatter are documented as thread-safe once configured.
    nonisolated(unsafe) private static let fractional: ISO8601DateFormatter = {
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return formatter
    }()

    nonisolated(unsafe) private static let whole: ISO8601DateFormatter = {
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime]
        return formatter
    }()

    private static let localFormats: [DateFormatter] = [
        "yyyy-MM-dd HH:mm:ss",
        "yyyy-MM-dd HH:mm",
        "yyyy-MM-dd'T'HH:mm:ss",
    ].map { format in
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.timeZone = .current
        formatter.dateFormat = format
        return formatter
    }

    static func parse(_ string: String?) -> Date? {
        guard let raw = string?.trimmingCharacters(in: .whitespacesAndNewlines), !raw.isEmpty else {
            return nil
        }
        if let date = fractional.date(from: raw) ?? whole.date(from: raw) {
            return date
        }
        for formatter in localFormats {
            if let date = formatter.date(from: raw) {
                return date
            }
        }
        return nil
    }

    /// The daemon's own format: UTC with milliseconds and a `Z` suffix.
    static func string(from date: Date) -> String {
        fractional.string(from: date)
    }
}
