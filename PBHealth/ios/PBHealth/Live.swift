import Foundation

enum LiveUtterance {
    private static func normalized(_ text: String) -> String {
        String(text.filter { $0.isLetter || $0.isNumber }).lowercased()
    }

    static func delay(_ text: String) -> TimeInterval {
        let words = normalized(text)
        if words.isEmpty || ["等一下", "等一等", "稍等", "等会儿", "等我一下", "让我想想", "还没说完"].contains(where: words.hasSuffix) {
            return .infinity
        }
        if ["因为","然后","比如","但是","还有","而且","如果","所以","另外","我觉得","我想","就是","那个","嗯","呃"].contains(where: words.hasSuffix) {
            return 4.5
        }
        return 2
    }

    static func input(_ raw: String, echo: String?) -> String {
        let words = normalized(raw)
        guard !words.isEmpty else { return "" }
        guard let echo else { return raw }
        let reference = normalized(echo)
        if reference.contains(words) { return "" }
        // A partial result can include the tail of the speaker followed by a real interruption.
        if words.count >= 3 {
            for size in stride(from: min(words.count, reference.count), through: 3, by: -1) {
                if reference.contains(words.prefix(size)) {
                    var remaining = size
                    let tail = raw.drop { char in
                        if remaining > 0 {
                            if char.isLetter || char.isNumber { remaining -= 1 }
                            return true
                        }
                        return !char.isLetter && !char.isNumber
                    }
                    return String(tail)
                }
            }
        }
        return raw
    }
}

struct LiveStatus: Codable {
    enum Phase: String, Codable { case idle, starting, listening, holding, waiting, speaking, stopped, failed }
    var phase: Phase
    var at = ISO8601DateFormatter().string(from: Date())
    var turns = 0
    var replies = 0
    var interruptions = 0
    var spoken = 0
    var echoes = 0
}
