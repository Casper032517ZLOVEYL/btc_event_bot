import Combine
import Foundation
import Security

struct Server: Hashable {
    let baseURL: URL
    let token: String

    init?(address: String, token: String) {
        let address = address.trimmingCharacters(in: .whitespacesAndNewlines)
        let token = token.trimmingCharacters(in: .whitespacesAndNewlines)
        let text = address.contains("://") ? address : "http://" + address
        guard let parts = URLComponents(string: text),
              let scheme = parts.scheme?.lowercased(), ["http", "https"].contains(scheme),
              let host = parts.host, !host.isEmpty, parts.user == nil, parts.password == nil,
              parts.query == nil, parts.fragment == nil, ["", "/"].contains(parts.path),
              let url = parts.url, !token.isEmpty else { return nil }
        self.baseURL = url
        self.token = token
    }

    func request(_ route: String, query: [URLQueryItem] = []) -> URLRequest {
        let url = baseURL.appending(path: "v1").appending(path: route).appending(queryItems: query)
        var request = URLRequest(url: url)
        request.setValue("Bearer " + token, forHTTPHeaderField: "Authorization")
        request.cachePolicy = .reloadIgnoringLocalCacheData
        request.timeoutInterval = 8
        return request
    }

    static func paired(_ link: URL) -> Server? {
        guard link.scheme == "btcwatch", link.host == "connect",
              let fields = URLComponents(url: link, resolvingAgainstBaseURL: false)?.queryItems,
              let address = fields.first(where: { $0.name == "server" })?.value,
              let token = fields.first(where: { $0.name == "token" })?.value else { return nil }
        return Server(address: address, token: token)
    }
}

enum PairingToken {
    private static let key: [String: Any] = [
        kSecClass as String: kSecClassGenericPassword,
        kSecAttrService as String: "com.btcwatch.mobile",
        kSecAttrAccount as String: "dashboard",
    ]

    static func load() -> String {
        var options = key
        options[kSecReturnData as String] = true
        var item: CFTypeRef?
        guard SecItemCopyMatching(options as CFDictionary, &item) == errSecSuccess,
              let data = item as? Data else { return "" }
        return String(decoding: data, as: UTF8.self)
    }

    static func save(_ token: String) {
        let data = Data(token.utf8)
        let updated = SecItemUpdate(key as CFDictionary, [kSecValueData as String: data] as CFDictionary)
        if updated == errSecItemNotFound {
            var entry = key
            entry[kSecValueData as String] = data
            entry[kSecAttrAccessible as String] = kSecAttrAccessibleWhenUnlockedThisDeviceOnly
            SecItemAdd(entry as CFDictionary, nil)
        }
    }
}

struct WalkState: Decodable {
    struct Macro: Decodable {
        struct Source: Decodable, Identifiable {
            let name: String
            let checkedAt: Double?
            let error: String?
            var id: String { name }
        }
        struct Event: Decodable, Identifiable {
            let source: String
            let title: String
            let url: URL
            let publishedAt: Double
            let eligible: Bool
            var id: URL { url }
        }
        struct Score: Decodable {
            let hits: Int
            let brier: Double?
        }
        let sources: [Source]
        let events: [Event]
        let paired: Int
        let pending: Int
        let eventCount: Int
        let stats: [String: Score]
    }

    struct Forecast: Decodable {
        let side: String
        let confidence, validUntil, end: Double
    }
    struct Twap: Decodable {
        let forecast: Forecast?
        let start, end: Double
        let at, expiresAt, price, target, gap, change15, change30, since: Double?
        let reason: String
        let eventId, direction: String?
    }

    struct WavePanel: Decodable {
        struct Round: Decodable {
            let current, currentAt, entry: Double?
            let end: Double
            let fresh: Bool?
            let waveSide, waveReason: String?
        }
        struct Snapshot: Decodable {
            struct Stage: Decodable {
                let stage: String
                let trend: Int
                let failure: Bool
                let invalid: Double?
            }
            struct Depth: Decodable {
                let buy, spread: Double
            }
            let at, bookAt: Double
            let fresh: Bool
            let price, ewo, rsi6, rsi14, macd, cvd, atr, fib, loc: Double?
            let wave: Stage?
            let depth: Depth?
            let side, reason: String?
            let count, bias, rawBias: Int?
            let bars: [[Double?]]
        }
        let current: Round?
        let wave: Snapshot
        struct Series: Decodable {
            struct Call: Decodable, Identifiable {
                let start, end, entry: Double
                let side, method: String
                let settle, accuracy: Double?
                let actual, caution: String?
                let hit: Int?
                var id: Double { start }
            }
            struct Predictions: Decodable {
                struct Paired: Decodable {
                    let baseline, candidate: Binance.Score
                }
                let current: Call?
                let preview: String?
                let rows: [Call]
                let accuracy: Double?
                let hits, samples, skipped, missing: Int
                let ties: Int?
                let paired: Paired
                let nextAt: Double?
            }
            struct Strategy: Decodable {
                let regime, side: String?
                let paused, leftZone: Bool
                let samples, streak: Int
                let probability, ev: Double?
                let threshold: Double?
                let windowDays: Int?
            }
            struct V22: Decodable {
                struct Result: Decodable {
                    let samples, hits: Int
                    let accuracy: Double?
                    let net, loss, drawdown, stress: Double
                }
                struct Monitor: Decodable {
                    let first, last: Double
                    let expected, observed, missed, entered, outside, confirmation: Int
                    let calibration, other, unfilled: Int
                    let results: Result
                }
                struct Recent: Decodable {
                    let baseline, candidate: Result
                    let confirmed: Int
                    let passed: Bool
                }
                struct Research: Decodable {
                    let seen, confirmed, paired: Int
                    let brier: [Double]?
                }
                struct Entries: Decodable {
                    let live, legacy: Result
                    let liveFrom: Double?
                }
                let monitor: Monitor?
                let entries: Entries?
                let recent: Recent?
                let research: Research?
                let researchError: String?
                let priorCurrent: Bool?
                struct Arms: Decodable {
                    let original, v21, v22Primary: Result
                }
                struct Period: Decodable {
                    let key, label, settlement: String
                    let arms: Arms
                    let passed: Bool
                }
                struct Audit: Decodable {
                    let passed: Bool
                    let periods: [Period]
                    let limits: [String]
                }
                struct Calibration: Decodable {
                    let rows, liveRows: Int
                    let start, until: Double?
                    let left, quarterStart: Double?
                }
                struct Current: Decodable {
                    let side, cohort, reason: String?
                    let probability: Double?
                    let samples: Int
                    let paused: Bool?
                }
                struct Latest: Decodable {
                    let start, checked: Double
                    let side, cohort, reason: String?
                    let probability: Double?
                    let samples: Int
                }
                let version: String
                let active, passed: Bool
                let threshold: Double
                let windowDays: Int
                let method: String
                let calibration: Calibration?
                let current: Current?
                let latest: Latest?
                let validation: Audit?
            }
            struct Validation: Decodable {
                struct Result: Decodable {
                    let samples, hits: Int
                    let accuracy, lower: Double?
                    let net, drawdown, loss: Double
                }
                struct Check: Decodable {
                    let start, checked: Double
                    let finalBook: Double?
                    let books: Int?
                    let reason, finalReason: String?
                    let entered: Int
                }
                let historyPassed, active, completed: Bool
                let total, aligned, pending, missing, required: Int
                let base, candidate: Result
                let latest: Check?
            }
            let v22: V22?
            let validation: Validation?
            let strategy: Strategy?
            let predictions: Predictions?
            let filtered, legacyUnknown: Int?
            let entryInterval: Int?
            let dailyEntries, dailyCap: Int?
            let nextAt: Double
            let preview: String?
            let noticeAt: Double?
            let current: Call?
            let rows: [Call]
            let groups: [String: Binance.Score]
            let accuracy: Double?
            let hits, samples, skipped, missing: Int
            let ties: Int?
        }
        let sequence: Series?
        let waveReview: Binance.Score
    }

    struct Binance: Decodable {
        let forecast: Forecast?
        struct Score: Decodable {
            let samples, hits: Int
            let accuracy, lower: Double?
        }
        struct Report: Decodable {
            let overall, up, down, forward: Score
            let testStart, testEnd: Double
            let target: Double
            let minimum: Int
            let quantile: Double?
            var threshold: String { target.formatted(.percent.precision(.fractionLength(0))) }
        }
        struct Daily: Decodable {
            struct Entry: Decodable {
                let referenceAt: Double
                let side: String
            }
            let limit: Int
            let entries: [Entry]
        }
        let report: Report?
        let daily: Daily?
        let at, expiresAt, price, change1, change5, referenceAt: Double?
        let direction: String?
        let reason: String

        var trend: String {
            guard let change1, let change5 else { return "—" }
            if change1 > 0 && change5 > 0 { return "走高" }
            if change1 < 0 && change5 < 0 { return "走低" }
            return "分化或持平"
        }
    }

    struct TradeStats: Decodable {
        let trades: Int
        let hits: Int
        let net: Double
        let drawdown: Double
    }
    struct Research: Decodable {
        struct Execution: Decodable {
            let trades: Int
            let hits: Int
            let net: Double
            let drawdown: Double
            let skips: [String: Int]
            let matchedChange: Double?
            var stats: TradeStats { TradeStats(trades: trades, hits: hits, net: net, drawdown: drawdown) }
        }
        struct Audit: Decodable {
            let checked: Int
            let mismatches: Int
            let frozenRulesMatch: Bool?
        }
        struct Stability: Decodable {
            let windows: Int
            let minWindows: Int
            let profitable: Int
            let withoutBest: Double?
            let interval: [Double]?
        }
        struct Probability: Decodable {
            let modelBrier: Double?
            let marketBrier: Double?
        }
        let windows: Int
        let stake: Int
        let execution: [String: Execution]
        let filters: [String: Execution]
        let probability: Probability
        let stability: Stability
        let audit: Audit
    }
    let gateTwap: Twap?
    let binance: Binance?
    let binanceWave: WavePanel?
    struct KronosShadow: Decodable {
        struct Latest: Decodable {
            let start: Double
            let side: String?
            let upProbability, predReturn, inferenceMs: Double?
            let actual: String?
            let hit: Int?
        }
        let version, model, device, status, error: String?
        let samples, hits, required: Int
        let accuracy, lower, brier: Double?
        let pending, ties, total: Int?
        let ready, shadowOnly, release: Bool?
        let latest: Latest?
        let note: String?
        let startedAt: Double?
    }
    let kronosShadow: KronosShadow?
    let updatedAt: Double?
    let research: Research?
    let macro: Macro?

    init(from decoder: Decoder) throws {
        let values = try decoder.container(keyedBy: CodingKeys.self)
        gateTwap = try? values.decode(Twap.self, forKey: .gateTwap)
        binanceWave = try? values.decode(WavePanel.self, forKey: .binanceWave)
        binance = try? values.decode(Binance.self, forKey: .binance)
        kronosShadow = try? values.decode(KronosShadow.self, forKey: .kronosShadow)
        updatedAt = try values.decodeIfPresent(Double.self, forKey: .updatedAt)
        research = try? values.decode(Research.self, forKey: .research)
        // An optional news panel must not prevent the account from loading.
        macro = try? values.decode(Macro.self, forKey: .macro)
    }

    private enum CodingKeys: String, CodingKey {
        case gateTwap, binance, binanceWave, kronosShadow, updatedAt, research, macro
    }
}

@MainActor
final class MarketData: ObservableObject {
    @Published private(set) var walk: WalkState?
    @Published private(set) var error: String?

    func watch(_ server: Server) async {
        walk = nil
        error = nil
        while !Task.isCancelled {
            do {
                let state = try await Self.get(WalkState.self, route: "walk", server: server)
                guard !Task.isCancelled else { return }
                walk = state
                error = nil
            } catch {
                guard !Task.isCancelled else { return }
                self.error = "信号台刷新失败（\(error.localizedDescription)）"
            }
            try? await Task.sleep(for: .seconds(1))
        }
    }

    nonisolated static func get<T: Decodable>(_ type: T.Type, route: String, server: Server,
                                             query: [URLQueryItem] = []) async throws -> T {
        let (data, response) = try await URLSession.shared.data(for: server.request(route, query: query))
        try check(response)
        return try decode(type, from: data)
    }

    private nonisolated static func decode<T: Decodable>(_ type: T.Type, from data: Data) throws -> T {
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        return try decoder.decode(type, from: data)
    }

    private nonisolated static func check(_ response: URLResponse) throws {
        let status = (response as? HTTPURLResponse)?.statusCode
        switch status {
        case 200: return
        case 401: throw ConnectionProblem("配对码无效，请到设置重新连接。")
        case 503: throw ConnectionProblem("手机接口已连接，Mac 信号台暂不可用。")
        default: throw ConnectionProblem("手机接口未返回有效数据。")
        }
    }
}

private struct ConnectionProblem: LocalizedError {
    let errorDescription: String?
    init(_ message: String) { errorDescription = message }
}
