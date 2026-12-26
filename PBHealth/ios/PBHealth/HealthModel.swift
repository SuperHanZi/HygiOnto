import Foundation
import HealthKit
import SwiftUI
import UIKit
import BackgroundTasks

@MainActor
enum LocalStore {
    static func url() throws -> URL {
        let base = try FileManager.default.url(for:.applicationSupportDirectory,in:.userDomainMask,
                                                appropriateFor:nil,create:true)
        let directory = base.appendingPathComponent("PBHealth",isDirectory:true)
        try FileManager.default.createDirectory(at:directory,withIntermediateDirectories:true,
            attributes:[.protectionKey:FileProtectionType.completeUntilFirstUserAuthentication])
        var folder = directory
        var values = URLResourceValues()
        values.isExcludedFromBackup = true
        try folder.setResourceValues(values)
        return directory.appendingPathComponent("snapshot.json")
    }
    static func save(_ snapshot: Snapshot) throws {
        let file = try url()
        try Snapshot.encoder().encode(snapshot).write(to:file,options:[.atomic,.completeFileProtectionUntilFirstUserAuthentication])
        var mutableFile = file
        var values = URLResourceValues()
        values.isExcludedFromBackup = true
        try mutableFile.setResourceValues(values)
    }
    static func load() -> Snapshot? {
        guard let url = try? url(), let data = try? Data(contentsOf:url) else { return nil }
        return try? Snapshot.decoder().decode(Snapshot.self,from:data)
    }
    static func backgroundFile() throws -> URL {
        try url().deletingLastPathComponent().appendingPathComponent("background-status.json")
    }
    static func clearAbandonedDrafts() {
        guard let dir = try? draftDirectory(),
              let files = try? FileManager.default.contentsOfDirectory(at: dir, includingPropertiesForKeys: nil)
        else { return }
        for file in files where file.pathExtension == "m4a" && UUID(uuidString: file.deletingPathExtension().lastPathComponent) != nil {
            try? FileManager.default.removeItem(at: file)
        }
    }

    static func draftDirectory() throws -> URL {
        let dir = try url().deletingLastPathComponent().appendingPathComponent("checkin-drafts", isDirectory: true)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true,
                                                attributes: [.protectionKey: FileProtectionType.complete])
        return dir
    }

    static func trendStatus(_ value: TrendDiagnostic) {
        guard let path = try? url().deletingLastPathComponent().appendingPathComponent("trend-status.json") else { return }
        try? JSONEncoder().encode(value).write(to: path, options: [.atomic, .completeFileProtection])
    }

    static func checkInStatus(_ event: CheckInStatus.Event) {
        try? CheckInStatus.record(event, in: url().deletingLastPathComponent())
    }
    static func delete() throws {
        try CheckInStatus.clear(in: url().deletingLastPathComponent())
        let trends = try url().deletingLastPathComponent().appendingPathComponent("trend-status.json")
        if FileManager.default.fileExists(atPath: trends.path) { try FileManager.default.removeItem(at: trends) }
        let status=try backgroundFile()
        if FileManager.default.fileExists(atPath:status.path) { try FileManager.default.removeItem(at:status) }
        let file = try url()
        if FileManager.default.fileExists(atPath:file.path) { try FileManager.default.removeItem(at:file) }
        try? FileManager.default.removeItem(at:FileManager.default.temporaryDirectory.appendingPathComponent("PBHealth-export"))
    }
    static func export(_ snapshot: Snapshot) throws -> URL {
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent("PBHealth-export",isDirectory:true)
        try FileManager.default.createDirectory(at:directory,withIntermediateDirectories:true)
        let file = directory.appendingPathComponent("PBHealth-snapshot.json")
        try Snapshot.encoder().encode(snapshot).write(to:file,options:[.atomic,.completeFileProtection])
        return file
    }
}

@MainActor
final class HealthModel: ObservableObject {
    static let shared = HealthModel()
    private let reader = HealthReader()
    let bridge = Bridge()
    lazy var trends = TrendStore(owner: { [bridge] in bridge.checkInOwner },
                                 fetch: { [bridge] owner in try await bridge.fetchInsights(for: owner) },
                                 record: { LocalStore.trendStatus($0) })

    func refreshTrends() async {
        guard UIApplication.shared.applicationState == .active else { return }
        await trends.refresh()
    }

    lazy var checkIns = CheckInSender(owner: { [bridge] in bridge.checkInOwner }, file: { owner in
        CheckInStatus.queueURL(try LocalStore.url().deletingLastPathComponent(), owner: owner)
    }, report: { [weak self] event in
        LocalStore.checkInStatus(event)
        if case .dialogue(.ready) = event { Task { await self?.refreshTrends() } }
    }, dialogue: { [bridge] item, owner in
        try await bridge.requestDialogue(item, for: owner)
    }, upload: { [bridge] clip, url, owner in
        try await bridge.uploadAudio(clip, url: url, for: owner)
    }, post: { [bridge] item, owner in try await bridge.postCheckIn(item, for: owner) })
    private let optInKey = "PBHealth.collectionEnabled"
    @Published private(set) var snapshot: Snapshot?
    @Published private(set) var enabled: Bool
    @Published private(set) var syncing = false
    @Published private(set) var readFailed = false
    @Published var message: String?
    @Published var exportURL: URL?
    private var observers: [HKObserverQuery] = []
    private var inFlight: Task<Void,Never>?
    private static let unlockKey="PBHealth.unlockReadPending"
    private var cycle=ReadCycle(pending:UserDefaults.standard.bool(forKey:HealthModel.unlockKey))
    private var generation = 0
    private var stopping = false
    @Published private(set) var backgroundWarning:String?
    private var backgroundLog:BackgroundLog?
    private var registered=false
    private var scheduleCheck=0
    private var recoveryReceipt:DeliveryReceipt?
    private var closingReceipt:DeliveryReceipt?
    private var closingWork:Task<Void,Never>?
    static let cacheID="org.pbhealth.personal.cache-upload"
    private var cacheRegistered=false
    private var cacheCheck=0
    private var cacheQueued:Bool?
    private var cacheReceipt:DeliveryReceipt?
    private var cacheWork:Task<Void,Never>?

    // A short assertion only while handling a real UIKit notification. It never requests a wake.
    func protectedDataRecovered() {
        guard enabled,!stopping else { return }
        cycle.unlocked()
        UserDefaults.standard.set(true,forKey:Self.unlockKey)
        record(.protectedDataAvailable)
        markPending()
        closingWork?.cancel()
        closingReceipt?.finish(false)
        // Claim the current pass before yielding the main actor to an observer callback.
        let current=inFlight.flatMap { $0.isCancelled ? nil : $0 }
        if inFlight==nil || current != nil { cycle.enqueue("protectedDataAvailable") }
        if recoveryReceipt != nil,current != nil {
            record(.coalesced)
            return
        }
        recoveryReceipt?.finish(false)
        let token=generation
        let lease=ReadLease()
        if current != nil { cycle.join(lease.id); record(.coalesced) }
        var id=UIBackgroundTaskIdentifier.invalid
        let receipt=DeliveryReceipt(onExpire:{ [weak self] in self?.expireBackgroundWork(lease) }) { [weak self] _ in
            if id != .invalid { UIApplication.shared.endBackgroundTask(id) }
            self?.recoveryReceipt=nil
        }
        recoveryReceipt=receipt
        if UIApplication.shared.applicationState != .active {
            id=UIApplication.shared.beginBackgroundTask(withName:"PB Health recovery") { [weak receipt] in
                receipt?.expire()
            }
            record(id == .invalid ? .extensionUnavailable : .extensionGranted)
        }
        receipt.arm()
        Task { @MainActor [weak self] in
            guard let self,self.enabled,token==self.generation,self.recoveryReceipt===receipt else {
                receipt.finish(false)
                return
            }
            if let current {
                await current.value
                receipt.finish(!self.cycle.pending)
            } else {
                let success=await self.recover("protectedDataAvailable",lease:lease)
                receipt.finish(success)
            }
        }
    }

    private func record(_ event:BackgroundLog.Event,earliest:Date?=nil,generatedAt:Date?=nil,
                        readTrigger:BackgroundLog.Event?=nil) {
        guard enabled, !stopping, let file=try? LocalStore.backgroundFile() else { return }
        let app=UIApplication.shared
        let state:BackgroundLog.App = app.applicationState == .active ? .foreground :
            app.applicationState == .background ? .background : .inactive
        let refresh:BackgroundLog.Refresh
        switch app.backgroundRefreshStatus {
        case .available: refresh = .available
        case .denied: refresh = .denied
        case .restricted: refresh = .restricted
        @unknown default: refresh = .unknown
        }
        if backgroundLog==nil {
            let data=try? Data(contentsOf:file)
            backgroundLog=data.flatMap { try? Snapshot.decoder().decode(BackgroundLog.self,from:$0) } ?? BackgroundLog()
        }
        backgroundLog?.append(.init(at:Date(),event:event,app:state,refresh:refresh,
                                    protectedDataAvailable:app.isProtectedDataAvailable,earliest:earliest,generatedAt:generatedAt,readTrigger:readTrigger))
        let encoder=JSONEncoder()
        encoder.dateEncodingStrategy = .iso8601
        try? encoder.encode(backgroundLog).write(to:file,options:[.atomic,.completeFileProtectionUntilFirstUserAuthentication])
    }

    func registration(_ success:Bool) {
        registered=success
        guard enabled else { return }
        record(success ? .registered : .registrationFailed)
        if !success { backgroundWarning="系统后台刷新注册失败，仍会尝试健康观察通知。" }
    }


    @Published private(set) var nights: [NightReview] = []
    @Published private(set) var foodStatus = "等待健康授权"
    @Published private(set) var feedStatus = "等待连接私人主机"
    @Published private(set) var writing = UserDefaults.standard.bool(forKey:"PBHealth.autoWrite")
    private var prompting=false

    @Published private(set) var owner:OwnerDay?
    @Published private(set) var tea:[Intake]=[]
    @Published private(set) var exercise=ExerciseReview()
    @Published private(set) var motionEnabled=UserDefaults.standard.bool(forKey:"PBHealth.motion")
    var action:String {
        switch exercise.status {
        case .unknown: return "暂时看不到当日圆环目标，不据此催练。"
        case .reached: return "今天的锻炼圆环已合上。目标已达，今天不再提醒加练。"
        case .inProgress: return "今天仍在记录。按自己的状态安排活动，稍后再核对圆环。"
        }
    }
    func connectMotion() async {
        guard enabled,!stopping,!prompting,UIApplication.shared.applicationState == .active else { return }
        prompting=true
        defer { prompting=false }
        let token=generation
        do {
            try await reader.authorizeExercise()
            guard enabled,token==generation else { return }
            motionEnabled=true
            registerObservers()
            UserDefaults.standard.set(true,forKey:"PBHealth.motion")
            if let task=inFlight { await task.value }
            await refresh(force:true)
        } catch { message="训练与圆环授权未完成，已有记录保留。" }
    }
    func foreground() async {
        if inFlight != nil { cycle.enteredForeground() }
        guard enabled, !stopping, !prompting,recoveryReceipt==nil else { return }
        scheduleRecovery()
        if bridge.ownerHost || bridge.transferFailure != nil {
            await refresh(force:true)
        } else if !UserDefaults.standard.bool(forKey:"PBHealth.askedForIntake") {
            await enableWriting()
        } else if !motionEnabled {
            await connectMotion()
        } else { await refresh(force:true) }
    }
    func enableWriting() async {
        guard enabled, bridge.canWriteBack, !prompting, !stopping, UIApplication.shared.applicationState == .active else { return }
        prompting=true
        defer { prompting=false }
        let token=generation
        do {
            try await reader.authorizeFood()
            guard token == generation && enabled else { return }
            let prefs=UserDefaults.standard
            prefs.set(true,forKey:"PBHealth.askedForIntake")
            if prefs.object(forKey:"PBHealth.writeStart")==nil {
                prefs.set(Calendar.current.startOfDay(for:Date()),forKey:"PBHealth.writeStart")
            }
            writing = !reader.allowedFoods.isEmpty
            prefs.set(writing,forKey:"PBHealth.autoWrite")
            if let task=inFlight { await task.value }
            await refresh(force:true,trigger:"foreground")
        } catch { foodStatus="未完成系统授权，请在健康中检查权限。" }
    }
    func pauseWriting() {
        writing=false
        UserDefaults.standard.set(false,forKey:"PBHealth.autoWrite")
        UserDefaults.standard.set(true,forKey:"PBHealth.askedForIntake")
        foodStatus="自动写入已暂停"
    }
    func acceptInvitation(_ invitation:SnapshotPairing,expectedAddress:String) throws {
        guard !stopping, !prompting else { throw BridgeError.staleConfig }
        try bridge.accept(invitation,expectedAddress:expectedAddress)
        worker?.cancel()
        archiveEnabled=false
        pauseWriting()
        owner=nil
        tea=[]
        nights=[]
        feedStatus="仅同步汇总，未授权事件或写入"
    }
    private func review(_ token:Int,validFeed:LocalFeed?) async {
        let binding=bridge.generation
        let now=Date()
        let results=try? await reader.nights(validFeed?.windows ?? [],now:now)
        guard generation==token,binding==bridge.generation,enabled,!Task.isCancelled else { return }
        let motion=motionEnabled ? await reader.exercise(now) : ExerciseReview()
        guard generation==token,binding==bridge.generation,enabled,!Task.isCancelled else { return }
        exercise=motion
        owner=validFeed?.reports?.first { $0.day==Metrics.key(now,calendar:Calendar.current) }
        tea=validFeed?.intake.filter { $0.drink=="wuyi_rock_tea" && $0.kind == .water && $0.value.isFinite && $0.value>0 && $0.value<100000 } ?? []
        nights=results ?? []
        let allowed=reader.allowedFoods
        let names=allowed.map(\.name).joined(separator:"、")
        if bridge.ownerHost {
            feedStatus=validFeed == nil ? "三康 Hub 归档授权待核" :
                (validFeed?.archive == true ? "三康 Hub · 历史同步已授权" : "三康 Hub · 主机未启用历史归档")
        } else {
            feedStatus=bridge.snapshotOnly ? "仅同步汇总，未授权事件或写入" :
                (validFeed == nil ? "未收到私人主机行为记录" : "已连接 PilotMac · 私网")
        }
        let prefs=UserDefaults.standard
        var count=0, held=0
        if bridge.canWriteBack, writing, let feed=validFeed,let since=prefs.object(forKey:"PBHealth.writeStart") as? Date {
            for e in feed.intake {
                guard generation==token,enabled,bridge.enabled,bridge.generation==binding,writing,!Task.isCancelled,UIApplication.shared.isProtectedDataAvailable else { return }
                guard e.valid(now:Date(),since:since),allowed.contains(e.kind) else { held+=1; continue }
                if (try? await reader.writeIntake(e,since:since,stillEnabled:{
                    self.generation==token && self.enabled && self.bridge.enabled && self.bridge.generation==binding && self.writing && UIApplication.shared.isProtectedDataAvailable
                })) == true { count+=1 }
                else { held+=1 }
            }
        }
        guard generation==token,binding==bridge.generation,enabled,!Task.isCancelled else { return }
        if bridge.ownerHost { foodStatus="只读迁移，自动写入已关闭" }
        else if allowed.isEmpty { foodStatus="尚无写入权限，请在「健康」核对「三康」。" }
        else if !writing { foodStatus="自动写入已暂停" }
        else {
            let detail=validFeed == nil ? "等待私网同步" : (count+held == 0 ? "暂无已核实记录" : "回读 \(count) 项 · 待核 \(held) 项")
            foodStatus="已允许"+names+" · "+detail
        }
        // Metadata-only on-device receipt, separate from the uploaded daily snapshot.
        if let file=try? LocalStore.url().deletingLastPathComponent().appendingPathComponent("review-status.json") {
            let proof:[String:Any]=["date":ISO8601DateFormatter().string(from:Date()),"feed":validFeed != nil,
                "watchStages":nights.contains { $0.seconds(.core)+$0.seconds(.deep)+$0.seconds(.rem)>0 },
                "camera":nights.contains { $0.covered>0 },"checked":count,"held":held,
                "goalVisible":exercise.goal != nil,"goalMet":exercise.status == .reached,
                "historyDays":exercise.history.count,"hikingVisible":exercise.count>0,
                "napReported":owner?.napMinutes != nil,"teaReported":!tea.isEmpty,
                "enabled":writing,"permissions":allowed.map(\.rawValue)]
            try? JSONSerialization.data(withJSONObject:proof).write(to:file,options:[.atomic,.completeFileProtectionUntilFirstUserAuthentication])
        }
    }


    @Published private(set) var historyMessage="历史导入待连接"
    @Published private(set) var historyPaused=UserDefaults.standard.bool(forKey:"PBHealth.pauseArchive")
    private var worker:Task<Void,Never>?
    private var archiveEnabled=false
    private var missingFeed=false
    private var draining=false
    private let deltaKey="PBHealth.archive1.deltaQueue"
    private let readKey="PBHealth.readPending"
    private var revision=0
    static let retryID="org.pbhealth.personal.retry"

    private var cacheEligible:Bool {
        enabled && !stopping && bridge.historyHost && snapshot?.canReplaceSnapshot == true &&
            bridge.cacheAction(saved:snapshot?.generatedAt) == .replay
    }

    func registerCacheTask(_ success:Bool) {
        cacheRegistered=success
        record(success ? .cacheRegistered : .cacheRegistrationFailed)
        reconcileCache()
    }

    // Inspect only our own request. Drop stale inspections after a newer ACK, disconnect or wake.
    private func reconcileCache() {
        cacheCheck+=1
        guard cacheRegistered,cacheReceipt==nil else { return }
        let check=cacheCheck
        BGTaskScheduler.shared.getPendingTaskRequests { [weak self] requests in
            Task { @MainActor in
                guard let self,self.cacheCheck==check else { return }
                self.cacheQueued=requests.contains { $0.identifier==Self.cacheID }
                self.updateCacheRequest()
            }
        }
    }

    // Submit synchronously before releasing the current system lease. A callback obtained after
    // task completion may never run if iOS suspends the process immediately.
    private func updateCacheRequest(afterWake:Bool=false) {
        cacheCheck+=1
        guard cacheRegistered,cacheReceipt==nil else { return }
        let eligible=cacheEligible
        switch CachePlan.action(eligible:eligible,queued:cacheQueued ?? !eligible) {
        case .none: return
        case .cancel:
            BGTaskScheduler.shared.cancel(taskRequestWithIdentifier:Self.cacheID)
            cacheQueued=false
            record(.cacheCancelled)
        case .submit:
            let request=BGProcessingTaskRequest(identifier:Self.cacheID)
            request.requiresNetworkConnectivity=true
            request.requiresExternalPower=false
            if afterWake { request.earliestBeginDate=Date().addingTimeInterval(900) }
            do {
                try BGTaskScheduler.shared.submit(request)
                cacheQueued=true
                record(.cacheScheduled,earliest:request.earliestBeginDate,generatedAt:snapshot?.generatedAt)
            } catch {
                cacheQueued=false
                record(.cacheScheduleFailed)
            }
        }
    }

    // The processing lease owns only this POST. Expiring it cannot cancel an observer or fresh read.
    func processCache(_ task:BGTask) {
        cacheCheck+=1
        cacheQueued=false
        guard cacheReceipt==nil,cacheEligible else {
            task.setTaskCompleted(success:true)
            return
        }
        record(.cacheProcessing,generatedAt:snapshot?.generatedAt)
        let receipt=DeliveryReceipt(onExpire:{ [weak self] in
            self?.cacheWork?.cancel()
            self?.record(.cacheExpired)
        }) { [weak self] success in
            self?.cacheReceipt=nil
            self?.cacheWork=nil
            self?.updateCacheRequest(afterWake:true)
            task.setTaskCompleted(success:success)
        }
        cacheReceipt=receipt
        task.expirationHandler={ [weak receipt] in Task { @MainActor in receipt?.expire() } }
        receipt.arm()
        cacheWork=Task { @MainActor [weak self] in
            guard let self,self.cacheReceipt===receipt,!Task.isCancelled else { receipt.finish(false); return }
            if let closing=self.closingWork { await closing.value }
            else { await self.replayIfPending() }
            receipt.finish(!self.bridge.pendingSnapshot)
        }
    }

    private func cancelCacheWork() {
        let registered=cacheRegistered
        cacheRegistered=false
        closingWork?.cancel()
        closingReceipt?.finish(false)
        cacheWork?.cancel()
        cacheReceipt?.finish(false)
        cacheCheck+=1
        BGTaskScheduler.shared.cancel(taskRequestWithIdentifier:Self.cacheID)
        cacheQueued=false
        cacheRegistered=registered
    }

    func scheduleRecovery(consumed:Bool=false) {
        guard enabled, registered, !stopping else { return }
        scheduleCheck+=1
        let check=scheduleCheck
        if consumed {
            // Renew before any asynchronous work. A locked or expired wake still needs a successor.
            submitRefresh(existing:[],consumed:true)
            return
        }
        BGTaskScheduler.shared.getPendingTaskRequests { [weak self] requests in
            Task { @MainActor in
                guard let self, self.enabled, self.scheduleCheck==check else { return }
                let dates=requests.filter { $0.identifier==Self.retryID }.map { $0.earliestBeginDate }
                self.submitRefresh(existing:dates,consumed:false)
            }
        }
    }
    private func submitRefresh(existing:[Date?],consumed:Bool) {
        guard let date=RefreshPlan.next(now:Date(),pending:existing,enabled:enabled,consumed:consumed) else {
            record(.retained,earliest:existing.first ?? nil)
            return
        }
        let request=BGAppRefreshTaskRequest(identifier:Self.retryID)
        request.earliestBeginDate=date
        do {
            try BGTaskScheduler.shared.submit(request)
            record(.scheduled,earliest:date)
        } catch {
            record(.schedulingFailed)
            backgroundWarning="后台刷新请求未获系统接受，将在下次启动或状态变化时重试。"
        }
    }
    func recover(_ trigger:String,lease:ReadLease) async -> Bool {
        guard enabled else { return true }
        scheduleRecovery(consumed:trigger=="scheduledRefresh")
        await refresh(force:true,trigger:trigger,lease:lease)
        return !cycle.pending && !UserDefaults.standard.bool(forKey:readKey) && !bridge.pendingSnapshot &&
            (!bridge.historyHost || historyPaused || UserDefaults.standard.data(forKey:deltaKey)==nil)
    }
    func expireBackgroundWork(_ lease:ReadLease) {
        lease.expired=true
        guard enabled else { return }
        record(.leaseExpired)
        guard cycle.expired(lease.id),UIApplication.shared.applicationState != .active else { return }
        record(.expired)
        markPending()
        inFlight?.cancel()
    }
    func protectedDataClosing() {
        guard enabled,!stopping,closingReceipt==nil else { return }
        cycle.locked()
        record(.protectionClosing)
        markPending()
        guard cacheEligible else {
            record(bridge.pendingSnapshot ? .cacheDeferred : .noPendingCache)
            return
        }
        updateCacheRequest()
        let binding=bridge.generation
        let token=generation
        var id=UIBackgroundTaskIdentifier.invalid
        let receipt=DeliveryReceipt(onExpire:{ [weak self] in
            self?.closingWork?.cancel()
            self?.record(.expired)
        }) { [weak self] _ in
            self?.closingReceipt=nil
            self?.closingWork=nil
            self?.updateCacheRequest()
            if id != .invalid { UIApplication.shared.endBackgroundTask(id) }
        }
        closingReceipt=receipt
        id=UIApplication.shared.beginBackgroundTask(withName:"PB Health pending upload") { [weak receipt] in
            receipt?.expire()
        }
        record(id == .invalid ? .extensionUnavailable : .extensionGranted)
        receipt.arm()
        // Do not start a HealthKit query or manufacture an observer event at lock time.
        closingWork=Task { @MainActor [weak self] in
            guard let self else { receipt.finish(false); return }
            if self.bridge.transferring,let running=self.inFlight { await running.value }
            let original=self.snapshot?.generatedAt
            await CachePlan.attempts(pause:{ seconds in
                self.record(.cacheBackoff,generatedAt:original)
                try await Task.sleep(for:.seconds(seconds))
            },eligible:{
                self.closingReceipt===receipt && self.generation==token && self.bridge.generation==binding &&
                    self.cacheEligible && self.snapshot?.generatedAt==original && !self.bridge.transferring
            }) {
                await self.replayIfPending()
                return self.bridge.pendingSnapshot && self.bridge.retryDisposition == .network
            }
            receipt.finish(!self.bridge.pendingSnapshot)
        }
    }

    private func replayIfPending() async {
        guard enabled,!stopping,!Task.isCancelled,bridge.historyHost else { return }
        guard !bridge.transferring else { record(.coalesced); return }
        guard let snapshot,bridge.cacheAction(saved:snapshot.generatedAt) == .replay else {
            record(bridge.pendingSnapshot ? .cacheDeferred : .noPendingCache)
            return
        }
        let binding=bridge.generation
        record(.cacheAttempt,generatedAt:snapshot.generatedAt)
        let acknowledged=await bridge.send(snapshot,origin:.retry,expectedGeneration:binding)
        guard enabled,bridge.historyHost,binding==bridge.generation else { return }
        record(acknowledged ? .replayed : .uploadPending,generatedAt:snapshot.generatedAt)
        if !acknowledged && bridge.retryDisposition == .stop { record(.cacheHeld,generatedAt:snapshot.generatedAt) }
    }

    func leaveForeground() {
        guard enabled else { return }
        record(.enteredBackground)
        reconcileCache()
        if let worker {
            worker.cancel()
            if !historyPaused, bridge.historyHost { markPending() }
        }
        scheduleRecovery()
    }

    private func anchorKey(_ name:String) -> String {
        let revisit=["oxygen_saturation","workout","resting_hr","hrv_sdnn"].contains(name)
        return "PBHealth.archive1." + (revisit ? "watchModels1." : "sources1.") + name
    }

    // Reuse foreground anchors, but never run a second writer or scan the entire history here.
    private enum Pass { case priority, remaining, normal }
    private func syncDeltas(_ token:Int, trigger:String, pass:Pass) async -> Bool {
        guard bridge.historyHost, !historyPaused, enabled, generation==token,
              !Task.isCancelled else { return false }
        let prefs=UserDefaults.standard
        let types=reader.historyTypes.filter { $0.0 != "workout" || motionEnabled }
        var queue=prefs.data(forKey:deltaKey).flatMap { try? JSONDecoder().decode(DeltaQueue.self,from:$0) } ?? DeltaQueue()
        let recovery=trigger=="scheduledRefresh" || trigger=="protectedDataAvailable"
        if pass == .remaining && queue.next==nil { return true }
        if pass != .remaining && (!recovery || queue.next==nil) {
            let unfinished=Set(prefs.stringArray(forKey:"PBHealth.archive1.unfinished") ?? [])
            queue.enqueue(ArchiveResume.order(types,pending:unfinished).map { $0.0 })
        }
        if pass == .priority { queue.prioritizeSleep() }
        prefs.set(try? JSONEncoder().encode(queue),forKey:deltaKey)
        guard archiveEnabled, worker==nil, !draining else {
            if pass == .priority { record(.priorityDeferred) }
            return false
        }
        draining=true
        let binding=bridge.generation
        defer {
            draining=false
            if enabled, generation==token {
                if queue.next != nil { prefs.set(try? JSONEncoder().encode(queue),forKey:deltaKey) }
                else { prefs.removeObject(forKey:deltaKey) }
            }
        }
        func ready() throws {
            guard generation==token, enabled, !Task.isCancelled, !historyPaused, archiveEnabled, binding==bridge.generation,
                  bridge.historyHost, UIApplication.shared.isProtectedDataAvailable else {
                throw CancellationError()
            }
        }
        do {
            let limit=pass == .priority ? 1 : pass == .remaining ? 2 : 3
            try await queue.drain(limit:limit) { name in
                try ready()
                guard let type=types.first(where: { $0.0==name })?.1 else { throw ReaderError.unavailable }
                let key=anchorKey(name)
                let (page,next)=try await reader.page(name,type:type,cursor:prefs.data(forKey:key),limit:256)
                try ready()
                let fromBackground=["observerBackground","scheduledRefresh","protectedDataAvailable"].contains(trigger)
                try await bridge.archive(page,background:true,reportBackground:fromBackground)
                try ready()
                prefs.set(next,forKey:key)
                return page.complete
            }
            if pass == .priority { record(.priorityStored) }
            historyMessage=queue.next==nil ? "后台已核对本轮样本" : "后台已保存进度 · 等待继续"
            return true
        } catch {
            if (error as? HKError)?.code == .errorDatabaseInaccessible { record(.databaseInaccessible) }
            record(pass == .priority ? .priorityDeferred : .deltaDeferred)
            if enabled, generation==token, !historyPaused { historyMessage="后台增量待续传" }
            return false
        }
    }
    func toggleHistory() {
        historyPaused.toggle()
        UserDefaults.standard.set(historyPaused,forKey:"PBHealth.pauseArchive")
        if historyPaused { worker?.cancel(); historyMessage="历史导入已暂停" }
        else { startHistory() }
    }
    private func startHistory() {
        guard worker==nil, !draining, enabled, !historyPaused, archiveEnabled,bridge.historyHost,
              UIApplication.shared.applicationState == .active else { return }
        let token=generation
        worker=Task { @MainActor in
            defer { worker=nil }
            do { try await importHistory(token) }
            catch {
                guard !Task.isCancelled,enabled,token==generation else { return }
                let code=(error as NSError).code
                let reason=(error as? BridgeError)?.errorDescription ?? "读取中断 \(code)"
                historyMessage=reason+" · 再次刷新可续传"
                if let base=try? LocalStore.url().deletingLastPathComponent() {
                    try? Data("\(code)".utf8).write(to:base.appendingPathComponent("history-error.txt"),options:.atomic)
                }
            }
        }
    }
    private func importHistory(_ token:Int) async throws {
        let prefs=UserDefaults.standard
        let c=Calendar(identifier:.gregorian)
        let today=c.startOfDay(for:Date())
        let prefix="PBHealth.archive1."
        let binding=bridge.generation
        func ready() throws {
            guard !Task.isCancelled,enabled,generation==token,archiveEnabled,!historyPaused,binding==bridge.generation,
                  bridge.historyHost,UIApplication.shared.applicationState == .active else {
                throw CancellationError()
            }
        }
        func deliver<T:Encodable>(_ page:T) async throws {
            var attempt=0
            while true {
                try ready()
                do { try await bridge.archive(page); return }
                catch {
                    guard let wait=ArchiveResume.delay(error,attempt:attempt) else { throw error }
                    try ready()
                    attempt+=1
                    historyMessage="私网传输中断 · 正在重试第 \(attempt) 次"
                    try await Task.sleep(nanoseconds:wait)
                }
            }
        }
        let priorityKey=prefix+"unfinished"
        var pending=Set(prefs.stringArray(forKey:priorityKey) ?? [])
        var work=ArchiveResume.order(reader.historyTypes,pending:pending)
        var cursor=(prefs.object(forKey:prefix+"before") as? Date).map { c.startOfDay(for:$0) } ?? today
        historyMessage="正在查找最早的可见记录和设备来源"
        guard let oldest=try await reader.earliestSample() else { historyMessage="暂无可见历史记录";return }
        let first=c.startOfDay(for:oldest)
        var finishedDays=cursor<=first
        var count=0
        func sendDays() async throws {
            try ready()
            let start=max(first,c.date(byAdding:.day,value:-120,to:cursor)!)
            let page=try await reader.dayPage(start:start,until:cursor,complete:start==first)
            try ready()
            try await deliver(page)
            try ready()
            cursor=start
            prefs.set(start,forKey:prefix+"before")
            finishedDays=start==first
            historyMessage="日汇总已回溯至 "+Metrics.key(start,calendar:c)
        }
        // Revisit recent complete days, including late-arriving Watch data.
        if let last=prefs.object(forKey:prefix+"recent") as? Date,last<today {
            try ready()
            let begin=max(first,c.date(byAdding:.day,value:-29,to:last)!)
            var end=today
            while end>begin {
                let a=max(begin,c.date(byAdding:.day,value:-120,to:end)!)
                let page=try await reader.dayPage(start:a,until:end,complete:finishedDays)
                try ready()
                try await deliver(page)
                try ready()
                end=a
            }
        }
        prefs.set(today,forKey:prefix+"recent")
        while !finishedDays || !work.isEmpty {
            try ready()
            if !finishedDays { try await sendDays() }
            if !work.isEmpty {
                let (name,type)=work.removeFirst()
                let key=anchorKey(name)
                if pending.insert(name).inserted { prefs.set(Array(pending),forKey:priorityKey) }
                let (page,next)=try await reader.page(name,type:type,cursor:prefs.data(forKey:key))
                try ready()
                try await deliver(page)
                try ready()
                prefs.set(next,forKey:key)
                count+=page.samples.count
                if page.complete {
                    pending.remove(name)
                    prefs.set(Array(pending),forKey:priorityKey)
                } else { work.append((name,type)) }
                historyMessage="本轮已核对 \(count) 条 · 剩余 \(work.count) 类 · 日汇总至 "+Metrics.key(cursor,calendar:c)
            }
            await Task.yield()
        }
        try ready()
        prefs.removeObject(forKey:deltaKey)
        historyMessage="可见历史及来源已同步 · 最早 "+Metrics.key(first,calendar:c)+" · 本轮 \(count) 条"
    }

    private init() {
        snapshot = LocalStore.load()
        enabled = UserDefaults.standard.bool(forKey:optInKey)
        bridge.onQueueChange={ [weak self] in self?.updateCacheRequest() }
        bridge.onDisconnect={ [weak self] in
            self?.trends.clear()
            self?.checkIns.disconnect()
            self?.cancelCacheWork()
        }
        if bridge.ownerHost {
            writing=false
            feedStatus="已配对 三康 Hub · 等待核对归档授权"
            foodStatus="只读迁移，自动写入已关闭"
        }
    }
    func connect() async {
        guard !stopping else { return }
        let token = generation
        do {
            try await reader.authorize()
            guard token == generation else { return }
            enabled = true
            UserDefaults.standard.set(true,forKey:optInKey)
            registration(registered)
            registerObservers()
            await refresh(force:true)
        } catch { message = error.localizedDescription }
    }
    func registerObservers() {
        guard enabled, HKHealthStore.isHealthDataAvailable() else { return }
        var watched=reader.types
        if motionEnabled { watched.append(HKObjectType.workoutType()) }
        let token=generation
        for type in watched where !observers.contains(where:{ $0.objectType==type }) {
            let sleep=type == HKCategoryType(.sleepAnalysis)
            let observer = HKObserverQuery(sampleType:type,predicate:nil) { [weak self] _, completion, error in
                Task { @MainActor in
                    guard let self, self.enabled, self.generation==token else { completion(); return }
                    if let error {
                        self.record(UIApplication.shared.applicationState == .background ? .observerBackground : .observerForeground)
                        self.record((error as? HKError)?.code == .errorDatabaseInaccessible ? .databaseInaccessible : .observerError)
                        self.markPending()
                        let retry=Task { @MainActor in await self.replayIfPending() }
                        let receipt=DeliveryReceipt(onExpire:{ retry.cancel() }) { _ in completion() }
                        receipt.arm()
                        await retry.value
                        receipt.finish(true)
                        return
                    }
                    let trigger = UIApplication.shared.applicationState == .background ? "observerBackground" : "observerForeground"
                    let lease=ReadLease()
                    let receipt=DeliveryReceipt(onExpire:{ self.expireBackgroundWork(lease) }) { _ in completion() }
                    receipt.arm()
                    await self.refresh(force:true,trigger:trigger,lease:lease)
                    receipt.finish(true)
                }
            }
            reader.store.execute(observer)
            observers.append(observer)
            reader.store.enableBackgroundDelivery(for:type,frequency:sleep ? .immediate : .hourly) { [weak self] success,error in
                Task { @MainActor in
                    guard let self, self.enabled, self.generation==token else { return }
                    if !success || error != nil {
                        self.record(sleep ? .sleepDeliveryFailed : .deliveryFailed)
                        if sleep || self.backgroundWarning==nil {
                            self.backgroundWarning=sleep ? "睡眠后台通知未启用，等待系统刷新补读。" : "部分后台通知未启用。"
                        }
                    } else if sleep { self.record(.sleepDeliveryEnabled) }
                }
            }
        }
    }
    private func markPending() {
        revision += 1
        UserDefaults.standard.set(true,forKey:readKey)
        scheduleRecovery()
    }
    func refresh(force: Bool, trigger: String = "foreground",lease:ReadLease?=nil) async {
        guard enabled,!stopping,lease?.expired != true else { return }
        if !force, let last=snapshot?.generatedAt,Date().timeIntervalSince(last)<900 { return }
        let token=generation
        if let running=inFlight,running.isCancelled {
            await running.value
            guard enabled,!stopping,generation==token,!Task.isCancelled,lease?.expired != true else { return }
        }
        // UIKit records the real unlock exactly once before dispatch. A subsequent wake may satisfy
        // that read obligation under its own trigger, but cannot borrow the original wake label.
        if trigger != "protectedDataAvailable" {
            if let wake=BackgroundLog.Event(rawValue:trigger) { record(wake) }
            markPending()
        }
        cycle.enqueue(trigger)
        cycle.join(lease?.id)
        if let running=inFlight {
            record(.coalesced)
            await running.value
            return
        }
        let task=Task { @MainActor in
            syncing=true
            defer {
                syncing=false
                inFlight=nil
                cycle.finish()
                if cycle.pending { record(.unlockReadDeferred) }
                scheduleRecovery()
            }
            while enabled,generation==token,!Task.isCancelled,
                  let pass=cycle.next(background:UIApplication.shared.applicationState == .background) {
                await collect(pass:pass,token:token,attempt:revision)
            }
        }
        inFlight=task
        await task.value
    }
    private func collect(pass:ReadCycle.Pass, token:Int, attempt:Int) async {
        let trigger=pass.reason
        guard enabled, generation == token, !Task.isCancelled else { return }
        let action=bridge.syncAction(saved:snapshot?.generatedAt)
        guard action == .read else {
            message="健康数据受保护，等待系统允许读取。"
            record(.protectedUnavailable)
            await replayIfPending()
            return
        }
        do {
            let binding=bridge.generation
            let feed=bridge.historyHost ? try? await bridge.fetchFeed() : nil
            guard generation==token,enabled,!Task.isCancelled,bridge.generation==binding else { return }
            guard UIApplication.shared.isProtectedDataAvailable else { record(.protectedUnavailable); return }
            let validFeed=bridge.enabled ? feed : nil
            missingFeed=validFeed==nil
            archiveEnabled=validFeed?.archive==true
            if missingFeed && bridge.historyHost { record(.feedUnavailable) }
            if let current=validFeed, current.archive != true {
                UserDefaults.standard.removeObject(forKey:deltaKey)
            }
            let priority=RefreshPlan.priority(trigger:trigger,
                background:UIApplication.shared.applicationState == .background,
                paired:bridge.historyHost,archive:archiveEnabled,
                paused:historyPaused,readable:UIApplication.shared.isProtectedDataAvailable)
            var delivered=true
            if priority {
                if let worker {
                    worker.cancel()
                    await worker.value
                }
                guard enabled,generation==token,!Task.isCancelled,binding==bridge.generation else { return }
                delivered=await syncDeltas(token,trigger:trigger,pass:.priority)
            }
            guard enabled,generation==token,!Task.isCancelled,binding==bridge.generation else { return }
            guard UIApplication.shared.isProtectedDataAvailable else { record(.protectedUnavailable); return }
            await review(token,validFeed:validFeed)
            guard enabled,generation==token,!Task.isCancelled,binding==bridge.generation else { return }
            guard UIApplication.shared.isProtectedDataAvailable else { record(.protectedUnavailable); return }
            guard cycle.current(pass) else { return }
            let stillBackground = UIApplication.shared.applicationState == .background && !cycle.sawForeground
            let source = trigger=="observerBackground" && !stillBackground ? "observerForeground" : trigger
            var next = try await reader.read(trigger:source)
            // Only daily summaries, no routes, workout start times, or detailed sleep records.
            if exercise.day==next.days.last?.date {
                for i in next.days.indices {
                    let day=next.days[i].date
                    next.days[i].ring=exercise.history[day]
                    if day==exercise.day {
                        next.days[i].hikingMinutes=exercise.hiking
                        if let minutes=exercise.minutes,let goal=exercise.goal {
                            next.days[i].ring=RingDay(date:day,minutes:minutes,goal:goal)
                        }
                    }
                }
            }
            guard enabled, generation == token, !Task.isCancelled else { return }
            guard UIApplication.shared.isProtectedDataAvailable, next.canReplaceSnapshot else {
                record(UIApplication.shared.isProtectedDataAvailable ? .readIncomplete : .protectedUnavailable)
                message="无可见样本或读取不完整，保留上次快照，等待补读。"
                return
            }
            guard cycle.current(pass) else { return }
            if next.collectionTrigger=="observerBackground", cycle.sawForeground || UIApplication.shared.applicationState != .background {
                next.collectionTrigger="observerForeground"
            }
            try LocalStore.save(next)
            snapshot = next
            exportURL = nil
            message = nil
            readFailed = false
            record(.saved)
            guard binding==bridge.generation else { return }
            if cycle.saved(pass) {
                UserDefaults.standard.removeObject(forKey:Self.unlockKey)
                let cause=next.recoveryTrigger ?? next.collectionTrigger
                record(.unlockReadSaved,generatedAt:next.generatedAt,readTrigger:cause.flatMap(BackgroundLog.Event.init(rawValue:)))
            }
            let stamp=next.generatedAt
            let acknowledged=await bridge.send(next,origin:.fresh,expectedGeneration:binding) { [weak self] in
                self?.record(.prepared,generatedAt:stamp)
            }
            guard enabled, generation==token, !Task.isCancelled,binding==bridge.generation else { return }
            if bridge.historyHost { record(acknowledged ? .uploaded : .uploadPending,generatedAt:stamp) }
            if UIApplication.shared.applicationState == .active { startHistory() }
            else if delivered, archiveEnabled || (bridge.historyHost && missingFeed) {
                delivered=await syncDeltas(token,trigger:source,pass:priority ? .remaining : .normal)
            }
            if delivered, !cycle.pending, enabled, generation==token, !Task.isCancelled, revision==attempt, binding==bridge.generation,
               !bridge.pendingSnapshot, !missingFeed || !bridge.historyHost {
                UserDefaults.standard.removeObject(forKey:readKey)
            }
        } catch {
            if enabled, generation==token, !Task.isCancelled {
                let protected = (error as? HKError)?.code == .errorDatabaseInaccessible
                if !protected, !(error is CancellationError), UIApplication.shared.isProtectedDataAvailable,
                   UIApplication.shared.applicationState == .active {
                    readFailed = true
                }
                record(protected ? .databaseInaccessible : .readFailed)
                await replayIfPending()
                message="健康数据待补读，上次快照已保留。"
            }
        }
    }
    func stopAndDelete() async {
        guard !stopping else { return }
        stopping = true
        BGTaskScheduler.shared.cancel(taskRequestWithIdentifier:Self.retryID)
        scheduleCheck+=1
        recoveryReceipt?.finish(false)
        cancelCacheWork()
        backgroundLog=nil
        backgroundWarning=nil
        readFailed=false
        UserDefaults.standard.removeObject(forKey:readKey)
        UserDefaults.standard.removeObject(forKey:Self.unlockKey)
        cycle=ReadCycle()
        worker?.cancel()
        archiveEnabled=false
        for name in UserDefaults.standard.dictionaryRepresentation().keys where name.hasPrefix("PBHealth.archive1.") {
            UserDefaults.standard.removeObject(forKey:name)
        }
        defer { stopping = false }
        pauseWriting()
        nights=[]
        owner=nil
        tea=[]
        exercise=ExerciseReview()
        enabled = false
        bridge.disable()
        generation += 1
        UserDefaults.standard.set(false,forKey:optInKey)
        inFlight?.cancel()
        for observer in observers { reader.store.stop(observer) }
        observers.removeAll()
        var deliveryStopped = true
        do { try await reader.store.disableAllBackgroundDelivery() }
        catch { deliveryStopped = false }
        if let task = inFlight { await task.value }
        do {
            try LocalStore.delete()
            let proof=try LocalStore.url().deletingLastPathComponent().appendingPathComponent("review-status.json")
            if FileManager.default.fileExists(atPath:proof.path) { try FileManager.default.removeItem(at:proof) }
            let ids=proof.deletingLastPathComponent().appendingPathComponent("verified-intakes.json")
            if FileManager.default.fileExists(atPath:ids.path) { try FileManager.default.removeItem(at:ids) }
            UserDefaults.standard.set(Date(),forKey:"PBHealth.writeStart")
            snapshot = nil
            exportURL = nil
            message = deliveryStopped
                ? "已停止采集并清除本地快照与自述。健康 App 内原始数据未被更改。"
                : "已停止采集并清除本地快照与自述。未能确认 HealthKit 已关闭后台通知。"
        } catch { message = "采集已停止，但本地文件删除失败：" + error.localizedDescription }
    }
    func prepareExport() {
        do {
            guard let snapshot else { throw ReaderError.noSnapshot }
            exportURL = try LocalStore.export(snapshot)
        } catch { message = error.localizedDescription }
    }
}
