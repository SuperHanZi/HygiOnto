import SwiftUI
import AVFoundation

struct CheckInEntry: View {
    @ObservedObject var sender: CheckInSender
    @State private var presenting = false
    var body: some View {
        Button {
            sender.activate()
            presenting = true
        } label: {
            HStack(spacing: 14) {
                Image(systemName: "waveform")
                    .font(.title2.bold()).foregroundStyle(.white)
                    .frame(width: 48, height: 48).background(.teal.gradient, in: Circle())
                VStack(alignment: .leading, spacing: 4) {
                    Text("说一说").font(.title3.bold()).foregroundStyle(Color(uiColor: .label))
                    if let queue = sender.queue, let item = queue.featured, let turn = queue.turn(item) {
                        if turn.state == .ready {
                            Label("查看最新回复", systemImage: "bubble.left.fill")
                                .font(.subheadline.bold()).foregroundStyle(Color.healthAction)
                        } else if turn.state.waiting && !queue.held.contains(item.id) {
                            Label("等待回复", systemImage: "ellipsis.bubble").font(.subheadline)
                        } else {
                            Label("查看提问状态", systemImage: "bubble.left").font(.subheadline)
                        }
                    } else { Text("记下感受、饮食和活动，或问个问题").font(.subheadline).foregroundStyle(Color(uiColor: .secondaryLabel)) }
                }
                Spacer()
                Image(systemName: "chevron.right").font(.footnote.bold()).foregroundStyle(Color(uiColor: .secondaryLabel))
            }
            .padding(14).background(.background, in: RoundedRectangle(cornerRadius: 18))
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .sheet(isPresented: $presenting) { CheckInSheet(sender: sender) }
    }
}

private struct CheckInSheet: View {
    @ObservedObject var sender: CheckInSender
    @StateObject private var speech = MandarinSpeech()
    @Environment(\.scenePhase) private var phase
    @Environment(\.dismiss) private var dismiss
    @FocusState private var focused: Bool
    @State private var text = ""
    @State private var clips: [URL] = []
    @State private var preparation: UUID?
    @State private var scrollToQuestion: UUID?
    @State private var expanded = false
    @State private var editing: CheckIn?
    @State private var error: String?

    private var idle: Bool { speech.phase == .idle }
    private var editable: Bool { idle && text.isEmpty && clips.isEmpty && editing == nil }
    private var count: Int { text.unicodeScalars.count }

    var body: some View {
        NavigationStack {
            ScrollViewReader { scroll in
                List {
                    if let queue = sender.queue {
                        if let item = queue.featured {
                            Section("最新问答") {
                                record(item, queue: queue, scroll: scroll, featured: true)
                                    .id("featured")
                            }
                        }
                        Section {
                            composer(queue.owner)
                        } header: {
                            Text(editing == nil ? "本人自述" : "纠正记录 · 保留原时间、旧版本与原声")
                        } footer: {
                            Text("普通话在本机转写。发送后原声保存在三康 Hub，模型只接收文字与必要摘要。离线时先存本机。提问时 Magpie 会使用本次文字和近期对话。不会写入 Apple 健康。")
                        }.id("composer").disabled(preparation != nil)
                        delivery(queue)
                        if !queue.history.isEmpty {
                            Section("最近的记录") {
                                ForEach(queue.history) { item in
                                    record(item, queue: queue, scroll: scroll, featured: false)
                                }
                            }
                        }
                    } else {
                        ContentUnavailableView(sender.status, systemImage: "lock.icloud",
                                               description: Text("请先连接已授权的三康 Hub。"))
                        Button("重新检查") { sender.activate() }
                    }
                }
                .scrollDismissesKeyboard(.interactively)
                .onChange(of: scrollToQuestion) { _, _ in
                    guard editable, !focused else { return }
                    withAnimation { scroll.scrollTo("featured", anchor: .top) }
                }
            }
            .navigationTitle("说一说 · 三康 Hub").navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button(editable ? "完成" : "取消") { clear(); dismiss() }
                }
                ToolbarItemGroup(placement: .keyboard) {
                    Spacer()
                    Button("收起键盘") { focused = false }
                }
            }
        }
        .privacySensitive()
        .interactiveDismissDisabled(!editable)
        .overlay { if phase != .active { Color(uiColor: .systemBackground).ignoresSafeArea() } }
        .onDisappear { clear() }
        .onChange(of: sender.queue?.owner) { _, _ in speech.cancel(); clear() }
        .onChange(of: phase) { _, next in
            if next == .background || (next == .inactive && speech.phase == .recording) {
                speech.interrupt()
            }
        }
        .onReceive(NotificationCenter.default.publisher(for: AVAudioSession.interruptionNotification)) { _ in
            if !idle { speech.interrupt() }
        }
    }

    @ViewBuilder private func composer(_ id: UUID) -> some View {
        TextField("说说今天的状态、饮食和活动，或继续提问…", text: $text, axis: .vertical)
            .lineLimit(4...10).focused($focused).disabled(!idle).autocorrectionDisabled()
        if !speech.preview.isEmpty {
            Text(verbatim: speech.preview).lineLimit(5).truncationMode(.head)
                .foregroundStyle(Color(uiColor: .secondaryLabel))
        }
        if idle {
            Button {
                focused = false
                error = nil
                speech.start { transcript, clip in
                    if let clip { clips.append(clip) }
                    guard !transcript.isEmpty else { return }
                    if !text.isEmpty { text.append("\n") }
                    text.append(transcript)
                }
            } label: { Label(text.isEmpty ? "开始口述" : "继续口述", systemImage: "mic.fill") }
        } else {
            if speech.phase == .recording {
                Label("持续听写中 · 本段还可说 \(speech.secondsLeft) 秒", systemImage: "waveform")
                    .font(.subheadline.monospacedDigit()).foregroundStyle(Color.healthAction)
            }
            HStack {
                if speech.phase == .recording {
                    Button { speech.finish() } label: {
                        Label("结束口述", systemImage: "stop.circle.fill").foregroundStyle(.red)
                    }
                } else {
                    ProgressView()
                    Text(speech.phase == .asking ? "准备中" : "正在转写")
                }
                Spacer()
                Button("取消口述") { speech.cancel() }
            }.buttonStyle(.borderless)
        }
        if !clips.isEmpty {
            HStack {
                Label("附带 \(clips.count) 段原声", systemImage: "waveform")
                Spacer()
                Button("移除原声") { discardClips() }.buttonStyle(.borderless).disabled(!idle)
            }.font(.footnote)
        }
        if preparation != nil { ProgressView("正在整理原声…") }
        if let message = error ?? speech.message {
            Text(message).font(.footnote).foregroundStyle(Color(uiColor: .secondaryLabel))
        }
        HStack {
            Text("\(count) / 2000").font(.caption.monospacedDigit())
                .foregroundStyle(count > 2000 ? Color.red : .secondary)
            Spacer()
            if !editable && idle { Button("放弃") { clear() }.buttonStyle(.borderless) }
        }
        HStack {
            Button("只记录") { submit(id, ask: false) }
                .buttonStyle(.bordered)
            Spacer()
            Button { submit(id, ask: true) } label: {
                Label("发送并提问", systemImage: "paperplane.fill")
            }.buttonStyle(.borderedProminent).tint(.healthFill)
        }
        .disabled(!idle || !CheckIn.valid(text) || editing?.text == text)
    }

    private func submit(_ id: UUID, ask: Bool) {
        guard idle, preparation == nil, CheckIn.valid(text) else { return }
        let ticket = UUID()
        preparation = ticket
        let parts = clips
        Task { @MainActor in
            defer { if ticket == preparation { preparation = nil } }
            do {
                let clip = parts.isEmpty ? nil : try await VoiceClip.join(parts)
                defer { if parts.count > 1, let clip { try? FileManager.default.removeItem(at: clip) } }
                guard ticket == preparation, sender.queue?.owner == id else { return }
                try sender.submit(text, source: clip == nil ? .text : .voice, correcting: editing,
                                  for: id, ask: ask, clip: clip)
                clear()
                if ask { expanded = false; scrollToQuestion = ticket }
            } catch {
                if ticket == preparation { self.error = "暂未保存。请检查本机空间或原声大小（最多 24 MB），再试一次。" }
            }
        }
    }

    private func discardClips() {
        for url in clips { try? FileManager.default.removeItem(at: url) }
        clips = []
    }

    private func clear() {
        focused = false
        speech.cancel()
        editing = nil
        text = ""
        error = nil
        preparation = nil
        discardClips()
    }

    private func delivery(_ queue: CheckInQueue) -> some View {
        HStack {
            if sender.sending { ProgressView() }
            VStack(alignment: .leading) {
                Text(sender.status).font(.subheadline)
                if queue.waitingAudio > 0 { Text("原声待同步 · \(queue.waitingAudio) 段").font(.caption) }
            }
            Spacer()
            if !sender.sending && (!queue.pending.isEmpty || queue.waitingAudio > 0) {
                Button("重试") { sender.retry() }.buttonStyle(.borderless)
            }
        }
    }

    private func record(_ item: CheckIn, queue: CheckInQueue, scroll: ScrollViewProxy, featured: Bool) -> some View {
        func compose() {
            scroll.scrollTo("composer", anchor: .top)
            focused = true
        }
        return row(item, queue: queue, featured: featured, followUp: compose) {
            editing = item
            text = item.text
            error = nil
            compose()
        }
    }

    private func row(_ item: CheckIn, queue: CheckInQueue, featured: Bool,
                     followUp: @escaping () -> Void, edit: @escaping () -> Void) -> some View {
        let held = queue.held.contains(item.id)
        let pending = queue.pending.contains(item)
        return VStack(alignment: .leading, spacing: 8) {
            if let date = ISO8601DateFormatter().date(from: item.recordedAt) {
                Text(date.formatted(date: .abbreviated, time: .shortened))
                    .font(.caption).foregroundStyle(Color(uiColor: .secondaryLabel))
            }
            if featured {
                DisclosureGroup {
                    Text(verbatim: item.text).textSelection(.enabled)
                } label: {
                    Text(verbatim: item.text).lineLimit(1).foregroundStyle(Color(uiColor: .secondaryLabel))
                }
            } else { Text(verbatim: item.text) }
            HStack {
                Text(item.source == .voice ? "口述" : "文字")
                if item.revision > 1 { Text("第 \(item.revision) 版") }
                Text(held ? "被拒收" : pending ? "待发送" : "已送达")
                Spacer()
                Button("纠正", action: edit).buttonStyle(.borderless).disabled(!editable || held)
            }.font(.footnote)
            if let audio = queue.audio(item) {
                switch audio.state {
                case .stored: Label("原声已存 Hub", systemImage: "checkmark.icloud").foregroundStyle(Color.healthAction).font(.caption)
                case .pending: Label("原声待同步", systemImage: "icloud.and.arrow.up").font(.caption)
                case .held: Label("原声待同步 · 请重试", systemImage: "exclamationmark.icloud").font(.caption)
                }
            }
            if let turn = queue.turn(item), !held {
                Divider()
                VStack(alignment: .leading, spacing: 8) {
                    HStack {
                        Label("三康 · Magpie", systemImage: "bubble.left.and.text.bubble.right")
                            .font(.footnote.bold()).foregroundStyle(Color.healthAction)
                        Spacer()
                        if turn.state.waiting { ProgressView().controlSize(.small) }
                    }
                    switch turn.state {
                    case .queued: Text(pending ? "记录送达后再提问" : "等待上一条回复")
                    case .pending: Text("正在等待模型回复…")
                    case .busy: Text("暂未收到回复，正在重试…")
                    case .ready:
                        let answer = turn.answer ?? ""
                        let collapsible = featured && answer.count > 120
                        Text(verbatim: collapsible && !expanded ? String(answer.prefix(120)) + "…" : answer)
                            .font(.body).lineSpacing(3).textSelection(.enabled)
                        HStack {
                            if collapsible {
                                Button(expanded ? "收起" : "展开完整回复") { expanded.toggle() }
                            }
                            Spacer()
                            Button("继续提问", action: followUp).disabled(!editable)
                        }.buttonStyle(.borderless)
                    case .disabled: Text("主机对话未启用或授权已失效。")
                    case .expired: Text("记录已更新，此次提问已失效。")
                    case .error: Text("未能取得有效回复。")
                    case .timedOut: Text("等待回复超时，记录已送达。")
                    }
                }.font(.subheadline)
            }
        }.padding(.vertical, 4)
    }
}
