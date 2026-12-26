import Foundation
import Testing
@testable import HeadroomCore

@Suite("SpeedModels")
struct SpeedModelsTests {
    @Test("Decodes real search-sessions speed --json output including optional and null fields")
    func decodesRealJson() {
        let json = """
        {
          "since_day": "2026-11-25",
          "until_day": "",
          "total_steps": 152452,
          "scan": {
            "files_discovered": 14,
            "files_parsed": 3,
            "samples_written": 120,
            "elapsed_ms": 215
          },
          "models": [
            {
              "harness": "agy",
              "model": "gemini-4-hydrogen-medium",
              "overall": {
                "steps": 1130,
                "decode_tok_s": 284.9,
                "method": "ols",
                "r2": 0.966,
                "ttft_sec": 2.0,
                "e2e_large_tok_s": 249.1,
                "e2e_large_steps": 188,
                "total_output_tokens": 1293716
              },
              "latest_day": "2026-12-08",
              "latest_decode_tok_s": 294.9,
              "baseline_decode_tok_s": 286.5,
              "delta_pct": 2.94,
              "daily": [
                {
                  "day": "2026-12-06",
                  "metrics": {
                    "steps": 307,
                    "decode_tok_s": 261.2,
                    "method": "ols",
                    "r2": 0.97,
                    "ttft_sec": 2.0,
                    "e2e_large_tok_s": 228.8,
                    "e2e_large_steps": 60,
                    "total_output_tokens": 397387
                  }
                },
                {
                  "day": "2026-12-08",
                  "metrics": {
                    "steps": 285,
                    "decode_tok_s": 294.9,
                    "method": "ols",
                    "r2": 0.96,
                    "ttft_sec": 2.0,
                    "e2e_large_tok_s": 261.7,
                    "e2e_large_steps": 51,
                    "total_output_tokens": 322797
                  }
                }
              ],
              "context_ttft": [
                { "label": "0–100k", "steps": 50, "median_sec": 2.0 },
                { "label": "100–250k", "steps": 115, "median_sec": 2.4 }
              ]
            },
            {
              "harness": "omp",
              "model": "deepseek-flash",
              "provider": "local",
              "overall": {
                "steps": 45,
                "decode_tok_s": 195.0,
                "method": "e2e",
                "r2": null,
                "ttft_sec": null,
                "e2e_large_tok_s": null,
                "e2e_large_steps": 0,
                "total_output_tokens": 41000
              },
              "latest_day": "2026-12-08",
              "latest_decode_tok_s": null,
              "baseline_decode_tok_s": null,
              "delta_pct": null,
              "daily": [],
              "context_ttft": []
            }
          ]
        }
        """

        let snapshot = SpeedSnapshot.decode(from: Data(json.utf8), collectedAt: 1_796_410_800)
        #expect(snapshot != nil)
        guard let snapshot else { return }

        #expect(snapshot.sinceDay == "2026-11-25")
        #expect(snapshot.totalSteps == 152_452)
        #expect(snapshot.scan.filesParsed == 3)
        #expect(snapshot.models.count == 2)
        #expect(snapshot.harnessCount == 2)

        let first = snapshot.models[0]
        #expect(first.id == "agy:gemini-4-hydrogen-medium")
        #expect(first.provider == "")
        #expect(first.displayRate == 294.9)
        #expect(first.isApproximate == false)
        #expect(first.contextTtft.count == 2)

        let second = snapshot.models[1]
        #expect(second.provider == "local")
        #expect(second.displayRate == 195.0)
        #expect(second.isApproximate == true)
        #expect(second.deltaPct == nil)

        // Day slots fill the gap between 2026-12-06 and 2026-12-08.
        #expect(snapshot.daySlots(maxSlots: 14) == ["2026-12-06", "2026-12-07", "2026-12-08"])
    }

    @Test("topModels selects highest-step daily drivers and orders them fastest-first")
    func topModelsSelectionAndSorting() {
        func model(_ harness: String, _ name: String, steps: Int, rate: Double, ttft: Double? = 2.0) -> ModelSpeedSummary {
            ModelSpeedSummary(
                harness: harness,
                model: name,
                overall: SpeedRateMetrics(steps: steps, decodeTokS: rate, method: .ols, ttftSec: ttft),
                latestDecodeTokS: rate
            )
        }

        let snap = SpeedSnapshot(
            sinceDay: "2026-11-25",
            totalSteps: 50_000,
            models: [
                model("agy", "gemini-4-hydrogen-low", steps: 8, rate: 310, ttft: 1.8),
                model("agy", "gemini-4-hydrogen-high", steps: 7_300, rate: 267, ttft: 2.0),
                model("agy", "gemini-4-hydrogen-tiered-high", steps: 8_300, rate: 261, ttft: 3.0),
                model("agy", "gemini-4-neon-high", steps: 36_000, rate: 182, ttft: 5.0),
                model("claude", "claude-sonnet-5-5", steps: 22_000, rate: 177, ttft: 1.5),
                model("claude", "claude-opus-5-5", steps: 25_000, rate: 127, ttft: 1.7),
                model("codex", "gpt-6.2-astra", steps: 15_000, rate: 52, ttft: 4.6),
            ],
            collectedAt: 100
        )

        let top = snap.topModels(limit: 4)
        // Top 4 by steps: neon-high (36k), opus (25k), sonnet (22k), astra (15k) — NOT the 8-step outlier!
        // Ordered fastest-first:
        #expect(top.map(\.model) == [
            "gemini-4-neon-high",
            "claude-sonnet-5-5",
            "claude-opus-5-5",
            "gpt-6.2-astra",
        ])

        // Model sort groups base models and orders effort levels (low -> high -> tiered-high).
        let byModel = snap.sortedModels(by: .model).map(\.model)
        #expect(byModel == [
            "claude-opus-5-5",
            "claude-sonnet-5-5",
            "gemini-4-hydrogen-low",
            "gemini-4-hydrogen-high",
            "gemini-4-hydrogen-tiered-high",
            "gemini-4-neon-high",
            "gpt-6.2-astra",
        ])

        // TTFT sort orders fastest first-token latency first.
        let byTtft = snap.sortedModels(by: .ttft).map(\.model)
        #expect(byTtft.first == "claude-sonnet-5-5")
        #expect(byTtft.last == "gemini-4-neon-high")
    }

    @Test("topModels promotes newly active models over stale high-total ones without letting tiny samples win")
    func topModelsFavorsRecentDailyDrivers() {
        func dailyModel(_ harness: String, _ name: String, rate: Double, days: [(String, Int)]) -> ModelSpeedSummary {
            let rows = days.map { day, steps in
                SpeedDailyRow(day: day, metrics: SpeedRateMetrics(steps: steps, decodeTokS: rate, method: .ols, ttftSec: 2.0))
            }
            return ModelSpeedSummary(
                harness: harness,
                model: name,
                overall: SpeedRateMetrics(steps: rows.reduce(0) { $0 + $1.metrics.steps }, decodeTokS: rate, method: .ols, ttftSec: 2.0),
                latestDay: days.map(\.0).max(),
                latestDecodeTokS: rate,
                daily: rows
            )
        }

        // Legacy model ran heavily 5–9 days ago then stopped; new model started 3 days ago with steady usage.
        let snap = SpeedSnapshot(
            sinceDay: "2026-12-09",
            totalSteps: 20_000,
            models: [
                dailyModel("codex", "gpt-old-stale", rate: 50, days: [
                    ("2026-12-09", 2_000), ("2026-12-10", 2_000), ("2026-12-11", 2_000), ("2026-12-12", 2_000), ("2026-12-13", 2_000),
                ]),
                dailyModel("agy", "gemini-new-driver", rate: 410, days: [
                    ("2026-12-16", 600), ("2026-12-17", 650), ("2026-12-18", 700),
                ]),
                dailyModel("agy", "gemini-tiny-probe", rate: 500, days: [
                    ("2026-12-18", 25),
                ]),
                dailyModel("claude", "claude-steady", rate: 135, days: [
                    ("2026-12-12", 500), ("2026-12-13", 500), ("2026-12-14", 500), ("2026-12-15", 500),
                    ("2026-12-16", 500), ("2026-12-17", 500), ("2026-12-18", 500),
                ]),
                dailyModel("omp", "deepseek-no-daily", rate: 300, days: []),
            ],
            collectedAt: 100
        )

        let top = snap.topModels(limit: 2)
        // New daily driver + steady daily driver beat both the stale 10k-step model and the 25-step probe;
        // output stays ordered fastest-first.
        #expect(top.map(\.model) == ["gemini-new-driver", "claude-steady"])
    }

    @Test("topModels reserves one slot for a newly appeared model on day 1 without letting multiple new variants crowd out incumbents")
    func topModelsReservesOneSlotForNewModel() {
        func dailyModel(_ harness: String, _ name: String, rate: Double, days: [(String, Int)]) -> ModelSpeedSummary {
            let rows = days.map { day, steps in
                SpeedDailyRow(day: day, metrics: SpeedRateMetrics(steps: steps, decodeTokS: rate, method: .ols, ttftSec: 2.0))
            }
            return ModelSpeedSummary(
                harness: harness,
                model: name,
                overall: SpeedRateMetrics(steps: rows.reduce(0) { $0 + $1.metrics.steps }, decodeTokS: rate, method: .ols, ttftSec: 2.0),
                latestDay: days.map(\.0).max(),
                latestDecodeTokS: rate,
                daily: rows
            )
        }

        let snap = SpeedSnapshot(
            sinceDay: "2026-12-12",
            totalSteps: 10_000,
            models: [
                dailyModel("agy", "incumbent-1", rate: 200, days: [("2026-12-12", 1_000), ("2026-12-17", 1_000), ("2026-12-18", 1_000)]),
                dailyModel("claude", "incumbent-2", rate: 150, days: [("2026-12-12", 900), ("2026-12-17", 900), ("2026-12-18", 900)]),
                dailyModel("codex", "incumbent-3", rate: 60, days: [("2026-12-12", 800), ("2026-12-17", 800), ("2026-12-18", 800)]),
                dailyModel("agy", "helium-high", rate: 435, days: [("2026-12-18", 300)]),
                dailyModel("agy", "helium-medium", rate: 415, days: [("2026-12-18", 180)]),
                dailyModel("agy", "tiny-probe", rate: 500, days: [("2026-12-18", 20)]),
            ],
            collectedAt: 100
        )

        // Only the highest-pace new model (`helium-high`) gets the reserved slot; `helium-medium` and `tiny-probe` do not.
        #expect(snap.topModels(limit: 3).map(\.model) == ["helium-high", "incumbent-1", "incumbent-2"])
    }

    @Test("topModels still returns models when all entries are below the minimum step threshold")
    func topModelsBelowThresholdFallback() {
        func model(_ name: String, day: String, steps: Int, rate: Double) -> ModelSpeedSummary {
            ModelSpeedSummary(
                harness: "agy",
                model: name,
                overall: SpeedRateMetrics(steps: steps, decodeTokS: rate, method: .ols, ttftSec: 2.0),
                latestDay: day,
                latestDecodeTokS: rate,
                daily: [SpeedDailyRow(day: day, metrics: SpeedRateMetrics(steps: steps, decodeTokS: rate, method: .ols, ttftSec: 2.0))]
            )
        }

        let snap = SpeedSnapshot(
            sinceDay: "2026-12-16",
            totalSteps: 45,
            models: [
                model("older-20", day: "2026-12-16", steps: 20, rate: 100),
                model("newer-15", day: "2026-12-18", steps: 15, rate: 300),
                model("newer-10", day: "2026-12-18", steps: 10, rate: 200),
            ],
            collectedAt: 100
        )

        #expect(snap.topModels(limit: 2).map(\.model) == ["newer-15", "newer-10"])
    }

    @Test("Formatting helpers handle rates, deltas, TTFT, and step counts")
    func formatting() {
        #expect(SpeedFormatting.rate(294.6) == "295 t/s")
        #expect(SpeedFormatting.rate(119.8, approximate: true) == "~120 t/s")
        #expect(SpeedFormatting.delta(27.4) == "+27% ▲")
        #expect(SpeedFormatting.delta(-11.2) == "-11% ▼")
        #expect(SpeedFormatting.delta(1.4) == "+1% ·")
        #expect(SpeedFormatting.delta(nil) == "—")
        #expect(SpeedFormatting.ttft(0.42) == "420ms")
        #expect(SpeedFormatting.ttft(2.04) == "2.0s")
        #expect(SpeedFormatting.ttft(43.2) == "43s")
        #expect(SpeedFormatting.ttft(nil) == "—")
        #expect(SpeedFormatting.rate(1e100) == "999999 t/s", "a finite out-of-range value clamps instead of trapping")
        #expect(SpeedFormatting.delta(-1e100) == "-999999% ▼")
        #expect(SpeedFormatting.ttft(1e100) == "999999s")
        #expect(SpeedFormatting.steps(152_452) == "152k")
        #expect(SpeedFormatting.steps(36_387) == "36.4k")
        #expect(SpeedFormatting.steps(1_125) == "1,125")
        #expect(SpeedFormatting.steps(42) == "42")
        #expect(SpeedFormatting.shortDay("2026-12-08") == "12-08")
    }

    @Test("HeadroomModel hides speed when tool is unavailable and loads/expands when present")
    @MainActor
    func modelSpeedLifecycle() async {
        // 1. Environment without search-sessions: zero speed data.
        let noSpeedModel = HeadroomModel(client: DemoQuotaClient(), speed: NoSpeedEnvironment(), store: InMemoryPreferencesStore())
        await noSpeedModel.refreshSpeed(forceSync: false).value
        #expect(noSpeedModel.hasSpeedData == false)
        #expect(noSpeedModel.visibleSpeedModels.isEmpty)
        #expect(noSpeedModel.canExpandSpeed == false)

        // 2. Demo environment with search-sessions: loads 8 models, shows top 6 collapsed, expands to all 8.
        let demoModel = HeadroomModel(client: DemoQuotaClient(), speed: DemoSpeedEnvironment(), store: InMemoryPreferencesStore())
        demoModel.open()
        await demoModel.refreshSpeed(forceSync: false).value
        #expect(demoModel.hasSpeedData == true)
        #expect(demoModel.canExpandSpeed == true)
        #expect(demoModel.visibleSpeedModels.count == 6)

        demoModel.speedExpanded = true
        #expect(demoModel.visibleSpeedModels.count == 8)

        let firstID = demoModel.visibleSpeedModels[0].id
        demoModel.toggleSpeedModelDetail(firstID)
        #expect(demoModel.expandedSpeedModelID == firstID)
        #expect(demoModel.expandedSpeedDailyRowCount == 7)

        demoModel.close()
        #expect(demoModel.speedExpanded == false)
        #expect(demoModel.expandedSpeedModelID == nil)
    }

    @Test("HeadroomModel uses fast no-sync paint then respects sync TTL unless forced")
    @MainActor
    func twoPhaseAndTTLRefresh() async {
        let env = CountingSpeedEnvironment()
        let model = HeadroomModel(client: DemoQuotaClient(), speed: env, store: InMemoryPreferencesStore())

        // Initial load: calls fast no-sync once, then background sync once.
        await model.refreshSpeed(forceSync: false).value
        #expect(env.noSyncCalls == 1)
        #expect(env.syncCalls == 1)
        #expect(model.hasSpeedData == true)

        // Re-opening within TTL skips both no-sync (already populated) and sync.
        await model.refreshSpeed(forceSync: false).value
        #expect(env.noSyncCalls == 1)
        #expect(env.syncCalls == 1)

        // Force sync (⌘R) bypasses TTL and runs incremental sync.
        await model.refreshSpeed(forceSync: true).value
        #expect(env.noSyncCalls == 1)
        #expect(env.syncCalls == 2)
    }
}

private final class CountingSpeedEnvironment: SpeedEnvironment, @unchecked Sendable {
    private let lock = NSLock()
    private var _noSyncCalls = 0
    private var _syncCalls = 0

    var noSyncCalls: Int {
        lock.lock()
        defer { lock.unlock() }
        return _noSyncCalls
    }

    var syncCalls: Int {
        lock.lock()
        defer { lock.unlock() }
        return _syncCalls
    }

    func isSpeedToolAvailable() -> Bool { true }

    func collectSpeed(allowSync: Bool) async -> SpeedSnapshot? {
        recordCall(allowSync: allowSync)
        return SpeedSnapshot(
            sinceDay: "2026-12-01",
            totalSteps: 500,
            models: [
                ModelSpeedSummary(
                    harness: "agy",
                    model: "gemini-4-neon-high",
                    overall: SpeedRateMetrics(steps: 500, decodeTokS: 180, method: .ols, ttftSec: 4.5),
                    latestDecodeTokS: allowSync ? 185 : 180
                ),
            ],
            collectedAt: DemoData.referenceNow
        )
    }

    private func recordCall(allowSync: Bool) {
        lock.withLock {
            if allowSync {
                _syncCalls += 1
            } else {
                _noSyncCalls += 1
            }
        }
    }
}
