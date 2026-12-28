import Foundation

// Pass a captured /v1/walk payload from the local test service.
@main
enum ValidationChecks {
    static func main() throws {
        let data = try Data(contentsOf: URL(fileURLWithPath: CommandLine.arguments[1]))
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        let walk = try decoder.decode(WalkState.self, from: data)
        guard let s = walk.binanceWave?.sequence, let v = s.validation, let v22 = s.v22,
              let forecasts = s.predictions, let kronos = walk.kronosShadow
        else { fatalError("Missing validation, V22, Kronos, entries or forecasts") }
        precondition(v.candidate.samples <= v.required && v.candidate.hits <= v.candidate.samples)
        precondition(!v.active || (v.historyPassed && v.completed))
        precondition(v.aligned <= v.total)
        precondition(v22.active && v22.passed)
        precondition(v22.threshold == 0.56 && v22.windowDays == 365)
        precondition(v22.validation?.periods.count == 3)
        precondition(v22.validation?.periods.allSatisfy { $0.arms.v22Primary.samples > 0 } == true)
        guard let m = v22.monitor, let recent = v22.recent, let r = v22.research,
              let entries = v22.entries
        else { fatalError("Missing sampling diagnostics") }
        precondition(m.observed + m.missed == m.expected)
        precondition(m.outside + m.confirmation + m.calibration + m.other + m.unfilled + m.entered == m.observed)
        precondition(r.paired <= r.confirmed && r.confirmed <= r.seen)
        precondition(recent.baseline.samples > 0 && !recent.passed)
        precondition(entries.live.samples + entries.legacy.samples == s.samples)
        precondition(entries.live.hits + entries.legacy.hits == s.hits)
        precondition(entries.liveFrom != nil)
        precondition(kronos.required == 200 && kronos.shadowOnly == true && (kronos.release ?? false) == false)
        print("checked", m.observed, "missed", m.missed, "research", r.seen)
        print("entries", s.samples, "forecasts", forecasts.samples, "aligned", v.aligned,
              "v21active", v.active, "v22active", v22.active, "v22periods", v22.validation?.periods.count ?? 0,
              "v22live", entries.live.samples, "legacy", entries.legacy.samples,
              "kronos", kronos.samples, "/", kronos.required)
    }
}
