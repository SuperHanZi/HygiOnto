import AVFoundation
import Foundation
import Testing
@testable import PBHealthCore

struct AudioTests {
    @Test func syntheticAACAndDraftCancellation() async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: false)
        defer { try? FileManager.default.removeItem(at: root) }
        let format = try #require(AVAudioFormat(standardFormatWithSampleRate: 44100, channels: 1))
        let data = try #require(AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 44100))
        data.frameLength = 44100
        data.floatChannelData?[0].update(repeating: 0, count: 44100)
        var parts = [URL]()
        for _ in 0..<2 {
            let writer = try VoiceClip(directory: root, format: format)
            writer.append(data)
            let url = try #require(writer.finish())
            parts.append(url)
            let file = try AVAudioFile(forReading: url)
            #expect(file.fileFormat.streamDescription.pointee.mFormatID == kAudioFormatMPEG4AAC)
        }
        let output = try await VoiceClip.join(parts)
        let final = try AVAudioFile(forReading: output)
        #expect(final.length >= 86000)
        #expect(final.fileFormat.streamDescription.pointee.mFormatID == kAudioFormatMPEG4AAC)
        let cancelled = try VoiceClip(directory: root, format: format)
        cancelled.append(data)
        cancelled.cancel()
        #expect(!FileManager.default.fileExists(atPath: cancelled.url.path))
    }

    @MainActor @Test func audioDoesNotBlockReplyAndReplaysOnlyUntilReceipt() async throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: false)
        defer { try? FileManager.default.removeItem(at: dir) }
        let url = dir.appendingPathComponent("queue")
        let clip = dir.appendingPathComponent("fixture.m4a")
        try Data("synthetic".utf8).write(to: clip)
        let owner = UUID()
        var events: [String] = []
        let sender = CheckInSender(owner: { owner }, file: { _ in url }, dialogue: { _, _ in
            events.append("answer"); return .ready("好")
        }, upload: { attachment, file, _ in
            #expect(try Data(contentsOf: file) == Data("synthetic".utf8))
            events.append("audio")
            if events.filter({$0 == "audio"}).count == 1 { throw URLError(.timedOut) }
            return .stored
        }) { _, _ in events.append("text"); return .stored }
        sender.activate()
        #expect(throws: CheckInQueue.Failure.self) {
            try sender.submit("甲", source: .text, correcting: nil, for: owner, clip: clip)
        }
        try sender.submit("甲", source: .voice, correcting: nil, for: owner, ask: true, clip: clip)
        let item = try #require(sender.queue?.next)
        for _ in 0..<100 where events.count < 3 { try await Task.sleep(for: .milliseconds(5)) }
        #expect(events.first == "text")
        #expect(sender.queue?.turn(item)?.answer == "好")
        #expect(sender.queue?.audio(item)?.state == .pending)
        sender.disconnect()
        sender.activate()
        for _ in 0..<100 where sender.queue?.audio(item)?.state != .stored { try await Task.sleep(for: .milliseconds(5)) }
        #expect(sender.queue?.audio(item)?.state == .stored)
        #expect(events.filter { $0 == "answer" }.count == 1)
        #expect(events.filter { $0 == "audio" }.count == 2)
        let attached = try #require(sender.queue?.audio(item))
        #expect(!FileManager.default.fileExists(atPath: attached.url(root: dir, owner: owner).path))
        #expect(attached.url(root: dir, owner: owner) != attached.url(root: dir, owner: UUID()))
    }
}
