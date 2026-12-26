import Combine
import Foundation

/// Explicit self-report. No snapshot values, credential, audio or local state on the wire.
struct CheckIn: Codable, Equatable, Identifiable {
    enum Source: String, Codable { case voice, text }
    let id: String
    let revision: Int
    let recordedAt: String
    let timeZone: String
    let source: Source
    let text: String

    static func valid(_ text: String) -> Bool {
        !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty && text.unicodeScalars.count <= 2000
    }

    func body() throws -> Data {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys]
        let data = try encoder.encode(self)
        guard Self.valid(text), (1...Int(Int32.max)).contains(revision),
              UUID(uuidString: id)?.uuidString.lowercased() == id, data.count <= 32768
        else { throw CheckInQueue.Failure.invalid }
        return data
    }

    func accepts(_ status: Int, _ data: Data) -> Bool {
        status == 200 && data.count <= 4096 && matched(data)?["status"] as? String == "stored"
    }
}

struct CheckInQueue: Codable {
    enum Failure: Error { case invalid, wrongPair, stale }
    let owner: UUID
    private(set) var pending = [CheckIn]()
    private var recent = [CheckIn]()
    // Absent in build 15. No old entry can implicitly become a chat request.
    private var attachments: [AudioAttachment]?
    var waitingAudio: Int { attachments?.filter { $0.state != .stored }.count ?? 0 }
    func audio(_ item: CheckIn) -> AudioAttachment? { attachments?.first { $0.matches(item) } }
    var nextAudio: AudioAttachment? {
        guard blocked == nil else { return nil }
        return attachments?.first { clip in
            clip.state == .pending && !pending.contains(where: clip.matches)
        }
    }

    mutating func attach(_ clip: AudioAttachment) {
        if attachments == nil { attachments = [] }
        attachments?.append(clip)
    }

    mutating func setAudio(_ clip: AudioAttachment, state: AudioAttachment.State) throws {
        guard let index = attachments?.firstIndex(of: clip) else { throw Failure.stale }
        attachments?[index].state = state
    }

    private var turns: [String: DialogueTurn]?
    var blocked: CheckInDelivery?

    func turn(_ item: CheckIn) -> DialogueTurn? {
        guard let turn = turns?[item.id], turn.revision == item.revision else { return nil }
        return turn
    }

    var question: CheckIn? {
        guard blocked == nil else { return nil }
        return recent.first { turn($0)?.state.waiting == true && !held.contains($0.id) }
    }

    mutating func update(_ item: CheckIn, _ response: DialogueReply, now: Date = Date()) throws {
        guard question == item, var turn = turn(item) else { throw Failure.stale }
        if turn.deadline == nil { turn.deadline = now.addingTimeInterval(135) }
        turn.apply(response)
        turns?[item.id] = turn
    }

    private(set) var held = Set<String>()

    init(owner: UUID) { self.owner = owner }

    var latest: [CheckIn] {
        var seen = Set<String>()
        return (recent + pending).reversed().filter { seen.insert($0.id).inserted }
    }
    var next: CheckIn? { pending.first { !held.contains($0.id) } }

    @discardableResult
    mutating func enqueue(_ text: String, source: CheckIn.Source, correcting old: CheckIn? = nil,
                          now: Date = Date(), zone: TimeZone = .current, ask: Bool = false) throws -> CheckIn {
        if let old {
            guard old.revision < Int32.max, latest.contains(old), old.text != text, !held.contains(old.id)
            else { throw Failure.stale }
        }
        let item = CheckIn(id: old?.id ?? UUID().uuidString.lowercased(), revision: (old?.revision ?? 0) + 1,
                           recordedAt: old?.recordedAt ?? ISO8601DateFormatter().string(from: now),
                           timeZone: old?.timeZone ?? zone.identifier, source: source, text: text)
        _ = try item.body()
        if ask {
            if turns == nil { turns = [:] }
            turns?[item.id] = DialogueTurn(revision: item.revision)
        } else { turns?[item.id] = nil }
        pending.append(item)
        return item
    }

    mutating func acknowledge(_ item: CheckIn) throws {
        guard next == item, let index = pending.firstIndex(of: item) else { throw Failure.stale }
        pending.remove(at: index)
        attachments?.removeAll { $0.id == item.id && $0.revision < item.revision && $0.state == .stored }
        recent.removeAll { $0.id == item.id }
        recent.append(item)
        // Keep open questions until they finish, even during a long offline replay.
        while recent.count > 30, let index = recent.firstIndex(where: { turn($0)?.state.waiting != true }) {
            let removed = recent.remove(at: index)
            attachments?.removeAll { $0.matches(removed) && $0.state == .stored }
            if turn(removed) != nil { turns?[removed.id] = nil }
        }
    }

    mutating func rememberLiveAnswer(_ item: CheckIn, answer: String) throws {
        guard recent.contains(item), latest.contains(item), turn(item) == nil else { throw Failure.stale }
        if turns == nil { turns = [:] }
        turns?[item.id] = DialogueTurn(revision: item.revision, state: .ready, answer: answer)
    }

    mutating func hold(_ item: CheckIn) throws {
        guard next == item else { throw Failure.stale }
        held.insert(item.id)
    }

    mutating func resume() {
        held.removeAll()
        blocked = nil
        for index in 0..<(attachments?.count ?? 0) where attachments?[index].state == .held {
            attachments?[index].state = .pending
        }
    }

    static func open(_ url: URL, owner: UUID) throws -> Self {
        let data: Data
        do { data = try Data(contentsOf: url) }
        catch CocoaError.fileReadNoSuchFile { return Self(owner: owner) }
        let stored = try JSONDecoder().decode(Self.self, from: data)
        guard stored.owner == owner else { throw Failure.wrongPair }
        guard stored.attachments?.allSatisfy({ UUID(uuidString: $0.id)?.uuidString.lowercased() == $0.id
            && (1...Int(Int32.max)).contains($0.revision) }) ?? true else { throw Failure.invalid }
        return stored
    }

    func save(to url: URL) throws {
        try JSONEncoder().encode(self).write(to: url, options: [.atomic, .completeFileProtection])
    }
}

enum CheckInDelivery: String, Codable { case queued, stored, invalidReceipt, unauthorized, conflict, deferred }

/// Independent of the health pipeline. The published queue changes only after atomic persistence.
@MainActor
final class CheckInSender: ObservableObject {
    private let report: (CheckInStatus.Event) -> Void
    private let owner: () -> UUID?
    private let file: (UUID) throws -> URL
    private let dialogue: (CheckIn, UUID) async throws -> DialogueReply
    private let upload: (AudioAttachment, URL, UUID) async throws -> CheckInDelivery
    private var audioWorker: Task<Void, Never>?
    private var waitingToRetryAudio = false
    private var conversation: Task<Void, Never>?
    private let post: (CheckIn, UUID) async throws -> CheckInDelivery
    private var worker: Task<Void, Never>?
    private var timer: Task<Void, Never>?
    private var delay = 10
    @Published private(set) var queue: CheckInQueue?
    @Published private(set) var status = "记下感受、饮食或活动，也可以提问"
    @Published private(set) var sending = false

    init(owner: @escaping () -> UUID?, file: @escaping (UUID) throws -> URL,
         report: @escaping (CheckInStatus.Event) -> Void = { _ in },
         dialogue: @escaping (CheckIn, UUID) async throws -> DialogueReply = { _, _ in .disabled },
         upload: @escaping (AudioAttachment, URL, UUID) async throws -> CheckInDelivery = { _, _, _ in .unauthorized },
         post: @escaping (CheckIn, UUID) async throws -> CheckInDelivery) {
        self.owner = owner
        self.file = file
        self.post = post
        self.report = report
        self.dialogue = dialogue
        self.upload = upload
    }

    func disconnect() {
        pause()
        queue = nil
        status = "请先连接三康 Hub"
    }

    func pause() {
        audioWorker?.cancel()
        audioWorker = nil
        waitingToRetryAudio = false
        conversation?.cancel()
        conversation = nil
        timer?.cancel()
        timer = nil
        worker?.cancel()
        worker = nil
        sending = false
    }

    func activate() {
        guard let id = owner() else { disconnect(); return }
        if queue?.owner != id {
            pause()
            queue = nil
            do { queue = try CheckInQueue.open(file(id), owner: id) }
            catch { status = "本机记录暂不可用，请解锁后重试"; return }
        }
        flush()
    }

    private func persist(_ value: CheckInQueue) throws {
        guard owner() == value.owner else { throw CheckInQueue.Failure.wrongPair }
        try value.save(to: file(value.owner))
        queue = value
    }

    @discardableResult
    func submit(_ text: String, source: CheckIn.Source, correcting: CheckIn?, for id: UUID, ask: Bool = false, clip: URL? = nil) throws -> CheckIn {
        guard var value = queue, value.owner == id else { throw CheckInQueue.Failure.wrongPair }
        let item = try value.enqueue(text, source: source, correcting: correcting, ask: ask)
        if let clip {
            guard source == .voice else { throw CheckInQueue.Failure.invalid }
            let audio = AudioAttachment(id: item.id, revision: item.revision)
            let saved = try audio.stage(clip, in: file(id).deletingLastPathComponent(), owner: id)
            value.attach(audio)
            do { try persist(value) }
            catch { try? FileManager.default.removeItem(at: saved); throw error }
            report(.audio(.pending, value.waitingAudio))
        } else { try persist(value) }
        if ask { report(.dialogue(.queued)) }
        report(.delivery(.queued, source, value.pending.count))
        flush()
        return item
    }

    // The live request exists only during this foreground turn. Restarting the app may
    // deliver a queued note or audio, but never initiates or replays a live conversation.
    func liveReply(to item: CheckIn, owner id: UUID,
                   request: (CheckIn, UUID) async throws -> DialogueReply) async throws -> DialogueReply {
        let deadline = ContinuousClock.now.advanced(by: .seconds(75))
        while ContinuousClock.now < deadline {
            try Task.checkCancellation()
            guard owner() == id, let value = queue, value.owner == id, value.latest.contains(item),
                  value.turn(item) == nil, value.blocked == nil, !value.held.contains(item.id) else {
                throw CheckInQueue.Failure.stale
            }
            if value.pending.contains(item) {
                guard sending else { throw URLError(.notConnectedToInternet) }
                try await Task.sleep(for: .milliseconds(75))
                continue
            }
            let result = try await request(item, id)
            try Task.checkCancellation()
            guard owner() == id, var current = queue, current.owner == id, current.blocked == nil,
                  current.latest.contains(item) else { throw CheckInQueue.Failure.stale }
            switch result {
            case .pending: continue
            case .busy: try await Task.sleep(for: .milliseconds(800))
            case .ready(let answer):
                try current.rememberLiveAnswer(item, answer: answer)
                try persist(current)
                report(.dialogue(.ready))
                return result
            default: return result
            }
        }
        return .timedOut
    }

    func retry() {
        guard !sending, var value = queue else { activate(); return }
        if waitingToRetryAudio {
            audioWorker?.cancel()
            audioWorker = nil
            waitingToRetryAudio = false
        }
        value.resume()
        do { try persist(value); flush() }
        catch { status = "无法保存，请稍后重试" }
    }

    private func startAudio() {
        guard audioWorker == nil, let value = queue, value.nextAudio != nil, value.owner == owner() else { return }
        audioWorker = Task { [weak self] in await self?.transferAudio(value.owner) }
    }

    private func transferAudio(_ id: UUID) async {
        defer { if !Task.isCancelled { audioWorker = nil } }
        var seconds = 10
        while !Task.isCancelled, owner() == id, let attachment = queue?.nextAudio {
            do {
                let url = try attachment.url(root: file(id).deletingLastPathComponent(), owner: id)
                let delivery = try await upload(attachment, url, id)
                guard !Task.isCancelled, owner() == id, var value = queue else { return }
                let state: AudioAttachment.State = delivery == .stored ? .stored : .held
                try value.setAudio(attachment, state: state)
                if delivery == .unauthorized { value.blocked = .unauthorized }
                try persist(value)
                report(.audio(state, value.waitingAudio))
                if state == .stored { try? FileManager.default.removeItem(at: url) }
                seconds = 10
            } catch {
                guard !Task.isCancelled, owner() == id else { return }
                waitingToRetryAudio = true
                do { try await Task.sleep(for: .seconds(seconds)) } catch { return }
                waitingToRetryAudio = false
                seconds = min(300, seconds * 2)
            }
        }
    }

    private func startAttachmentsAndDialogue() {
        startAudio()
        guard conversation == nil, let value = queue, value.question != nil, value.owner == owner() else { return }
        conversation = Task { [weak self] in await self?.poll(value.owner) }
    }

    private func poll(_ id: UUID) async {
        defer { if !Task.isCancelled { conversation = nil } }
        while !Task.isCancelled, owner() == id, let item = queue?.question {
            do {
                if queue?.turn(item)?.deadline == nil {
                    try saveReply(.pending, for: item)
                }
                guard let deadline = queue?.turn(item)?.deadline else { return }
                if deadline <= Date() { try saveReply(.timedOut, for: item); continue }
                let result: DialogueReply
                do { result = try await dialogue(item, id) }
                catch { result = .busy }
                guard !Task.isCancelled, owner() == id else { return }
                guard queue?.question == item else { continue }
                try saveReply(result, for: item)
                if queue?.question == item {
                    try await Task.sleep(for: .seconds(result == .busy ? 5 : 3))
                }
            } catch {
                if !Task.isCancelled { status = "暂时未能保存回复，请重新打开查看" }
                return
            }
        }
    }

    private func saveReply(_ response: DialogueReply, for item: CheckIn) throws {
        guard var value = queue else { throw CheckInQueue.Failure.stale }
        try value.update(item, response)
        try persist(value)
        if let turn = value.turn(item) { report(.dialogue(turn.state)) }
    }

    private func flush() {
        startAttachmentsAndDialogue()
        guard worker == nil, let value = queue, value.owner == owner() else { return }
        timer?.cancel()
        timer = nil
        if let reason = value.blocked {
            status = reason == .unauthorized ? "Hub 授权失效，待发送记录已保留" : "Hub 回执不匹配，已暂停发送"
            return
        }
        guard value.next != nil else {
            if value.pending.isEmpty {
                status = value.latest.isEmpty ? "记下感受、饮食或活动，也可以提问" : "三康 Hub 已收到文字"
            } else { status = "有记录被拒收，已保留在本机" }
            return
        }
        sending = true
        status = "正在发送 · 还剩 \(value.pending.count) 条"
        worker = Task { [weak self] in await self?.drain(value.owner) }
    }

    private func drain(_ id: UUID) async {
        defer {
            if !Task.isCancelled { sending = false; worker = nil }
        }
        while !Task.isCancelled, owner() == id, let item = queue?.next {
            do {
                let delivery = try await post(item, id)
                guard !Task.isCancelled, owner() == id, var value = queue else { return }
                switch delivery {
                case .stored: try value.acknowledge(item)
                case .conflict: try value.hold(item)
                case .unauthorized, .invalidReceipt: value.blocked = delivery
                case .queued, .deferred: throw CheckInQueue.Failure.invalid
                }
                try persist(value)
                report(.delivery(delivery, item.source, value.pending.count))
                startAttachmentsAndDialogue()
                if value.blocked != nil {
                    status = delivery == .unauthorized ? "Hub 授权失效，待发送记录已保留" : "Hub 回执不匹配，已暂停发送"
                    return
                }
                delay = 10
            } catch {
                guard !Task.isCancelled, owner() == id else { return }
                report(.delivery(.deferred, item.source, queue?.pending.count ?? 0))
                status = "已存本机，稍后自动重试"
                let seconds = delay
                delay = min(300, delay * 2)
                timer = Task { [weak self] in
                    do { try await Task.sleep(for: .seconds(seconds)) } catch { return }
                    self?.flush()
                }
                return
            }
        }
        guard !Task.isCancelled, let value = queue else { return }
        status = value.pending.isEmpty ? "三康 Hub 已收到文字" : "有记录被拒收，已保留在本机"
    }
}

/// Device acceptance probe. Only the last outcome of each stage is retained.
struct CheckInStatus: Codable {
    enum Authorization: String, Codable { case denied, microphoneDenied, granted }
    enum Recognition: String, Codable { case unavailable, cancelled, recording, partial, completed, failed, interrupted }
    enum Event {
        case authorization(Authorization)
        case recognition(Recognition, segments: Int? = nil)
        case audio(AudioAttachment.State, Int)
        case delivery(CheckInDelivery, CheckIn.Source, Int)
        case dialogue(DialogueTurn.State)
    }
    private struct Stamp<Value: Codable>: Codable {
        let status: Value
        var at = ISO8601DateFormatter().string(from: Date())
        var source: CheckIn.Source?
        var pending: Int?
        var segments: Int?
    }
    private var authorization: Stamp<Authorization>?
    private var recognition: Stamp<Recognition>?
    private var send: Stamp<CheckInDelivery>?
    private var audio: Stamp<AudioAttachment.State>?
    private var dialogue: Stamp<DialogueTurn.State>?
    private static let name = "checkin-status.json"

    static func queueURL(_ directory: URL, owner: UUID) -> URL {
        directory.appendingPathComponent("checkins-" + owner.uuidString + ".json")
    }

    static func record(_ event: Event, in directory: URL) throws {
        let url = directory.appendingPathComponent(name)
        var log = (try? JSONDecoder().decode(Self.self, from: Data(contentsOf: url))) ?? Self()
        switch event {
        case .authorization(let result): log.authorization = Stamp(status: result)
        case .recognition(let result, let count): log.recognition = Stamp(status: result, segments: count)
        case .audio(let state, let pending): log.audio = Stamp(status: state, pending: pending)
        case .dialogue(let result): log.dialogue = Stamp(status: result)
        case .delivery(let result, let source, let pending):
            log.send = Stamp(status: result, source: source, pending: pending)
        }
        try JSONEncoder().encode(log).write(to: url, options: [.atomic, .completeFileProtection])
    }

    static func clear(in directory: URL) throws {
        let manager = FileManager.default
        for file in try manager.contentsOfDirectory(at: directory, includingPropertiesForKeys: nil) {
            let base = file.deletingPathExtension().lastPathComponent
            if file.lastPathComponent == "checkin-drafts" || (base.hasPrefix("checkin-audio-")
                && UUID(uuidString: String(base.dropFirst("checkin-audio-".count))) != nil)
                || file.lastPathComponent == name || file.lastPathComponent == "live-status.json" || (file.pathExtension == "json" && base.hasPrefix("checkins-")
                && UUID(uuidString: String(base.dropFirst("checkins-".count))) != nil) {
                try manager.removeItem(at: file)
            }
        }
    }
}
