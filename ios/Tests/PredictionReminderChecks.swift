import Foundation

@main
enum PredictionReminderChecks {
    static func main() {
        let slot = 1800000000.0
        func preview(_ side: String?, _ delta: Double = 0, online: Bool = true,
                     age: Double = 1, checked: Double? = 0, offset: Double = 0) -> String? {
            let now = slot - 60 + delta
            return PredictionReminder.preview(side, next: slot + offset, notice: checked.map { slot - 60 + $0 },
                                              now: now, tick: now - age, online: online)
        }
        precondition(PredictionReminder.legacy("btc-prediction-minute-210"))
        precondition(PredictionReminder.legacy("btc-wave-entry-1min"))
        precondition(PredictionReminder.legacy("btc-entry-preview-hourly-2"))
        precondition(!PredictionReminder.legacy("btc-entry-preview-1800000000"))
        precondition(!PredictionReminder.legacy("unrelated"))
        precondition(preview("up") == "up")
        precondition(preview("down", 10) == "down")
        precondition(preview(nil) == nil && preview("other") == nil)
        precondition(preview("up", online: false) == nil)
        precondition(preview("up", age: 6) == nil)
        precondition(preview("up", checked: nil) == nil)
        precondition(preview("up", checked: -1) == nil)
        precondition(preview("up", 5, checked: 4) == nil)
        precondition(preview("up", -1) == nil && preview("up", 60) == nil)
        precondition(preview("up", 210, checked: 210, offset: 210) == nil)
        precondition(preview("down", 451, checked: 450, offset: 450) == "down")
        precondition(PredictionReminder.shouldNotify(next: slot, now: slot-59, last: slot-450))
        precondition(!PredictionReminder.shouldNotify(next: slot, now: slot-60, last: slot))
        precondition(!PredictionReminder.shouldNotify(next: slot, now: slot-55, last: 0))
        print("Screened previews only, no stale, late or repeated alerts")
    }
}
