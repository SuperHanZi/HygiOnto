import Foundation
import Testing
@testable import PBHealthCore

struct TrendTests {
    let example = """
    {"day":"2026-12-26","zone":"Asia/Shanghai","mode":"model","updatedAt":"2026-12-26T14:32:19.123456+00:00",
    "interpretation":"仅用于合成测试","partial":true,"metrics":[{"key":"steps","label":"步数","unit":"步","windows":[
    {"period":"7","days":6,"median":null},{"period":"30","days":28,"median":0.0},
    {"period":"90","days":82,"median":7600.0},{"period":"all","days":3000,"median":7440.0}]}]}
    """

    @Test func preserveMissingAndMeasuredZero() throws {
        let report = try HubInsights.parse(Data(example.utf8))
        #expect(report.updatedAt != nil)
        #expect(report.metrics[0].windows[0].median == nil)
        #expect(report.metrics[0].windows[1].median == 0)
        #expect(report.metrics[0].windows[3].days == 3000)
        let diagnostic = try JSONEncoder().encode(TrendDiagnostic(report))
        let serialized = String(decoding: diagnostic, as: UTF8.self)
        #expect(!serialized.contains("合成测试"))
        #expect(!serialized.contains("steps"))
        #expect(!serialized.contains("7440"))
    }

    @Test func rejectInvalidInputs() {
        for (from, to) in [("7600", "-1"), ("3000", "-1"), ("model", "local"), ("model", "newMode"),
                           ("2026-12-26","2026-02-30"), ("Asia/Shanghai", "Invalid"),
                           ("\"30\"", "\"7\""), ("\"partial\"", "\"secret\"")] {
            let body = example.replacingOccurrences(of: from, with: to)
            #expect(throws: (any Error).self) { try HubInsights.parse(Data(body.utf8)) }
        }
        #expect(throws: (any Error).self) { try HubInsights.parse(Data((example + String(repeating: " ", count: 65536)).utf8)) }
    }

    @Test func emptyModes() throws {
        for mode in ["local","pending","error","unknown"] {
            let text = #"{"day":"2026-12-26","zone":"Asia/Shanghai","mode":"\#(mode)","partial":true,"metrics":[]}"#
            let report = try HubInsights.parse(Data(text.utf8))
            #expect(report.mode.rawValue == mode && report.interpretation == nil)
        }
    }

    @MainActor @Test func clearOnRevocationAndRejectLateResponse() async throws {
        var owner: UUID? = UUID()
        var outcome = 0
        let report = try HubInsights.parse(Data(example.utf8))
        let store = TrendStore(owner: { owner }, fetch: { _ in
            switch outcome {
            case 0: return report
            case 1: throw URLError(.notConnectedToInternet)
            case 2: throw HubInsights.Failure.unauthorized
            default: owner = UUID(); return report
            }
        })
        await store.refresh()
        #expect(store.report != nil)
        outcome = 1
        await store.refresh()
        #expect(store.report != nil && store.state == .offline)
        outcome = 2
        await store.refresh()
        #expect(store.report == nil && store.state == .revoked)
        outcome = 3
        await store.refresh()
        #expect(store.report == nil)
    }

    @Test func newestQuestionRemainsVisibleAfterOrdinaryNotes() throws {
        var queue = CheckInQueue(owner: UUID())
        let item = try queue.enqueue("甲", source: .voice, ask: true)
        try queue.acknowledge(item)
        try queue.update(item, .ready("已收到"))
        let note = try queue.enqueue("乙", source: .text)
        #expect(queue.featured == item && queue.history == [note])
        let question = try queue.enqueue("丙", source: .text, ask: true)
        #expect(queue.featured == question && queue.history == [note, item])
    }
}

extension TrendTests {
    @Test func displayEffectiveDaysZoneAndSleepDuration() throws {
        let report = try HubInsights.parse(Data(example.utf8))
        #expect(report.zoneLabel == "北京时间")
        #expect(report.metrics[0].windows.map(\.daysLabel) == ["有效 6 天", "有效 28 天", "有效 82 天", "有效 3000 天"])
        #expect(HubInsights.Window(period: "7", days: 0, median: nil).daysLabel == "有效 0 天")
        let sleep = HubInsights.Metric(key: "sleep_night_window", label: "夜间窗口睡眠", unit: "分钟", windows: [])
        #expect(sleep.display(441) == "7 小时 21 分钟")
        #expect(sleep.display(60) == "1 小时 0 分钟")
        #expect(sleep.display(22) == "22 分钟")
        #expect(sleep.display(0) == "0 分钟")
        let exercise = HubInsights.Metric(key: "exercise_minutes", label: "锻炼", unit: "分钟", windows: [])
        #expect(exercise.display(120) == "120 分钟")
    }
}

extension TrendTests {
    @Test func everydayCopyUsesOnlyNewFieldsOrComparableHistory() throws {
        let old = try HubInsights.parse(Data(example.utf8))
        #expect(old.summary.contains("30 天") && old.summary.contains("0 步"))
        #expect(!old.summary.contains("仅用于合成测试"))
        let copy = #""headline":"这周晚上睡得比较规律。","explanation":"这几天入睡时间接近。","nextObservation":"看看醒来精神如何。","methodNote":"有两天缺记录。","partial":true"#
        let modern = try HubInsights.parse(Data(example.replacingOccurrences(of: "\"partial\":true", with: copy).utf8))
        #expect(modern.summary == "这周晚上睡得比较规律。")
        #expect(modern.explanation == "这几天入睡时间接近。")
        #expect(modern.nextObservation == "看看醒来精神如何。")
        #expect(modern.methodNote == "有两天缺记录。")
        #expect(!modern.isCurrent(at: Date(timeIntervalSince1970: 0)))
        let sleep = HubInsights.Metric(key: "sleep_night_window", label: "夜间窗口睡眠", unit: "分钟", windows: [])
        #expect(sleep.display(419.8) == "7 小时 0 分钟")
        #expect(sleep.display(18.2) == "18 分钟")
        #expect(old.metrics[0].display(101.5) == "102 步")
    }

    @Test func homeUsesEverydayUnitsAndDoesNotInventMissingData() {
        let day = HealthDay(date: "2025-01-02", partial: true, metrics: [
            "dietary_water": .observed(350, "ml", "test"),
            "sleep_night_window": .observed(419.9, "min", "test"),
            "steps": .observed(12.8, "steps", "test"),
            "sleep_nap_window": .missing("min", "test", failed: true)])
        #expect(day.homeSummary(.meals).contains("350 毫升"))
        #expect(day.homeSummary(.sleep).contains("7 小时"))
        #expect(!day.homeSummary(.sleep).contains("午睡"))
        #expect(day.homeSummary(.exercise).contains("13 步"))
        #expect(!day.homeSummary(.exercise).contains("今天"))
    }
}

extension TrendTests {
    @Test func oneMedianDefinitionWithHubEvidenceAndExample() {
        let note = "前30天有23天可比。把每天的数值从小到大排列，取中间的数，叫作中位数。如果正好有两个居中的数，就取两者的平均值。只比较时区、可见来源和统计方式一致的记录。"
        let copy = HubInsights.methodParagraphs(note).joined()
        #expect(copy.contains("23天可比"))
        #expect(copy.contains("时区、可见来源"))
        #expect(copy.components(separatedBy: "中位数").count == 2)
        #expect(copy.contains("5000"))
        let fallback = HubInsights.methodParagraphs(nil).joined()
        #expect(fallback.contains("中位数") && fallback.contains("来源"))
        #expect(HubInsights.zoneName("Asia/Shanghai") == "北京时间")
    }

    @Test func exerciseWrapsOnlyBetweenCompletePhrases() {
        let day = HealthDay(date: "2026-01-01", partial: true, metrics: [
            "steps": .observed(8123, "steps", "test")
        ], ring: RingDay(date: "2026-01-01", minutes: 125, goal: 30))
        let lines = day.homeLines(.exercise)
        #expect(lines.count == 2)
        #expect(lines[0].hasSuffix("步"))
        #expect(lines[1] == "锻炼 125 分钟")
    }
}
