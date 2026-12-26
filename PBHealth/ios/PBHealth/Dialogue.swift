import Foundation

/// Each recognition task revises its own partial result. A final freezes one segment only.
struct SpeechSegments {
    private var completed = [String]()
    private var current = ""
    private(set) var recovered = false
    var count: Int { completed.count + (current.isEmpty ? 0 : 1) }
    var text: String { (completed + [current]).filter { !$0.isEmpty }.joined(separator: "\n") }

    mutating func receive(_ text: String) {
        guard !text.isEmpty else { return }
        if current.count > text.count, current.hasPrefix(text) {
            recovered = true
            return
        }
        current = text
    }

    mutating func commit() {
        if !current.isEmpty { completed.append(current) }
        current = ""
    }
}

enum DialogueReply: Equatable {
    case pending, ready(String), disabled, error, busy, expired, timedOut
}

struct DialogueTurn: Codable {
    enum State: String, Codable {
        case queued, pending, ready, disabled, error, busy, expired, timedOut
        var waiting: Bool { self == .queued || self == .pending || self == .busy }
    }
    let revision: Int
    var state = State.queued
    var deadline: Date?
    var answer: String?

    mutating func apply(_ reply: DialogueReply) {
        switch reply {
        case .pending: state = .pending
        case .ready(let text): state = .ready; answer = text
        case .disabled: state = .disabled
        case .error: state = .error
        case .busy: state = .busy
        case .expired: state = .expired
        case .timedOut: state = .timedOut
        }
    }
}

extension CheckIn {
    func dialogueBody() throws -> Data {
        try JSONSerialization.data(withJSONObject: ["id": id, "revision": revision], options: .sortedKeys)
    }

    func matched(_ data: Data) -> [String: Any]? {
        Self.matched(data, id: id, revision: revision)
    }

    static func matched(_ data: Data, id: String, revision: Int) -> [String: Any]? {
        guard let reply = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              reply["id"] as? String == id, let n = reply["revision"] as? NSNumber,
              CFGetTypeID(n) != CFBooleanGetTypeID(), !["d", "f"].contains(String(cString: n.objCType)),
              n == NSNumber(value: revision) else { return nil }
        return reply
    }

    func reply(_ data: Data) -> DialogueReply? {
        guard data.count <= 32768, let raw = matched(data) else { return nil }
        switch raw["status"] as? String {
        case "pending": return .pending
        case "busy": return .busy
        case "disabled": return .disabled
        case "error": return .error
        case "ready":
            guard let answer = raw["answer"] as? String, answer.unicodeScalars.count <= 1000,
                  !answer.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return nil }
            return .ready(answer)
        default: return nil
        }
    }
}
