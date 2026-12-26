import Combine
import Foundation

struct HubInsights: Decodable {
    enum Failure: Error { case invalid, unauthorized }
    enum Mode: String, Codable { case model, local, pending, error, unknown }
    struct Window: Decodable {
        let period: String
        let days: Int
        let median: Double?
    }
    struct Metric: Identifiable, Decodable {
        let key, label, unit: String
        let windows: [Window]
        var id: String { key }
    }
    let day, zone: String
    let mode: Mode
    let updatedAt: Date?
    let interpretation: String?
    let headline, explanation, nextObservation, methodNote: String?
    let partial: Bool
    let metrics: [Metric]

    static func parse(_ data: Data) throws -> Self {
        guard data.count <= 65536 else { throw Failure.invalid }
        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .custom {
            let text = try $0.singleValueContainer().decode(String.self)
            let parser = ISO8601DateFormatter()
            if let date = parser.date(from: text) { return date }
            parser.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
            guard let date = parser.date(from: text) else { throw Failure.invalid }
            return date
        }
        let value = try decoder.decode(Self.self, from: data)
        let date = DateFormatter()
        date.locale = Locale(identifier: "en_US_POSIX")
        date.timeZone = TimeZone(secondsFromGMT: 0)
        date.dateFormat = "yyyy-MM-dd"
        guard let day = date.date(from: value.day), date.string(from: day) == value.day,
              TimeZone(identifier: value.zone) != nil,
              value.mode == .model || value.interpretation == nil,
              value.interpretation?.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty != true,
              Set(value.metrics.map(\.key)).count == value.metrics.count else { throw Failure.invalid }
        for item in value.metrics {
            guard !item.key.isEmpty, !item.label.isEmpty,
                  item.windows.map(\.period) == ["7", "30", "90", "all"] else { throw Failure.invalid }
            for window in item.windows {
                guard window.days >= 0, window.days <= (Int(window.period) ?? Int.max) else { throw Failure.invalid }
                if let median = window.median, !median.isFinite || median < 0 || window.days == 0 {
                    throw Failure.invalid
                }
            }
        }
        return value
    }
}

struct TrendDiagnostic: Encodable {
    let at = ISO8601DateFormatter().string(from: Date())
    let state: String
    let mode: HubInsights.Mode?
    let metricCount: Int?
    let hasInterpretation: Bool?
    let hasHeadline: Bool?

    init(_ report: HubInsights?) {
        state = report == nil ? "failed" : "fetched"
        mode = report?.mode
        metricCount = report?.metrics.count
        hasInterpretation = report.map { $0.interpretation != nil }
        hasHeadline = report.map { $0.headline?.isEmpty == false }
    }
}

@MainActor
final class TrendStore: ObservableObject {
    enum State { case unavailable, loading, loaded, offline, revoked }
    @Published private(set) var report: HubInsights?
    @Published private(set) var state = State.unavailable
    private let owner: () -> UUID?
    private let fetch: (UUID) async throws -> HubInsights
    private let record: (TrendDiagnostic) -> Void
    private var binding: UUID?
    private var request: UUID?
    private var work: Task<HubInsights, Error>?

    init(owner: @escaping () -> UUID?, fetch: @escaping (UUID) async throws -> HubInsights,
         record: @escaping (TrendDiagnostic) -> Void = { _ in }) {
        self.owner = owner
        self.fetch = fetch
        self.record = record
    }

    func clear() {
        work?.cancel()
        work = nil
        request = nil
        binding = nil
        report = nil
        state = .unavailable
    }

    func refresh() async {
        guard let id = owner() else { clear(); return }
        if id != binding { clear(); binding = id }
        work?.cancel()
        let token = UUID()
        request = token
        state = .loading
        let task = Task { [fetch] in try await fetch(id) }
        work = task
        let result = await task.result
        guard token == request else { return }
        guard id == owner() else { clear(); return }
        work = nil
        switch result {
        case .success(let value):
            report = value
            state = .loaded
            record(TrendDiagnostic(value))
        case .failure(let error):
            if case HubInsights.Failure.unauthorized = error {
                report = nil
                state = .revoked
            } else { state = .offline }
            record(TrendDiagnostic(nil))
        }
    }
}

extension CheckInQueue {
    var featured: CheckIn? { latest.first { turn($0) != nil } }
    var history: [CheckIn] {
        let id = featured?.id
        return latest.filter { $0.id != id }
    }
}

extension HubInsights {
    var zoneLabel: String { Self.zoneName(zone) }

    static func zoneName(_ zone: String) -> String {
        if zone == "Asia/Shanghai" { return "北京时间" }
        return TimeZone(identifier: zone)?.localizedName(for: .generic, locale: Locale(identifier: "zh_CN")) ?? zone
    }
}

extension HubInsights.Window {
    var daysLabel: String { "有效 " + String(days) + " 天" }
}

extension HubInsights.Metric {
    var everydayLabel: String {
        switch key {
        case "sleep_night_window": return "夜里睡多久"
        case "steps": return "每天走多少步"
        case "walking_distance": return "走路和跑步的距离"
        case "exercise_minutes": return "每天锻炼多久"
        case "hrv_sdnn": return "心跳间隔的变化"
        case "resting_hr": return "安静时的心跳"
        case "dietary_water": return "记录的饮水量"
        case "dietary_energy": return "记录的饮食热量"
        case "dietary_caffeine": return "记录的咖啡因"
        case "body_mass": return "体重"
        default: return label
        }
    }

    func display(_ median: Double) -> String {
        let style = FloatingPointFormatStyle<Double>.number.precision(.fractionLength(0...2))
        if key == "sleep_night_window", unit == "分钟" { return sleepDuration(median) }
        if key == "steps" { return median.rounded().formatted() + " 步" }
        return median.formatted(style) + " " + unit
    }
}

extension HubInsights {
    func isCurrent(at now: Date) -> Bool {
        let format = DateFormatter()
        format.locale = Locale(identifier: "en_US_POSIX")
        format.timeZone = TimeZone(identifier: zone)
        format.dateFormat = "yyyy-MM-dd"
        return day == format.string(from: now)
    }

    var summary: String {
        if let headline, !headline.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            return headline
        }
        // Prior Hubs provide only a technical paragraph. Use comparable days, never today's total.
        let candidates = [("sleep_night_window", "夜里通常睡"), ("steps", "一天通常走"),
                          ("exercise_minutes", "一天通常锻炼"), ("dietary_water", "一天通常记录饮水")]
        for (key, words) in candidates {
            guard let metric = metrics.first(where: { $0.key == key }),
                  let window = metric.windows.first(where: { $0.period == "30" }),
                  let value = window.median else { continue }
            return "前 30 天有 " + String(window.days) + " 天记录。你" + words + " " + metric.display(value) + "。"
        }
        switch mode {
        case .pending: return "新记录正在整理，稍后再来看。"
        case .unknown: return "这一天还没有足够的记录来比较。"
        case .error, .local, .model: return metrics.isEmpty
            ? "记录还不够，暂时看不出变化。" : "可以看看你平时的记录，再选不同的时段比一比。"
        }
    }
}

private func sleepDuration(_ minutes: Double) -> String {
    let rounded = minutes.rounded()
    if rounded < 60 { return rounded.formatted() + " 分钟" }
    return (rounded / 60).rounded(.down).formatted() + " 小时 "
        + rounded.truncatingRemainder(dividingBy: 60).formatted() + " 分钟"
}

extension HealthDay {
    func homeSummary(_ section: HomeSection) -> String {
        homeLines(section).joined(separator: " · ")
    }

    func homeLines(_ section: HomeSection) -> [String] {
        func amount(_ key: String, _ format: (Double) -> String) -> String? {
            guard let reading = metrics[key], reading.state == .observed, let value = reading.value,
                  value.isFinite && value >= 0 else { return nil }
            return format(value)
        }
        let lines: [String?]
        switch section {
        case .meals:
            lines = [amount("dietary_water") { "喝水 " + $0.rounded().formatted() + " 毫升" },
                     amount("dietary_energy") { "饮食 " + $0.rounded().formatted() + " 千卡" }]
        case .sleep:
            lines = [amount("sleep_night_window") { "夜里睡了 " + sleepDuration($0) },
                     amount("sleep_nap_window") { "午睡 " + sleepDuration($0) }]
        case .exercise:
            lines = [amount("steps") { "走了 " + $0.rounded().formatted() + " 步" },
                     ring.map { "锻炼 " + $0.minutes.rounded().formatted() + " 分钟" }]
        }
        let visible = lines.compactMap { $0 }
        return visible.isEmpty ? ["还没有可见记录"] : visible
    }
}


extension HubInsights {
    static func methodParagraphs(_ note: String?) -> [String] {
        let source = note?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        var parts = [String]()
        if !source.isEmpty { parts.append(source) }
        if !source.contains("中位数") {
            parts.append("把每天的数值从小到大排好，取中间那个数，叫中位数。正中间有两个数时，取它们的平均值。")
        }
        parts.append("例如，三天分别走了 3000、5000、9000 步。排在中间的是 5000 步，就用它代表这三天平常的步数。")
        if !source.contains("至少7天") {
            parts.append("有效天数是这项指标有可比记录的天数。缺记录的日子不算零。有效天数少于 7 天时，先不做比较。")
        }
        if !source.contains("来源") {
            parts.append("只比较时区、记录来源和统计方式一致的日子。换设备或漏记可能影响结果。")
        }
        return parts
    }
}
