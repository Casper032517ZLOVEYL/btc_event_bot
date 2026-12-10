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

struct GateState: Decodable {
    struct Report: Decodable {
        struct Stage: Decodable {
            struct Direction: Decodable {
                struct Calibration: Decodable { let samples: Int }
                let hits: Int
                let samples: Int
                let netUsdt: Double
                let qualified: Bool
                let calibration: Calibration
            }
            let ready: Bool
            let rounds: Int
            let hits: Int?
            let validationRounds: Int?
            let directions: [String: Direction]?
        }
        let minDirectionSamples: Int
        let stages: [String: Stage]
    }

    let settled: Int
    let report: Report?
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

    struct Paper: Decodable {
        struct Stats: Decodable {
            let trades: Int
            let hits: Int
            let net: Double
            let profit: Double
            let loss: Double
            let drawdownRate: Double
        }
        struct Entry: Decodable, Identifiable {
            let start: Double
            let at: Double
            let side: String
            let net: Double?
            let cost: String
            let topup: String
            var id: Double { start }
        }
        struct Transfer: Decodable, Identifiable {
            let id: Int
            let at: Double
            let amount: Double
            let reason: String
        }
        let stake: Int
        let minStake: Int?
        let maxStake: Int?
        let entries: Int
        let pending: Int
        let missed: Int
        let equity: Double
        let cash: Double
        let walletCap: Int?
        let funds: Double?
        let totalEquity: Double?
        let transfers: [Transfer]?
        let entryStatus: String?
        let checkedAt: Double?
        let topups: Double
        let topupCount: Int
        let stats: Stats
        let recent: [Entry]
    }

    struct TradeStats: Decodable {
        let trades: Int
        let hits: Int
        let net: Double
        let drawdown: Double
    }
    struct Settled: Decodable {
        let trades: Int
        let hits: Int
        let net: Double
        let drawdown: Double
        let rechecks: TradeStats?
        var first: TradeStats { TradeStats(trades: trades, hits: hits, net: net, drawdown: drawdown) }
    }
    struct Active: Decodable {
        let end: Double
        let paired: Int
        let quoted: Int
        let provisional: TradeStats?
        let rechecks: TradeStats?
        let status: String?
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
        struct Blind: Decodable {
            let status: String
            let start: Double?
            let targetRounds: Int
            let elapsed: Int?
            let paired: Int?
            let pending: Int?
            let missing: Int?
            let selection: String?
            let comparisons: [String: Execution]?
        }
        let windows: Int
        let stake: Int
        let execution: [String: Execution]
        let filters: [String: Execution]
        let probability: Probability
        let stability: Stability
        let audit: Audit
        let blind: Blind
    }
    let paired: Int
    let windows: Int
    let wfe: Double?
    let wfeReason: String?
    let result: Settled?
    let active: Active?
    let roundsWithRechecks: Int?
    let paperLive: Paper?
    let updatedAt: Double?
    let research: Research?
    let macro: Macro?

    init(from decoder: Decoder) throws {
        let values = try decoder.container(keyedBy: CodingKeys.self)
        paired = try values.decode(Int.self, forKey: .paired)
        windows = try values.decode(Int.self, forKey: .windows)
        wfe = try values.decodeIfPresent(Double.self, forKey: .wfe)
        wfeReason = try values.decodeIfPresent(String.self, forKey: .wfeReason)
        result = try values.decodeIfPresent(Settled.self, forKey: .result)
        active = try values.decodeIfPresent(Active.self, forKey: .active)
        roundsWithRechecks = try values.decodeIfPresent(Int.self, forKey: .roundsWithRechecks)
        paperLive = try values.decodeIfPresent(Paper.self, forKey: .paperLive)
        updatedAt = try values.decodeIfPresent(Double.self, forKey: .updatedAt)
        research = try values.decodeIfPresent(Research.self, forKey: .research)
        // An optional news panel must not prevent the account from loading.
        macro = try? values.decode(Macro.self, forKey: .macro)
    }

    private enum CodingKeys: String, CodingKey {
        case paired, windows, wfe, wfeReason, result, active, roundsWithRechecks, paperLive, updatedAt, research, macro
    }
}

@MainActor
final class MarketData: ObservableObject {
    @Published private(set) var gate: GateState?
    @Published private(set) var walk: WalkState?
    @Published private(set) var error: String?

    func watch(_ server: Server) async {
        gate = nil
        walk = nil
        error = nil
        while !Task.isCancelled {
            async let gateResult = Self.get(GateState.self, route: "gate", server: server)
            async let walkResult = Self.get(WalkState.self, route: "walk", server: server)
            var problems: [String] = []
            do {
                let state = try await gateResult
                guard !Task.isCancelled else { return }
                gate = state
            } catch {
                problems.append("Gate 刷新失败（\(error.localizedDescription)）")
            }
            do {
                let state = try await walkResult
                guard !Task.isCancelled else { return }
                walk = state
            } catch {
                problems.append("验证账本刷新失败（\(error.localizedDescription)）")
            }
            guard !Task.isCancelled else { return }
            error = problems.isEmpty ? nil : problems.joined(separator: "\n")
            try? await Task.sleep(for: .seconds(2))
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
