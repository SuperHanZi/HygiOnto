import SwiftUI
import UIKit
import Charts
import BackgroundTasks
import UniformTypeIdentifiers

extension Color {
    // Dark text on light surfaces, light text on dark surfaces. Filled buttons keep white text.
    static let healthAction = Color(uiColor: UIColor { traits in
        traits.userInterfaceStyle == .dark
            ? UIColor(red: 0.37, green: 0.90, blue: 0.83, alpha: 1)
            : UIColor(red: 0.00, green: 0.39, blue: 0.36, alpha: 1)
    })
    static let healthFill = Color(red: 0.00, green: 0.39, blue: 0.36)
}

@MainActor
final class AppDelegate: NSObject, UIApplicationDelegate {
    func application(_ application:UIApplication,
                     didFinishLaunchingWithOptions launchOptions:[UIApplication.LaunchOptionsKey:Any]? = nil) -> Bool {
        LocalStore.clearAbandonedDrafts()
        let registered=BGTaskScheduler.shared.register(forTaskWithIdentifier:HealthModel.retryID,using:.main) { task in
            Task { @MainActor in
                let lease=ReadLease()
                let receipt=DeliveryReceipt(onExpire:{ HealthModel.shared.expireBackgroundWork(lease) }) {
                    task.setTaskCompleted(success:$0)
                }
                task.expirationHandler={ [weak receipt] in Task { @MainActor in receipt?.expire() } }
                receipt.arm()
                let success=await HealthModel.shared.recover("scheduledRefresh",lease:lease)
                receipt.finish(success)
            }
        }
        let cacheRegistered=BGTaskScheduler.shared.register(forTaskWithIdentifier:HealthModel.cacheID,using:.main) { task in
            Task { @MainActor in HealthModel.shared.processCache(task) }
        }
        HealthModel.shared.registration(registered)
        HealthModel.shared.registerCacheTask(cacheRegistered)
        HealthModel.shared.registerObservers()
        HealthModel.shared.scheduleRecovery()
        return true
    }
    func applicationProtectedDataWillBecomeUnavailable(_ application:UIApplication) {
        HealthModel.shared.protectedDataClosing()
    }
    func applicationProtectedDataDidBecomeAvailable(_ application:UIApplication) {
        HealthModel.shared.protectedDataRecovered()
    }
}

@main
@MainActor
struct PBHealthApp: App {
    @UIApplicationDelegateAdaptor(AppDelegate.self) var delegate
    @StateObject private var model = HealthModel.shared
    @Environment(\.scenePhase) private var phase
    var body: some Scene {
        WindowGroup {
            Dashboard(model:model)
                .task { if phase == .active { model.checkIns.activate(); await model.refreshTrends() } }
                .task { if model.enabled, phase == .active { await model.foreground() } }
                .onChange(of:phase) { _, next in
                    if next == .background { model.checkIns.pause(); model.leaveForeground() }
                    if next == .active {
                        model.checkIns.activate()
                        Task { await model.refreshTrends() }
                    } else { model.trends.clear() }
                    if next == .active, model.enabled { Task { await model.foreground() } }
                }
        }
    }
}

private struct SettingsIcon: View {
    @ObservedObject var bridge: Bridge
    @ObservedObject var trends: TrendStore
    let collectionProblem: Bool

    var body: some View {
        let problem = collectionProblem || bridge.needsAttention || trends.state == .revoked
        if problem {
            Image(systemName: "gearshape.fill").foregroundStyle(.orange)
                .accessibilityLabel("数据与授权，采集或同步需要检查")
                .accessibilityHint("打开设置查看问题")
        } else {
            Image(systemName: "gearshape").foregroundStyle(Color.healthAction).accessibilityLabel("数据与授权")
        }
    }
}

@MainActor
struct Dashboard: View {
    struct TrendPoint: Identifiable {
        let date: String; let value: Double; let partial: Bool
        var id: String { date }
    }
    @ObservedObject var model: HealthModel
    @State private var selection = "hrv_sdnn"
    @State private var confirmingDelete = false
    private let accent = Color.healthAction
    private var latest: HealthDay? { model.snapshot?.days.last }
    private var observedCount: Int { latest?.metrics.values.filter { $0.state == .observed }.count ?? 0 }
    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 14) {
                    TrendEntry(store: model.trends)
                    LiveEntry(sender: model.checkIns, bridge: model.bridge)
                    CheckInEntry(sender: model.checkIns)
                    if let latest {
                        Text(latest.date + (latest.partial ? " · 已有记录" : " · 一天回顾"))
                            .font(.subheadline.weight(.medium)).foregroundStyle(Color(uiColor: .secondaryLabel))
                            .padding(.horizontal, 4).padding(.top, 4)
                    }
                    ForEach(HomeSection.allCases,id:\.self) { section in
                        homeCard(section)
                    }
                    if latest == nil {
                        VStack(alignment:.leading,spacing:12) {
                            Image(systemName:"waveform.path.ecg").font(.system(size:38)).foregroundStyle(accent)
                            Text("用设备记录代替手工填表").font(.title2.bold())
                            Text("连接健康数据后，读取最近 30 天的睡眠、心率、HRV、运动与已有的饮食记录。数据仅保存在此 iPhone，使用 Apple 的授权面板。")
                                .font(.subheadline).foregroundStyle(Color(uiColor: .secondaryLabel))
                            Button { Task { await model.connect() } } label: {
                                Label("连接 Apple Health",systemImage:"heart.text.square")
                                    .frame(maxWidth:.infinity).padding(.vertical,5)
                            }.buttonStyle(.borderedProminent).tint(.healthFill).disabled(model.syncing)
                        }.padding(20).frame(maxWidth:.infinity,alignment:.leading)
                            .background(.background,in:RoundedRectangle(cornerRadius:20))
                    }
                }.padding(18)
            }
            .background(Color(uiColor:.systemGroupedBackground))
            .navigationTitle("三康")
            .toolbar {
                ToolbarItem(placement:.topBarLeading) {
                    NavigationLink {
                        settings
                    } label: {
                        SettingsIcon(bridge: model.bridge, trends: model.trends,
                                     collectionProblem: model.readFailed || model.backgroundWarning != nil)
                    }
                }
            }
            .refreshable {
                async let trend: Void = model.refreshTrends()
                if model.enabled { await model.refresh(force:true) }
                await trend
            }
        }.tint(accent)
    }
    private func homeCard(_ section: HomeSection) -> some View {
        DisclosureGroup {
            if let latest, let snapshot = model.snapshot {
                VStack(alignment:.leading,spacing:12) {
                    switch section {
                    case .meals:
                        VStack(alignment:.leading,spacing:10) {
                            Label("摄入与自动写入",systemImage:"cup.and.saucer.fill").font(.headline)
                            Text("咖啡因记录  "+display("dietary_caffeine",latest.metrics["dietary_caffeine"])).font(.title3.bold())
                            Text(model.foodStatus).font(.subheadline)
                            Text(model.feedStatus+" · 仅处理已核实的摄入。未确定的茶汤浓度不写入。").font(.caption).foregroundStyle(Color(uiColor: .secondaryLabel))
                            if model.writing {
                                Button("暂停自动写入") { model.pauseWriting() }
                            } else if model.bridge.canWriteBack {
                                Button("授权并开启自动写入") { Task { await model.enableWriting() } }
                            }
                        }.padding(16).frame(maxWidth:.infinity,alignment:.leading)
                            .background(.background,in:RoundedRectangle(cornerRadius:18))
                    case .sleep:
                        SleepBoard(model:model)
                    case .exercise:
                        DailyReview(model:model,day:latest)
                    }
                    if let title = section.walkingTitle {
                        walkingHistory(title,snapshot)
                    }
                }.padding(.top,8)
            } else {
                Text("还没有可见的健康记录。").font(.footnote).foregroundStyle(Color(uiColor: .secondaryLabel))
            }
        } label: {
            HStack(spacing: 12) {
                Image(systemName: section == .meals ? "fork.knife" : section == .sleep ? "moon.stars.fill" : "figure.walk")
                    .font(.title3.weight(.medium)).frame(width: 32)
                    .foregroundStyle(section == .meals ? Color.orange : section == .sleep ? .indigo : .teal)
                VStack(alignment: .leading, spacing: 5) {
                    Text(section.rawValue).font(.headline).foregroundStyle(Color(uiColor: .label))
                    let lines = latest?.homeLines(section) ?? ["还没有可见记录"]
                    ViewThatFits(in: .horizontal) {
                        Text(verbatim: lines.joined(separator: " · ")).fixedSize(horizontal: true, vertical: true)
                        VStack(alignment: .leading, spacing: 3) {
                            ForEach(lines, id: \.self) { line in
                                Text(verbatim: line).fixedSize(horizontal: false, vertical: true)
                            }
                        }
                    }
                    .font(.subheadline.monospacedDigit())
                    .foregroundStyle(Color(uiColor: .secondaryLabel))
                }
                Spacer(minLength: 0)
            }
            .frame(maxWidth: .infinity, minHeight: 48, alignment: .leading)
            .contentShape(Rectangle())
        }.padding(16).background(.background,in:RoundedRectangle(cornerRadius:18))
    }

    private func walkingHistory(_ title: String,_ snapshot: Snapshot) -> some View {
        DisclosureGroup(title) {
            ForEach(snapshot.walkingHistory) { day in
                VStack(alignment:.leading,spacing:4) {
                    Text(day.date).font(.subheadline.bold())
                    ForEach(["steps","walking_distance"],id:\.self) { key in
                        let reading=day.metrics[key]
                        let result=reading?.state == .queryFailed ? "读取失败" :
                            (reading?.state == .observed ? display(key,reading) : "未知")
                        Text((Metrics.labels[key] ?? key) + "  " + result)
                        if let sources=reading?.sources, !sources.isEmpty {
                            Text("来源 · " + sources.joined(separator:"、")).foregroundStyle(Color(uiColor: .secondaryLabel))
                        }
                    }
                    Text("徒步训练  " + (day.hikingMinutes.map { $0.formatted() + " 分钟" } ?? "未知"))
                }.font(.caption.monospacedDigit()).frame(maxWidth:.infinity,alignment:.leading)
                Divider()
            }
        }
    }

    private var settings: some View {
        ScrollView {
            VStack(alignment:.leading,spacing:22) {
                collection
                if latest == nil && !model.enabled {
                    Text("在首页连接 Apple Health 后，可在这里管理同步与共享。")
                }
                if model.enabled && model.bridge.historyHost {
                    VStack(alignment:.leading,spacing:6) {
                        Text(model.bridge.hostName+" · 全时段历史").font(.headline)
                        Text(model.historyMessage).font(.caption)
                        Text("已授权类型的历史样本、手表来源和机型代号、每日汇总仅存入当前配对的私人主机。后台分批同步明细，前台可加快历史导入。锁屏期间暂不可读的记录会等待补传。").font(.caption).foregroundStyle(Color(uiColor: .secondaryLabel))
                        Button(model.historyPaused ? "继续历史导入" : "暂停历史导入") { model.toggleHistory() }
                    }.padding(16).frame(maxWidth:.infinity,alignment:.leading).background(.background,in:RoundedRectangle(cornerRadius:16))
                }
                if let latest, let snapshot = model.snapshot {
                    dataSection(snapshot)
                    LazyVGrid(columns:[GridItem(.flexible()),GridItem(.flexible())],spacing:12) {
                        tile("sleep_night_window",latest)
                        tile("hrv_sdnn",latest)
                        tile("resting_hr",latest)
                        tile("steps",latest)
                    }
                    trends(snapshot)
                    otherMetrics(latest)
                }
                if model.enabled || model.snapshot != nil || model.bridge.ownerHost {
                    Button("停止采集并清除本地快照与自述",role:.destructive) { confirmingDelete = true }
                        .font(.footnote)
                        .confirmationDialog("停止采集并删除本地快照与自述？",isPresented:$confirmingDelete,titleVisibility:.visible) {
                            Button("停止并删除",role:.destructive) { Task { await model.stopAndDelete() } }
                        } message: { Text("未发送的自述也会被删除。三康 Hub 上的记录与原声、Apple Health 原始记录都会保留。已经分享出去的文件不受影响。健康权限可在系统设置撤回。") }
                }
            }.padding(18)
        }
        .navigationTitle("数据与授权")
        .tint(.healthAction)
        .background(Color(uiColor:.systemGroupedBackground))
    }
    private var collection: some View {
        VStack(alignment:.leading,spacing:9) {
            HStack {
                Text("采集与同步").font(.headline)
                Spacer()
                if model.syncing { ProgressView() } else {
                    Label(model.enabled ? "采集已开启" : "未连接",systemImage:model.enabled ? "checkmark.circle" : "circle.dashed")
                       .font(.caption.weight(.medium))
                }
            }
            Text("本机快照 · " + (model.snapshot.map { $0.generatedAt.formatted(date:.abbreviated,time:.shortened) } ?? "等待首次同步"))
                .font(.subheadline.weight(.medium))
            if let s = model.snapshot {
                Text("已记录 \(observedCount)/\(Metrics.order.count) 项 · " + HubInsights.zoneName(s.timeZone))
                    .font(.caption).foregroundStyle(Color(uiColor: .secondaryLabel))
            }
            if model.trends.state == .revoked {
                Text("三康 Hub 趋势读取授权已失效，请检查配对。").font(.footnote).foregroundStyle(.orange)
            }
            if let issue=model.bridge.transferFailure {
                Text(issue).font(.footnote).foregroundStyle(.orange)
            } else if model.bridge.ownerHost {
                Text("三康 Hub · " + model.bridge.message).font(.footnote)
                DisclosureGroup("连接详情") {
                    Text(verbatim: model.bridge.endpoint).font(.footnote.monospaced())
                        .foregroundStyle(Color(uiColor: .label)).textSelection(.enabled)
                        .frame(maxWidth: .infinity, alignment: .leading)
                }.font(.subheadline)
            }
            if model.enabled {
                Button { Task { await model.refresh(force:true) } } label: {
                    Label("同步健康数据", systemImage: "arrow.clockwise")
                }.disabled(model.syncing)
            }
            if let warning=model.backgroundWarning { Text(warning).font(.footnote).foregroundStyle(.orange) }
            if let m = model.message { Text(m).font(.footnote).foregroundStyle(.orange) }
        }.foregroundStyle(Color(uiColor: .label)).padding(17).frame(maxWidth:.infinity,alignment:.leading)
            .background(.background,in:RoundedRectangle(cornerRadius:18))
    }
    private func display(_ key:String,_ r:Reading?) -> String {
        guard let r,r.state == .observed,let value = r.value else { return "—" }
        if key.hasPrefix("sleep_") {
            let total = Int(value.rounded())
            return "\(total/60) 小时 \(total%60) 分"
        }
        return value.formatted(.number.precision(.fractionLength(0...1))) + " " + r.unit
    }
    private func tile(_ key:String,_ day:HealthDay) -> some View {
        VStack(alignment:.leading,spacing:10) {
            Text(Metrics.labels[key] ?? key).font(.caption).foregroundStyle(Color(uiColor: .secondaryLabel))
            Text(display(key,day.metrics[key])).font(.system(.title2,design:.rounded,weight:.semibold))
                .minimumScaleFactor(0.55).lineLimit(1).monospacedDigit()
            if let snapshot = model.snapshot, let b = Metrics.baseline(key,snapshot:snapshot) {
                Text("历史中位数 "+display(key,.observed(b.0,day.metrics[key]?.unit ?? "","baseline"))+" · \(b.1)天")
                    .font(.caption2).foregroundStyle(Color(uiColor: .secondaryLabel)).lineLimit(2)
            } else { Text("等待足够历史数据").font(.caption2).foregroundStyle(Color(uiColor: .secondaryLabel)) }
        }.frame(maxWidth:.infinity,minHeight:100,alignment:.leading).padding(13)
            .background(.background,in:RoundedRectangle(cornerRadius:16))
    }
    private func trends(_ snapshot:Snapshot) -> some View {
        VStack(alignment:.leading,spacing:10) {
            HStack {
                Text("30 天趋势").font(.headline)
                Spacer()
                Picker("趋势指标",selection:$selection) {
                    ForEach(Metrics.order,id:\.self) { key in Text(Metrics.labels[key] ?? key).tag(key) }
                }.pickerStyle(.menu).font(.caption)
            }
            let available = snapshot.days.compactMap { day -> TrendPoint? in
                guard let r = day.metrics[selection], r.state == .observed, let value = r.value else { return nil }
                return TrendPoint(date:day.date,value:value,partial:day.partial)
            }
            if available.isEmpty {
                ContentUnavailableView("无可见样本",systemImage:"chart.xyaxis.line",description:Text("没有样本不代表测量值为零。"))
                    .frame(height:190)
            } else {
                Chart {
                    ForEach(available) { item in
                        PointMark(x:.value("日期",item.date),y:.value("值",item.value))
                            .foregroundStyle(item.partial ? Color.orange : accent)
                    }
                    if let b = Metrics.baseline(selection,snapshot:snapshot) {
                        RuleMark(y:.value("历史中位数",b.0))
                            .lineStyle(StrokeStyle(lineWidth:1,dash:[5,4])).foregroundStyle(Color(uiColor: .secondaryLabel))
                    }
                }
                .chartXScale(domain:snapshot.days.map(\.date))
                .chartXAxis(.hidden)
                .frame(height:175)
                HStack {
                    Text(snapshot.days.first?.date ?? "")
                    Spacer()
                    Text(snapshot.days.last?.date ?? "")
                }.font(.caption2).foregroundStyle(Color(uiColor: .secondaryLabel))
                Text("点：每日实有记录；橙点：今日未结束；虚线：满足 7 个记录日的历史中位数。")
                    .font(.caption2).foregroundStyle(Color(uiColor: .secondaryLabel))
            }
        }.padding(16).background(.background,in:RoundedRectangle(cornerRadius:18))
    }
    private func otherMetrics(_ day:HealthDay) -> some View {
        VStack(alignment:.leading,spacing:10) {
            Text("其他指标").font(.headline)
            ForEach(Metrics.order.filter { !["sleep_night_window","hrv_sdnn","resting_hr","steps"].contains($0) },id:\.self) { key in
                HStack(alignment:.firstTextBaseline) {
                    Text(Metrics.labels[key] ?? key).font(.subheadline)
                    Spacer()
                    if day.metrics[key]?.state == .queryFailed {
                        Text("读取失败").font(.caption).foregroundStyle(.orange)
                    } else {
                        Text(display(key,day.metrics[key])).font(.subheadline.monospacedDigit())
                    }
                }
                Divider()
            }
            Text("睡眠按前日 18:00–当日 12:00 的夜间窗口，以及 12:00–18:00 的午后窗口统计，合并重叠的已睡眠区间。未记录午睡不等于没有午睡。饮食与咖啡因仅显示已写入 Health 的记录。")
                .font(.caption).foregroundStyle(Color(uiColor: .secondaryLabel))
        }.padding(16).background(.background,in:RoundedRectangle(cornerRadius:18))
    }
    private func dataSection(_ snapshot:Snapshot) -> some View {
        VStack(alignment:.leading,spacing:12) {
            Text("共享与导出").font(.headline)
            Text("已生成的报告只包含每日汇总及必要的数据来源信息，默认不发送至外部；如启用下方私人主机同步，后续汇总将发往你指定的 HTTPS 地址。")
                .font(.caption).foregroundStyle(Color(uiColor: .secondaryLabel))
            BridgeSettings(model:model, bridge:model.bridge, snapshot:snapshot)
            Divider()
            Button("重新请求 Health 读取权限") { Task { await model.connect() } }.disabled(model.syncing)
            Button("生成 PB Agent 数据文件") { model.prepareExport() }
                .buttonStyle(.bordered)
            if let url = model.exportURL {
                ShareLink(item:url) { Label("分享 JSON 报告",systemImage:"square.and.arrow.up") }
                    .buttonStyle(.borderedProminent).tint(.healthFill)
            }
        }.frame(maxWidth:.infinity,alignment:.leading).padding(16)
            .background(.background,in:RoundedRectangle(cornerRadius:18))
    }
}

@MainActor
struct BridgeSettings: View {
    @ObservedObject var model: HealthModel
    @State private var importing=false
    @State private var invitation:SnapshotPairing?
    @ObservedObject var bridge: Bridge
    let snapshot: Snapshot
    @State private var url = ""
    @State private var token = ""
    @State private var confirm = false
    @State private var confirmPilotMac = false
    @State private var error: String?
    var body: some View {
        VStack(alignment:.leading,spacing:8) {
            Text("私人主机同步").font(.subheadline.bold())
            if !bridge.ownerHost {
                Text(bridge.message).font(.caption).foregroundStyle(Color(uiColor: .secondaryLabel))
            }
            if bridge.enabled {
                if !bridge.ownerHost {
                    DisclosureGroup("连接详情") {
                        Text(verbatim: bridge.endpoint).font(.footnote.monospaced())
                            .foregroundStyle(Color(uiColor: .label)).textSelection(.enabled)
                    }
                }
                if bridge.ownerHost {
                    Text("三康 Hub · 已授权汇总和历史读取。仅在主机开放归档时同步明细。旧待发事件及自动写入权限不迁移。关闭同步会停止发送自述和原声，未送达记录留在本机，不转交给新配对。")
                        .font(.caption).foregroundStyle(Color(uiColor: .secondaryLabel))
                } else if bridge.snapshotOnly {
                    Text("仅发送新生成的 30 天汇总。历史明细、旧队列、事件和自动写入均不启用。")
                        .font(.caption).foregroundStyle(Color(uiColor: .secondaryLabel))
                }
                Button("关闭主机同步",role:.destructive) { bridge.disable() }
            } else {
                Text("授权后，将向指定的私人主机发送最近 30 天每日健康汇总（包括获准的圆环目标、进度与徒步时长）、来源和相关手表样本的结束时间。")
                    .font(.caption).foregroundStyle(Color(uiColor: .secondaryLabel))
                Button("导入本机配对文件") { importing=true }
                    .fileImporter(isPresented:$importing,allowedContentTypes:[.json]) { result in
                        guard case .success(let file)=result else { return }
                        do {
                            let scoped=file.startAccessingSecurityScopedResource()
                            defer { if scoped { file.stopAccessingSecurityScopedResource() } }
                            let info=try file.resourceValues(forKeys:[.isRegularFileKey,.isUbiquitousItemKey,.isSymbolicLinkKey])
                            guard file.isFileURL, info.isRegularFile==true, info.isUbiquitousItem != true,
                                  info.isSymbolicLink != true else { throw PairingFailure.invalid }
                            let handle=try FileHandle(forReadingFrom:file)
                            defer { try? handle.close() }
                            let data=try handle.read(upToCount:SnapshotPairing.limit+1) ?? Data()
                            invitation=try SnapshotPairing.preview(data,now:Date())
                            error=nil
                        } catch { self.error=PairingFailure.invalid.localizedDescription }
                    }
                    .sheet(item:$invitation) { pair in
                        ConfirmPairing(pair:pair) { address in
                            try model.acceptInvitation(pair,expectedAddress:address)
                            token=""
                            url=""
                            error=nil
                        }
                    }
                Text("文件含密钥。请只选择自己通过可信渠道保存在「我的 iPhone」中的文件。")
                    .font(.caption).foregroundStyle(Color(uiColor: .secondaryLabel))
                Button("通过 USB 配对 PilotMac 并启用同步") { confirmPilotMac = true }
                    .confirmationDialog("允许将健康汇总和已开启的历史归档同步到 PilotMac？",isPresented:$confirmPilotMac,titleVisibility:.visible) {
                        Button("授权同步到 PilotMac") {
                            do {
                                try bridge.pairPilotMac()
                                token = ""
                                error = nil
                                let binding=bridge.generation
                                Task { await bridge.send(snapshot,origin:.saved,expectedGeneration:binding) }
                            } catch { self.error = error.localizedDescription }
                        }
                    } message: {
                        Text("如果配对主机开启历史归档，会同步所有获准的可见历史、来源与手表机型代号。可在「数据与授权」中暂停。仅使用已通过 USB 配置的专用证书，连接同一局域网中的 " + PrivatePairing.endpoint)
                    }
                TextField("https://主机/v1/snapshot",text:$url)
                    .keyboardType(.URL).textInputAutocapitalization(.never).autocorrectionDisabled()
                    .textFieldStyle(.roundedBorder)
                SecureField("服务器写入令牌",text:$token).textFieldStyle(.roundedBorder)
                    .textInputAutocapitalization(.never).autocorrectionDisabled()
                Button("启用并首次同步") { confirm = true }
                    .disabled(url.isEmpty || token.isEmpty)
                    .confirmationDialog("允许将 30 天健康汇总发送到这个地址？",isPresented:$confirm,titleVisibility:.visible) {
                        Button("授权同步") {
                            do {
                                try bridge.configure(url:url,token:token)
                                token = ""
                                error = nil
                                let binding=bridge.generation
                                Task { await bridge.send(snapshot,origin:.saved,expectedGeneration:binding) }
                            } catch { self.error = error.localizedDescription }
                        }
                    } message: { Text(url) }
            }
            if let error { Text(error).font(.caption).foregroundStyle(.orange) }
        }
    }
}

extension SnapshotPairing: Identifiable {
    var id: UUID { pairingID }
}

@MainActor
private struct ConfirmPairing: View {
    let pair:SnapshotPairing
    let accept:(String) throws -> Void
    @Environment(\.dismiss) private var dismiss
    @State private var expectedHost=""
    @State private var verified=false
    @State private var failure:String?

    var body: some View {
        NavigationStack {
            Form {
                Section("与自己的主机屏幕核对") {
                    Text(pair.endpoint)
                    Text("服务证书 SHA-256").font(.caption)
                    Text(pair.serviceSHA256).font(.caption.monospaced())
                    TextField("输入主机上的 IPv4 地址",text:$expectedHost)
                        .keyboardType(.decimalPad).textInputAutocapitalization(.never).autocorrectionDisabled()
                    Toggle("已逐项核对端口和完整证书指纹",isOn:$verified)
                }
                Section("授权范围") {
                    Text("仅在下一次读取后发送新生成的最近 30 天每日健康汇总，含获准的来源、手表样本结束时间、圆环目标、进度及徒步时长。")
                    Text("不发送旧快照、历史明细或待发事件。暂停自动写入。主机证书验证失败时不会发送健康数据。")
                    Button("确认并授权汇总同步") {
                        do {
                            guard verified,let port=SnapshotPairing.address(pair.endpoint)?.port else {
                                throw PairingFailure.mismatch
                            }
                            try accept("https://"+expectedHost+":"+String(port)+"/v1/snapshot")
                            dismiss()
                        } catch { failure=error.localizedDescription }
                    }.disabled(!verified || expectedHost.isEmpty)
                    if let failure { Text(failure).foregroundStyle(.orange) }
                }
            }
            .navigationTitle("核对配对主机")
            .toolbar { ToolbarItem(placement:.cancellationAction) { Button("取消") { dismiss() } } }
        }
    }
}

private extension WatchStage {
    var color: Color {
        switch self {
        case .awake: return .orange
        case .rem: return .cyan
        case .core: return .blue
        case .deep: return .indigo
        case .unspecified: return .gray
        }
    }
}
@MainActor
private struct SleepBoard: View {
    @ObservedObject var model: HealthModel
    @State private var chosen=""
    var body: some View {
        VStack(alignment:.leading,spacing:14) {
            Label("睡眠对照",systemImage:"moon.stars.fill").font(.headline)
            if let n=model.nights.first(where:{$0.id==chosen}) ?? model.nights.first {
                Picker("夜间窗口结束日",selection:Binding(get:{n.id},set:{chosen=$0})) {
                    ForEach(model.nights) { row in Text(row.id).tag(row.id) }
                }.pickerStyle(.menu)
                HStack {
                    Text(n.start,style:.time)
                    Spacer()
                    Text("Apple Watch").foregroundStyle(Color(uiColor: .secondaryLabel))
                    Spacer()
                    Text(n.end,style:.time)
                }.font(.caption.monospacedDigit())
                timeline(n)
                ForEach(WatchStage.allCases,id:\.self) { stage in
                    if n.seconds(stage)>0 {
                        HStack {
                            Circle().fill(stage.color).frame(width:9,height:9)
                            Text(stage.rawValue)
                            Spacer()
                            Text("\(Int((n.seconds(stage)/60).rounded())) 分")
                            if n.covered>0 {
                                let visible=n.spans.filter{$0.stage==stage}.contains { s in
                                    n.coverage.contains { $0.start < s.end && s.start < $0.end }
                                }
                                Text(visible ? "· 翻身 \(n.turns.filter{n.stage(at:$0)==stage}.count) 次" : "· 未覆盖")
                            }
                        }.font(.subheadline.monospacedDigit())
                    }
                }
                Divider()
                if n.coverage.isEmpty {
                    Text("翻身未知 · 尚无同步的机位覆盖记录")
                } else {
                    Text("共同覆盖 \(Int(n.covered/60)) 分钟 · 观察到 \(n.turns.count) 次翻身，\(n.matched) 次可对齐")
                    DisclosureGroup("逐次查看") {
                        ForEach(n.turns,id:\.self) { t in
                            HStack { Text(t,style:.time); Spacer(); Text(n.stage(at:t)?.rawValue ?? "未对齐") }
                        }
                    }
                }
                if n.conflicts>0 { Text("手表分期冲突 \(Int(n.conflicts)) 秒，已排除。").foregroundStyle(.orange) }
                Text("色带按时间显示手表分期。绿色为摄像头覆盖，竖线为翻身。两路记录只做时间对照，不能据此判断呼吸安全或诊断睡眠问题。")
                    .font(.caption).foregroundStyle(Color(uiColor: .secondaryLabel))
                if n.id==model.nights.first?.id {
                    Label("今晚可以做什么",systemImage:"lightbulb").font(.subheadline.bold())
                    Text(action(n)).font(.subheadline)
                }
            } else {
                Text("暂无可见的 Apple Watch 睡眠分期。保留上方睡眠汇总，等手表同步后再对照。")
            }
        }.padding(16).background(.background,in:RoundedRectangle(cornerRadius:18))
    }
    private func action(_ n:NightReview) -> String {
        guard n.conflicts == 0, !Calendar.current.isDateInToday(n.start),
              Calendar.current.isDateInToday(n.end), n.seconds(.core)+n.seconds(.deep)+n.seconds(.rem)>0 else {
            return "等完整夜间记录到齐再比较。今晚照常作息。"
        }
        let bedtime=model.nights.dropFirst().prefix(14).compactMap { row -> Double? in
            guard row.conflicts==0,let first=row.spans.first(where:{$0.stage != .awake}) else { return nil }
            let parts=Calendar.current.dateComponents([.hour,.minute],from:first.start)
            let h=parts.hour ?? 0
            return Double((h<12 ? h+24 : h)*60+(parts.minute ?? 0))
        }
        guard bedtime.count>=7,let base=Metrics.median(bedtime),let first=n.spans.first(where:{$0.stage != .awake}) else {
            return "保持规律作息。积累 7 晚可用记录后，会对照近期的入睡时间。"
        }
        let p=Calendar.current.dateComponents([.hour,.minute],from:first.start)
        let h=p.hour ?? 0
        let delay=(h<12 ? h+24 : h)*60+(p.minute ?? 0)-Int(base.rounded())
        let usual=String(format:"%02d:%02d",(Int(base)/60)%24,Int(base)%60)
        if delay>=30 { return "手表首次记到睡眠比近期中位时间 \(usual) 晚约 \(delay) 分钟。今晚试着提前收尾，明早再看入睡时间。" }
        return "近期入睡中位时间约 \(usual)。今晚按平常节奏收尾即可，不必为某次翻身改变计划。"
    }
    private func timeline(_ n:NightReview) -> some View {
        Canvas { ctx,size in
            let scale=size.width / CGFloat(n.end.timeIntervalSince(n.start))
            func x(_ d:Date) -> CGFloat { CGFloat(d.timeIntervalSince(n.start))*scale }
            for s in n.spans {
                let i=WatchStage.allCases.firstIndex(of:s.stage) ?? 0
                let box=CGRect(x:x(s.start),y:CGFloat(i)*15,width:max(0.5,x(s.end)-x(s.start)),height:13)
                ctx.fill(Path(box),with:.color(s.stage.color))
            }
            for v in n.coverage {
                ctx.fill(Path(CGRect(x:x(v.start),y:80,width:x(v.end)-x(v.start),height:5)),with:.color(.green))
            }
            for turn in n.turns {
                ctx.fill(Path(CGRect(x:x(turn),y:0,width:1.5,height:86)),with:.color(.primary))
            }
        }.frame(height:88).background(.quaternary,in:RoundedRectangle(cornerRadius:6))
        .accessibilityLabel("手表分期和翻身时间轴，分项统计见下方")
    }
}

@MainActor
private struct DailyReview: View {
    @ObservedObject var model:HealthModel
    let day:HealthDay
    private func value(_ key:String,_ unit:String) -> String {
        guard let r=day.metrics[key],r.state == .observed,let v=r.value else { return "未知" }
        return v.formatted(.number.precision(.fractionLength(0...2)))+" "+unit
    }
    var body: some View {
        VStack(alignment:.leading,spacing:12) {
            Label("运动量与下一步",systemImage:"figure.hiking").font(.headline)
            Text("全天锻炼 "+value("exercise_minutes","分钟")+" · 步行及跑步 "+value("walking_distance","公里"))
                .font(.subheadline.monospacedDigit())
            if model.owner?.day==day.date && model.owner?.hike==true {
                Text("本人记录 · 下午登山").foregroundStyle(Color(uiColor: .secondaryLabel))
            }
            if let duration=model.exercise.hiking {
                Text("健康中有一笔徒步训练，约 \(Int(duration.rounded())) 分钟。已单列，不重复累加。")
            } else if model.exercise.count>1 {
                Text("健康中有 \(model.exercise.count) 笔徒步训练，保留来源，不重复累加。")
            } else { Text("暂无可见的徒步训练条目。全天统计不等于登山数据。").font(.caption).foregroundStyle(Color(uiColor: .secondaryLabel)) }
            if let m=model.exercise.minutes,let goal=model.exercise.goal,goal>0 {
                ProgressView(value:min(m,goal),total:goal).tint(.teal)
                Text("手表锻炼圆环 · \(Int(m)) / \(Int(goal)) 分钟").font(.caption)
            }
            Text(model.action).font(.subheadline.weight(.medium))
            if !model.exercise.history.isEmpty {
                DisclosureGroup("每周与双周复盘") {
                    let past=model.snapshot?.days.dropLast().suffix(14).map { $0 } ?? []
                    ForEach([7,14],id:\.self) { count in
                        let rows=Array(past.suffix(count))
                        let result=RingDay.tally(rows.map(\.date),history:model.exercise.history)
                        Text("前 \(count) 天 · 达标 \(result.met) 天 / 可核 \(result.visible) 天 · 未知 \(count-result.visible) 天")
                            .frame(maxWidth:.infinity,alignment:.leading).font(.subheadline)
                    }
                    Text("每天按当日目标核对。对照睡眠和恢复感受，再讨论维持、上调或下调。").font(.caption).foregroundStyle(Color(uiColor: .secondaryLabel))
                    ForEach(Array(past.reversed())) { row in
                        HStack {
                            Text(String(row.date.suffix(5)))
                            Spacer()
                            if let ring=model.exercise.history[row.date] {
                                Text("\(Int(ring.minutes))/\(Int(ring.goal)) 分")
                            } else { Text("圆环未知") }
                            Spacer()
                            if let n=row.metrics["sleep_night_window"]?.value {
                                Text("睡眠 \(Int(n/60))时\(Int(n)%60)分")
                            } else { Text("睡眠未知") }
                        }.font(.caption.monospacedDigit())
                    }
                }
            }
            if !model.motionEnabled || model.exercise.goal==nil {
                Button("读取训练和锻炼圆环") { Task { await model.connectMotion() } }.disabled(model.syncing)
            }
            Divider()
            Label("午休与饮茶",systemImage:"sun.horizon").font(.headline)
            Text("健康 · 午后睡眠 "+value("sleep_nap_window","分钟")+" · 饮水 "+value("dietary_water","毫升"))
                .font(.subheadline)
            if model.owner?.day==day.date,let n=model.owner?.napMinutes {
                Text("本人记录 · 午睡 \(n) 分钟。时段未知，与设备记录分开，不叠加。")
                    .font(.caption).foregroundStyle(Color(uiColor: .secondaryLabel))
            }
            ForEach(model.tea.filter{Metrics.key($0.time,calendar:Calendar.current)==day.date},id:\.key) { item in
                Text("本人记录 · 武夷岩茶 \(item.time.formatted(date:.omitted,time:.shortened))–\(item.finish.formatted(date:.omitted,time:.shortened)) · \(Int(item.value)) 毫升")
                    .font(.caption).foregroundStyle(Color(uiColor: .secondaryLabel))
            }
        }.padding(16).frame(maxWidth:.infinity,alignment:.leading)
            .background(.background,in:RoundedRectangle(cornerRadius:18))
    }
}
