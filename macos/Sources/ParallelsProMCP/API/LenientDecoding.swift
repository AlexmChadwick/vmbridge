import Foundation

// Decoding helpers that keep the app working when the daemon adds, drops or
// slightly changes fields. Unknown keys are ignored by `Decodable` already;
// these cover missing keys, `null`s and harmless type drift (e.g. `1` for `true`).

extension KeyedDecodingContainer {
    /// The value for `key`, or `fallback` when it is missing, null or of another type.
    func lenient<T: Decodable>(_ key: Key, default fallback: @autoclosure () -> T) -> T {
        if let value = try? decodeIfPresent(T.self, forKey: key) {
            return value
        }
        return fallback()
    }

    /// The value for `key`, or nil when it is missing, null or of another type.
    func lenient<T: Decodable>(_ key: Key) -> T? {
        try? decodeIfPresent(T.self, forKey: key)
    }

    /// A boolean that also accepts 0/1 and "true"/"false"/"on"/"off"/"yes"/"no".
    func lenientBool(_ key: Key, default fallback: Bool) -> Bool {
        if let value = try? decodeIfPresent(Bool.self, forKey: key) { return value }
        if let value = try? decodeIfPresent(Int.self, forKey: key) { return value != 0 }
        if let value = try? decodeIfPresent(String.self, forKey: key) {
            switch value.lowercased() {
            case "true", "on", "yes", "1": return true
            case "false", "off", "no", "0": return false
            default: break
            }
        }
        return fallback
    }

    /// An integer that also accepts a whole Double or a numeric string.
    func lenientInt(_ key: Key) -> Int? {
        if let value = try? decodeIfPresent(Int.self, forKey: key) { return value }
        if let value = try? decodeIfPresent(Double.self, forKey: key), value.isFinite { return Int(value) }
        if let value = try? decodeIfPresent(String.self, forKey: key) { return Int(value) }
        return nil
    }

    /// Text that also accepts numbers, booleans and arrays of strings (joined by newlines).
    /// Empty strings become nil.
    func lenientText(_ key: Key) -> String? {
        let text: String?
        if let value = try? decodeIfPresent(String.self, forKey: key) {
            text = value
        } else if let value = try? decodeIfPresent(Int.self, forKey: key) {
            text = String(value)
        } else if let value = try? decodeIfPresent(Double.self, forKey: key) {
            text = String(value)
        } else if let value = try? decodeIfPresent(Bool.self, forKey: key) {
            text = value ? "true" : "false"
        } else if let value = try? decodeIfPresent([String].self, forKey: key) {
            text = value.joined(separator: "\n")
        } else {
            text = nil
        }
        guard let text, !text.isEmpty else { return nil }
        return text
    }

    /// An array that skips elements which fail to decode instead of failing as a whole.
    func lossyArray<Element: Decodable>(_ key: Key) -> [Element] {
        (try? decodeIfPresent(LossyArray<Element>.self, forKey: key))?.elements ?? []
    }
}

/// Decodes an array element by element, dropping the ones that do not decode.
struct LossyArray<Element: Decodable>: Decodable {
    var elements: [Element]

    init(from decoder: any Decoder) throws {
        var container = try decoder.unkeyedContainer()
        var elements: [Element] = []
        while !container.isAtEnd {
            if let element = try? container.decode(Element.self) {
                elements.append(element)
            } else if (try? container.decode(SkippedValue.self)) == nil {
                break // Could not even skip the value; stop rather than loop forever.
            }
        }
        self.elements = elements
    }
}

/// Consumes any JSON value without reading it.
private struct SkippedValue: Decodable {
    init(from decoder: any Decoder) throws {}
}

/// A string-keyed coding key for dictionaries with arbitrary keys.
struct AnyCodingKey: CodingKey, Hashable {
    var stringValue: String
    var intValue: Int?

    init(_ string: String) {
        stringValue = string
        intValue = nil
    }

    init?(stringValue: String) {
        self.init(stringValue)
    }

    init?(intValue: Int) {
        stringValue = String(intValue)
        self.intValue = intValue
    }
}

extension KeyedDecodingContainer where Key == AnyCodingKey {
    /// Every key whose value is text (or convertible to text).
    func textDictionary() -> [String: String] {
        var result: [String: String] = [:]
        for key in allKeys {
            if let text = lenientText(key) {
                result[key.stringValue] = text
            }
        }
        return result
    }
}
