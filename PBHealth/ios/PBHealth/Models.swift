import Foundation

enum MetricState: String, Codable { case observed, noData, queryFailed }

struct Reading: Codable {
    var value: Double?
    var unit: String
    var state: MetricState
    var method: String
    var sampleCount: Int?
    var sources: [String]?
    // Normalized HealthKit sourceRevision.productType; identifies saving device, not necessarily sensor.
    var sourceProductKinds: [String]?
    // Latest completed Watch sample contributing to this reading, independent of upload time.
    var latestWatchSampleEnd: Date? = nil
    static func missing(_ unit: String, _ method: String, failed: Bool = false) -> Reading {
        Reading(value: nil, unit: unit, state: failed ? .queryFailed : .noData,
                method: method, sampleCount: nil, sources: nil, sourceProductKinds: nil)
    }
    static func observed(_ value: Double, _ unit: String, _ method: String,
                         count: Int? = nil, sources: [String]? = nil, productKinds: [String]? = nil,
                         latestWatchSampleEnd: Date? = nil) -> Reading {
        Reading(value: value, unit: unit, state: .observed, method: method,
                sampleCount: count, sources: sources, sourceProductKinds: productKinds,
                latestWatchSampleEnd: latestWatchSampleEnd)
    }
}

struct HealthDay: Codable, Identifiable {
    var date: String
    var partial: Bool
    var metrics: [String: Reading]
    var ring: RingDay? = nil
    var hikingMinutes: Double? = nil
    var id: String { date }
}

struct Snapshot: Codable {
    let schemaVersion: String
    let generatedAt: Date
    let timeZone: String
    let source: String
    var days: [HealthDay]
    var collectionTrigger: String? = nil
    // Optional extension understood by the new audit. Older receivers accept an omitted trigger.
    var recoveryTrigger: String? = nil
    var canReplaceSnapshot: Bool {
        let readings = days.flatMap { $0.metrics.values }
        return readings.contains { $0.state == .observed } && !readings.contains { $0.state == .queryFailed }
    }
    static func stored(status:Int,body:Data) -> Bool {
        status == 200 && (try? JSONDecoder().decode([String:String].self,from:body))?["status"] == "stored"
    }
    static func encoder() -> JSONEncoder {
        let e = JSONEncoder()
        e.dateEncodingStrategy = .iso8601
        e.outputFormatting = [.prettyPrinted, .sortedKeys]
        return e
    }
    static func decoder() -> JSONDecoder {
        let d = JSONDecoder()
        d.dateDecodingStrategy = .iso8601
        return d
    }
}

// A presentation-only grouping. Never migrate stored HealthKit keys or targets.
enum HomeSection: String, CaseIterable {
    case meals = "吃到位"
    case sleep = "睡够时"
    case exercise = "练够力"

    var walkingTitle: String? { self == .exercise ? "走够里" : nil }
}

extension Snapshot {
    var walkingHistory: [HealthDay] { Array(days.reversed()) }
}

enum Metrics {
    // Stable interface keys; units must never be silently changed.
    static let labels: [String: String] = [
        "sleep_night_window": "夜间窗口睡眠", "sleep_nap_window": "午后窗口睡眠",
        "hrv_sdnn": "心率变异性 HRV", "resting_hr": "静息心率",
        "heart_rate": "日均心率", "respiratory_rate": "呼吸频率",
        "oxygen_saturation": "血氧饱和度", "steps": "步数",
        "active_energy": "活动能量", "exercise_minutes": "锻炼分钟",
        "walking_distance": "步行 / 跑步距离", "mindful_minutes": "正念时长",
        "dietary_caffeine": "咖啡因记录", "dietary_water": "饮水记录",
        "dietary_energy": "饮食能量记录", "body_mass": "体重",
        "vo2_max": "最大摄氧量"
    ]
    static let order = ["sleep_night_window","sleep_nap_window","hrv_sdnn","resting_hr",
        "heart_rate","respiratory_rate","oxygen_saturation","steps","active_energy",
        "exercise_minutes","walking_distance","mindful_minutes","dietary_caffeine",
        "dietary_water","dietary_energy","body_mass","vo2_max"]
    static func median(_ values: [Double]) -> Double? {
        let v = values.sorted()
        guard !v.isEmpty else { return nil }
        let i = v.count / 2
        return v.count % 2 == 0 ? (v[i-1] + v[i]) / 2 : v[i]
    }
    // Merge overlapping intervals from sources to avoid adding sleep stages twice.
    static func minutes(_ intervals: [DateInterval], within window: DateInterval) -> Double? {
        let clipped = intervals.compactMap { interval -> DateInterval? in
            let s = max(interval.start, window.start)
            let e = min(interval.end, window.end)
            return e > s ? DateInterval(start: s, end: e) : nil
        }.sorted { $0.start < $1.start }
        guard let first = clipped.first else { return nil }
        var end = first.end, total = first.duration
        for interval in clipped.dropFirst() {
            if interval.start >= end {
                total += interval.duration
                end = interval.end
            } else if interval.end > end {
                total += interval.end.timeIntervalSince(end)
                end = interval.end
            }
        }
        return total / 60
    }
    static func key(_ date: Date, calendar: Calendar) -> String {
        let c = calendar.dateComponents([.year, .month, .day], from: date)
        return String(format: "%04d-%02d-%02d", c.year!, c.month!, c.day!)
    }
    static func baseline(_ key: String, snapshot: Snapshot) -> (Double, Int)? {
        guard let latest = snapshot.days.last else { return nil }
        let values = snapshot.days.filter { !$0.partial && $0.date < latest.date }
            .suffix(28).compactMap { day -> Double? in
                guard let r = day.metrics[key], r.state == .observed else { return nil }
                return r.value
            }
        guard values.count >= 7, let median = median(values) else { return nil }
        return (median, values.count)
    }
}

enum WatchStage: String, CaseIterable {
    case awake = "清醒", rem = "快速眼动", core = "核心睡眠", deep = "深睡", unspecified = "未分期"
}
struct StageSpan {
    let start: Date
    let end: Date
    let stage: WatchStage
}
struct MotionWindow: Codable {
    let start: Date
    let end: Date
    let turns: [Date]
}
enum FoodKind: String, Codable, CaseIterable {
    case caffeine, water, energy
    var name: String { switch self { case .caffeine: return "咖啡因"; case .water: return "饮水"; case .energy: return "饮食能量" } }
    var unit: String { switch self { case .caffeine: return "mg"; case .water: return "ml"; case .energy: return "kcal" } }
}
struct Intake: Codable {
    let id: UUID
    let time: Date
    let kind: FoodKind
    let value: Double
    let unit: String
    let evidence: String
    var end: Date? = nil
    var previousTime: Date? = nil
    var version: Int? = nil
    var drink: String? = nil
    var revision: Int { version ?? 1 }
    var finish: Date { end ?? time }
    var key: String { "org.pbhealth.intake." + id.uuidString + "." + kind.rawValue }
    func valid(now:Date, since:Date) -> Bool {
        time >= since && finish >= time && finish <= now && finish.timeIntervalSince(time)<=86400 &&
        ((revision == 1 && previousTime == nil) ||
         (revision == 2 && previousTime.map { $0>=since && $0<=now && abs($0.timeIntervalSince(time))<=86400 } == true)) &&
        value.isFinite && value > 0 && unit == kind.unit &&
        ["measured","verified_label","confirmed_by_owner"].contains(evidence)
    }
}
struct OwnerDay: Codable {
    let day: String
    var napMinutes: Int?
    var hike: Bool?
}
enum ExerciseDecision: Equatable {
    case unknown, inProgress, reached
    static func check(_ minutes:Double?,goal:Double?) -> Self {
        guard let minutes,let goal,minutes.isFinite,goal.isFinite,minutes>=0,goal>0 else { return .unknown }
        return minutes >= goal ? .reached : .inProgress
    }
}
struct LocalFeed: Codable {
    var archive:Bool?=nil
    var reports: [OwnerDay]? = nil
    var intake: [Intake] = []
    var windows: [MotionWindow] = []
    func checked(now: Date) -> Bool {
        let sorted = windows.sorted { $0.start < $1.start }
        return Set(intake.map(\.key)).count == intake.count && intake.count <= 500 &&
            windows.count <= 2000 && zip(sorted,sorted.dropFirst()).allSatisfy { $0.end <= $1.start } &&
            windows.allSatisfy { span in
                span.start < span.end && span.end <= now && span.end.timeIntervalSince(span.start) <= 86400 &&
                span.turns.count <= 1000 && Set(span.turns).count == span.turns.count &&
                span.turns.allSatisfy { span.start <= $0 && $0 < span.end }
            }
    }
}
struct NightReview: Identifiable {
    let id: String
    let spans: [StageSpan]
    let conflicts: Double
    let coverage: [DateInterval]
    let turns: [Date]
    var start: Date { spans.first!.start }
    var end: Date { spans.last!.end }
    func seconds(_ stage: WatchStage) -> Double {
        spans.filter { $0.stage == stage }.reduce(0) { $0+$1.end.timeIntervalSince($1.start) }
    }
    func stage(at time:Date) -> WatchStage? {
        spans.first { $0.start <= time && time < $0.end }?.stage
    }
    var matched: Int { turns.filter { stage(at:$0) != nil }.count }
    var covered: Double {
        spans.reduce(0) { total, s in
            total + coverage.reduce(0) { $0 + max(0,min($1.end,s.end).timeIntervalSince(max($1.start,s.start))) }
        }
    }
    static func make(_ id:String, window:DateInterval, watch:[StageSpan], camera:[MotionWindow]) -> Self? {
        let rows = watch.filter { $0.start < window.end && $0.end > window.start && $0.end > $0.start }
        let bounds = Set(rows.flatMap { [max(window.start,$0.start),min(window.end,$0.end)] }).sorted()
        var clean = [StageSpan]()
        var conflict = 0.0
        for (a,b) in zip(bounds,bounds.dropFirst()) {
            var stages = Set(rows.filter { $0.start < b && $0.end > a }.map(\.stage))
            if stages.count > 1 && !stages.contains(.awake) { stages.remove(.unspecified) }
            if stages.count > 1 { conflict += b.timeIntervalSince(a); continue }
            guard let stage = stages.first else { continue }
            clean.append(StageSpan(start:a,end:b,stage:stage))
        }
        guard let first=clean.first, let last=clean.last else { return nil }
        let valid = camera.filter { $0.start < last.end && $0.end > first.start }
        let clips = valid.map { DateInterval(start:max(first.start,$0.start),end:min(last.end,$0.end)) }
        let events = valid.flatMap(\.turns).filter { $0 >= first.start && $0 < last.end }.sorted()
        return NightReview(id:id,spans:clean,conflicts:conflict,coverage:clips,turns:events)
    }
}

struct RingDay: Codable {
    let date: String
    let minutes: Double
    let goal: Double
    static func tally(_ dates:[String],history:[String:RingDay]) -> (met:Int,visible:Int) {
        let valid=Set(dates).compactMap { history[$0] }.map { ExerciseDecision.check($0.minutes,goal:$0.goal) }.filter { $0 != .unknown }
        return (valid.filter{$0 == .reached}.count,valid.count)
    }
}


// A public product class, never a hardware ID. Older samples can lack this field.
enum WatchProduct {
    static func normalized(_ value: String?) -> String? {
        guard let raw = value?.lowercased(), raw.utf8.count <= 12,
              raw.range(of: #"^watch[0-9]{1,3},[0-9]{1,3}\z"#, options: .regularExpression) != nil else { return nil }
        return "Watch" + raw.dropFirst(5)
    }
}

// Priority affects order only. Every enabled type is still queried through its end receipt.
enum ArchiveResume {
    static func order<T>(_ items:[(String,T)], pending:Set<String>) -> [(String,T)] {
        items.filter { pending.contains($0.0) } + items.filter { !pending.contains($0.0) }
    }
    static func delay(_ error:Error, attempt:Int) -> UInt64? {
        guard (0..<3).contains(attempt), let e=error as? URLError,
              [.timedOut,.networkConnectionLost,.notConnectedToInternet,.cannotConnectToHost].contains(e.code)
              else { return nil }
        return UInt64(1 << attempt) * 1_000_000_000
    }
}

// No health values. A stream retires only after its empty terminal page was acknowledged.
struct DeltaQueue: Codable {
    private var names = [String]()
    var next: String? { names.first }
    mutating func enqueue(_ streams:[String]) {
        for name in streams where !names.contains(name) { names.append(name) }
    }
    mutating func prioritizeSleep() {
        names.removeAll { $0=="sleep" }
        names.insert("sleep",at:0)
    }
    @MainActor mutating func drain(limit:Int, upload:(String) async throws -> Bool) async throws {
        for _ in 0..<limit {
            try Task.checkCancellation()
            guard let name = next else { return }
            let complete = try await upload(name)
            names.removeFirst()
            if !complete { names.append(name) }
        }
    }
}

@MainActor
final class DeliveryReceipt {
    private var complete:((Bool)->Void)?
    private var timeout:Task<Void,Never>?
    private let onExpire:()->Void
    init(onExpire:@escaping ()->Void,complete:@escaping (Bool)->Void) {
        self.onExpire=onExpire
        self.complete=complete
    }
    func arm() {
        timeout=Task { @MainActor [weak self] in
            do { try await Task.sleep(for:.seconds(20)) } catch { return }
            self?.expire()
        }
    }
    func expire() {
        guard complete != nil else { return }
        onExpire()
        finish(false)
    }
    func finish(_ success:Bool) {
        timeout?.cancel()
        let action=complete
        complete=nil
        action?(success)
    }
}

enum SyncAction {
    case read, wait, replay

    static func choose(readable:Bool,paired:Bool,pending:String?,saved:Date?) -> Self {
        if readable { return .read }
        return cached(paired:paired,pending:pending,saved:saved)
    }

    // Protection-closing notifications may only finish an existing transfer, never initiate a read.
    static func cached(paired:Bool,pending:String?,saved:Date?) -> Self {
        // The persisted snapshot uses ISO 8601 with second precision, including after a restart.
        guard paired,let saved,let pending,
              pending == ISO8601DateFormatter().string(from:saved) else { return .wait }
        return .replay
    }
}

enum RefreshPlan {
    // Replacing an existing request also replaces its earliest date. Never move it later.
    static func next(now:Date,pending:[Date?],enabled:Bool,consumed:Bool=false) -> Date? {
        let target=now.addingTimeInterval(15*60)
        guard enabled,consumed || !pending.contains(where:{ ($0 ?? now)<=target }) else { return nil }
        return target
    }
    static func priority(trigger:String,background:Bool,paired:Bool,archive:Bool,paused:Bool,readable:Bool) -> Bool {
        background && paired && archive && !paused && readable &&
            ["observerBackground","scheduledRefresh","protectedDataAvailable"].contains(trigger)
    }
}

// Closed enums only. Never serialize HealthKit objects, counts, arbitrary errors or request metadata.
struct BackgroundLog: Codable {
    enum Event:String,Codable {
        case registered, registrationFailed, scheduled, retained, schedulingFailed
        case sleepDeliveryEnabled, sleepDeliveryFailed, deliveryFailed, observerError
        case foreground, observerForeground, observerBackground, protectedDataAvailable, scheduledRefresh
        case enteredBackground, protectionClosing, protectedUnavailable, databaseInaccessible, expired, extensionGranted, extensionUnavailable
        case feedUnavailable, priorityStored, priorityDeferred, deltaDeferred
        case cacheRegistered, cacheRegistrationFailed, cacheScheduled, cacheScheduleFailed, cacheCancelled
        case cacheProcessing, cacheExpired, cacheBackoff, cacheHeld
        case unlockReadSaved, unlockReadDeferred, leaseExpired
        case prepared, noPendingCache, cacheAttempt, cacheDeferred
        case readFailed, readIncomplete, saved, uploaded, uploadPending, replayed, coalesced
    }
    enum App:String,Codable { case foreground, background, inactive }
    enum Refresh:String,Codable { case available, denied, restricted, unknown }
    struct Entry:Codable {
        let at:Date
        let event:Event
        let app:App
        let refresh:Refresh
        let protectedDataAvailable:Bool
        let earliest:Date?
        var generatedAt:Date? = nil
        var readTrigger:Event? = nil
    }
    private(set) var events=[Entry]()
    private(set) var registration:Entry?
    private(set) var priorityDelivery:Entry?
    private(set) var scheduling:Entry?
    private(set) var lastWake:Entry?
    private(set) var lastDelivery:Entry?
    private(set) var lastPrepared:Entry?
    private(set) var lastCacheCheck:Entry?
    private(set) var cacheScheduling:Entry?
    private(set) var cacheWake:Entry?
    private(set) var lastProtectionChange:Entry?
    private(set) var lastUnlockRead:Entry?
    private(set) var lastBlocked:Entry?
    private(set) var lastPriority:Entry?
    mutating func append(_ item:Entry) {
        events.append(item)
        if item.event == .protectionClosing || item.event == .protectedDataAvailable { lastProtectionChange=item }
        if events.count>64 { events.removeFirst(events.count-64) }
        switch item.event {
        case .registered,.registrationFailed: registration=item
        case .sleepDeliveryEnabled,.sleepDeliveryFailed: priorityDelivery=item
        case .scheduled,.retained,.schedulingFailed: scheduling=item
        case .observerBackground,.scheduledRefresh,.protectedDataAvailable: lastWake=item
        case .protectedUnavailable,.databaseInaccessible,.expired,.observerError: lastBlocked=item
        case .priorityStored,.priorityDeferred: lastPriority=item
        case .uploaded,.replayed,.uploadPending: lastDelivery=item
        case .cacheRegistered,.cacheRegistrationFailed,.cacheScheduled,.cacheScheduleFailed,.cacheCancelled:
            cacheScheduling=item
        case .cacheProcessing,.cacheExpired: cacheWake=item
        case .unlockReadSaved,.unlockReadDeferred: lastUnlockRead=item
        case .prepared: lastPrepared=item
        case .cacheAttempt,.noPendingCache,.cacheDeferred: lastCacheCheck=item
        default: break
        }
    }
}

// Stop the underlying operation on expiration, even if its callback never arrives.
// Late callbacks race cancellation on the main actor and cannot resume a second time.
@MainActor
final class CancellableRead<Value> {
    private var reply:CheckedContinuation<Value,Error>?
    private var stop:(()->Void)?
    func run(_ start:(CancellableRead<Value>)->()->Void) async throws -> Value {
        try await withTaskCancellationHandler {
            try Task.checkCancellation()
            return try await withCheckedThrowingContinuation { continuation in
                reply=continuation
                stop=start(self)
            }
        } onCancel: {
            Task { @MainActor in
                self.stop?()
                self.finish(.failure(CancellationError()))
            }
        }
    }
    nonisolated func resume(returning value:Value) {
        Task { @MainActor in self.finish(.success(value)) }
    }
    nonisolated func resume(throwing error:Error) {
        Task { @MainActor in self.finish(.failure(error)) }
    }
    private func finish(_ result:Result<Value,Error>) {
        let continuation=reply
        stop=nil
        reply=nil
        continuation?.resume(with:result)
    }
}

// Scheduling a network opportunity is separate from HealthKit refresh and never triggers a read.
enum CachePlan {
    enum Action { case none, submit, cancel }
    enum Retry { case network, later, stop }

    static func action(eligible:Bool,queued:Bool) -> Action {
        guard eligible != queued else { return .none }
        return eligible ? .submit : .cancel
    }

    static func http(_ status:Int) -> Retry {
        [408,429].contains(status) || (500...599).contains(status) ? .later : .stop
    }

    static func after(_ error:Error) -> Retry {
        if error is CancellationError { return .later }
        guard let error=error as? URLError else { return .stop }
        switch error.code {
        case .notConnectedToInternet,.networkConnectionLost,.timedOut,.cannotConnectToHost,
             .cannotFindHost,.dnsLookupFailed,.dataNotAllowed,.internationalRoamingOff: return .network
        case .cancelled: return .later
        default: return .stop
        }
    }

    @MainActor static func attempts(pause:(Int) async throws -> Void,eligible:() -> Bool,
                                    retry:() async -> Bool) async {
        for delay in [0,1,3,6] {
            guard !Task.isCancelled,eligible() else { return }
            if delay>0 {
                do { try await pause(delay) } catch { return }
            }
            guard !Task.isCancelled,eligible(),await retry() else { return }
        }
    }
}

// Keep a durable obligation to read, but never carry a wake label into a later cycle.
// The ticket prevents a read already in progress from satisfying a newer unlock.
struct ReadCycle {
    struct Pass {
        let reason:String
        fileprivate let ticket:UUID?
    }
    private var ticket:UUID?
    private var liveUnlock=false
    private var queued:String?
    private var passes=0
    private var owners=Set<UUID>()
    private var hasOrdinaryCaller=false
    private(set) var sawForeground=false

    init(pending:Bool=false) { if pending { ticket=UUID() } }
    var pending:Bool { ticket != nil }

    mutating func unlocked() {
        if queued=="protectedDataAvailable" { queued=nil }
        ticket=UUID()
        liveUnlock=true
    }
    mutating func locked() {
        if pending { ticket=UUID() }
        liveUnlock=false
        if queued=="protectedDataAvailable" { queued=nil }
    }
    mutating func enteredForeground() { sawForeground=true }
    mutating func enqueue(_ trigger:String) {
        if trigger=="foreground" || trigger=="observerForeground" { enteredForeground() }
        if trigger=="protectedDataAvailable" {
            if liveUnlock { queued=trigger }
        } else if queued != "protectedDataAvailable" && queued != "observerBackground" {
            queued=trigger
        }
    }
    mutating func next(background:Bool) -> Pass? {
        guard let trigger=queued,
              passes<2 || (passes==2 && trigger=="protectedDataAvailable" && liveUnlock) else { return nil }
        queued=nil
        passes+=1
        if trigger=="protectedDataAvailable" { liveUnlock=false }
        let reason=trigger=="observerBackground" && (!background || sawForeground) ? "observerForeground" : trigger
        return Pass(reason:reason,ticket:ticket)
    }
    func current(_ pass:Pass) -> Bool {
        pass.ticket==nil || pass.ticket==ticket
    }
    mutating func saved(_ pass:Pass) -> Bool {
        guard let ticket,pass.ticket==ticket else { return false }
        self.ticket=nil
        liveUnlock=false
        return true
    }
    mutating func join(_ owner:UUID?) {
        if let owner { owners.insert(owner) } else { hasOrdinaryCaller=true }
    }
    mutating func expired(_ owner:UUID) -> Bool {
        owners.remove(owner) != nil && owners.isEmpty && !hasOrdinaryCaller
    }
    mutating func finish() {
        owners.removeAll()
        hasOrdinaryCaller=false
        sawForeground=false
        if queued=="protectedDataAvailable" { liveUnlock=false }
        queued=nil
        passes=0
    }
}

@MainActor
final class ReadLease {
    let id=UUID()
    var expired=false
}
