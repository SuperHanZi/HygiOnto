import Foundation
import HealthKit

enum ReaderError: LocalizedError {
    case unavailable, allFailed, noSnapshot
    var errorDescription: String? {
        switch self {
        case .unavailable: return "此设备不支持 HealthKit。"
        case .allFailed: return "本次读取全部失败，保留上次快照；请解锁设备后重试。"
        case .noSnapshot: return "尚无可导出的本地快照。"
        }
    }
}

@MainActor
final class HealthReader {
    let store = HKHealthStore()
    private func runQuery<Value>(_ make:(CancellableRead<Value>)->HKQuery) async throws -> Value {
        try await CancellableRead<Value>().run { reply in
            let query=make(reply)
            store.execute(query)
            // Only long-running queries support HKHealthStore.stop. One-shot queries finish
            // independently; cancellation releases our waiter and ignores any late delivery.
            return { [store] in
                if let live=query as? HKStatisticsCollectionQuery, live.statisticsUpdateHandler != nil {
                    store.stop(live)
                }
            }
        }
    }
    struct Spec {
        let key: String
        let id: HKQuantityTypeIdentifier
        let unit: HKUnit
        let display: String
        let cumulative: Bool
        var multiplier: Double = 1
        var median: Bool = false
        var method: String { median ? "sample_median" : cumulative ? "healthkit_daily_sum" : "healthkit_daily_average" }
        var type: HKQuantityType? { HKObjectType.quantityType(forIdentifier: id) }
    }
    let specs: [Spec] = [
        .init(key:"hrv_sdnn",id:.heartRateVariabilitySDNN,unit:.secondUnit(with:.milli),display:"ms",cumulative:false,median:true),
        .init(key:"resting_hr",id:.restingHeartRate,unit:HKUnit.count().unitDivided(by:.minute()),display:"bpm",cumulative:false),
        .init(key:"heart_rate",id:.heartRate,unit:HKUnit.count().unitDivided(by:.minute()),display:"bpm",cumulative:false),
        .init(key:"respiratory_rate",id:.respiratoryRate,unit:HKUnit.count().unitDivided(by:.minute()),display:"breaths/min",cumulative:false),
        .init(key:"oxygen_saturation",id:.oxygenSaturation,unit:.percent(),display:"%",cumulative:false,multiplier:100),
        .init(key:"steps",id:.stepCount,unit:.count(),display:"steps",cumulative:true),
        .init(key:"active_energy",id:.activeEnergyBurned,unit:.kilocalorie(),display:"kcal",cumulative:true),
        .init(key:"exercise_minutes",id:.appleExerciseTime,unit:.minute(),display:"min",cumulative:true),
        .init(key:"walking_distance",id:.distanceWalkingRunning,unit:.meterUnit(with:.kilo),display:"km",cumulative:true),
        .init(key:"dietary_caffeine",id:.dietaryCaffeine,unit:.gramUnit(with:.milli),display:"mg",cumulative:true),
        .init(key:"dietary_water",id:.dietaryWater,unit:.literUnit(with:.milli),display:"ml",cumulative:true),
        .init(key:"dietary_energy",id:.dietaryEnergyConsumed,unit:.kilocalorie(),display:"kcal",cumulative:true),
        .init(key:"body_mass",id:.bodyMass,unit:.gramUnit(with:.kilo),display:"kg",cumulative:false),
        .init(key:"vo2_max",id:.vo2Max,unit:HKUnit.literUnit(with:.milli).unitDivided(by:HKUnit.gramUnit(with:.kilo).unitMultiplied(by:.minute())),display:"ml/kg/min",cumulative:false)
    ]
    var types: [HKSampleType] {
        var result: [HKSampleType] = specs.compactMap { $0.type }.map { $0 as HKSampleType }
        for id in [HKCategoryTypeIdentifier.sleepAnalysis,.mindfulSession] {
            if let t = HKObjectType.categoryType(forIdentifier:id) { result.append(t) }
        }
        return result
    }
    // The rolling snapshot uses coarse saving-device provenance only.
    private func productKind(_ sample: HKSample) -> String {
        guard let type = sample.sourceRevision.productType?.lowercased() else { return "Unknown" }
        if type.hasPrefix("watch") { return "AppleWatch" }
        if type.hasPrefix("iphone") { return "iPhone" }
        return "Other"
    }
    private func productKinds(_ samples: [HKSample]) -> [String] {
        Array(Set(samples.map(productKind))).sorted()
    }
    private func latestWatchEnd(_ samples: [HKSample], through cutoff: Date) -> Date? {
        samples.filter { productKind($0) == "AppleWatch" && $0.endDate <= cutoff }.map(\.endDate).max()
    }
    func authorize() async throws {
        guard HKHealthStore.isHealthDataAvailable() else { throw ReaderError.unavailable }
        try await store.requestAuthorization(toShare: [], read: Set(types.map { $0 as HKObjectType }))
    }
    private func samples(_ type: HKSampleType, start: Date, end: Date,
                         strict: Bool = false) async throws -> [HKSample] {
        let predicate = HKQuery.predicateForSamples(withStart:start,end:end,options:strict ? .strictStartDate : [])
        return try await runQuery { continuation in
            let query = HKSampleQuery(sampleType:type,predicate:predicate,limit:HKObjectQueryNoLimit,sortDescriptors:nil) {
                _, samples, error in
                if let error { continuation.resume(throwing:error) }
                else { continuation.resume(returning:samples ?? []) }
            }
            return query
        }
    }
    private func stats(_ spec: Spec, start: Date, end: Date,
                       calendar: Calendar) async throws -> [String: Reading] {
        guard let type = spec.type else { return [:] }
        if spec.median {
            let samples = try await samples(type,start:start,end:end,strict:true).compactMap { $0 as? HKQuantitySample }
            let valid = samples.filter { ($0.quantity.doubleValue(for:spec.unit) * spec.multiplier).isFinite }
            let groups = Dictionary(grouping:valid) { Metrics.key($0.startDate,calendar:calendar) }
            return groups.compactMapValues { group -> Reading? in
                let values = group.map { $0.quantity.doubleValue(for:spec.unit) * spec.multiplier }
                guard let m = Metrics.median(values) else { return nil }
                return .observed(m,spec.display,spec.method,count:values.count,
                                 sources:Array(Set(group.map { $0.sourceRevision.source.name })).sorted(),
                                 productKinds:productKinds(group),latestWatchSampleEnd:latestWatchEnd(group,through:end))
            }
        }
        let predicate = HKQuery.predicateForSamples(withStart:start,end:end,options:[])
        let option: HKStatisticsOptions = spec.cumulative ? .cumulativeSum : .discreteAverage
        // Collection queries use daily calendar buckets, with HealthKit combining sources.
        let collection: HKStatisticsCollection = try await runQuery { continuation in
            var interval = DateComponents()
            interval.day = 1
            let query = HKStatisticsCollectionQuery(quantityType:type,quantitySamplePredicate:predicate,
                                                     options:option,anchorDate:start,intervalComponents:interval)
            query.initialResultsHandler = { _, result, error in
                if let error { continuation.resume(throwing:error) }
                else if let result { continuation.resume(returning:result) }
                else { continuation.resume(throwing:ReaderError.allFailed) }
            }
            return query
        }
        var result: [String: Reading] = [:]
        collection.enumerateStatistics(from:start,to:end) { item, _ in
            let quantity = spec.cumulative ? item.sumQuantity() : item.averageQuantity()
            if let quantity {
                let value = quantity.doubleValue(for:spec.unit) * spec.multiplier
                if value.isFinite {
                    result[Metrics.key(item.startDate,calendar:calendar)] = .observed(value,spec.display,spec.method)
                }
            }
        }
        return result
    }
    func read(days length: Int = 30, now: Date = Date(), trigger: String = "foreground") async throws -> Snapshot {
        guard HKHealthStore.isHealthDataAvailable() else { throw ReaderError.unavailable }
        var calendar = Calendar(identifier:.gregorian)
        calendar.timeZone = .current
        let today = calendar.startOfDay(for:now)
        let first = calendar.date(byAdding:.day,value:-(length-1),to:today)!
        let dates = (0..<length).map { calendar.date(byAdding:.day,value:$0,to:first)! }
        var days = dates.map { HealthDay(date:Metrics.key($0,calendar:calendar),
                           partial:$0 == today,metrics:[:]) }
        var successfulQueries = 0
        for spec in specs {
            try Task.checkCancellation()
            do {
                let map = try await stats(spec,start:first,end:now,calendar:calendar)
                successfulQueries += 1
                for i in days.indices { days[i].metrics[spec.key] = map[days[i].date] ?? .missing(spec.display,spec.method) }
            } catch {
                if (error as? HKError)?.code == .errorDatabaseInaccessible { throw error }
                let failed=(error as? HKError)?.code != .errorNoData
                for i in days.indices { days[i].metrics[spec.key] = .missing(spec.display,spec.method,failed:failed) }
            }
        }
        // Sleep stages: only "asleep" values. Union overlapping samples; not clinical sleep scoring.
        // Day labels use calendar date; sleep windows are intentionally explicit.
        if let sleep = HKObjectType.categoryType(forIdentifier:.sleepAnalysis) {
            let keys = ["sleep_night_window","sleep_nap_window"]
            do {
                let previous = calendar.date(byAdding:.day,value:-1,to:first)!
                let start = calendar.date(bySettingHour:18,minute:0,second:0,of:previous)!
                let all = try await samples(sleep,start:start,end:now).compactMap { $0 as? HKCategorySample }
                successfulQueries += 1
                let asleepValues: Set<Int> = [
                    HKCategoryValueSleepAnalysis.asleepUnspecified.rawValue,
                    HKCategoryValueSleepAnalysis.asleepCore.rawValue,
                    HKCategoryValueSleepAnalysis.asleepDeep.rawValue,
                    HKCategoryValueSleepAnalysis.asleepREM.rawValue
                ]
                let asleep = all.filter { asleepValues.contains($0.value) && $0.endDate > $0.startDate }
                for i in days.indices {
                    let date = dates[i]
                    let prev = calendar.date(byAdding:.day,value:-1,to:date)!
                    let evening = calendar.date(bySettingHour:18,minute:0,second:0,of:prev)!
                    let noon = calendar.date(bySettingHour:12,minute:0,second:0,of:date)!
                    let next = calendar.date(bySettingHour:18,minute:0,second:0,of:date)!
                    for (key,bounds) in zip(keys,[(evening,noon),(noon,next)]) {
                        let end = min(bounds.1,now)
                        let method = "asleep_interval_union"
                        guard end > bounds.0 else { days[i].metrics[key] = .missing("min",method); continue }
                        let window = DateInterval(start:bounds.0,end:end)
                        let relevant = asleep.filter { $0.endDate > window.start && $0.startDate < window.end }
                        let intervals = relevant.map { DateInterval(start:$0.startDate,end:$0.endDate) }
                        if let value = Metrics.minutes(intervals,within:window) {
                            days[i].metrics[key] = .observed(value,"min",method,count:relevant.count,
                                sources:Array(Set(relevant.map { $0.sourceRevision.source.name })).sorted(),
                                productKinds:productKinds(relevant),latestWatchSampleEnd:latestWatchEnd(relevant,through:end))
                        } else { days[i].metrics[key] = .missing("min",method) }
                    }
                }
            } catch {
                if (error as? HKError)?.code == .errorDatabaseInaccessible { throw error }
                let failed=(error as? HKError)?.code != .errorNoData
                for i in days.indices { for key in keys { days[i].metrics[key] = .missing("min","asleep_interval_union",failed:failed) } }
            }
        }
        if let mindful = HKObjectType.categoryType(forIdentifier:.mindfulSession) {
            do {
                let all = try await samples(mindful,start:first,end:now).filter { $0.endDate > $0.startDate }
                successfulQueries += 1
                for i in days.indices {
                    let end = min(calendar.date(byAdding:.day,value:1,to:dates[i])!,now)
                    let method = "interval_union"
                    guard end > dates[i] else { days[i].metrics["mindful_minutes"] = .missing("min",method); continue }
                    let window = DateInterval(start:dates[i],end:end)
                    let relevant = all.filter { $0.endDate > window.start && $0.startDate < window.end }
                    if let value = Metrics.minutes(relevant.map { DateInterval(start:$0.startDate,end:$0.endDate) },within:window) {
                        days[i].metrics["mindful_minutes"] = .observed(value,"min",method,count:relevant.count,
                            sources:Array(Set(relevant.map { $0.sourceRevision.source.name })).sorted(),
                                productKinds:productKinds(relevant))
                    } else { days[i].metrics["mindful_minutes"] = .missing("min",method) }
                }
            } catch {
                if (error as? HKError)?.code == .errorDatabaseInaccessible { throw error }
                let failed=(error as? HKError)?.code != .errorNoData
                for i in days.indices { days[i].metrics["mindful_minutes"] = .missing("min","interval_union",failed:failed) }
            }
        }
        guard successfulQueries > 0 else { throw ReaderError.allFailed }
        let recovery = trigger == "protectedDataAvailable" || trigger == "scheduledRefresh"
        return Snapshot(schemaVersion:"0.1",generatedAt:now,timeZone:calendar.timeZone.identifier,
                        source:"HealthKit",days:days,collectionTrigger:recovery ? nil : trigger,
                        recoveryTrigger:recovery ? trigger : nil)
    }
}

extension FoodKind {
    var quantityType: HKQuantityType {
        switch self {
        case .caffeine: return HKQuantityType(.dietaryCaffeine)
        case .water: return HKQuantityType(.dietaryWater)
        case .energy: return HKQuantityType(.dietaryEnergyConsumed)
        }
    }
    var hkUnit: HKUnit {
        switch self {
        case .caffeine: return .gramUnit(with:.milli)
        case .water: return .literUnit(with:.milli)
        case .energy: return .kilocalorie()
        }
    }
}
extension HealthReader {
    func nights(_ windows:[MotionWindow], now:Date) async throws -> [NightReview] {
        var c=Calendar(identifier:.gregorian)
        c.timeZone = .current
        let today=c.startOfDay(for:now)
        let from=c.date(byAdding:.day,value:-30,to:today)!
        let data = try await samples(HKCategoryType(.sleepAnalysis),start:from,end:now)
        let watch=data.compactMap { item -> StageSpan? in
            guard let sample=item as? HKCategorySample, productKind(item)=="AppleWatch" else { return nil }
            let stage:WatchStage
            switch HKCategoryValueSleepAnalysis(rawValue:sample.value) {
            case .awake: stage = .awake
            case .asleepCore: stage = .core
            case .asleepDeep: stage = .deep
            case .asleepREM: stage = .rem
            case .asleepUnspecified: stage = .unspecified
            default: return nil
            }
            return StageSpan(start:item.startDate,end:item.endDate,stage:stage)
        }
        return (0..<30).compactMap { i in
            let day=c.date(byAdding:.day,value:-i,to:today)!
            let prev=c.date(byAdding:.day,value:-1,to:day)!
            let begin=c.date(bySettingHour:18,minute:0,second:0,of:prev)!
            let finish=min(now,c.date(bySettingHour:12,minute:0,second:0,of:day)!)
            return NightReview.make(Metrics.key(day,calendar:c),window:DateInterval(start:begin,end:finish),
                                    watch:watch,camera:windows)
        }
    }
    var allowedFoods: [FoodKind] {
        FoodKind.allCases.filter { store.authorizationStatus(for:$0.quantityType) == .sharingAuthorized }
    }
    func authorizeFood() async throws {
        let quantities=FoodKind.allCases.map(\.quantityType)
        try await store.requestAuthorization(toShare:Set(quantities.map { $0 as HKSampleType }),
                                             read:Set(quantities.map { $0 as HKObjectType }))
    }
    func writeIntake(_ event:Intake, since:Date, stillEnabled:() -> Bool) async throws -> Bool {
        guard event.valid(now:Date(),since:since), allowedFoods.contains(event.kind) else { return false }
        let type=event.kind.quantityType
        let unit=event.kind.hkUnit
        func matches(_ s:HKQuantitySample) -> Bool {
            s.sourceRevision.source == HKSource.default() &&
            s.metadata?[HKMetadataKeySyncIdentifier] as? String == event.key &&
            (s.metadata?[HKMetadataKeySyncVersion] as? NSNumber)?.intValue == event.revision &&
            abs(s.startDate.timeIntervalSince(event.time)) < 1 &&
            abs(s.endDate.timeIntervalSince(event.finish)) < 1 &&
            abs(s.quantity.doubleValue(for:unit)-event.value) < 0.0001
        }
        func nearby() async throws -> [HKQuantitySample] {
            let previous=event.previousTime ?? event.time
            return try await samples(type,start:min(previous,event.time).addingTimeInterval(-300),
                                      end:max(previous,event.finish).addingTimeInterval(300))
                .compactMap { $0 as? HKQuantitySample }
        }
        let existing=try await nearby()
        guard stillEnabled() else { return false }
        // Keep only verified IDs locally. Never recreate a sample the owner subsequently deleted.
        let ledger=try LocalStore.url().deletingLastPathComponent().appendingPathComponent("verified-intakes.json")
        var confirmed=[String:Date]()
        if FileManager.default.fileExists(atPath:ledger.path) {
            confirmed=try JSONDecoder().decode([String:Date].self,from:Data(contentsOf:ledger))
        }
        func remember() throws {
            confirmed=confirmed.filter { Date().timeIntervalSince($0.value) < 32*86400 }
            confirmed[event.key]=event.time
            try JSONEncoder().encode(confirmed).write(to:ledger,options:[.atomic,.completeFileProtectionUntilFirstUserAuthentication])
        }
        func sameIdentity(_ s: HKQuantitySample) -> Bool {
            s.sourceRevision.source == HKSource.default() &&
            s.metadata?[HKMetadataKeySyncIdentifier] as? String == event.key
        }
        let own=existing.filter(sameIdentity)
        if own.count==1, matches(own[0]) {
            if confirmed[event.key] != event.time { try remember() }
            return true
        }
        if let previous=event.previousTime {
            // A time correction may replace exactly one verified record, never insert a second one.
            guard own.count==1,confirmed[event.key]==previous,
                  (own[0].metadata?[HKMetadataKeySyncVersion] as? NSNumber)?.intValue == event.revision-1,
                  own[0].startDate==previous,abs(own[0].quantity.doubleValue(for:unit)-event.value)<0.0001 else { return false }
        } else if !own.isEmpty || confirmed[event.key] != nil { return false }
        guard !existing.contains(where:{ $0.sourceRevision.source != HKSource.default() &&
            $0.endDate>=event.time.addingTimeInterval(-300) && $0.startDate<=event.finish.addingTimeInterval(300) }),
            !Task.isCancelled,stillEnabled() else { return false }
        var meta:[String:Any]=[HKMetadataKeySyncIdentifier:event.key,HKMetadataKeySyncVersion:event.revision]
        if event.evidence=="confirmed_by_owner" { meta[HKMetadataKeyWasUserEntered]=true }
        let sample=HKQuantitySample(type:type,quantity:HKQuantity(unit:unit,doubleValue:event.value),
            start:event.time,end:event.finish,metadata:meta)
        try await store.save(sample)
        let readback=try await nearby().filter(sameIdentity)
        guard readback.count==1,matches(readback[0]) else { return false }
        try remember()
        return true
    }
}

struct ExerciseReview {
    var day: String = ""
    var history: [String:RingDay] = [:]
    var minutes: Double?
    var goal: Double?
    var hiking: Double?
    var count: Int = 0
    var status: ExerciseDecision { .check(minutes,goal:goal) }
}
extension HealthReader {
    func authorizeExercise() async throws {
        try await store.requestAuthorization(toShare:[],read:[HKObjectType.activitySummaryType(),HKObjectType.workoutType()])
    }
    func exercise(_ now:Date) async -> ExerciseReview {
        let calendar=Calendar(identifier:.gregorian)
        var d=calendar.dateComponents([.year,.month,.day],from:now)
        d.calendar=calendar
        var start=calendar.dateComponents([.year,.month,.day],from:calendar.date(byAdding:.day,value:-14,to:now)!)
        start.calendar=calendar
        let summaries: [HKActivitySummary]=(try? await runQuery { continuation in
            let q=HKActivitySummaryQuery(predicate:HKQuery.predicate(forActivitySummariesBetweenStart:start,end:d)) { _,values,error in
                continuation.resume(returning:error == nil ? (values ?? []) : [])
            }
            return q
        }) ?? []
        let workouts=(try? await samples(HKObjectType.workoutType(),start:calendar.startOfDay(for:now),end:now,strict:true)) ?? []
        let hikes=workouts.compactMap { $0 as? HKWorkout }.filter { $0.workoutActivityType == .hiking && $0.endDate <= now }
        var days=[String:RingDay]()
        for s in summaries {
            guard let date=calendar.date(from:s.dateComponents(for:calendar)),let target=s.exerciseTimeGoal?.doubleValue(for:.minute()),target>0 else { continue }
            let key=Metrics.key(date,calendar:calendar)
            days[key]=RingDay(date:key,minutes:s.appleExerciseTime.doubleValue(for:.minute()),goal:target)
        }
        let today=days.removeValue(forKey:Metrics.key(now,calendar:calendar))
        return ExerciseReview(day:Metrics.key(now,calendar:calendar),history:days,minutes:today?.minutes,goal:today?.goal,
                              hiking:hikes.count == 1 ? hikes[0].duration/60 : nil,count:hikes.count)
    }
}

struct HistoryRow: Encodable {
    let id:UUID
    let start:Double
    let end:Double
    let value:Double
    let unit:String
    let source:String
    let device:String
    let zone:String?
    let activity:UInt?
    let manufacturer:String?
    let model:String?
    let manual:Bool?
    let indoor:Bool?
    let watchModel:String?
    let writer:String?
}
struct SamplePage: Encodable {
    var provenance=1
    let kind:String
    let samples:[HistoryRow]
    let deleted:[UUID]
    let complete:Bool
}
struct DaysPage: Encodable {
    var kind="days"
    let days:[HealthDay]
    let zone:String
    let complete:Bool
}
extension HealthReader {
    var historyTypes:[(String,HKSampleType)] {
        var pairs=specs.compactMap { spec -> (String,HKSampleType)? in
            guard let type=spec.type else { return nil }
            return (spec.key,type)
        }
        let extra:[(String,HKSampleType)]=[("workout",HKObjectType.workoutType()),
                                 ("sleep",HKCategoryType(.sleepAnalysis)),
                                 ("mindful_minutes",HKCategoryType(.mindfulSession))]
        pairs.insert(contentsOf:extra,at:0)
        return pairs
    }
    func earliestSample() async throws -> Date? {
        var earliest:Date?
        for (_,type) in historyTypes {
            try Task.checkCancellation()
            let first:Date?=try await runQuery { continuation in
                let sort=NSSortDescriptor(key:HKSampleSortIdentifierStartDate,ascending:true)
                let q=HKSampleQuery(sampleType:type,predicate:nil,limit:1,sortDescriptors:[sort]) { _,items,error in
                    if let error { continuation.resume(throwing:error) }
                    else { continuation.resume(returning:items?.first?.startDate) }
                }
                return q
            }
            if let d=first { earliest=min(earliest ?? d,d) }
        }
        return earliest
    }
    func page(_ key:String,type:HKSampleType,cursor:Data?,limit:Int=4000) async throws -> (SamplePage,Data) {
        let anchor=try cursor.flatMap { try NSKeyedUnarchiver.unarchivedObject(ofClass:HKQueryAnchor.self,from:$0) }
        let (items,deleted,next):([HKSample],[HKDeletedObject],HKQueryAnchor)=try await runQuery { continuation in
            let q=HKAnchoredObjectQuery(type:type,predicate:nil,anchor:anchor,limit:limit) { _,samples,removed,newAnchor,error in
                if let error { continuation.resume(throwing:error) }
                else if let next=newAnchor { continuation.resume(returning:(samples ?? [],removed ?? [],next)) }
                else { continuation.resume(throwing:ReaderError.allFailed) }
            }
            return q
        }
        let spec=specs.first { $0.key==key }
        let output=try items.map { s -> HistoryRow in
            var value:Double, unit:String
            var activity:UInt?
            if let quantity=s as? HKQuantitySample,let spec {
                value=quantity.quantity.doubleValue(for:spec.unit)*spec.multiplier
                unit=spec.display
            } else if let cat=s as? HKCategorySample {
                value=Double(cat.value)
                unit="category"
            } else if let workout=s as? HKWorkout {
                value=workout.duration
                unit="s"
                activity=workout.workoutActivityType.rawValue
            } else { throw ReaderError.allFailed }
            // Keep sourceRevision (writer) separate from the sensor reported by HKDevice.
            // No device names, local identifiers, UDIs, serials or unrelated metadata.
            func label(_ value:String?) -> String? {
                guard let t=value?.trimmingCharacters(in:.whitespacesAndNewlines),
                      !t.isEmpty,t.utf8.count<=256 else { return nil }
                return t
            }
            let origin=s.sourceRevision.source
            return HistoryRow(id:s.uuid,start:s.startDate.timeIntervalSince1970,end:s.endDate.timeIntervalSince1970,
                              value:value,unit:unit,source:s.sourceRevision.source.bundleIdentifier,
                              device:productKind(s),zone:s.metadata?[HKMetadataKeyTimeZone] as? String,activity:activity,
                              manufacturer:label(s.device?.manufacturer),model:label(s.device?.model),
                              manual:(s.metadata?[HKMetadataKeyWasUserEntered] as? NSNumber)?.boolValue,
                              indoor:(s.metadata?[HKMetadataKeyIndoorWorkout] as? NSNumber)?.boolValue,
                              watchModel:WatchProduct.normalized(s.sourceRevision.productType),
                              writer:origin.bundleIdentifier.hasPrefix("com.apple.") ? nil : label(origin.name))
        }
        return (SamplePage(kind:key,samples:output,deleted:deleted.map(\.uuid),complete:output.isEmpty && deleted.isEmpty),
                try NSKeyedArchiver.archivedData(withRootObject:next,requiringSecureCoding:true))
    }
    func dayPage(start:Date,until:Date,complete:Bool) async throws -> DaysPage {
        let c=Calendar(identifier:.gregorian)
        let n=c.dateComponents([.day],from:start,to:until).day!
        guard (1...120).contains(n) else { throw ReaderError.allFailed }
        // The last row is a partial day. Discard it after querying past midnight.
        let snap=try await read(days:n+1,now:until.addingTimeInterval(1))
        var rows=Array(snap.days.dropLast())
        guard rows.count==n,!rows.contains(where:{ $0.metrics.values.contains { $0.state == .queryFailed } }) else {
            throw ReaderError.allFailed
        }
        var first=c.dateComponents([.year,.month,.day],from:start)
        var last=c.dateComponents([.year,.month,.day],from:until.addingTimeInterval(-1))
        first.calendar=c
        last.calendar=c
        let rings:[HKActivitySummary]=try await runQuery { continuation in
            let q=HKActivitySummaryQuery(predicate:HKQuery.predicate(forActivitySummariesBetweenStart:first,end:last)) { _,data,error in
                if let error { continuation.resume(throwing:error) }
                else { continuation.resume(returning:data ?? []) }
            }
            return q
        }
        for r in rings {
            guard let date=c.date(from:r.dateComponents(for:c)),let g=r.exerciseTimeGoal?.doubleValue(for:.minute()),g>0 else { continue }
            let day=Metrics.key(date,calendar:c)
            if let i=rows.firstIndex(where:{$0.date==day}) {
                rows[i].ring=RingDay(date:day,minutes:r.appleExerciseTime.doubleValue(for:.minute()),goal:g)
            }
        }
        return DaysPage(days:rows,zone:snap.timeZone,complete:complete)
    }
}
