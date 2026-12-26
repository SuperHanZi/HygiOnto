import SwiftUI

private extension HubInsights {
    var stamp: String {
        guard let updatedAt else { return day + " · 暂无分析时间" }
        let formatter = DateFormatter()
        formatter.timeZone = TimeZone(identifier: zone)
        formatter.dateFormat = "yyyy-MM-dd HH:mm"
        return "分析于 " + formatter.string(from: updatedAt) + " " + zoneLabel
    }
}

private extension TrendStore {
    var notice: String? {
        switch state {
        case .unavailable: return "请先连接已配对的三康 Hub。"
        case .revoked: return "Hub 授权已失效，请检查配对。"
        case .offline: return report == nil ? "暂时无法获取趋势，请稍后重试。" : "刷新失败，以下为上次结果。"
        case .loading: return report == nil ? "正在整理你的记录…" : nil
        case .loaded: return nil
        }
    }
}

struct TrendEntry: View {
    @ObservedObject var store: TrendStore
    @Environment(\.scenePhase) private var phase
    @State private var show = false
    var body: some View {
        Button { show = true } label: {
            VStack(alignment: .leading, spacing: 9) {
                HStack {
                    Label("个人趋势与解读", systemImage: "chart.line.uptrend.xyaxis")
                        .font(.headline).foregroundStyle(Color.healthAction)
                    Spacer()
                    if store.state == .loading { ProgressView().controlSize(.small) }
                    Image(systemName: "chevron.right").font(.footnote.bold()).foregroundStyle(Color(uiColor: .secondaryLabel))
                }
                if let message = store.notice { Text(message).font(.footnote).foregroundStyle(Color(uiColor: .secondaryLabel)) }
                if let report = store.report, phase == .active {
                    if !report.isCurrent(at: Date()) {
                        Text("上次报告 · " + report.day).font(.caption.weight(.medium))
                    }
                    Text(verbatim: report.summary)
                        .font(.body.weight(.medium)).lineSpacing(3).multilineTextAlignment(.leading)
                        .fixedSize(horizontal: false, vertical: true)
                    Text(report.stamp).font(.caption).foregroundStyle(Color(uiColor: .secondaryLabel))
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading).padding(16)
            .background(
                LinearGradient(colors: [.teal.opacity(0.11), .teal.opacity(0.025)],
                               startPoint: .topLeading, endPoint: .bottomTrailing),
                in: RoundedRectangle(cornerRadius: 18))
            .background(.background, in: RoundedRectangle(cornerRadius: 18))
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityHint("查看完整解读和你平时的记录")
        .privacySensitive()
        .sheet(isPresented: $show) { TrendDetail(store: store) }
    }
}

private struct TrendDetail: View {
    @ObservedObject var store: TrendStore
    @Environment(\.dismiss) private var dismiss
    @Environment(\.scenePhase) private var phase
    @State private var index = 1
    @Environment(\.dynamicTypeSize) private var textSize
    private let periods = ["7 天", "30 天", "90 天", "长期"]

    private var rangePicker: some View {
        Picker("历史范围", selection: $index) {
            ForEach(periods.indices, id: \.self) { i in Text(periods[i]).tag(i) }
        }
    }

    private func metricRow(_ metric: HubInsights.Metric) -> some View {
        let window = metric.windows[index]
        let layout = textSize.isAccessibilitySize ? AnyLayout(VStackLayout(alignment: .leading, spacing: 4))
            : AnyLayout(HStackLayout(alignment: .firstTextBaseline, spacing: 8))
        return layout {
            VStack(alignment: .leading, spacing: 5) {
                Text(verbatim: metric.everydayLabel).font(.body.weight(.medium))
                Text(verbatim: window.daysLabel).font(.caption).foregroundStyle(Color(uiColor: .secondaryLabel))
            }
            if !textSize.isAccessibilitySize { Spacer(minLength: 0) }
            if let median = window.median {
                Text(verbatim: metric.display(median)).font(.headline.monospacedDigit())
            } else { Text("记录还不够").foregroundStyle(Color(uiColor: .secondaryLabel)) }
        }.padding(.vertical, 4)
    }

    var body: some View {
        NavigationStack {
            List {
                if let message = store.notice {
                    Section {
                        Text(message)
                        if store.state == .offline || store.state == .revoked {
                            Button("重新获取") { Task { await store.refresh() } }
                        }
                    }
                }
                if let report = store.report, phase == .active {
                    Section {
                        VStack(alignment: .leading, spacing: 12) {
                            Text(verbatim: report.summary).font(.title3.bold())
                            if let explanation = report.explanation, !explanation.isEmpty, explanation != report.summary {
                                Text(verbatim: explanation)
                            }
                            if let observation = report.nextObservation, !observation.isEmpty {
                                Label("下次留意", systemImage: "eye").font(.headline).foregroundStyle(Color.healthAction)
                                Text(verbatim: observation)
                            }
                            Text(report.stamp).font(.caption).foregroundStyle(Color(uiColor: .secondaryLabel))
                        }.lineSpacing(3).textSelection(.enabled).padding(.vertical, 6)
                    } header: {
                        Text((report.isCurrent(at: Date()) ? "报告日 · " : "上次报告 · ") + report.day)
                    } footer: {
                        if report.partial { Text("这一天的记录还不完整。") }
                    }
                    if !report.metrics.isEmpty {
                        Section {
                            if textSize.isAccessibilitySize { rangePicker.pickerStyle(.menu) }
                            else { rangePicker.pickerStyle(.segmented) }
                            ForEach(report.metrics) { metric in metricRow(metric) }
                        } header: { Text("看看自己平时的情况") }
                        footer: { Text("只看报告日之前有记录的完整日。这里的数值是个人以往的水平。") }
                    }
                    Section {
                        DisclosureGroup("怎么算的") {
                            ForEach(HubInsights.methodParagraphs(report.methodNote), id: \.self) { paragraph in
                                Text(verbatim: paragraph)
                            }
                        }
                        DisclosureGroup("了解指标") {
                            Text("夜间睡眠只算夜里记录到的睡眠，午睡单独看。")
                            Text("安静时每分钟心跳多少次，叫静息心率。")
                            Text("相邻两次心跳间隔的长短会变化。这种变化叫心率变异性（HRV），这里用毫秒表示。看自己的长期变化，单次高低不能说明身体好坏。")
                            Text("饮水和饮食热量只包括记下来的部分，可能少于实际摄入。")
                        }
                    }
                }
            }
            .navigationTitle("个人趋势与解读").navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .confirmationAction) { Button("完成") { dismiss() } }
                ToolbarItem(placement: .cancellationAction) {
                    if store.state == .loading { ProgressView() }
                    else {
                        Button { Task { await store.refresh() } } label: {
                            Image(systemName: "arrow.clockwise").accessibilityLabel("刷新趋势")
                        }
                    }
                }
            }
            .refreshable { await store.refresh() }
        }.privacySensitive()
    }
}
