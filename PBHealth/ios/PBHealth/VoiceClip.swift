import AVFoundation
import Foundation

/// One protected AAC file per uninterrupted microphone session, independent of ASR segments.
final class VoiceClip: @unchecked Sendable {
    enum Failure: Error { case invalidAudio }
    static let maximum = 24 * 1024 * 1024
    private let lock = NSLock()
    private var file: AVAudioFile?
    private var failed = false
    let url: URL

    private static func fresh(_ directory: URL) -> URL {
        directory.appendingPathComponent(UUID().uuidString).appendingPathExtension("m4a")
    }

    init(directory: URL, format: AVAudioFormat) throws {
        url = Self.fresh(directory)
        let settings: [String: Any] = [
            AVFormatIDKey: kAudioFormatMPEG4AAC,
            AVSampleRateKey: format.sampleRate,
            AVNumberOfChannelsKey: Int(format.channelCount),
            AVEncoderBitRateKey: 96000
        ]
        file = try AVAudioFile(forWriting: url, settings: settings,
                               commonFormat: format.commonFormat, interleaved: format.isInterleaved)
    }

    func append(_ buffer: AVAudioPCMBuffer) {
        lock.lock()
        defer { lock.unlock() }
        guard !failed else { return }
        do { try file?.write(from: buffer) } catch { failed = true }
    }

    func finish() -> URL? {
        lock.lock()
        defer { lock.unlock() }
        guard let length = file?.length, length > 0, !failed else {
            file = nil
            try? FileManager.default.removeItem(at: url)
            return nil
        }
        file = nil
        return url
    }

    func cancel() {
        lock.lock()
        defer { lock.unlock() }
        file = nil
        try? FileManager.default.removeItem(at: url)
    }

    static func join(_ clips: [URL]) async throws -> URL {
        guard let first = clips.first else { throw Failure.invalidAudio }
        if clips.count == 1 { return first }
        let composition = AVMutableComposition()
        for clip in clips {
            let asset = AVURLAsset(url: clip)
            let duration = try await asset.load(.duration)
            try await composition.insertTimeRange(CMTimeRange(start: .zero, duration: duration),
                                            of: asset, at: composition.duration)
        }
        let url = fresh(first.deletingLastPathComponent())
        guard let exporter = AVAssetExportSession(asset: composition, presetName: AVAssetExportPresetAppleM4A)
        else { throw Failure.invalidAudio }
        do {
            if #available(iOS 18, macOS 15, *) {
                try await exporter.export(to: url, as: .m4a)
            } else {
                exporter.outputURL = url
                exporter.outputFileType = .m4a
                await exporter.export()
                guard exporter.status == .completed else { throw Failure.invalidAudio }
            }
        } catch {
            try? FileManager.default.removeItem(at: url)
            throw error
        }
        return url
    }
}

struct AudioAttachment: Codable, Equatable {
    enum State: String, Codable { case pending, stored, held }
    let id: String
    let revision: Int
    var state = State.pending

    func url(root: URL, owner: UUID) -> URL {
        root.appendingPathComponent("checkin-audio-" + owner.uuidString, isDirectory: true)
            .appendingPathComponent(id + "-" + String(revision) + ".m4a")
    }

    func matches(_ item: CheckIn) -> Bool { item.id == id && item.revision == revision }

    func stage(_ clip: URL, in root: URL, owner: UUID) throws -> URL {
        let destination = url(root: root, owner: owner)
        let size = try clip.resourceValues(forKeys: [.fileSizeKey]).fileSize ?? 0
        guard (1...VoiceClip.maximum).contains(size) else { throw VoiceClip.Failure.invalidAudio }
        let manager = FileManager.default
        try manager.createDirectory(at: destination.deletingLastPathComponent(), withIntermediateDirectories: true,
                                    attributes: [.protectionKey: FileProtectionType.complete])
        try manager.copyItem(at: clip, to: destination)
        return destination
    }
}
