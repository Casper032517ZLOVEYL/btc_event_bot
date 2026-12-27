import Foundation

// Pass a captured /v1/walk payload from the local test service.
@main
enum ValidationChecks {
    static func main() throws {
        let data = try Data(contentsOf: URL(fileURLWithPath: CommandLine.arguments[1]))
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        let walk = try decoder.decode(WalkState.self, from: data)
        guard let s = walk.binanceWave?.sequence, let v = s.validation, let forecasts = s.predictions
        else { fatalError("Missing validation, entries or forecasts") }
        precondition(v.candidate.samples <= v.required && v.candidate.hits <= v.candidate.samples)
        precondition(!v.active || (v.historyPassed && v.completed))
        precondition(v.aligned <= v.total)
        print("entries", s.samples, "forecasts", forecasts.samples, "aligned", v.aligned, "active", v.active)
    }
}
