import Foundation
import Testing
@testable import PBHealthCore

struct LiveTests {
    @Test func pausesAndIncompleteSpeech() {
        #expect(LiveUtterance.delay("今天去走路了。") == 2)
        #expect(LiveUtterance.delay("我觉得因为，") > 3)
        #expect(LiveUtterance.delay("等一下。") == .infinity)
        #expect(LiveUtterance.delay("吃了半碗饭，等一下。") == .infinity)
        #expect(LiveUtterance.delay("等一下，今天还有别的。") == 2)
        #expect(LiveUtterance.delay("……") == .infinity)
    }

    @Test func speakerEchoDoesNotTriggerAnotherTurn() {
        let reply = "嗯，今天精神怎么样？"
        #expect(LiveUtterance.input("嗯今天精神。", echo: reply).isEmpty)
        #expect(LiveUtterance.input("今天精神怎么样？", echo: reply).isEmpty)
        #expect(LiveUtterance.input("今天精神怎么样？我想说", echo: reply) == "我想说")
        #expect(LiveUtterance.input("我想补充", echo: reply) == "我想补充")
        #expect(LiveUtterance.input("。", echo: nil).isEmpty)
    }

    @MainActor @Test func liveRequiresReceiptAndNeverUsesOrdinaryDialogue() async throws {
        let url = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: url) }
        let owner = UUID()
        var events: [String] = []
        let sender = CheckInSender(owner: { owner }, file: { _ in url }, dialogue: { _,_ in
            events.append("ordinary"); return .error
        }) { _,_ in events.append("stored"); return .stored }
        sender.activate()
        let item = try sender.submit("合成测试", source: .voice, correcting: nil, for: owner)
        let reply = try await sender.liveReply(to: item, owner: owner) { question, pair in
            #expect(question == item && pair == owner)
            events.append("live")
            return events.count == 2 ? .pending : .ready("可以再说一句吗？")
        }
        #expect(reply == .ready("可以再说一句吗？"))
        #expect(events == ["stored","live","live"])
        #expect(sender.queue?.turn(item)?.answer == "可以再说一句吗？")
        sender.disconnect()
        sender.activate()
        #expect(sender.queue?.question == nil)
    }

    @MainActor @Test func interruptedResponseNeverCommitsOrReplays() async throws {
        let url = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: url) }
        let owner = UUID()
        let sender = CheckInSender(owner: { owner }, file: { _ in url }) { _,_ in .stored }
        sender.activate()
        let item = try sender.submit("合成测试", source: .voice, correcting: nil, for: owner)
        var callback: CheckedContinuation<DialogueReply,Never>?
        let task = Task {
            try await sender.liveReply(to: item, owner: owner) { _,_ in
                await withCheckedContinuation { callback = $0 }
            }
        }
        for _ in 0..<100 where callback == nil { try await Task.sleep(for: .milliseconds(5)) }
        let resume = try #require(callback)
        task.cancel()
        resume.resume(returning: .ready("迟到回复"))
        _ = try? await task.value
        #expect(sender.queue?.turn(item) == nil)
        #expect(sender.queue?.question == nil)
    }

    @Test func diagnosticHasNoConversationFields() throws {
        let raw = try JSONEncoder().encode(LiveStatus(phase: .listening))
        let object = try #require(JSONSerialization.jsonObject(with: raw) as? [String: Any])
        #expect(Set(object.keys) == ["phase","at","turns","replies","interruptions","spoken","echoes"])
    }
}

extension LiveTests {
    @MainActor @Test func offlineNotesNeverTriggerDelayedLiveRequests() async throws {
        let url = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: url) }
        let owner = UUID()
        var connected = false
        var attempts = 0
        let sender = CheckInSender(owner: { owner }, file: { _ in url }) { _,_ in
            if !connected { throw URLError(.notConnectedToInternet) }
            return .stored
        }
        sender.activate()
        let item = try sender.submit("合成测试", source: .voice, correcting: nil, for: owner)
        let reply = try? await sender.liveReply(to: item, owner: owner) { _,_ in
            attempts += 1
            return .ready("迟到")
        }
        #expect(reply == nil && attempts == 0)
        sender.disconnect()
        connected = true
        sender.activate()
        for _ in 0..<100 where sender.sending { try await Task.sleep(for: .milliseconds(5)) }
        #expect(sender.queue?.pending.isEmpty == true)
        #expect(sender.queue?.question == nil && attempts == 0)
    }
}
