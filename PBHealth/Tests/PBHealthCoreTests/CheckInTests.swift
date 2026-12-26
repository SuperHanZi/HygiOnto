import Foundation
import Testing
@testable import PBHealthCore

struct CheckInTests {
    @Test func wireAndReceipt() throws {
        var queue = CheckInQueue(owner: UUID())
        let first = try queue.enqueue("合成测试", source: .voice, now: Date(timeIntervalSince1970: 0),
                                      zone: TimeZone(identifier: "Asia/Shanghai")!)
        let raw = try #require(JSONSerialization.jsonObject(with: first.body()) as? [String: Any])
        #expect(Set(raw.keys) == ["id", "recordedAt", "timeZone", "revision", "text", "source"])
        #expect(raw["recordedAt"] as? String == "1970-01-01T00:00:00Z")
        #expect(raw["id"] as? String == first.id.lowercased())
        #expect(raw["source"] as? String == "voice")
        func receipt(_ id: String, revision: String = "1", status: String = "stored") -> Data {
            Data(#"{"status":"\#(status)","id":"\#(id)","revision":\#(revision)}"#.utf8)
        }
        #expect(first.accepts(200, receipt(first.id)))
        #expect(!first.accepts(409, receipt(first.id)))
        #expect(!first.accepts(200, receipt(UUID().uuidString)))
        #expect(!first.accepts(200, receipt(first.id, status: "queued")))
        for revision in ["2", "true", "1.0", "\"1\""] {
            #expect(!first.accepts(200, receipt(first.id, revision: revision)))
        }
    }

    @Test func offlineCorrectionSurvivesRestart() throws {
        let owner = UUID()
        var queue = CheckInQueue(owner: owner)
        let original = try queue.enqueue("测试甲", source: .voice, now: .distantPast)
        let edit = try queue.enqueue("测试乙", source: .text, correcting: original)
        #expect(edit.id == original.id && edit.revision == 2)
        #expect(edit.recordedAt == original.recordedAt && edit.timeZone == original.timeZone)
        #expect(queue.latest == [edit])
        #expect(throws: CheckInQueue.Failure.self) { try queue.enqueue("测试丙", source: .text, correcting: original) }
        let file = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: file) }
        try queue.save(to: file)
        #expect(throws: CheckInQueue.Failure.self) { try CheckInQueue.open(file, owner: UUID()) }
        var restored = try CheckInQueue.open(file, owner: owner)
        #expect(restored.next == original)
        #expect(try restored.next?.body() == original.body())
        #expect(throws: CheckInQueue.Failure.self) { try restored.acknowledge(edit) }
        try restored.acknowledge(original)
        #expect(restored.next == edit)
        #expect(throws: CheckInQueue.Failure.self) { try restored.acknowledge(original) }
        try restored.acknowledge(edit)
        #expect(restored.next == nil && restored.latest == [edit])
        try Data("invalid".utf8).write(to: file)
        #expect(throws: (any Error).self) { try CheckInQueue.open(file, owner: owner) }
    }

    @Test func strictTextLimits() throws {
        var queue = CheckInQueue(owner: UUID())
        for text in ["", " \n\t", String(repeating: "🍎", count: 2001)] {
            #expect(throws: CheckInQueue.Failure.self) { try queue.enqueue(text, source: .text) }
        }
        let text = String(repeating: "🍎", count: 2000)
        let note = try queue.enqueue(text, source: .text)
        #expect(note.text == text)
        #expect(try note.body().count <= 32768)
    }

    @Test func conflictHoldsOnlyRelatedRevisions() throws {
        var queue = CheckInQueue(owner: UUID())
        let first = try queue.enqueue("A", source: .text)
        _ = try queue.enqueue("B", source: .text, correcting: first)
        let other = try queue.enqueue("C", source: .text)
        try queue.hold(first)
        #expect(queue.next == other)
        try queue.acknowledge(other)
        #expect(queue.next == nil && queue.pending.count == 2)
        queue.resume()
        #expect(queue.next == first)
    }
}

@MainActor
struct CheckInSenderTests {
    private func waitUntilIdle(_ sender: CheckInSender) async throws {
        for _ in 0..<200 where sender.sending {
            try await Task.sleep(for: .milliseconds(5))
        }
        try #require(!sender.sending)
    }

    @Test func coalescesWhileOfflineAndRestartsWithSameIDs() async throws {
        let url = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: url) }
        let id = UUID()
        var attempts: [CheckIn] = []
        let sender = CheckInSender(owner: { id }, file: { _ in url }) { item, _ in
            attempts.append(item)
            if attempts.count == 1 { throw URLError(.notConnectedToInternet) }
            return .stored
        }
        sender.activate()
        try sender.submit("A", source: .voice, correcting: nil, for: id)
        let first = try #require(sender.queue?.next)
        try sender.submit("B", source: .text, correcting: first, for: id)
        sender.activate()
        try await waitUntilIdle(sender)
        #expect(attempts == [first])
        #expect(try CheckInQueue.open(url, owner: id).pending.count == 2)
        sender.pause()
        sender.activate()
        try await waitUntilIdle(sender)
        #expect(attempts.map(\.revision) == [1, 1, 2])
        #expect(attempts.allSatisfy { $0.id == first.id })
        #expect(try CheckInQueue.open(url, owner: id).pending.isEmpty)
    }

    @Test func lateReceiptAfterDisconnectCannotCommit() async throws {
        let url = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: url) }
        let id = UUID()
        var active: UUID? = id
        var waiting: CheckedContinuation<CheckInDelivery, Never>?
        let sender = CheckInSender(owner: { active }, file: { _ in url }) { _, _ in
            await withCheckedContinuation { waiting = $0 }
        }
        sender.activate()
        try sender.submit("A", source: .text, correcting: nil, for: id)
        for _ in 0..<200 where waiting == nil { try await Task.sleep(for: .milliseconds(5)) }
        let reply = try #require(waiting)
        sender.disconnect()
        active = nil
        reply.resume(returning: .stored)
        try await Task.sleep(for: .milliseconds(15))
        #expect(sender.queue == nil && !sender.sending)
        #expect(try CheckInQueue.open(url, owner: id).pending.count == 1)
        #expect(throws: CheckInQueue.Failure.self) { try sender.submit("B", source: .text, correcting: nil, for: id) }
    }

    @Test(arguments: [CheckInDelivery.unauthorized, .invalidReceipt])
    func permanentFailureRequiresExplicitRetry(_ reason: CheckInDelivery) async throws {
        let url = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: url) }
        let id = UUID()
        var count = 0
        let sender = CheckInSender(owner: { id }, file: { _ in url }) { _, _ in
            count += 1
            return count == 1 ? reason : .stored
        }
        sender.activate()
        try sender.submit("A", source: .text, correcting: nil, for: id)
        try await waitUntilIdle(sender)
        sender.disconnect()
        sender.activate()
        try await waitUntilIdle(sender)
        #expect(count == 1)
        sender.retry()
        try await waitUntilIdle(sender)
        #expect(count == 2 && sender.queue?.pending.isEmpty == true)
    }
}

struct CheckInStatusTests {
    @Test func minimalReceiptAndScopedCleanup() throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: false)
        defer { try? FileManager.default.removeItem(at: root) }
        let id = UUID()
        let queueURL = CheckInStatus.queueURL(root, owner: id)
        let otherURL = root.appendingPathComponent("checkins-other.json")
        try Data().write(to: otherURL)
        var queue = CheckInQueue(owner: id)
        let item = try queue.enqueue("synthetic-only", source: .text)
        try queue.save(to: queueURL)
        try CheckInStatus.record(.authorization(.denied), in: root)
        try CheckInStatus.record(.recognition(.cancelled), in: root)
        try CheckInStatus.record(.delivery(.stored, .text, 0), in: root)
        let url = root.appendingPathComponent("checkin-status.json")
        let raw = try Data(contentsOf: url)
        let output = String(decoding: raw, as: UTF8.self)
        for value in [item.id, item.text, id.uuidString] { #expect(!output.contains(value)) }
        let data = try #require(JSONSerialization.jsonObject(with: raw) as? [String: [String: Any]])
        #expect(Set(data.keys) == ["authorization", "recognition", "send"])
        #expect(data["send"]?["status"] as? String == "stored")
        #expect(data["send"]?["pending"] as? Int == 0)
        #expect((data["send"]?["at"] as? String)?.hasSuffix("Z") == true)
        try CheckInStatus.clear(in: root)
        #expect(!FileManager.default.fileExists(atPath: url.path))
        #expect(!FileManager.default.fileExists(atPath: queueURL.path))
        #expect(FileManager.default.fileExists(atPath: otherURL.path))
    }
}
