import Foundation

public enum SpeedMethod: String, Codable, Sendable, Equatable, Hashable {
    case exact
    case ols
    case e2e

    public var label: String { rawValue }
}

public enum SpeedSortOrder: String, CaseIterable, Sendable, Identifiable {
    case decode
    case steps
    case model
    case ttft

    public var id: String { rawValue }

    public var title: String {
        switch self {
        case .decode: "Speed"
        case .steps: "Steps"
        case .model: "Model"
        case .ttft: "TTFT"
        }
    }
}

public struct SpeedRateMetrics: Codable, Equatable, Hashable, Sendable {
    public let steps: Int
    public let decodeTokS: Double
    public let method: SpeedMethod
    public let r2: Double?
    public let ttftSec: Double?
    public let e2eLargeTokS: Double?
    public let e2eLargeSteps: Int
    public let totalOutputTokens: Int64

    enum CodingKeys: String, CodingKey {
        case steps
        case decodeTokS = "decode_tok_s"
        case method
        case r2
        case ttftSec = "ttft_sec"
        case e2eLargeTokS = "e2e_large_tok_s"
        case e2eLargeSteps = "e2e_large_steps"
        case totalOutputTokens = "total_output_tokens"
    }

    public init(
        steps: Int,
        decodeTokS: Double,
        method: SpeedMethod,
        r2: Double? = nil,
        ttftSec: Double? = nil,
        e2eLargeTokS: Double? = nil,
        e2eLargeSteps: Int = 0,
        totalOutputTokens: Int64 = 0
    ) {
        self.steps = steps
        self.decodeTokS = decodeTokS
        self.method = method
        self.r2 = r2
        self.ttftSec = ttftSec
        self.e2eLargeTokS = e2eLargeTokS
        self.e2eLargeSteps = e2eLargeSteps
        self.totalOutputTokens = totalOutputTokens
    }
}

public struct SpeedDailyRow: Codable, Equatable, Hashable, Sendable, Identifiable {
    public var id: String { day }
    public let day: String
    public let metrics: SpeedRateMetrics

    public init(day: String, metrics: SpeedRateMetrics) {
        self.day = day
        self.metrics = metrics
    }
}

public struct SpeedContextTtftBucket: Codable, Equatable, Hashable, Sendable, Identifiable {
    public var id: String { label }
    public let label: String
    public let steps: Int
    public let medianSec: Double

    enum CodingKeys: String, CodingKey {
        case label
        case steps
        case medianSec = "median_sec"
    }

    public init(label: String, steps: Int, medianSec: Double) {
        self.label = label
        self.steps = steps
        self.medianSec = medianSec
    }
}

public struct ModelSpeedSummary: Codable, Equatable, Hashable, Sendable, Identifiable {
    public var id: String { "\(harness):\(model)" }
    public let harness: String
    public let model: String
    public let provider: String
    public let overall: SpeedRateMetrics
    public let latestDay: String?
    public let latestDecodeTokS: Double?
    public let baselineDecodeTokS: Double?
    public let deltaPct: Double?
    public let daily: [SpeedDailyRow]
    public let contextTtft: [SpeedContextTtftBucket]

    enum CodingKeys: String, CodingKey {
        case harness
        case model
        case provider
        case overall
        case latestDay = "latest_day"
        case latestDecodeTokS = "latest_decode_tok_s"
        case baselineDecodeTokS = "baseline_decode_tok_s"
        case deltaPct = "delta_pct"
        case daily
        case contextTtft = "context_ttft"
    }

    public init(
        harness: String,
        model: String,
        provider: String = "",
        overall: SpeedRateMetrics,
        latestDay: String? = nil,
        latestDecodeTokS: Double? = nil,
        baselineDecodeTokS: Double? = nil,
        deltaPct: Double? = nil,
        daily: [SpeedDailyRow] = [],
        contextTtft: [SpeedContextTtftBucket] = []
    ) {
        self.harness = harness
        self.model = model
        self.provider = provider
        self.overall = overall
        self.latestDay = latestDay
        self.latestDecodeTokS = latestDecodeTokS
        self.baselineDecodeTokS = baselineDecodeTokS
        self.deltaPct = deltaPct
        self.daily = daily
        self.contextTtft = contextTtft
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        harness = try c.decode(String.self, forKey: .harness)
        model = try c.decode(String.self, forKey: .model)
        provider = try c.decodeIfPresent(String.self, forKey: .provider) ?? ""
        overall = try c.decode(SpeedRateMetrics.self, forKey: .overall)
        latestDay = try c.decodeIfPresent(String.self, forKey: .latestDay)
        latestDecodeTokS = try c.decodeIfPresent(Double.self, forKey: .latestDecodeTokS)
        baselineDecodeTokS = try c.decodeIfPresent(Double.self, forKey: .baselineDecodeTokS)
        deltaPct = try c.decodeIfPresent(Double.self, forKey: .deltaPct)
        daily = try c.decodeIfPresent([SpeedDailyRow].self, forKey: .daily) ?? []
        contextTtft = try c.decodeIfPresent([SpeedContextTtftBucket].self, forKey: .contextTtft) ?? []
    }

    /// Headline decode rate shown in the dashboard (latest day when available, else overall).
    public var displayRate: Double {
        latestDecodeTokS ?? overall.decodeTokS
    }

    public var isApproximate: Bool {
        overall.method == .e2e
    }
}

public struct SpeedScanReport: Codable, Equatable, Hashable, Sendable {
    public let filesDiscovered: Int
    public let filesParsed: Int
    public let samplesWritten: Int
    public let elapsedMs: Int

    enum CodingKeys: String, CodingKey {
        case filesDiscovered = "files_discovered"
        case filesParsed = "files_parsed"
        case samplesWritten = "samples_written"
        case elapsedMs = "elapsed_ms"
    }

    public init(filesDiscovered: Int = 0, filesParsed: Int = 0, samplesWritten: Int = 0, elapsedMs: Int = 0) {
        self.filesDiscovered = filesDiscovered
        self.filesParsed = filesParsed
        self.samplesWritten = samplesWritten
        self.elapsedMs = elapsedMs
    }
}

public struct SpeedSnapshot: Equatable, Sendable {
    public let sinceDay: String
    public let untilDay: String
    public let totalSteps: Int
    public let scan: SpeedScanReport
    public let models: [ModelSpeedSummary]
    public let collectedAt: TimeInterval

    public init(
        sinceDay: String,
        untilDay: String = "",
        totalSteps: Int,
        scan: SpeedScanReport = SpeedScanReport(),
        models: [ModelSpeedSummary],
        collectedAt: TimeInterval
    ) {
        self.sinceDay = sinceDay
        self.untilDay = untilDay
        self.totalSteps = totalSteps
        self.scan = scan
        self.models = models
        self.collectedAt = collectedAt
    }

    public var isAvailable: Bool {
        !models.isEmpty
    }

    public var harnessCount: Int {
        Set(models.map(\.harness)).count
    }

    public var maxDisplayRate: Double {
        models.map(\.displayRate).max() ?? 0
    }

    private static let topModelHalfLifeDays = 2.0
    private static let topModelMinSteps = 50
    private static let newModelMaxFirstAgeDays = 2
    private static let newModelMaxLastAgeDays = 1

    private struct ModelUsageStats {
        let score: Double
        let firstAgeDays: Int?
        let lastAgeDays: Int?

        var isNewlyActive: Bool {
            guard let first = firstAgeDays, let last = lastAgeDays else { return false }
            return first <= SpeedSnapshot.newModelMaxFirstAgeDays && last <= SpeedSnapshot.newModelMaxLastAgeDays
        }
    }

    /// Picks the most active recent daily drivers by exponentially decayed daily pace
    /// (half-life 2d, normalized over each model's span since first seen in the window),
    /// guarantees one slot (when `limit >= 2`) for the top newly appeared model
    /// (`firstAge <= 2d`, `lastAge <= 1d`, `>= 50` steps) so brand-new models show up on
    /// day 1, and orders the selected set fastest-first.
    public func topModels(limit: Int = 6) -> [ModelSpeedSummary] {
        guard limit > 0 else { return [] }
        let statsByID = usageStats()
        let ranked = models.sorted { a, b in
            let aQualified = a.overall.steps >= Self.topModelMinSteps
            let bQualified = b.overall.steps >= Self.topModelMinSteps
            if aQualified != bQualified { return aQualified }
            let sa = statsByID[a.id]?.score ?? 0
            let sb = statsByID[b.id]?.score ?? 0
            if sa != sb { return sa > sb }
            if a.overall.steps != b.overall.steps { return a.overall.steps > b.overall.steps }
            if a.displayRate != b.displayRate { return a.displayRate > b.displayRate }
            return a.id < b.id
        }
        var picked = Array(ranked.prefix(limit))
        if limit >= 2,
           picked.count == limit,
           !picked.contains(where: { $0.overall.steps >= Self.topModelMinSteps && statsByID[$0.id]?.isNewlyActive == true }),
           let newest = ranked.first(where: { $0.overall.steps >= Self.topModelMinSteps && statsByID[$0.id]?.isNewlyActive == true }) {
            picked[picked.count - 1] = newest
        }
        return picked.sorted { a, b in
            if a.displayRate != b.displayRate { return a.displayRate > b.displayRate }
            return a.overall.steps > b.overall.steps
        }
    }

    private func usageStats() -> [String: ModelUsageStats] {
        let fmt = Self.makeISODayFormatter()
        let cal = Self.utcCalendar
        var parsedDays: [String: Date] = [:]
        for model in models {
            for row in model.daily where parsedDays[row.day] == nil {
                if let date = fmt.date(from: row.day) {
                    parsedDays[row.day] = date
                }
            }
        }
        guard let anchor = parsedDays.values.max() else {
            return Dictionary(
                models.map { ($0.id, ModelUsageStats(score: Double($0.overall.steps), firstAgeDays: nil, lastAgeDays: nil)) },
                uniquingKeysWith: { a, b in a.score >= b.score ? a : b }
            )
        }

        let decay = pow(0.5, 1.0 / Self.topModelHalfLifeDays)
        var stats: [String: ModelUsageStats] = [:]
        stats.reserveCapacity(models.count)
        for model in models {
            var weightedSteps = 0.0
            var firstAge: Int?
            var lastAge: Int?
            for row in model.daily {
                guard let date = parsedDays[row.day],
                      let diff = cal.dateComponents([.day], from: date, to: anchor).day else {
                    continue
                }
                let age = max(0, diff)
                weightedSteps += Double(max(0, row.metrics.steps)) * pow(decay, Double(age))
                firstAge = firstAge.map { max($0, age) } ?? age
                lastAge = lastAge.map { min($0, age) } ?? age
            }
            if let firstAge {
                let weightedSpan = (1.0 - pow(decay, Double(firstAge + 1))) / (1.0 - decay)
                let score = weightedSpan > 0 ? weightedSteps / weightedSpan : 0
                stats[model.id] = ModelUsageStats(score: score, firstAgeDays: firstAge, lastAgeDays: lastAge)
            } else {
                stats[model.id] = ModelUsageStats(score: 0, firstAgeDays: nil, lastAgeDays: nil)
            }
        }
        return stats
    }

    public func sortedModels(by order: SpeedSortOrder) -> [ModelSpeedSummary] {
        switch order {
        case .decode:
            return models.sorted { a, b in
                if a.displayRate != b.displayRate { return a.displayRate > b.displayRate }
                return a.overall.steps > b.overall.steps
            }
        case .steps:
            return models.sorted { a, b in
                if a.overall.steps != b.overall.steps { return a.overall.steps > b.overall.steps }
                return a.displayRate > b.displayRate
            }
        case .model:
            return models.sorted { a, b in
                let ka = Self.modelSortKey(a.model)
                let kb = Self.modelSortKey(b.model)
                if ka != kb { return ka < kb }
                return a.harness < b.harness
            }
        case .ttft:
            return models.sorted { a, b in
                let ta = a.overall.ttftSec ?? .infinity
                let tb = b.overall.ttftSec ?? .infinity
                if ta != tb { return ta < tb }
                return a.displayRate > b.displayRate
            }
        }
    }

    /// Contiguous YYYY-MM-DD slots covering the last `maxSlots` days observed across models.
    public func daySlots(maxSlots: Int = 14) -> [String] {
        guard maxSlots > 0 else { return [] }
        let uniqueDays = Set(models.flatMap { $0.daily.map(\.day) }).sorted()
        guard let firstDay = uniqueDays.first, let lastDay = uniqueDays.last else { return [] }

        let fmt = Self.makeISODayFormatter()
        let cal = Self.utcCalendar

        if let start = fmt.date(from: firstDay), let end = fmt.date(from: lastDay),
           let diff = cal.dateComponents([.day], from: start, to: end).day, diff >= 0 {
            let span = diff + 1
            let count = min(span, maxSlots)
            let anchor = span <= maxSlots ? start : (cal.date(byAdding: .day, value: -(count - 1), to: end) ?? start)
            return (0..<count).compactMap { offset in
                cal.date(byAdding: .day, value: offset, to: anchor).map { fmt.string(from: $0) }
            }
        }
        return Array(uniqueDays.suffix(maxSlots))
    }

    private static var utcCalendar: Calendar {
        var cal = Calendar(identifier: .gregorian)
        cal.timeZone = TimeZone(secondsFromGMT: 0)!
        return cal
    }

    private static func makeISODayFormatter() -> DateFormatter {
        let fmt = DateFormatter()
        fmt.locale = Locale(identifier: "en_US_POSIX")
        fmt.timeZone = TimeZone(secondsFromGMT: 0)
        fmt.dateFormat = "yyyy-MM-dd"
        return fmt
    }

    private struct ModelSortKey: Comparable {
        let base: String
        let isTiered: Int
        let effortRank: Int
        let raw: String

        static func < (lhs: ModelSortKey, rhs: ModelSortKey) -> Bool {
            if lhs.base != rhs.base { return lhs.base < rhs.base }
            if lhs.isTiered != rhs.isTiered { return lhs.isTiered < rhs.isTiered }
            if lhs.effortRank != rhs.effortRank { return lhs.effortRank < rhs.effortRank }
            return lhs.raw < rhs.raw
        }
    }

    private static func modelSortKey(_ model: String) -> ModelSortKey {
        let lower = model.lowercased()
        let suffixes: [(String, Int, Int)] = [
            ("-tiered-xhigh", 1, 4),
            ("-tiered-high", 1, 3),
            ("-tiered-medium", 1, 2),
            ("-tiered-low", 1, 1),
            ("-xhigh", 0, 4),
            ("-high", 0, 3),
            ("-medium", 0, 2),
            ("-low", 0, 1),
        ]
        for (suffix, isTiered, rank) in suffixes where lower.hasSuffix(suffix) {
            let base = String(lower.dropLast(suffix.count))
            return ModelSortKey(base: base, isTiered: isTiered, effortRank: rank, raw: lower)
        }
        return ModelSortKey(base: lower, isTiered: 0, effortRank: 0, raw: lower)
    }

    public static func decode(from data: Data, collectedAt: TimeInterval) -> SpeedSnapshot? {
        guard let payload = try? JSONDecoder().decode(RawSpeedPayload.self, from: data) else {
            return nil
        }
        return SpeedSnapshot(
            sinceDay: payload.sinceDay,
            untilDay: payload.untilDay,
            totalSteps: payload.totalSteps,
            scan: payload.scan,
            models: payload.models,
            collectedAt: collectedAt
        )
    }
}

private struct RawSpeedPayload: Decodable {
    let sinceDay: String
    let untilDay: String
    let totalSteps: Int
    let scan: SpeedScanReport
    let models: [ModelSpeedSummary]

    enum CodingKeys: String, CodingKey {
        case sinceDay = "since_day"
        case untilDay = "until_day"
        case totalSteps = "total_steps"
        case scan
        case models
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        sinceDay = try c.decodeIfPresent(String.self, forKey: .sinceDay) ?? ""
        untilDay = try c.decodeIfPresent(String.self, forKey: .untilDay) ?? ""
        totalSteps = try c.decodeIfPresent(Int.self, forKey: .totalSteps) ?? 0
        scan = try c.decodeIfPresent(SpeedScanReport.self, forKey: .scan) ?? SpeedScanReport()
        models = try c.decodeIfPresent([ModelSpeedSummary].self, forKey: .models) ?? []
    }
}

public enum SpeedFormatting {
    public static func rate(_ tokS: Double, approximate: Bool = false) -> String {
        let prefix = approximate ? "~" : ""
        return "\(prefix)\(UsageFormatting.roundedInt(tokS)) t/s"
    }

    public static func delta(_ pct: Double?) -> String {
        guard let pct, pct.isFinite else { return "—" }
        let rounded = UsageFormatting.roundedInt(pct)
        let sign = rounded >= 0 ? "+" : ""
        if pct >= 5.0 { return "\(sign)\(rounded)% ▲" }
        if pct <= -5.0 { return "\(sign)\(rounded)% ▼" }
        return "\(sign)\(rounded)% ·"
    }

    public static func ttft(_ sec: Double?) -> String {
        guard let sec, sec.isFinite, sec >= 0 else { return "—" }
        if sec < 1.0 {
            return "\(UsageFormatting.roundedInt(sec * 1000.0))ms"
        }
        if sec < 10.0 {
            return String(format: "%.1fs", sec)
        }
        return "\(UsageFormatting.roundedInt(sec))s"
    }

    public static func steps(_ count: Int) -> String {
        if count >= 100_000 {
            return "\(Int((Double(count) / 1_000.0).rounded()))k"
        }
        if count >= 10_000 {
            return String(format: "%.1fk", Double(count) / 1_000.0)
        }
        if count >= 1_000 {
            let thousands = count / 1_000
            let rem = count % 1_000
            return String(format: "%d,%03d", thousands, rem)
        }
        return "\(count)"
    }

    public static func shortDay(_ isoDay: String) -> String {
        if isoDay.count >= 10 {
            return String(isoDay.dropFirst(5).prefix(5))
        }
        return isoDay
    }
}
