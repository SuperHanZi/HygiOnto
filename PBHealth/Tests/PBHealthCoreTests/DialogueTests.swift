import Foundation
import Testing
@testable import PBHealthCore

struct DialogueTests {
    @Test func recognitionContinuesAcrossFinalsAndSilence() {
        var parts = SpeechSegments()
        parts.receive("甲")
        parts.receive("甲乙")
        parts.commit()
        parts.commit()
        parts.receive("丙")
        parts.commit()
        parts.receive("丁戊")
        #expect(parts.text == "甲乙\n丙\n丁戊")
        parts.receive("丁")
        parts.commit()
        #expect(parts.text == "甲乙\n丙\n丁戊")
    }

    @Test func wireContainsNoTextAndMatchesCurrentRevision() throws {
        var queue = CheckInQueue(owner: UUID())
        let item = try queue.enqueue("测试", source: .text, ask: true)
        let raw = try #require(JSONSerialization.jsonObject(with: item.dialogueBody()) as? [String: Any])
        #expect(Set(raw.keys) == ["id", "revision"])
        func reply(_ id: String, _ revision: String, _ status: String, _ answer: String) -> DialogueReply? {
            let data = Data(#"{"id":"\#(id)","revision":\#(revision),"status":"\#(status)","answer":"\#(answer)"}"#.utf8)
            return item.reply(data)
        }
        #expect(reply(item.id, "1", "ready", "收到") == .ready("收到"))
        #expect(reply(item.id, "1", "pending", "") == .pending)
        #expect(reply(item.id, "1", "ready", " ") == nil)
        #expect(reply(item.id, "1", "ready", String(repeating: "甲", count: 1001)) == nil)
        #expect(reply(UUID().uuidString, "1", "ready", "收到") == nil)
        #expect(reply(item.id, "2", "ready", "收到") == nil)
        #expect(reply(item.id, "true", "ready", "收到") == nil)
        #expect(reply(item.id, "1", "unexpected", "收到") == nil)
    }

    @Test func previousQueueNeverTriggersChatAndCorrectionSupersedesPriorAnswer() throws {
        let owner = UUID()
        var queue = CheckInQueue(owner: owner)
        let item = try queue.enqueue("甲", source: .voice)
        try queue.acknowledge(item)
        let old = try JSONEncoder().encode(queue)
        queue = try JSONDecoder().decode(CheckInQueue.self, from: old)
        #expect(queue.question == nil)
        let second = try queue.enqueue("乙", source: .text, correcting: item, ask: true)
        #expect(queue.question == nil)
        try queue.acknowledge(second)
        #expect(queue.question == second)
        let third = try queue.enqueue("丙", source: .text, correcting: second)
        #expect(queue.question == nil)
        #expect(throws: CheckInQueue.Failure.self) { try queue.update(second, .ready("过期")) }
        try queue.acknowledge(third)
        #expect(queue.question == nil)
    }

    @MainActor @Test func chatAfterReceiptOnlyAndOfflineIntentSurvivesRestart() async throws {
        let url = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: url) }
        let id = UUID()
        var events: [String] = []
        let sender = CheckInSender(owner: { id }, file: { _ in url }, dialogue: { _, _ in
            events.append("ask")
            return .ready("已收到")
        }) { _, _ in
            events.append("send")
            if events.count == 1 { throw URLError(.notConnectedToInternet) }
            return .stored
        }
        sender.activate()
        try sender.submit("A", source: .text, correcting: nil, for: id, ask: true)
        for _ in 0..<100 where sender.sending { try await Task.sleep(for: .milliseconds(5)) }
        #expect(events == ["send"])
        let item = try #require(sender.queue?.next)
        sender.disconnect()
        sender.activate()
        for _ in 0..<100 where sender.queue?.turn(item)?.answer == nil { try await Task.sleep(for: .milliseconds(5)) }
        #expect(events == ["send", "send", "ask"])
        #expect(try CheckInQueue.open(url, owner: id).turn(item)?.answer == "已收到")
        sender.activate()
        try sender.submit("B", source: .text, correcting: nil, for: id)
        for _ in 0..<100 where sender.sending { try await Task.sleep(for: .milliseconds(5)) }
        #expect(events == ["send", "send", "ask", "send"])
    }
}
