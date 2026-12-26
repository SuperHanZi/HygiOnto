import AVFoundation
import SwiftUI
import UIKit

@MainActor
private final class LiveRoom: ObservableObject {
    struct Line: Identifiable {
        let id = UUID()
        let user: Bool
        let text: String
    }

    @Published private(set) var phase = LiveStatus.Phase.idle
    @Published private(set) var lines = [Line]()
    @Published private(set) var transcript = ""
    @Published private(set) var issue: String?
    private let microphone = MandarinSpeech()
    private let speaker = AVSpeechSynthesizer()
    private var monitor: Task<Void, Never>?
    private var transport: Task<Void, Never>?
    private var owner: UUID?
    private var current: UUID?
    private var sender: CheckInSender?
    private var bridge: Bridge?
    private var stats = LiveStatus(phase: .idle)
    private var lastPreview = ""
    private var echo: String?
    private var echoUntil = 0.0
    private var speakingSince = 0.0
    private var playbackObserved = false
    private var lastChange = 0.0
    private var started = 0.0
    private var voiceBegan = 0.0
    private var now: Double { ProcessInfo.processInfo.systemUptime }
    var active: Bool { owner != nil }
    var askingPermission: Bool { microphone.phase == .asking }

    private func mark(_ next: LiveStatus.Phase) {
        phase = next
        stats.phase = next
        stats.at = ISO8601DateFormatter().string(from: Date())
        guard let url = try? LocalStore.url().deletingLastPathComponent().appendingPathComponent("live-status.json") else { return }
        try? JSONEncoder().encode(stats).write(to: url, options: [.atomic, .completeFileProtection])
    }

    func start(_ sender: CheckInSender, _ bridge: Bridge) {
        guard !active, UIApplication.shared.applicationState == .active else { return }
        sender.activate()
        guard let id = bridge.checkInOwner, sender.queue?.owner == id, sender.queue?.blocked == nil else {
            issue = "请先检查三康 Hub 配对与同步授权。"
            return
        }
        self.sender = sender
        self.bridge = bridge
        owner = id
        stats = LiveStatus(phase: .starting)
        issue = nil
        lines.removeAll()
        mark(.starting)
        microphone.start(live: true) { _, _ in }
        started = now
        lastChange = now
        monitor = Task { [weak self] in
            while !Task.isCancelled {
                do { try await Task.sleep(for: .milliseconds(100)) } catch { return }
                guard let self, self.active else { return }
                self.tick()
            }
        }
    }

    func stop(_ reason: String? = nil, clear: Bool = false) {
        if clear { lines.removeAll() }
        guard active else { return }
        owner = nil
        current = nil
        monitor?.cancel()
        monitor = nil
        transport?.cancel()
        transport = nil
        speaker.stopSpeaking(at: .immediate)
        microphone.cancel()
        transcript = ""
        lastPreview = ""
        echo = nil
        issue = reason
        sender = nil
        bridge = nil
        mark(reason == nil ? .stopped : .failed)
    }

    private func tick() {
        guard bridge?.checkInOwner == owner, sender?.queue?.owner == owner, sender?.queue?.blocked == nil else {
            stop("配对或授权已改变。", clear: true)
            return
        }
        if askingPermission { return }
        guard UIApplication.shared.applicationState == .active else { stop(); return }
        guard microphone.phase == .recording else {
            stop(microphone.message ?? "麦克风暂时不可用，请重试。")
            return
        }
        if phase == .starting {
            speaker.usesApplicationAudioSession = true
            lastChange = now
            mark(.listening)
        }
        if now - started > 1200 { stop("本次对话已满 20 分钟，可重新开始。"); return }
        if microphone.preview != lastPreview {
            lastPreview = microphone.preview
            if !lastPreview.isEmpty { receive(lastPreview) }
        }
        guard active else { return }
        if phase == .speaking {
            if speaker.isSpeaking && !playbackObserved {
                playbackObserved = true
                stats.spoken += 1
                mark(.speaking)
            } else if !speaker.isSpeaking && playbackObserved {
                echoUntil = now + 1.2
                lastChange = now
                mark(.listening)
            } else if !playbackObserved && now - speakingSince > 5 {
                stop("未能确认播报，请查看文字回复。")
                return
            }
        }
        if phase != .speaking, echo != nil, now >= echoUntil {
            if transcript.isEmpty, !lastPreview.isEmpty { resetCapture() }
            echo = nil
        }
        if phase == .listening || phase == .holding {
            let quiet = now - lastChange
            if quiet > 75 { stop("已静音一段时间，麦克风已关闭。"); return }
            guard !transcript.isEmpty else { return }
            if now - voiceBegan > 180 || !CheckIn.valid(transcript) {
                stop("这段话过长，未发送。请重新开始，分几段说。")
                return
            }
            let delay = LiveUtterance.delay(transcript)
            if quiet >= delay, microphone.quietFor > 0.6 || quiet > delay + 1 { send() }
        }
    }

    private func receive(_ raw: String) {
        let input = LiveUtterance.input(raw, echo: echo)
        guard !input.isEmpty else {
            if echo != nil { stats.echoes += 1 }
            return
        }
        if phase == .speaking || phase == .waiting {
            interrupt(manual: false)
        }
        if transcript.isEmpty {
            voiceBegan = now
            do { try microphone.captureLiveSpeech() }
            catch { stop("无法暂存这段原声，已停止。"); return }
        }
        guard transcript != input else { return }
        transcript = input
        lastChange = now
        let next: LiveStatus.Phase = LiveUtterance.delay(input).isInfinite ? .holding : .listening
        if next != phase { mark(next) }
    }

    private func resetCapture() {
        microphone.rotateLiveSpeech(keep: false)
        lastPreview = ""
        transcript = ""
        lastChange = now
    }

    func interrupt(manual: Bool) {
        guard active else { return }
        current = nil
        transport?.cancel()
        transport = nil
        if phase == .speaking {
            speaker.stopSpeaking(at: .immediate)
            echoUntil = now + 1.2
        }
        stats.interruptions += 1
        if manual { resetCapture() }
        mark(.listening)
    }

    func send() {
        guard let id = owner, let sender, let bridge, id == bridge.checkInOwner,
              UIApplication.shared.applicationState == .active,
              !transcript.isEmpty, CheckIn.valid(transcript), phase == .listening || phase == .holding else { return }
        let text = transcript
        guard let clip = microphone.rotateLiveSpeech(keep: true) else {
            stop("这段原声未能保存，未发送。")
            return
        }
        defer { try? FileManager.default.removeItem(at: clip) }
        transcript = ""
        lastPreview = ""
        echo = nil
        let item: CheckIn
        do { item = try sender.submit(text, source: .voice, correcting: nil, for: id, clip: clip) }
        catch { stop("未能保存这段话，请检查本机空间与配对。"); return }
        lines.append(Line(user: true, text: text))
        stats.turns += 1
        let ticket = UUID()
        current = ticket
        mark(.waiting)
        transport = Task { [weak self] in
            do {
                let result = try await sender.liveReply(to: item, owner: id) { question, owner in
                    try await bridge.requestDialogue(question, for: owner, live: true)
                }
                guard !Task.isCancelled, let self, self.current == ticket else { return }
                guard self.owner == bridge.checkInOwner, UIApplication.shared.applicationState == .active else {
                    self.stop(clear: true); return
                }
                switch result {
                case .ready(let answer): self.speak(answer)
                case .disabled: self.stop("实时回答未启用或授权已失效。")
                case .timedOut: self.stop("等待回复超时，已停止收音。")
                default: self.stop("暂时未收到有效回复，已停止收音。")
                }
            } catch {
                guard !Task.isCancelled, let self, self.current == ticket else { return }
                self.stop("对话连接中断，已提交的记录可在「说一说」查看。")
            }
        }
    }

    private func speak(_ answer: String) {
        // A late server response must not erase speech that arrived just before the next UI tick.
        if !microphone.preview.isEmpty { receive(microphone.preview) }
        guard phase == .waiting else { return }
        current = nil
        lines.append(Line(user: false, text: answer))
        stats.replies += 1
        guard let voice = AVSpeechSynthesisVoice(language: "zh-CN") else {
            stop("本机没有可用的普通话声音，请查看文字回复。")
            return
        }
        resetCapture()
        echo = answer
        let utterance = AVSpeechUtterance(string: answer)
        utterance.voice = voice
        utterance.rate = AVSpeechUtteranceDefaultSpeechRate
        speakingSince = now
        playbackObserved = false
        mark(.speaking)
        speaker.speak(utterance)
    }
}

struct LiveEntry: View {
    @ObservedObject var sender: CheckInSender
    @ObservedObject var bridge: Bridge
    @State private var visible = false

    var body: some View {
        Button { visible = true } label: {
            HStack(spacing: 12) {
                Image(systemName: "waveform.circle.fill").font(.largeTitle)
                VStack(alignment: .leading, spacing: 4) {
                    Text("实时对话").font(.title3.bold())
                    Text("边说边聊，随时打断").font(.subheadline)
                }
                Spacer()
                Image(systemName: "chevron.right").font(.subheadline.bold())
            }
            .foregroundStyle(.white).padding(16).contentShape(Rectangle())
            .background(Color.healthFill.gradient, in: RoundedRectangle(cornerRadius: 18))
        }
        .buttonStyle(.plain)
        .sheet(isPresented: $visible) { LivePanel(sender: sender, bridge: bridge) }
    }
}

private struct LivePanel: View {
    @ObservedObject var sender: CheckInSender
    @ObservedObject var bridge: Bridge
    @Environment(\.dismiss) private var dismiss
    @Environment(\.scenePhase) private var scene
    @StateObject private var room = LiveRoom()

    private var title: String {
        switch room.phase {
        case .idle: return "想聊点什么？"
        case .starting: return "正在准备麦克风"
        case .listening: return "正在听你说"
        case .holding: return "等你继续说"
        case .waiting: return "正在等三康回答"
        case .speaking: return "正在播报，可以插话"
        case .stopped: return "对话已结束"
        case .failed: return "已停止收音"
        }
    }

    var body: some View {
        NavigationStack {
            VStack(spacing: 8) {
                Label(title, systemImage: room.active ? "waveform" : "mic.circle")
                    .font(.title3.bold()).foregroundStyle(Color.healthAction)
                    .padding(.vertical, 10)
                ScrollViewReader { scroll in
                    ScrollView {
                        LazyVStack(alignment: .leading, spacing: 14) {
                            if !room.active {
                                Text("开始后会持续收音。停顿约两秒，每轮文字与原声自动保存到三康 Hub。Magpie 只将文字与必要摘要发给模型，回答会自动读出，也可能接着提问。")
                                Text("请在安静、私密的地方使用，避免录入旁人的声音。可以说“等一下”留出思考时间。退出或切到后台会停止。")
                                    .foregroundStyle(Color(uiColor: .secondaryLabel)).font(.subheadline)
                            }
                            ForEach(room.lines) { line in
                                VStack(alignment: .leading, spacing: 6) {
                                    Text(line.user ? "你" : "三康 · Magpie")
                                        .font(.caption.bold()).foregroundStyle(Color.healthAction)
                                    Text(verbatim: line.text).lineSpacing(3).textSelection(.enabled)
                                }
                                .frame(maxWidth: .infinity, alignment: .leading).padding(14)
                                .background(line.user ? Color(uiColor: .secondarySystemGroupedBackground) : Color.healthAction.opacity(0.10),
                                            in: RoundedRectangle(cornerRadius: 16))
                            }
                            if let issue = room.issue {
                                Text(issue).font(.callout).foregroundStyle(Color(uiColor: .label))
                            }
                            if room.active {
                                Text(verbatim: room.transcript.isEmpty ? "说完会自动发送，也可以点按发送。" : room.transcript)
                                    .font(room.transcript.isEmpty ? .subheadline : .body)
                                    .foregroundStyle(Color(uiColor: room.transcript.isEmpty ? .secondaryLabel : .label))
                            }
                            Color.clear.frame(height: 1).id("end")
                        }.padding(.horizontal, 18)
                    }
                    .onChange(of: room.lines.count) { _, _ in scroll.scrollTo("end", anchor: .bottom) }
                    .onChange(of: room.transcript) { _, _ in scroll.scrollTo("end", anchor: .bottom) }
                    .onChange(of: room.phase) { _, phase in
                        if phase == .failed { scroll.scrollTo("end", anchor: .bottom) }
                    }
                }
                controls.padding(.horizontal, 18).padding(.bottom, 12)
            }
            .background(Color(uiColor: .systemGroupedBackground))
            .navigationTitle("实时对话").navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("关闭") { room.stop(clear: true); dismiss() }
                }
            }
        }
        .privacySensitive()
        .overlay { if scene != .active { Color(uiColor: .systemBackground).ignoresSafeArea() } }
        .onDisappear { room.stop(clear: true) }
        .onChange(of: scene) { _, next in
            if next == .background || (next == .inactive && !room.askingPermission) {
                room.stop(clear: true)
            }
        }
        .onChange(of: bridge.checkInOwner) { _, _ in room.stop(clear: true) }
        .onReceive(NotificationCenter.default.publisher(for: AVAudioSession.interruptionNotification)) { notice in
            if notice.userInfo?[AVAudioSessionInterruptionTypeKey] as? UInt == AVAudioSession.InterruptionType.began.rawValue {
                room.stop("语音被中断，请重新开始。")
            }
        }
    }

    @ViewBuilder private var controls: some View {
        if room.active {
            HStack(spacing: 14) {
                if room.phase == .waiting || room.phase == .speaking {
                    Button { room.interrupt(manual: true) } label: {
                        Label("打断", systemImage: "hand.raised").frame(maxWidth: .infinity)
                    }.buttonStyle(.bordered)
                } else {
                    Button { room.send() } label: {
                        Label("发送", systemImage: "arrow.up.circle").frame(maxWidth: .infinity)
                    }.buttonStyle(.bordered).disabled(room.transcript.isEmpty)
                }
                Button(role: .destructive) { room.stop() } label: {
                    Label("结束", systemImage: "stop.fill").frame(maxWidth: .infinity)
                }.buttonStyle(.borderedProminent)
            }.controlSize(.large)
        } else {
            Button { room.start(sender, bridge) } label: {
                Label("开始实时对话", systemImage: "mic.fill").frame(maxWidth: .infinity)
            }.buttonStyle(.borderedProminent).tint(.healthFill).controlSize(.large)
        }
    }
}
