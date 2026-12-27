import Foundation

/// One-shot reminders follow the server's screened one-minute preview.
enum PredictionReminder {
    static let prefix = "btc-entry-preview-"
    static let lastKey = "lastScreenedPreviewSlot"
    static func legacy(_ id: String) -> Bool {
        id == "btc-wave-entry-1min" || id.hasPrefix("btc-prediction-minute-")
            || id.hasPrefix("btc-prediction-hourly-") || id.hasPrefix(prefix + "hourly-")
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
