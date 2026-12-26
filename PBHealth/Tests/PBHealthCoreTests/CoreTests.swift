import Foundation
import Testing
@testable import PBHealthCore
struct CoreTests {
    @Test func overlapAndClip() {
        let start=Date(timeIntervalSince1970:0)
        func interval(_ s:Double,_ e:Double)->DateInterval {
            DateInterval(start:start.addingTimeInterval(s),end:start.addingTimeInterval(e))
        }
        #expect(Metrics.minutes([interval(0,120),interval(60,180),interval(240,360)],within:interval(30,300)) == 3.5)
        #expect(Metrics.minutes([interval(0,60)],within:interval(120,180)) == nil)
    }
    @Test func median() {
        #expect(Metrics.median([10,4,8,6]) == 7)
        #expect(Metrics.median([]) == nil)
    }
    @Test func baselineOnlyUsesCompleteObservedDays() {
        var days = (1...30).map { index in
            HealthDay(date: String(format:"2026-11-%02d",index), partial:index == 30,
                      metrics:["steps":.observed(Double(index),"steps","healthkit_daily_sum")])
        }
        func snapshot() -> Snapshot {
            Snapshot(schemaVersion:"0.1",generatedAt:Date(),timeZone:"UTC",source:"HealthKit",days:days)
        }
        #expect(Metrics.baseline("steps",snapshot:snapshot())?.0 == 15.5)
        for i in 1...21 { days[i].metrics["steps"] = .missing("steps","healthkit_daily_sum") }
        #expect(Metrics.baseline("steps",snapshot:snapshot())?.1 == 7)
        days[22].metrics["steps"] = .missing("steps","healthkit_daily_sum",failed:true)
        #expect(Metrics.baseline("steps",snapshot:snapshot()) == nil)
    }
    @Test func roundTripPreservesMissingAndZero() throws {
        let day = HealthDay(date:"2026-12-23",partial:true,metrics:[
            "steps":.observed(0,"steps","healthkit_daily_sum"),
            "hrv_sdnn":.missing("ms","sample_median")])
        let original = Snapshot(schemaVersion:"0.1",generatedAt:Date(),timeZone:"UTC",source:"HealthKit",
                                days:[day],collectionTrigger:"observerBackground")
        let decoded = try Snapshot.decoder().decode(Snapshot.self,from:Snapshot.encoder().encode(original))
        #expect(decoded.days[0].metrics["steps"]?.value == 0)
        #expect(decoded.days[0].metrics["hrv_sdnn"]?.value == nil)
        #expect(decoded.days[0].metrics["hrv_sdnn"]?.state == .noData)
        #expect(decoded.collectionTrigger == "observerBackground")
    }
}

struct ReviewTests {
    let t=Date(timeIntervalSince1970:1000)
    func at(_ n:Double) -> Date { t.addingTimeInterval(n) }
    @Test func alignment() throws {
        let spans=[StageSpan(start:at(-5),end:at(10),stage:.core),
                   StageSpan(start:t,end:at(8),stage:.core),
                   StageSpan(start:at(10),end:at(20),stage:.deep),
                   StageSpan(start:at(17),end:at(22),stage:.awake)]
        let w=DateInterval(start:t,end:at(21))
        let c=MotionWindow(start:at(4),end:at(22),turns:[at(5),at(10),at(18),at(21)])
        let n=try #require(NightReview.make("day",window:w,watch:spans,camera:[c]))
        #expect(n.seconds(.core)==10 && n.seconds(.deep)==7)
        #expect(n.conflicts==3 && n.covered==14)
        #expect(n.turns.count==3 && n.matched==2)
        #expect(n.stage(at:at(10)) == .deep)
        #expect(n.stage(at:at(18)) == nil)
        #expect(NightReview.make("day",window:w,watch:[],camera:[c]) == nil)
        #expect(NightReview.make("day",window:w,watch:spans,camera:[])?.coverage.isEmpty == true)
    }
    @Test func rejectInvalidEvidence() {
        func item(_ value:Double=15,_ unit:String="mg",_ source:String="measured") -> Intake {
            Intake(id:UUID(),time:t,kind:.caffeine,value:value,unit:unit,evidence:source)
        }
        let a=item()
        #expect(a.valid(now:at(1),since:t))
        for b in [item(-1),item(.infinity),item(1,"g"),item(1,"mg","estimated")] {
            #expect(!b.valid(now:t,since:t))
        }
        #expect(!a.valid(now:at(-1),since:at(-5)))
        #expect(!a.valid(now:at(4),since:at(1)))
        #expect(!LocalFeed(intake:[a,a]).checked(now:t))
        let c=MotionWindow(start:t,end:at(1),turns:[at(1)])
        #expect(!LocalFeed(windows:[c]).checked(now:at(2)))
        let d=MotionWindow(start:t,end:at(1),turns:[])
        #expect(!LocalFeed(windows:[d,d]).checked(now:at(2)))
        #expect(LocalFeed(windows:[d]).checked(now:at(2)))
    }
}

struct ActivityTests {
    @Test func historicalTargets() {
        let days=["a":RingDay(date:"a",minutes:25,goal:20),"b":RingDay(date:"b",minutes:25,goal:30),
                  "c":RingDay(date:"c",minutes:5,goal:0),"today":RingDay(date:"today",minutes:30,goal:30)]
        let t=RingDay.tally(["a","b","c","missing","a"],history:days)
        #expect(t.met==1 && t.visible==2)
        #expect(ExerciseDecision.check(nil,goal:30) == .unknown)
        #expect(ExerciseDecision.check(15,goal:nil) == .unknown)
        #expect(ExerciseDecision.check(29,goal:30) == .inProgress)
        #expect(ExerciseDecision.check(30,goal:30) == .reached)
    }
    @Test func correctedInterval() {
        let now=Date()
        var item=Intake(id:UUID(),time:now.addingTimeInterval(-120),kind:.water,value:90,unit:"ml",evidence:"confirmed_by_owner")
        let key=item.key
        let since=now.addingTimeInterval(-300)
        #expect(item.valid(now:now,since:since))
        item.version=2
        #expect(!item.valid(now:now,since:since))
        item.previousTime=now
        item.end=now.addingTimeInterval(-30)
        #expect(item.valid(now:now,since:since) && key==item.key)
        item.end=now.addingTimeInterval(30)
        #expect(!item.valid(now:now,since:since))
    }
}

struct RingCodingTests {
    @Test func roundtripDailyOnly() throws {
        var row=HealthDay(date:"2026-01-01",partial:true,metrics:[:])
        let old=try Snapshot.encoder().encode(row)
        #expect(try Snapshot.decoder().decode(HealthDay.self,from:old).ring==nil)
        row.ring=RingDay(date:row.date,minutes:42,goal:35)
        row.hikingMinutes=20
        let data=try Snapshot.encoder().encode(row)
        let value=try Snapshot.decoder().decode(HealthDay.self,from:data)
        #expect(value.ring?.goal==35 && value.ring?.minutes==42 && value.hikingMinutes==20)
    }
}

@Suite struct WatchProductTests {
    @Test func productFamilyOnly() {
        #expect(WatchProduct.normalized("watch8,2") == "Watch8,2")
        #expect(WatchProduct.normalized("Watch10,12") == "Watch10,12")
        for value in [nil,"iPhone1,2","Watch","Watch1,2-serial","Watch3,2\n","Watch4,12345"] {
            #expect(WatchProduct.normalized(value) == nil)
        }
    }
}

extension CoreTests {
    @Test func resumeInterruptedArchive() {
        let types = [("a",1),("b",2),("c",3),("d",4)]
        let order = ArchiveResume.order(types,pending:["d","b","old"])
        #expect(order.map { $0.1 } == [2,4,1,3])
        #expect(ArchiveResume.order(types,pending:[]).map { $0.1 } == [1,2,3,4])
        #expect(ArchiveResume.delay(URLError(.networkConnectionLost),attempt:0) == 1_000_000_000)
        #expect(ArchiveResume.delay(URLError(.timedOut),attempt:2) == 4_000_000_000)
        #expect(ArchiveResume.delay(URLError(.timedOut),attempt:3) == nil)
        #expect(ArchiveResume.delay(URLError(.serverCertificateUntrusted),attempt:0) == nil)
        #expect(ArchiveResume.delay(CancellationError(),attempt:0) == nil)
    }
}

struct BackgroundSyncTests {
    @Test func failedOrEmptyReadCannotReplaceVerifiedSnapshot() {
        var snap = Snapshot(schemaVersion:"0.1", generatedAt:Date(), timeZone:"UTC", source:"HealthKit",
                            days:[HealthDay(date:"2026-01-01",partial:true,metrics:[:])])
        snap.days[0].metrics["hrv_sdnn"] = .missing("ms","median")
        #expect(!snap.canReplaceSnapshot)
        snap.days[0].metrics["steps"] = .observed(0,"steps","sum")
        #expect(snap.canReplaceSnapshot)
        snap.days[0].metrics["hrv_sdnn"] = .missing("ms","median",failed:true)
        #expect(!snap.canReplaceSnapshot)
    }

    @MainActor @Test func interruptedPassResumesWithoutSkippingPagesOrStarvingOtherTypes() async throws {
        var queue = DeltaQueue()
        queue.enqueue(["sleep","steps","hrv_sdnn","steps"])
        queue = try JSONDecoder().decode(DeltaQueue.self,from:JSONEncoder().encode(queue))
        #expect(queue.next == "sleep")
        do {
            try await queue.drain(limit:3) { _ in throw URLError(.networkConnectionLost) }
            Issue.record("Network error was ignored")
        } catch { #expect((error as? URLError)?.code == .networkConnectionLost) }
        #expect(queue.next == "sleep")
        var stored = [String]()
        try await queue.drain(limit:3) { name in
            stored.append(name)
            return name != "sleep"
        }
        #expect(stored == ["sleep","steps","hrv_sdnn"])
        #expect(queue.next == "sleep")
        queue.enqueue(["sleep","workout"])
        try await queue.drain(limit:2) { _ in true }
        #expect(queue.next == nil)
    }

    @MainActor @Test func expirationAndNormalReturnOnlyFinishOnce() {
        var results=[Bool]()
        var cancelled=0
        let expired=DeliveryReceipt(onExpire:{ cancelled+=1 }) { results.append($0) }
        expired.expire()
        expired.finish(true)
        expired.expire()
        let normal=DeliveryReceipt(onExpire:{ cancelled+=1 }) { results.append($0) }
        normal.finish(true)
        normal.expire()
        #expect(results == [false,true])
        #expect(cancelled == 1)
    }

    @Test func unavailableDataOnlyReplaysMatchingPairedSnapshot() {
        let t=Date(timeIntervalSince1970:12.55)
        let pending="1970-01-01T00:00:12Z"
        #expect(SyncAction.choose(readable:false,paired:true,pending:pending,saved:t) == .replay)
        #expect(SyncAction.choose(readable:true,paired:true,pending:pending,saved:t) == .read)
        #expect(SyncAction.choose(readable:false,paired:false,pending:pending,saved:t) == .wait)
        #expect(SyncAction.choose(readable:false,paired:true,pending:nil,saved:t) == .wait)
        #expect(SyncAction.choose(readable:false,paired:true,pending:pending,saved:nil) == .wait)
        #expect(SyncAction.choose(readable:false,paired:true,pending:pending,saved:t.addingTimeInterval(1)) == .wait)
    }

    @Test func pairedSnapshotNeedsExplicitStoreReceipt() {
        #expect(Snapshot.stored(status:200,body:Data(#"{"status":"stored"}"#.utf8)))
        #expect(!Snapshot.stored(status:202,body:Data(#"{"status":"stored"}"#.utf8)))
        #expect(!Snapshot.stored(status:200,body:Data(#"{"status":"queued"}"#.utf8)))
        #expect(!Snapshot.stored(status:200,body:Data()))
    }
}

struct WakeTests {
    @Test func keepEarlierRequestAcrossLaunchAndRenewAfterWake() {
        let now=Date(timeIntervalSince1970:1000)
        let earlier=now.addingTimeInterval(30)
        #expect(RefreshPlan.next(now:now,pending:[],enabled:true) == now.addingTimeInterval(900))
        #expect(RefreshPlan.next(now:now,pending:[earlier],enabled:true) == nil)
        #expect(RefreshPlan.next(now:now,pending:[nil],enabled:true) == nil)
        #expect(RefreshPlan.next(now:now,pending:[now.addingTimeInterval(-60)],enabled:true) == nil)
        #expect(RefreshPlan.next(now:now,pending:[now.addingTimeInterval(3600)],enabled:true) == now.addingTimeInterval(900))
        #expect(RefreshPlan.next(now:now,pending:[],enabled:false) == nil)
        #expect(RefreshPlan.next(now:now,pending:[earlier],enabled:true,consumed:true) == now.addingTimeInterval(900))
    }

    @MainActor @Test func priorityPagePrecedesBacklogAndRetriesWithoutSkipping() async throws {
        var queue=DeltaQueue()
        queue.enqueue(["steps","workout","sleep","hrv_sdnn"])
        queue.prioritizeSleep()
        do {
            try await queue.drain(limit:1) { _ in throw URLError(.notConnectedToInternet) }
            Issue.record("Failed priority delivery advanced the page")
        } catch { #expect(queue.next=="sleep") }
        queue=try JSONDecoder().decode(DeltaQueue.self,from:JSONEncoder().encode(queue))
        queue.prioritizeSleep()
        var order=[String]()
        try await queue.drain(limit:1) { name in order.append(name); return true }
        #expect(order==["sleep"])
        try await queue.drain(limit:2) { name in order.append(name); return true }
        #expect(order==["sleep","steps","workout"])
        #expect(queue.next=="hrv_sdnn")
        queue.prioritizeSleep()
        #expect(queue.next=="sleep")
    }

    @Test func onlyAuthorizedBackgroundMayStartPriorityPage() {
        func allowed(_ trigger:String="scheduledRefresh", background:Bool=true,paired:Bool=true,
                     archive:Bool=true,paused:Bool=false,readable:Bool=true) -> Bool {
            RefreshPlan.priority(trigger:trigger,background:background,paired:paired,
                                 archive:archive,paused:paused,readable:readable)
        }
        #expect(allowed())
        #expect(allowed("observerBackground"))
        #expect(allowed("protectedDataAvailable"))
        #expect(!allowed("foreground"))
        #expect(!allowed("observerForeground"))
        #expect(!allowed("protectedDataUnavailableRetry"))
        #expect(!allowed(background:false))
        #expect(!allowed(paired:false))
        #expect(!allowed(archive:false))
        #expect(!allowed(paused:true))
        #expect(!allowed(readable:false))
    }

    @MainActor @Test func expirationUnblocksOutstandingQueryAndIgnoresLateCallback() async throws {
        let read=CancellableRead<Int>()
        var started=false
        var stops=0
        let work=Task { @MainActor in
            try await read.run { _ in
                started=true
                return { stops+=1 }
            }
        }
        while !started { await Task.yield() }
        work.cancel()
        do {
            _=try await work.value
            Issue.record("Cancelled read returned a value")
        } catch { #expect(error is CancellationError) }
        read.resume(returning:7)
        await Task.yield()
        #expect(stops==1)
        let value=try await CancellableRead<Int>().run { reply in
            reply.resume(returning:8)
            return { stops+=1 }
        }
        #expect(value==8)
        #expect(stops==1)
    }

    @Test func boundedLocalStatusPreservesRegistrationAndLastBackgroundWake() throws {
        var log=BackgroundLog()
        let start=Date(timeIntervalSince1970:1000)
        func entry(_ event:BackgroundLog.Event, _ offset:Double=0) -> BackgroundLog.Entry {
            .init(at:start.addingTimeInterval(offset),event:event,app:.background,refresh:.available,
                  protectedDataAvailable:false,earliest:nil)
        }
        log.append(entry(.registered))
        log.append(entry(.sleepDeliveryFailed))
        log.append(entry(.scheduledRefresh))
        log.append(entry(.protectedUnavailable))
        for n in 1...120 { log.append(entry(.foreground,Double(n))) }
        let data=try Snapshot.encoder().encode(log)
        let decoded=try Snapshot.decoder().decode(BackgroundLog.self,from:data)
        #expect(decoded.events.count==64)
        #expect(decoded.events.last?.at==start.addingTimeInterval(120))
        #expect(decoded.registration?.event == .registered)
        #expect(decoded.priorityDelivery?.event == .sleepDeliveryFailed)
        #expect(decoded.lastWake?.event == .scheduledRefresh)
        #expect(decoded.lastBlocked?.event == .protectedUnavailable)
        let object=try #require(JSONSerialization.jsonObject(with:data) as? [String:Any])
        let entries=try #require(object["events"] as? [[String:Any]])
        #expect(Set(entries[0].keys)==["at","event","app","refresh","protectedDataAvailable"])
    }
}

struct ProtectionNoticeTests {
    @Test func closingNoticeOnlyReplaysPendingCache() {
        let saved=Date(timeIntervalSince1970:1800000000)
        let stamp=ISO8601DateFormatter().string(from:saved)
        #expect(SyncAction.cached(paired:true,pending:stamp,saved:saved) == .replay)
        #expect(SyncAction.cached(paired:true,pending:nil,saved:saved) == .wait)
        #expect(SyncAction.cached(paired:false,pending:stamp,saved:saved) == .wait)
        #expect(SyncAction.cached(paired:true,pending:stamp,saved:nil) == .wait)
        #expect(SyncAction.cached(paired:true,pending:stamp,saved:saved.addingTimeInterval(1)) == .wait)
    }

    @Test func noWorkIsNotAnAcknowledgement() throws {
        var log=BackgroundLog()
        let now=Date(timeIntervalSince1970:1800000000)
        func append(_ event:BackgroundLog.Event) {
            log.append(.init(at:now,event:event,app:.background,refresh:.available,
                             protectedDataAvailable:false,earliest:nil))
        }
        append(.protectionClosing)
        append(.noPendingCache)
        #expect(log.lastDelivery==nil)
        #expect(log.lastCacheCheck?.event == .noPendingCache)
        append(.prepared)
        append(.cacheAttempt)
        append(.uploadPending)
        #expect(log.lastPrepared?.event == .prepared)
        #expect(log.lastDelivery?.event == .uploadPending)
        append(.replayed)
        append(.protectedDataAvailable)
        let copy=try Snapshot.decoder().decode(BackgroundLog.self,from:Snapshot.encoder().encode(log))
        #expect(copy.lastDelivery?.event == .replayed)
        #expect(copy.lastCacheCheck?.event == .cacheAttempt)
        #expect(copy.lastProtectionChange?.event == .protectedDataAvailable)
    }
}

struct CacheRecoveryTests {
    @Test func doNotSubmitEmptyOrDuplicateRequests() {
        #expect(CachePlan.action(eligible:false,queued:false) == .none)
        #expect(CachePlan.action(eligible:false,queued:true) == .cancel)
        #expect(CachePlan.action(eligible:true,queued:true) == .none)
        #expect(CachePlan.action(eligible:true,queued:false) == .submit)
    }

    @Test func onlyTransientNetworkErrorsAllowShortRetries() {
        #expect(CachePlan.after(URLError(.notConnectedToInternet)) == .network)
        #expect(CachePlan.after(URLError(.timedOut)) == .network)
        #expect(CachePlan.after(URLError(.networkConnectionLost)) == .network)
        #expect(CachePlan.after(URLError(.cancelled)) == .later)
        #expect(CachePlan.after(URLError(.serverCertificateUntrusted)) == .stop)
        #expect(CachePlan.after(URLError(.secureConnectionFailed)) == .stop)
        #expect(CachePlan.after(URLError(.badURL)) == .stop)
        #expect(CachePlan.http(403) == .stop)
        #expect(CachePlan.http(307) == .stop)
        #expect(CachePlan.http(409) == .stop)
        #expect(CachePlan.http(429) == .later)
        #expect(CachePlan.http(503) == .later)
    }

    @MainActor @Test func firstAttemptImmediateAndStopOnDeliveryOrRevocation() async {
        var calls=0
        var waits=[Int]()
        await CachePlan.attempts(pause:{ n in waits.append(n) },eligible:{true}) {
            calls+=1
            return calls<3
        }
        #expect(calls==3)
        #expect(waits==[1,3])
        var authorized=true
        calls=0
        await CachePlan.attempts(pause:{ _ in authorized=false },eligible:{authorized}) {
            calls+=1
            return true
        }
        #expect(calls==1)
        waits=[]
        await CachePlan.attempts(pause:{ waits.append($0) },eligible:{true}) { true }
        #expect(waits==[1,3,6])
        await CachePlan.attempts(pause:{ _ in },eligible:{false}) {
            Issue.record("Nothing pending")
            return false
        }
    }
}

struct ReadCycleTests {
    @Test func unlockBeatsLaterForegroundAndHasBoundedFinalPass() throws {
        var cycle=ReadCycle()
        cycle.enqueue("observerBackground")
        #expect(cycle.next(background:true)?.reason=="observerBackground")
        cycle.enqueue("observerForeground")
        #expect(cycle.next(background:false)?.reason=="observerForeground")
        cycle.unlocked()
        cycle.enqueue("protectedDataAvailable")
        cycle.enqueue("observerForeground")
        cycle.enqueue("foreground")
        let thirdPass=cycle.next(background:false)
        let third=try #require(thirdPass)
        #expect(third.reason=="protectedDataAvailable")
        cycle.unlocked()
        cycle.enqueue("protectedDataAvailable")
        let thirdSaved=cycle.saved(third)
        #expect(!thirdSaved)
        #expect(cycle.next(background:false)==nil)
        cycle.finish()
        #expect(cycle.pending)
        cycle.enqueue("scheduledRefresh")
        let laterPass=cycle.next(background:true)
        let later=try #require(laterPass)
        #expect(later.reason=="scheduledRefresh")
        let laterSaved=cycle.saved(later)
        #expect(laterSaved)
        #expect(!cycle.pending)
    }

    @Test func mergeIntoFirstOrSecondPassWithoutForgingBackground() throws {
        var cycle=ReadCycle()
        cycle.enqueue("observerBackground")
        let firstPass=cycle.next(background:false)
        let first=try #require(firstPass)
        #expect(first.reason=="observerForeground")
        cycle.unlocked()
        cycle.enqueue("protectedDataAvailable")
        cycle.enqueue("observerBackground")
        let firstSaved=cycle.saved(first)
        #expect(!firstSaved)
        let nextPass=cycle.next(background:false)
        let next=try #require(nextPass)
        #expect(next.reason=="protectedDataAvailable")
        let nextSaved=cycle.saved(next)
        #expect(nextSaved)
        cycle.enqueue("foreground")
        #expect(cycle.next(background:false)==nil)
        cycle.finish()
        cycle.unlocked()
        cycle.enqueue("protectedDataAvailable")
        cycle.enqueue("observerForeground")
        #expect(cycle.next(background:false)?.reason=="protectedDataAvailable")
    }

    @Test func relockAndRestartRetainWorkButNeverReplayWakeLabel() throws {
        var cycle=ReadCycle()
        cycle.unlocked()
        cycle.enqueue("protectedDataAvailable")
        let oldPass=cycle.next(background:true)
        let old=try #require(oldPass)
        cycle.locked()
        #expect(!cycle.current(old))
        let oldSaved=cycle.saved(old)
        #expect(!oldSaved)
        cycle.enqueue("protectedDataAvailable")
        #expect(cycle.next(background:true)==nil)
        cycle.finish()
        var restored=ReadCycle(pending:cycle.pending)
        restored.enqueue("foreground")
        let freshPass=restored.next(background:false)
        let fresh=try #require(freshPass)
        #expect(fresh.reason=="foreground")
        let freshSaved=restored.saved(fresh)
        #expect(freshSaved)
        #expect(!restored.pending)
    }

    @Test func foregroundOverlapAndRevocationAreIsolated() throws {
        var cycle=ReadCycle(pending:true)
        cycle.enqueue("observerBackground")
        cycle.enqueue("foreground")
        let mixed=cycle.next(background:true)
        let pass=try #require(mixed)
        #expect(pass.reason=="observerForeground")
        let lease=UUID()
        cycle.join(lease)
        cycle=ReadCycle()
        #expect(!cycle.pending)
        #expect(!cycle.current(pass))
        let expired=cycle.expired(lease)
        #expect(!expired)
        cycle.enqueue("observerBackground")
        #expect(cycle.next(background:true)?.reason=="observerBackground")
        cycle.enteredForeground()
        #expect(cycle.sawForeground)
        cycle.finish()
        #expect(!cycle.sawForeground)
    }

    @Test func unlockReceiptIsIndependentOfDeliveryAndSurvivesLogRotation() throws {
        var log=try Snapshot.decoder().decode(BackgroundLog.self,from:Data(#"{"events":[]}"#.utf8))
        let now=Date(timeIntervalSince1970:1800000000)
        #expect(log.lastUnlockRead==nil)
        log.append(.init(at:now,event:.unlockReadDeferred,app:.background,refresh:.available,
                         protectedDataAvailable:false,earliest:nil))
        #expect(log.lastUnlockRead?.generatedAt==nil)
        log.append(.init(at:now,event:.unlockReadSaved,app:.foreground,refresh:.available,
                         protectedDataAvailable:true,earliest:nil,generatedAt:now,readTrigger:.observerForeground))
        for _ in 0..<70 {
            log.append(.init(at:now,event:.coalesced,app:.foreground,refresh:.available,
                             protectedDataAvailable:true,earliest:nil))
        }
        let copy=try Snapshot.decoder().decode(BackgroundLog.self,from:Snapshot.encoder().encode(log))
        #expect(copy.events.count==64)
        #expect(copy.lastUnlockRead?.event == .unlockReadSaved)
        #expect(copy.lastUnlockRead?.generatedAt==now)
        #expect(copy.lastUnlockRead?.readTrigger == .observerForeground)
        #expect(copy.lastDelivery==nil)
        #expect(copy.lastProtectionChange==nil)
    }

    @Test func expirationOnlyCancelsTheFinalOwnerOfItsOwnRead() {
        var cycle=ReadCycle()
        let old=UUID(),unlock=UUID(),other=UUID()
        cycle.join(old)
        cycle.join(unlock)
        let oldExpired=cycle.expired(old)
        #expect(!oldExpired)
        let unknownExpired=cycle.expired(other)
        #expect(!unknownExpired)
        let finalExpired=cycle.expired(unlock)
        #expect(finalExpired)
        cycle.finish()
        cycle.join(other)
        let lateExpired=cycle.expired(old)
        #expect(!lateExpired)
        cycle.join(nil)
        let sharedExpired=cycle.expired(other)
        #expect(!sharedExpired)
    }
}
