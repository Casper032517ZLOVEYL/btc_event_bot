import Foundation

/// One-minute entry-check alerts. Predictions are recorded every 3.5 minutes;
/// only the 7.5-minute entry grid gets a local reminder.
enum PredictionReminder {
    static let prefix = "btc-entry-preview-"
    static let legacyID = "btc-wave-entry-1min"
    static let zone = TimeZone(secondsFromGMT: 8 * 3600) ?? .gmt

    struct Slot {
        let id: String
        let components: DateComponents
    }

    /// Beijing :00, :07:30, :15:00, :22:30, :30:00, :37:30, :45:00, :52:30.
    /// A minute/second-only repeating calendar trigger fires every hour.
    static let schedule: [Slot] = [(0, 0), (7, 30), (15, 0), (22, 30),
                                   (30, 0), (37, 30), (45, 0), (52, 30)].enumerated().map { index, pair in
        var components = DateComponents()
        components.minute = pair.0
        components.second = pair.1
        components.timeZone = zone
        return Slot(id: prefix + "hourly-" + String(index), components: components)
    }

    static func legacy(_ id: String) -> Bool {
        id == "btc-wave-entry-1min" || id.hasPrefix("btc-prediction-minute-")
            || id.hasPrefix("btc-prediction-hourly-")
    }

    static func preview(_ side: String?, next: Double, notice: Double?, now: Double,
                        tick: Double?, online: Bool) -> String? {
        guard online, let tick, now - tick >= -1, now - tick < 6,
              next.truncatingRemainder(dividingBy: 450) == 0,
              next > now, next - now <= 60,
              let notice, next - notice > 57, next - notice <= 60, notice <= now,
              side == "up" || side == "down" else { return nil }
        return side
    }

    static func shouldNotify(next: Double, now: Double, last: Double) -> Bool {
        next > last && next - now > 55 && next - now <= 60
    }
}
