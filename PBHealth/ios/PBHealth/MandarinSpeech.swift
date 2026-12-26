import AVFoundation
import Speech
import UIKit

/// Keep one audio tap alive across recognizer finals. Only the active request receives live buffers.
private final class SpeechInput: @unchecked Sendable {
    private let lock = NSLock()
    private var current: SFSpeechAudioBufferRecognitionRequest?
    private var writer: VoiceClip?
    private var live = false
    private var onset = [AVAudioPCMBuffer]()
    private var duration: Double = 0
    private var lastSound = -Double.infinity

    /// Bounded volatile lead-in compensates for speech recognition latency. No live file
    /// is opened until a non-echo transcript is detected. Drop pre-roll on stop or playback.
    func resetLeadIn(active: Bool) {
        lock.lock()
        defer { lock.unlock() }
        live = active
        onset.removeAll()
        duration = 0
        lastSound = -.infinity
    }

    var quietFor: TimeInterval {
        lock.lock()
        defer { lock.unlock() }
        return ProcessInfo.processInfo.systemUptime - lastSound
    }

    func setWriter(_ value: VoiceClip?) {
        lock.lock()
        writer = value
        if let value, live {
            for buffer in onset { value.append(buffer) }
            onset.removeAll()
            duration = 0
        }
        lock.unlock()
    }

    func replace(with next: SFSpeechAudioBufferRecognitionRequest?) {
        lock.lock()
        let old = current
        current = next
        lock.unlock()
        old?.endAudio()
    }

    func receive(_ buffer: AVAudioPCMBuffer) {
        lock.lock()
        defer { lock.unlock() }
        current?.append(buffer)
        writer?.append(buffer)
        guard live, buffer.frameLength > 0 else { return }
        if let channel = buffer.floatChannelData?[0] {
            var energy: Float = 0
            let count = Int(buffer.frameLength)
            for i in 0..<count { energy += channel[i] * channel[i] }
            if energy > 0.0004 * Float(count) { lastSound = ProcessInfo.processInfo.systemUptime }
        }
        if writer == nil, let copy = buffer.copy() as? AVAudioPCMBuffer {
            onset.append(copy)
            duration += Double(copy.frameLength) / copy.format.sampleRate
            while duration > 1.8, !onset.isEmpty {
                let first = onset.removeFirst()
                duration -= Double(first.frameLength) / first.format.sampleRate
            }
        }
    }
}

@MainActor
final class MandarinSpeech: ObservableObject {
    enum Phase { case idle, asking, recording, finishing }
    @Published private(set) var phase = Phase.idle
    @Published private(set) var preview = ""
    @Published private(set) var message: String?
    private var sessionID: UUID?
    private var recognizer: SFSpeechRecognizer?
    private var engine: AVAudioEngine?
    private let inputStream = SpeechInput()
    private var segments = SpeechSegments()
    private var segmentID: UUID?
    private var failures = 0
    private var uncertain = false
    @Published private(set) var secondsLeft = 180
    private var recognition: SFSpeechRecognitionTask?
    private var timeout: Task<Void, Never>?
    private var permissionTask: Task<Void, Never>?
    private var apply: ((String, URL?) -> Void)?
    private var writer: VoiceClip?
    private var audioActive = false
    private var live = false
    var quietFor: TimeInterval { inputStream.quietFor }

    func captureLiveSpeech() throws {
        guard live, phase == .recording, let engine else { throw VoiceClip.Failure.invalidAudio }
        guard writer == nil else { return }
        let format = engine.inputNode.outputFormat(forBus: 0)
        writer = try VoiceClip(directory: LocalStore.draftDirectory(), format: format)
        inputStream.setWriter(writer)
    }

    /// Rotate just the recognition request and local clip. The microphone stays open.
    @discardableResult
    func rotateLiveSpeech(keep: Bool) -> URL? {
        guard live, phase == .recording, let id = sessionID, let recognizer else { return nil }
        segmentID = nil
        recognition?.cancel()
        inputStream.setWriter(nil)
        inputStream.resetLeadIn(active: true)
        let file = keep ? writer?.finish() : nil
        if !keep { writer?.cancel() }
        writer = nil
        segments = SpeechSegments()
        preview = ""
        failures = 0
        nextSegment(id, recognizer)
        return file
    }


    func start(live: Bool = false, apply: @escaping (String, URL?) -> Void) {
        guard phase == .idle else { return }
        message = nil
        guard let recognizer = SFSpeechRecognizer(locale: Locale(identifier: "zh-CN")),
              recognizer.supportsOnDeviceRecognition else {
            LocalStore.checkInStatus(.recognition(.unavailable))
            message = "本机暂不支持普通话转写，请打字。"
            return
        }
        segments = SpeechSegments()
        secondsLeft = 180
        failures = 0
        uncertain = false
        self.live = live
        self.apply = apply
        self.recognizer = recognizer
        let id = UUID()
        sessionID = id
        phase = .asking
        permissionTask = Task {
            let speech = await withCheckedContinuation { continuation in
                SFSpeechRecognizer.requestAuthorization { continuation.resume(returning: $0) }
            }
            guard sessionID == id else { return }
            guard speech == .authorized else {
                LocalStore.checkInStatus(.authorization(.denied))
                cancel("语音识别未授权，可在系统设置中开启，也可以打字。")
                return
            }
            let allowed = await AVAudioApplication.requestRecordPermission()
            guard sessionID == id else { return }
            guard allowed else {
                LocalStore.checkInStatus(.authorization(.microphoneDenied))
                cancel("麦克风未授权，可在系统设置中开启，也可以打字。")
                return
            }
            LocalStore.checkInStatus(.authorization(.granted))
            // Permission sheets briefly move the scene to inactive.
            for _ in 0..<20 where UIApplication.shared.applicationState == .inactive {
                do { try await Task.sleep(for: .milliseconds(100)) } catch { return }
            }
            guard sessionID == id else { return }
            guard UIApplication.shared.applicationState == .active,
                  recognizer.supportsOnDeviceRecognition, recognizer.isAvailable else {
                cancel("本机转写暂不可用，请打字或稍后重试。", result: .unavailable)
                return
            }
            do { try record(id, recognizer) }
            catch { cancel("无法启动录音，请打字或稍后重试。", result: .failed) }
        }
    }

    private func record(_ id: UUID, _ recognizer: SFSpeechRecognizer) throws {
        let session = AVAudioSession.sharedInstance()
        if live {
            try session.setCategory(.playAndRecord, mode: .voiceChat, options: [.defaultToSpeaker])
        } else { try session.setCategory(.record, mode: .measurement) }
        try session.setActive(true)
        audioActive = true
        guard session.isInputAvailable else {
            cancel("麦克风暂不可用，请打字。", result: .unavailable)
            return
        }
        let engine = AVAudioEngine()
        let input = engine.inputNode
        if live { try input.setVoiceProcessingEnabled(true) }
        let format = input.outputFormat(forBus: 0)
        guard format.sampleRate > 0, format.channelCount > 0 else {
            cancel("麦克风暂不可用，请打字。", result: .unavailable)
            return
        }
        if live {
            inputStream.resetLeadIn(active: true)
        } else {
            writer = try VoiceClip(directory: LocalStore.draftDirectory(), format: format)
            inputStream.setWriter(writer)
        }
        self.engine = engine
        Self.tap(input, format, inputStream)
        phase = .recording
        nextSegment(id, recognizer)
        engine.prepare()
        try engine.start()
        LocalStore.checkInStatus(.recognition(.recording))
        if live { return }
        timeout = Task { [weak self] in
            for remaining in (0..<180).reversed() {
                do { try await Task.sleep(for: .seconds(1)) } catch { return }
                guard self?.sessionID == id else { return }
                self?.secondsLeft = remaining
            }
            self?.finish()
        }
    }

    private func nextSegment(_ id: UUID, _ recognizer: SFSpeechRecognizer) {
        let key = UUID()
        let started = Date()
        segmentID = key
        let request = SFSpeechAudioBufferRecognitionRequest()
        request.requiresOnDeviceRecognition = true
        request.shouldReportPartialResults = true
        request.addsPunctuation = true
        inputStream.replace(with: request)
        recognition = recognizer.recognitionTask(with: request) { [weak self] result, error in
            let text = result?.bestTranscription.formattedString
            let final = result?.isFinal == true
            let failed = error != nil
            let silence = (error as NSError?)?.code == 1110
            Task { @MainActor in
                guard let self, self.sessionID == id, self.segmentID == key else { return }
                if let text, !text.isEmpty {
                    self.segments.receive(text)
                    self.preview = self.segments.text
                    self.failures = 0
                }
                guard final || failed else { return }
                if self.phase == .finishing {
                    self.complete(partial: !final)
                    return
                }
                if failed && !final {
                    // A natural pause may close an empty recognition request. Only a burst of
                    // immediate failures ends the session. Keep recording through longer pauses.
                    if !silence { self.uncertain = true }
                    self.failures = Date().timeIntervalSince(started) < 1 ? self.failures + 1 : 0
                }
                guard self.failures < 3, let recognizer = self.recognizer,
                      recognizer.supportsOnDeviceRecognition, self.engine?.isRunning == true else {
                    self.interrupt()
                    return
                }
                self.segments.commit()
                self.nextSegment(id, recognizer)
            }
        }
    }

    nonisolated private static func tap(_ input: AVAudioInputNode, _ format: AVAudioFormat,
                                        _ stream: SpeechInput) {
        input.installTap(onBus: 0, bufferSize: 1024, format: format) { buffer, _ in
            stream.receive(buffer)
        }
    }

    private func stopAudio() {
        timeout?.cancel()
        timeout = nil
        engine?.stop()
        engine?.inputNode.removeTap(onBus: 0)
        engine = nil
        inputStream.replace(with: nil)
        inputStream.setWriter(nil)
        inputStream.resetLeadIn(active: false)
        if audioActive {
            try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
            audioActive = false
        }
    }

    func finish() {
        guard phase == .recording else { return }
        phase = .finishing
        stopAudio()
        let id = sessionID
        timeout = Task { [weak self] in
            do { try await Task.sleep(for: .seconds(3)) } catch { return }
            if self?.sessionID == id { self?.complete(partial: true) }
        }
    }

    func interrupt() {
        guard phase != .idle else { return }
        if live { cancel("实时语音已中断，请重新开始。", result: .interrupted); return }
        let transcript = preview
        let append = apply
        stopAudio()
        let clip = writer?.finish()
        writer = nil
        cancel(clip == nil ? "口述中断，原声未保存，请重新口述或改用文字。" : "口述已中断，草稿和原声仍在，可继续口述。", result: .interrupted)
        if clip != nil || !transcript.isEmpty { append?(transcript, clip) }
    }

    private func complete(partial: Bool) {
        let needsReview = partial || uncertain || segments.recovered
        let reachedLimit = secondsLeft == 0
        let transcript = preview
        let append = apply
        let clip = writer?.finish()
        writer = nil
        cancel(result: transcript.isEmpty ? .failed : needsReview ? .partial : .completed)
        if clip != nil || !transcript.isEmpty { append?(transcript, clip) }
        if clip == nil { message = "未能保存原声，请重新口述或仅发送文字。" }
        else if transcript.isEmpty { message = "没有听清，原声已暂存。请补充文字或重新口述。" }
        else {
            if needsReview { message = "转写可能不完整，请核对后继续口述或修改。" }
            else if reachedLimit { message = "已到 3 分钟，文字已保留。可继续口述。" }
        }
    }

    func cancel(_ reason: String? = nil, result: CheckInStatus.Recognition = .cancelled) {
        let active = sessionID != nil
        live = false
        sessionID = nil
        segmentID = nil
        let count = segments.count
        segments = SpeechSegments()
        permissionTask?.cancel()
        permissionTask = nil
        stopAudio()
        writer?.cancel()
        writer = nil
        recognition?.cancel()
        recognition = nil
        recognizer = nil
        phase = .idle
        preview = ""
        apply = nil
        message = reason
        if active { LocalStore.checkInStatus(.recognition(result, segments: count)) }
    }
}
