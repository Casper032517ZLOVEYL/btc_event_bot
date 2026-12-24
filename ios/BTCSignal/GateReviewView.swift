import SwiftUI

private enum ReviewStage: String, CaseIterable, Identifiable {
    case open, middle
    var id: Self { self }
    
}

private struct Review: Decodable {
    struct Counts: Decodable {
        let hits: Int
        let samples: Int
    }
    struct Row: Decodable, Identifiable {
        let start: Double
        let at: Double
        let method: String
        let kind: String
        let up: Double
        let prediction: String?
        let actual: String?
        let hit: Bool?
        let hits: Int
        let samples: Int

        var id: Double { start }
    }
    struct Opening: Decodable {
        struct Segment: Decodable {
            let eligible: Int
            let samples: Int
            let firstModel: Int
            let firstMarket: Int
            let lateMarket: Int
        }
        let history: Segment
        let trial: Segment
        let trialStart: Double
        let lateWindow: [Int]
    }
    struct Comparison: Decodable {
        let samples: Int
        let modelHits: Int
        let originalHits: Int
    }
    struct Regimes: Decodable {
        let counts: [String: Counts]
        let trend: [String: Counts]
    }
    struct Congestion: Decodable {
        let all: Counts
        let kept: Counts
        let skipped: Counts
        let unknown: Counts
    }

    let page: Int
    let pages: Int
    let rows: [Row]
    let totals: [String: Counts]
    let comparison: Comparison
    let opening: Opening?
    let regimes: Regimes?
    let congestion: Congestion?
    let error: String?
}

struct GateReviewView: View {
    @Environment(\.appStrings) private var l
    private static let beijingClock: DateFormatter = {
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.timeZone = TimeZone(secondsFromGMT: 8 * 3600)
        formatter.dateFormat = "M/d HH:mm:ss"
        return formatter
    }()

    let server: Server?
    @Environment(\.scenePhase) private var phase
    @State private var stage = ReviewStage.open
    @State private var page = 1
    @State private var report: Review?
    @State private var error: String?

    private struct Query: Equatable {
        let server: Server
        let stage: ReviewStage
        let page: Int
    }

    private var activeQuery: Query? {
        guard let server, phase == .active else { return nil }
        return Query(server: server, stage: stage, page: page)
    }

    var body: some View {
        ScrollViewReader { scroll in
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 12) {
                    Picker(l("采样阶段"), selection: $stage) {
                        ForEach(ReviewStage.allCases) { item in Text(item == .open ? l("开盘首分钟") : l("盘中")).tag(item) }
                    }
                    .pickerStyle(.segmented)
                    .id("top")
                    Text(l("采样与轮次时间均为北京时间"))
                        .font(.caption).foregroundStyle(Palette.detail)
                    if let error {
                        Label(l(error), systemImage: "exclamationmark.circle").font(.footnote).foregroundStyle(Palette.amber)
                    }
                    if let report {
                        summary(report)
                        if let opening = report.opening {
                            let window = opening.lateWindow.map(String.init).joined(separator: "–")
                            openingComparison(l("历史同轮对照"), opening.history, window: window)
                            openingComparison(l("前瞻跟踪"), opening.trial, window: window,
                                              subtitle: dateText(opening.trialStart) + l(" 起"))
                        }
                        if let regimes = report.regimes { regimesCard(regimes, congestion: report.congestion) }
                        HStack {
                            Text(l("逐轮结果")).font(.headline)
                            Spacer()
                            pagePicker(report)
                        }
                        if report.rows.isEmpty {
                            Text(l("此阶段暂无 Gate 样本")).foregroundStyle(Palette.detail)
                        }
                        ForEach(report.rows) { row in sampleCard(row) }
                        HStack { Spacer(); pagePicker(report); Spacer() }.padding(.vertical, 4)
                    } else if server == nil {
                        Text(l("请先在连接设置中配对 Mac 信号台。")).foregroundStyle(Palette.detail)
                    } else if error == nil {
                        ProgressView(l("读取 Gate 逐轮结果")).frame(maxWidth: .infinity).padding()
                    }
                }
                .frame(maxWidth: 560)
                .padding(.horizontal, 16)
                .padding(.vertical, 10)
                .frame(maxWidth: .infinity)
            }
            .onChange(of: stage) { _, _ in page = 1 }
            .onChange(of: page) { _, _ in scroll.scrollTo("top") }
        }
        .background(Palette.background.ignoresSafeArea())
        .navigationTitle(l("Gate 逐样本命中率"))
        .navigationBarTitleDisplayMode(.inline)
        .task(id: activeQuery) {
            guard let query = activeQuery else { return }
            await load(query)
        }
    }

    private func load(_ query: Query) async {
        report = nil
        error = nil
        let parameters = [URLQueryItem(name: "stage", value: query.stage.rawValue),
                          URLQueryItem(name: "page", value: String(query.page))]
        while !Task.isCancelled {
            do {
                let result = try await MarketData.get(Review.self, route: "review", server: query.server, query: parameters)
                guard !Task.isCancelled, activeQuery == query else { return }
                report = result
                error = result.error.map { l("Gate 账本更新暂不可用（{}）", $0) }
            } catch {
                guard !Task.isCancelled, activeQuery == query else { return }
                self.error = error.localizedDescription
            }
            try? await Task.sleep(for: .seconds(5))
        }
    }

    private func summary(_ report: Review) -> some View {
        panel {
            Text(l("累计命中率")).font(.headline)
            if stage == .middle, report.comparison.samples > 0 {
                statistic(l("盘中模型"), rate(report.comparison.modelHits, report.comparison.samples))
                statistic(l("同轮原模型"), rate(report.comparison.originalHits, report.comparison.samples))
            } else {
                statistic(l("走步模型"), rate(report.totals["model"]))
            }
            statistic(l("盘口基准"), rate(report.totals["market"]))
        }
    }

    private func openingComparison(_ title: String, _ sample: Review.Opening.Segment,
                                   window: String, subtitle: String? = nil) -> some View {
        panel {
            HStack(alignment: .firstTextBaseline) {
                Text(title).font(.headline)
                Spacer()
                Text(l("已配对 {}/{} 轮", sample.samples, sample.eligible)).font(.caption.monospacedDigit())
                    .foregroundStyle(Palette.detail)
            }
            if let subtitle { Text(subtitle).font(.caption).foregroundStyle(Palette.detail) }
            statistic(l("首条模型"), rate(sample.firstModel, sample.samples))
            statistic(l("首条盘口"), rate(sample.firstMarket, sample.samples))
            statistic(window + l(" 秒盘口"), rate(sample.lateMarket, sample.samples))
        }
    }

    private func regimesCard(_ report: Review.Regimes, congestion: Review.Congestion?) -> some View {
        panel {
            DisclosureGroup(l("盘中行情分组与粘连过滤")) {
                VStack(alignment: .leading, spacing: 8) {
                    statistic(l("单边趋势"), rate(report.counts["trend"]))
                    statistic(l("来回震荡"), rate(report.counts["range"]))
                    statistic(l("混合或低波动"), rate(report.counts["mixed"]))
                    statistic(l("行情不足"), rate(report.counts["unknown"]))
                    Divider()
                    statistic(l("顺势判断"), rate(report.trend["aligned"]))
                    statistic(l("逆势判断"), rate(report.trend["opposed"]))
                    statistic(l("单纯跟随趋势"), rate(report.trend["follow"]))
                    if let congestion {
                        Divider()
                        statistic(l("粘连过滤前"), rate(congestion.all))
                        statistic(l("保留样本"), rate(congestion.kept))
                        statistic(l("被跳过样本"), rate(congestion.skipped))
                        statistic(l("波幅数据不足"), l("{} 轮", congestion.unknown.samples))
                    }
                }
                .padding(.top, 9)
            }
            .font(.subheadline.weight(.semibold))
        }
    }

    private func sampleCard(_ row: Review.Row) -> some View {
        let verdict = row.hit.map { $0 ? l("命中") : l("未命中") } ?? (row.actual == nil ? l("待结算") : "—")
        let tint = row.hit.map { $0 ? Palette.mint : Palette.rose } ?? Palette.detail
        let prediction = row.prediction.map { outcome($0) + " " + percent(max(row.up, 1 - row.up)) } ?? l("均势")
        return panel {
            HStack {
                Text(dateText(row.start)).font(.subheadline.bold().monospacedDigit())
                Spacer()
                Text(verdict).font(.caption.bold()).foregroundStyle(tint)
                    .padding(.horizontal, 8).padding(.vertical, 4)
                    .background(tint.opacity(0.12), in: Capsule())
            }
            statistic(l("采样时间 · ") + method(row), timeText(row.at))
            statistic(l("预测 ") + prediction, l("官方 ") + outcome(row.actual))
            statistic(l("累计命中率"), rate(row.hits, row.samples))
        }
    }

    private func pagePicker(_ report: Review) -> some View {
        HStack(spacing: 12) {
            Button(l("上一页"), systemImage: "chevron.left") { page = report.page - 1 }
                .labelStyle(.iconOnly).disabled(report.page <= 1)
            Text(l("{} / {} 页", report.page, report.pages)).font(.caption.monospacedDigit())
                .foregroundStyle(Palette.detail)
            Button(l("下一页"), systemImage: "chevron.right") { page = report.page + 1 }
                .labelStyle(.iconOnly).disabled(report.page >= report.pages)
        }
        .buttonStyle(.borderless)
    }

    private func panel<Content: View>(@ViewBuilder contents: () -> Content) -> some View {
        VStack(alignment: .leading, spacing: 9, content: contents)
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(14)
            .background(Palette.panel, in: RoundedRectangle(cornerRadius: 14))
            .overlay { RoundedRectangle(cornerRadius: 14).strokeBorder(Palette.border.opacity(0.35)) }
    }

    private func statistic(_ title: String, _ value: String) -> some View {
        HStack {
            Text(title).foregroundStyle(Palette.detail)
            Spacer(minLength: 8)
            Text(value).monospacedDigit().multilineTextAlignment(.trailing)
        }
        .font(.caption)
    }

    private func method(_ row: Review.Row) -> String {
        if row.method == "market" { return l("盘口基准") }
        if stage == .open { return l("走步模型") }
        switch row.kind {
        case "market_blend": return l("盘口组合模型")
        case "time_scaled": return l("时间调整模型")
        case "market": return l("纯盘口")
        case "market_twap": return l("TWAP 修正盘口")
        default: return l("原模型")
        }
    }

    private func outcome(_ side: String?) -> String {
        switch side {
        case "up": return l("涨")
        case "down": return l("跌")
        default: return l("待结算")
        }
    }

    private func rate(_ counts: Review.Counts?) -> String {
        guard let counts else { return "—" }
        return rate(counts.hits, counts.samples)
    }

    private func rate(_ hits: Int, _ samples: Int) -> String {
        guard samples > 0 else { return "—" }
        return percent(Double(hits) / Double(samples)) + "（\(hits)/\(samples)）"
    }

    private func percent(_ fraction: Double) -> String {
        fraction.formatted(.percent.precision(.fractionLength(2)))
    }

    private func dateText(_ timestamp: Double) -> String {
        Self.beijingClock.string(from: Date(timeIntervalSince1970: timestamp))
    }

    private func timeText(_ timestamp: Double) -> String {
        String(dateText(timestamp).split(separator: " ").last ?? "")
    }
}
