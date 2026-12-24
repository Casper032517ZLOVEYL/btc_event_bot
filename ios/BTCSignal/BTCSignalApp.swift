import SwiftUI
import UIKit

@main
struct BTCSignalApp: App {
    @AppStorage("displayMode") private var displayMode = "dark"
    @AppStorage("appLanguage") private var appLanguage = "zh-Hans"

    var body: some Scene {
        WindowGroup {
            DashboardView()
                .preferredColorScheme(displayMode == "dark" ? .dark : displayMode == "light" ? .light : nil)
                .environment(\.locale, Locale(identifier: appLanguage))
                .environment(\.appStrings, AppStrings(language: appLanguage))
        }
    }
}

struct AppStrings {
    private let catalog: Bundle?

    init(language: String) {
        catalog = Bundle.main.url(forResource: language, withExtension: "lproj").flatMap(Bundle.init(url:))
    }

    func callAsFunction(_ key: String, _ arguments: Any...) -> String {
        let template = catalog?.localizedString(forKey: key, value: key, table: nil) ?? key
        let parts = template.components(separatedBy: "{}")
        guard parts.count == arguments.count + 1 else { return template }
        return zip(parts.dropLast(), arguments).map { $0 + String(describing: $1) }.joined() + (parts.last ?? "")
    }
}

private struct AppStringsKey: EnvironmentKey {
    static let defaultValue = AppStrings(language: "zh-Hans")
}

extension EnvironmentValues {
    var appStrings: AppStrings {
        get { self[AppStringsKey.self] }
        set { self[AppStringsKey.self] = newValue }
    }
}

enum Palette {
    static let background = adaptive(light: (0.93,0.95,0.98), dark:(0.031,0.055,0.11))
    static let panel = adaptive(light: (1,1,1), dark:(0.063,0.098,0.173))
    static let blue = adaptive(light:(0,0.35,0.62), dark:(0.337,0.784,1))
    static let detail = Color(uiColor: .secondaryLabel)
    static let border = adaptive(light:(0.78,0.83,0.91),dark:(0.13,0.19,0.29))
    static let amber = adaptive(light: (0.57, 0.32, 0.02), dark: (1, 0.74, 0.33))
    static let mint = adaptive(light: (0.04, 0.44, 0.29), dark: (0.39, 0.87, 0.72))
    static let rose = adaptive(light: (0.72, 0.12, 0.19), dark: (1, 0.51, 0.51))

    private static func adaptive(light: (CGFloat, CGFloat, CGFloat), dark: (CGFloat, CGFloat, CGFloat)) -> Color {
        Color(uiColor: UIColor { traits in
            let (red, green, blue) = traits.userInterfaceStyle == .dark ? dark : light
            return UIColor(red: red, green: green, blue: blue, alpha: 1)
        })
    }
}

struct DashboardView: View {
    @Environment(\.appStrings) private var l
    private enum Tab { case overview, swaps, trial, events }
    private enum EventTab { case signals, gate, validation }
    @State private var eventTab = EventTab.signals

    @Environment(\.scenePhase) private var phase
    @AppStorage("dashboardAddress") private var address = ""
    @State private var token = PairingToken.load()
    @State private var settings = false
    @State private var selectedTab = Tab.overview
    @StateObject private var market = MarketData()

    private var server: Server? { Server(address: address, token: token) }

    var body: some View {
        TabView(selection: $selectedTab) {
            NavigationStack {
                content {
                    if server == nil {
                        card {
                            Text(l("连接 Mac 信号台")).font(.headline)
                            Text(l("连接同一个 Wi-Fi 后，填写手机接口地址和配对码。"))
                            Button(l("设置连接"), systemImage: "link") { settings = true }
                                .buttonStyle(.bordered)
                        }
                    } else {
                        SwapView(rows: market.walk?.swaps ?? [], connected: market.error == nil && phase == .active,
                                 trial: market.walk?.trial, onSelect: { wallet in
                                selectedTab = wallet ? .trial : .swaps
                            })
                    }
                }
                .navigationTitle(l("监控看板"))
                .navigationBarTitleDisplayMode(.inline)
                .toolbar { settingsButton }
            }
            .tabItem { Label(l("监控看板"), systemImage: "square.grid.2x2.fill") }
            .tag(Tab.overview)

            NavigationStack {
                content {
                    if server == nil {
                        card {
                            Text(l("连接 Mac 信号台")).font(.headline)
                            Text(l("连接同一个 Wi-Fi 后，填写手机接口地址和配对码。"))
                            Button(l("设置连接"), systemImage: "link") { settings = true }
                                .buttonStyle(.bordered)
                        }
                    } else {
                        SwapView(rows: market.walk?.swaps ?? [], connected: market.error == nil && phase == .active)
                    }
                }
                .navigationTitle(l("OKX 永续"))
                .navigationBarTitleDisplayMode(.inline)
                .toolbar { settingsButton }
            }
            .tabItem { Label(l("OKX 永续"), systemImage: "chart.xyaxis.line") }
            .tag(Tab.swaps)

            NavigationStack {
                content {
                    if let t = market.walk?.trial {
                        TrialWallet(t: t, hourly: market.walk?.hourly)
                    } else {
                        Text(l("等待信号台更新"))
                    }
                }
                .navigationTitle(l("OKX 模拟钱包"))
                .navigationBarTitleDisplayMode(.inline)
                .toolbar { settingsButton }
            }
            .tabItem { Label(l("OKX 模拟钱包"), systemImage: "wallet.bifold") }
            .tag(Tab.trial)

            NavigationStack {
                VStack(spacing: 0) {
                    Picker(l("事件合约"), selection: $eventTab) {
                        Text(l("信号")).tag(EventTab.signals)
                        Text(l("Gate 命中率")).tag(EventTab.gate)
                        Text(l("复盘")).tag(EventTab.validation)
                    }.pickerStyle(.segmented).padding(.horizontal, 16).padding(.vertical, 8)
                    if server == nil {
                        content {
                            card {
                                Text(l("连接 Mac 信号台")).font(.headline)
                                Button(l("设置连接"), systemImage: "link") { settings = true }
                            }
                        }
                    } else {
                        eventPage
                    }
                }
                .background(Palette.background)
                .navigationTitle(l("事件合约"))
                .navigationBarTitleDisplayMode(.inline)
                .toolbar { settingsButton }
            }
            .tabItem { Label(l("事件合约"), systemImage: "waveform.path.ecg") }
            .tag(Tab.events)
        }
        .tint(Palette.mint)
        .sheet(isPresented: $settings) {
            ConnectionSettings(address: address, token: token, connect: save)
        }
        .onOpenURL { if let server = Server.paired($0) { save(server) } }
        .task {
            let env = ProcessInfo.processInfo.environment
            if let url = env["BTC_DASHBOARD_ADDRESS"], let code = env["BTC_DASHBOARD_TOKEN"],
               let config = Server(address: url, token: code) {
                save(config)
            }
            #if DEBUG
            if env["BTC_DASHBOARD_INITIAL_PAGE"] == "trial" { selectedTab = .trial }
            if env["BTC_DASHBOARD_INITIAL_PAGE"] == "signals" { selectedTab = .events }
            if env["BTC_DASHBOARD_INITIAL_PAGE"] == "review" {
                selectedTab = .events
                eventTab = .gate
            }
            #endif
        }
        .task(id: phase == .active ? server : nil) {
            guard phase == .active, let server else { return }
            await market.watch(server)
        }
    }

    @ViewBuilder
    private var eventPage: some View {
        switch eventTab {
        case .signals:
            content {
                binanceCard(market.walk?.binance)
                tapeCard(market.walk?.gateTwap)
            }
        case .gate:
            GateReviewView(server: server)
        case .validation:
            content {
                if let research = market.walk?.research {
                    card { disclosure(l("Gate 成交压力测试与自检")) { researchRows(research) } }
                }
                if let macro = market.walk?.macro { macroCard(macro) }
                else { Text(l("等待信号台更新")).foregroundStyle(Palette.detail) }
            }
        }
    }

    private func save(_ server: Server) {
        address = server.baseURL.absoluteString
        token = server.token
        PairingToken.save(token)
        settings = false
    }

    private var settingsButton: some ToolbarContent {
        ToolbarItem(placement: .topBarTrailing) {
            Button(l("设置"), systemImage: "gearshape") { settings = true }
                .labelStyle(.iconOnly)
        }
    }

    private func content<Content: View>(@ViewBuilder _ body: () -> Content) -> some View {
        ScrollView {
            VStack(spacing: 14) {
                if let error = market.error, server != nil {
                    Label(l(error), systemImage: "wifi.exclamationmark")
                        .font(.footnote)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding(13)
                        .background(Palette.rose.opacity(0.12), in: RoundedRectangle(cornerRadius: 14))
                        .foregroundStyle(Palette.rose)
                }
                body()
            }
            .frame(maxWidth: 560)
            .padding(.horizontal, 16)
            .padding(.vertical, 10)
            .frame(maxWidth: .infinity)
        }
        .background(Palette.background.ignoresSafeArea())
    }

    private func macroCard(_ macro: WalkState.Macro) -> some View {
        card {
            Text(l("宏观事件 · 涨跌预测对照")).font(.headline)
            Text(l("官方结算已配对 {} 轮 · 涉及 {} 条公告 · 待结算 {} 轮", macro.paired, macro.eventCount, macro.pending))
                .font(.footnote).foregroundStyle(Palette.detail)
            ForEach(macro.sources) { source in
                let connected = source.error == nil && source.checkedAt != nil
                HStack {
                    Text(source.name).font(.subheadline)
                    Spacer()
                    status(source.error != nil ? l("源暂不可用") : connected ? l("已检查") : l("等待连接"), active: connected)
                }
            }
            if macro.paired > 0 {
                let methods = [("original", l("原模型")), ("adjusted", l("宏观窗口调整")), ("market", l("仅 Gate 盘口"))]
                ForEach(methods.indices, id: \.self) { index in
                    let (key, title) = methods[index]
                    if let score = macro.stats[key], let brier = score.brier {
                        Text(title + " · \(score.hits)/\(macro.paired) · Brier "
                             + brier.formatted(.number.precision(.fractionLength(4))))
                            .font(.footnote.monospacedDigit())
                    }
                }
            }
            disclosure(l("最近官方公告")) {
                ForEach(macro.events) { event in
                    VStack(alignment: .leading, spacing: 3) {
                        Text(event.source + " · " + dateAndTime(event.publishedAt)
                             + (event.eligible ? l(" · 纳入事件筛选") : ""))
                            .font(.caption2).foregroundStyle(Palette.detail)
                        Link(event.title, destination: event.url).font(.footnote)
                    }
                }
            }
            Text(l("只使用预测前已收到的公告。发布后 30 分钟内，同轮检验宏观窗口调整。"))
                .font(.caption).foregroundStyle(Palette.detail)
        }
    }

    @ViewBuilder
    private func researchRows(_ research: WalkState.Research) -> some View {
        Text(l("{} 个完成窗口 · {} USDT/笔", research.windows, research.stake))
            .font(.caption).foregroundStyle(Palette.detail)
        if let model = research.probability.modelBrier, let market = research.probability.marketBrier {
            Text(l("Brier · 模型 ") + model.formatted(.number.precision(.fractionLength(4)))
                 + l(" / 盘口 ") + market.formatted(.number.precision(.fractionLength(4))))
                .font(.caption).foregroundStyle(Palette.detail)
        }
        let cases = [("at_signal", l("触发报价")), ("next", l("下一份盘口")), ("after_ten", l("第 10–20 秒首份盘口"))]
        let skipLabels = [("missing", l("缺快照")), ("depth", l("深度不足")), ("price", l("报价超限")), ("expired", l("超时"))]
        ForEach(cases.indices, id: \.self) { index in
            let (key, label) = cases[index]
            if let execution = research.execution[key] {
                results(label, execution.stats)
                let skipped = skipLabels.compactMap { reason, name in execution.skips[reason].map { "\(name) \($0)" } }
                if !skipped.isEmpty {
                    Text(skipped.joined(separator: " · ")).font(.caption).foregroundStyle(Palette.detail)
                }
                if key != "at_signal", let change = execution.matchedChange {
                    Text(l("同轮盈亏变化 ") + money(change) + " USDT").font(.caption).foregroundStyle(Palette.detail)
                }
            }
        }
        let audit = research.audit
        let rules = audit.frozenRulesMatch.map { $0 ? l("一致") : l("发现异常") } ?? l("待样本")
        Text(l("未来数据自检 · {} 个时点，差异 {} · 校准结果{}", audit.checked, audit.mismatches, rules))
            .font(.caption).foregroundStyle(Palette.detail)
        let stability = research.stability
        Text(l("延迟约 10 秒 · 盈利窗口 {}/{} · 去掉最佳窗口后 ", stability.profitable, stability.windows)
             + (stability.withoutBest.map { money($0) + " USDT" } ?? "—"))
            .font(.caption).foregroundStyle(Palette.detail)
        if let interval = stability.interval {
            Text(l("窗口重采样 95% 区间 ") + interval.map { money($0) + " USDT" }.joined(separator: l(" 至 ")))
                .font(.caption).foregroundStyle(Palette.detail)
        } else {
            Text(l("窗口重采样待满 {} 个完成窗口", stability.minWindows)).font(.caption).foregroundStyle(Palette.detail)
        }
        Text(l("历史规则对照 · 延迟约 10 秒")).font(.subheadline.bold())
        ForEach(rulesToCompare.indices, id: \.self) { index in
            let (key, label) = rulesToCompare[index]
            if let execution = research.filters[key] { results(label, execution.stats) }
        }
    }

    private var rulesToCompare: [(String, String)] { [("current", l("当前规则")), ("skip_congestion", l("跳过粘连")),
                                  ("avoid_countertrend", l("单边时跳过逆势"))] }

    private func binanceCard(_ event: WalkState.Binance?) -> some View {
        TimelineView(.periodic(from: .now, by: 1)) { context in
            card {
                HStack {
                    Text(l("币安 · BTCUSDT")).font(.headline)
                    Spacer()
                    let filter = event?.report?.quantile.map { l(" · 最强 {}%", String(Int(((1 - $0) * 100).rounded()))) } ?? ""
                    Text(l("10 分钟") + filter).font(.subheadline.bold()).foregroundStyle(Palette.amber)
                }
                if let event {
                    binanceContent(event, now: context.date.timeIntervalSince1970)
                    if let daily = event.daily, market.error == nil {
                        binanceDaily(daily)
                    }
                    if let report = event.report {
                        Divider()
                        HStack {
                            metric(l("历史回放命中率"), value: scoreLine(report.overall))
                            metric(l("95% 下限"), value: rate(report.overall.lower))
                        }
                        disclosure(l("方向验证与入场条件")) {
                            Text(l("看涨 ") + scoreLine(report.up) + l(" · 下限 ") + rate(report.up.lower))
                            Text(l("看跌 ") + scoreLine(report.down) + l(" · 下限 ") + rate(report.down.lower))
                            Text(l("实时验证 ") + scoreLine(report.forward))
                            Text(l("样本外时段 ") + dateAndTime(report.testStart) + l(" 至 ") + dateAndTime(report.testEnd) + l("（北京时间）"))
                            Text(l("校准、历史验证和实时验证的同方向样本各至少 {} 次，且三段命中率的 95% 置信下限均须高于 {}。", report.minimum, report.threshold))
                        }.font(.caption.monospacedDigit()).foregroundStyle(Palette.detail)
                    }
                } else {
                    Text(l("观望 · 等待币安指数")).foregroundStyle(Palette.detail)
                }
                Text(l("短线走势反映过去 1 与 5 分钟的价格变化。指数验证不含实际成交、支付率或收益。"))
                    .font(.caption).foregroundStyle(Palette.detail)
            }
        }
    }

    private func binanceDaily(_ daily: WalkState.Binance.Daily) -> some View {
        VStack(alignment: .leading, spacing: 7) {
            HStack {
                Text(l("今日已发布 · 北京时间"))
                Spacer()
                Text(l("{} / {} 次", daily.entries.count, daily.limit))
                    .foregroundStyle(Palette.amber)
            }.font(.subheadline.bold().monospacedDigit())
            ProgressView(value: Double(daily.entries.count), total: Double(daily.limit))
                .tint(Palette.amber).accessibilityLabel(l("今日入场提示"))
            ForEach(daily.entries, id: \.referenceAt) { entry in
                Text(beijingClock(entry.referenceAt) + (entry.side == "up" ? l(" · 看涨") : l(" · 看跌")))
                    .font(.caption.monospacedDigit()).foregroundStyle(Palette.detail)
            }
        }
    }

    @ViewBuilder
    private func forecast(_ f: WalkState.Forecast?, now: Double, title: String) -> some View {
        if let f, now < f.validUntil, f.confidence > 0.5, f.confidence <= 1, ["up","down"].contains(f.side) {
            VStack(alignment: .leading, spacing: 6) {
                HStack {
                    Text(l(title)).foregroundStyle(Palette.detail)
                    Spacer()
                    Text(l(f.side == "up" ? "偏涨" : "偏跌") + " " + rate(f.confidence)).bold()
                }
                ProgressView(value: f.confidence).tint(Palette.mint)
                Text(l("仅观察 · 预计到期 {} 北京时间", beijingClock(f.end))).foregroundStyle(Palette.detail)
            }.font(.caption.monospacedDigit()).padding(12)
             .background(Palette.detail.opacity(0.08), in: RoundedRectangle(cornerRadius: 10))
        }
    }

    @ViewBuilder
    private func binanceContent(_ event: WalkState.Binance, now: Double) -> some View {
        let fresh = phase == .active && market.error == nil && event.price != nil
            && (event.at ?? .infinity) <= now + 1 && now < (event.expiresAt ?? 0)
        let side = fresh && now < (event.referenceAt ?? 0) ? event.direction : nil
        let idle = event.daily?.entries.isEmpty == false ? l("暂无新入场提示") : l("今日暂无达标机会")
        HStack {
            metric(l("指数价格 · USDT"), value: fresh ? event.price.map(quotePrice) ?? "—" : "—", color: Palette.amber)
            metric(l("短线走势"), value: fresh ? l(event.trend) : "—")
        }
        HStack {
            metric(l("近 1 分钟 · USDT"), value: fresh ? delta(event.change1) : "—")
            metric(l("近 5 分钟 · USDT"), value: fresh ? delta(event.change5) : "—")
        }
        HStack {
            Text(side == "up" ? l("看涨入场提示") : side == "down" ? l("看跌入场提示") : idle)
                .font(.title2.bold()).foregroundStyle(side == "up" ? Palette.mint : side == "down" ? Palette.rose : Color.primary)
            Spacer()
            if let report = event.report {
                Text(l("胜率下限 > ") + report.threshold).font(.caption.bold()).foregroundStyle(Palette.amber)
            }
        }
        forecast(fresh ? event.forecast : nil, now: now, title: "同方向历史校准")
        if let t = event.referenceAt, side != nil {
            Text(l("参考入场 ") + beijingClock(t) + l(" · 北京时间")).font(.subheadline.monospacedDigit())
        } else {
            Text(!fresh && event.at != nil ? l("报价失效，等待新行情") : event.direction == nil ? l(event.reason) : l("参考入场时间已过"))
                .font(.subheadline)
        }
        if fresh, let at = event.at {
            Text(l("指数更新 ") + clock(at) + l(" · {} 秒前", max(0, Int(now - at))))
                .font(.caption.monospacedDigit()).foregroundStyle(Palette.detail)
        }
    }

    private func rate(_ value: Double?) -> String {
        guard let value else { return "—" }
        return value.formatted(.percent.precision(.fractionLength(2)))
    }

    private func scoreLine(_ score: WalkState.Binance.Score) -> String {
        score.samples > 0 ? rate(score.accuracy) + " (\(score.hits)/\(score.samples))" : l("暂无样本")
    }

    private func tapeCard(_ tape: WalkState.Twap?) -> some View {
        TimelineView(.periodic(from: .now, by: 1)) { context in
            card {
                Text(l("Gate · BTC 5 分钟 TWAP")).font(.headline)
                if let tape, tape.start <= context.date.timeIntervalSince1970,
                   context.date.timeIntervalSince1970 < tape.end {
                    tapeContent(tape, now: context.date.timeIntervalSince1970)
                } else {
                    Text(l("观望 · 等待本轮行情")).foregroundStyle(Palette.detail)
                }
                Text(l("盘中两段 15 秒走势、最近两次报价相对目标价的位置与模型方向一致，且校准概率至少 55% 才提示。仅供观察，未验证收益。"))
                    .font(.caption).foregroundStyle(Palette.detail)
            }
        }
    }

    @ViewBuilder
    private func tapeContent(_ tape: WalkState.Twap, now: Double) -> some View {
        let fresh = phase == .active && market.error == nil && (tape.at ?? .infinity) <= now
            && now < (tape.expiresAt ?? 0) && tape.price != nil && tape.target != nil
        let closing = now >= tape.end - 60
        let bias = fresh && !closing && (tape.at ?? 0) >= tape.start + 60 ? tape.direction : nil
        let left = max(0, Int(ceil(tape.end - now)))
        HStack {
            Text(clock(tape.start) + " – " + clock(tape.end)).foregroundStyle(Palette.detail)
            Spacer()
            Text(String(format: l("剩余 %d:%02d"), left / 60, left % 60)).foregroundStyle(Palette.amber)
        }.font(.subheadline.monospacedDigit())
        ProgressView(value: 300 - Double(left), total: 300).tint(Palette.amber)
        HStack {
            metric(l("当前 TWAP · USD"), value: fresh ? tape.price.map(quotePrice) ?? "—" : "—", color: Palette.amber)
            metric(l("目标价 · USD"), value: fresh ? tape.target.map(quotePrice) ?? "—" : "—")
        }
        HStack {
            metric(l("距目标"), value: fresh ? delta(tape.gap) : "—")
            metric(l("近 15 秒"), value: fresh ? delta(tape.change15) : "—")
            metric(l("近 30 秒"), value: fresh ? delta(tape.change30) : "—")
        }
        Divider()
        HStack {
            Text(bias == "up" ? l("偏涨") : bias == "down" ? l("偏跌") : l("观望"))
                .font(.title2.bold())
                .foregroundStyle(bias == "up" ? Palette.mint : bias == "down" ? Palette.rose : Color.primary)
            if bias != nil, let since = tape.since {
                Text(l("自 ") + clock(since) + l(" 起")).font(.caption.monospacedDigit()).foregroundStyle(Palette.detail)
            }
        }
        forecast(fresh && !closing ? tape.forecast : nil, now: now, title: "TWAP 模型")
        Text(!fresh && tape.at != nil ? l("报价失效，等待新行情") : closing && fresh ? l("最后 60 秒，仅显示行情") : l(tape.reason))
            .font(.subheadline)
        if fresh, let at = tape.at {
            HStack {
                Text(l("采集 ") + clock(at) + l(" · {} 秒前", String(Int(now - at)))).foregroundStyle(Palette.detail)
                Spacer()
                if let id = tape.eventId, id.range(of: "^[0-9]{1,24}$", options: .regularExpression) != nil,
                   let url = URL(string: "https://www.gate.com/zh/trade-events/btc-updown-5m?eventId=" + id) {
                    Link(l("查看本轮 ↗"), destination: url)
                }
            }.font(.footnote.monospacedDigit())
        }
    }

    private func quotePrice(_ value: Double) -> String {
        value.formatted(.number.locale(Locale(identifier: "en_US")).precision(.fractionLength(2...4)))
    }

    private func delta(_ value: Double?) -> String {
        guard let value else { return "—" }
        return (value > 0 ? "+" : "") + quotePrice(value)
    }

    private func results(_ name: String, _ stats: WalkState.TradeStats) -> some View {
        HStack {
            VStack(alignment: .leading, spacing: 3) {
                Text(name).font(.subheadline.bold())
                Text(l("命中 {}/{} · 回撤 ", stats.hits, stats.trades) + money(stats.drawdown))
                    .font(.caption.monospacedDigit()).foregroundStyle(Palette.detail)
            }
            Spacer()
            Text((stats.net > 0 ? "+" : "") + money(stats.net) + " USDT")
                .font(.subheadline.bold().monospacedDigit())
                .foregroundStyle(stats.net < 0 ? Palette.rose : stats.net > 0 ? Palette.mint : Palette.detail)
        }
    }

    private func status(_ text: String, active: Bool) -> some View {
        let color = active ? Palette.mint : Palette.amber
        return HStack(spacing: 5) {
            Circle().fill(color).frame(width: 5, height: 5).accessibilityHidden(true)
            Text(text).font(.caption.weight(.semibold))
        }
        .foregroundStyle(color)
        .padding(.horizontal, 8).padding(.vertical, 5)
        .background(color.opacity(0.11), in: Capsule())
    }

    private func metric(_ title: String, value: String, color: Color = .primary) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(title).font(.caption).foregroundStyle(Palette.detail)
            Text(value).font(.subheadline.bold().monospacedDigit()).foregroundStyle(color)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private func disclosure<Content: View>(_ title: String, @ViewBuilder content: @escaping () -> Content) -> some View {
        DisclosureGroup {
            VStack(alignment: .leading, spacing: 12, content: content)
                .padding(.top, 10)
        } label: {
            Text(title).font(.subheadline.weight(.semibold)).foregroundStyle(.primary)
        }
    }

    private func card<Content: View>(@ViewBuilder _ content: () -> Content) -> some View {
        VStack(alignment: .leading, spacing: 13, content: content)
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(16)
            .background(Palette.panel, in: RoundedRectangle(cornerRadius: 18))
            .overlay { RoundedRectangle(cornerRadius: 18).strokeBorder(Palette.border.opacity(0.35)) }
    }

    private func money(_ value: Double) -> String {
        value.formatted(.number.locale(Locale(identifier: "en_US")).precision(.fractionLength(2)))
    }

    private func percent(_ value: Double) -> String { value.formatted(.percent.precision(.fractionLength(1))) }
    private func clock(_ time: Double) -> String {
        Date(timeIntervalSince1970: time).formatted(.dateTime.hour(.twoDigits(amPM: .omitted)).minute(.twoDigits).second(.twoDigits))
    }

    private func beijingClock(_ time: Double) -> String {
        let style = Date.FormatStyle(timeZone: TimeZone(secondsFromGMT: 8 * 3600) ?? .gmt)
            .hour(.twoDigits(amPM: .omitted)).minute(.twoDigits).second(.twoDigits)
        return Date(timeIntervalSince1970: time).formatted(style)
    }

    private func dateAndTime(_ time: Double) -> String {
        let style = Date.FormatStyle(timeZone: TimeZone(secondsFromGMT: 8 * 3600) ?? .gmt)
            .month(.twoDigits).day(.twoDigits).hour(.twoDigits(amPM: .omitted)).minute(.twoDigits)
        return Date(timeIntervalSince1970: time).formatted(style)
    }
}

private struct ConnectionSettings: View {
    @Environment(\.appStrings) private var l
    @Environment(\.dismiss) private var dismiss
    @AppStorage("displayMode") private var displayMode = "dark"
    @AppStorage("appLanguage") private var appLanguage = "zh-Hans"
    @State var address: String
    @State var token: String
    let connect: (Server) -> Void

    var body: some View {
        NavigationStack {
            Form {
                Section(l("外观与语言")) {
                    Picker(l("显示模式"), selection: $displayMode) {
                        Text(l("跟随系统")).tag("system")
                        Text(l("浅色")).tag("light")
                        Text(l("深色")).tag("dark")
                    }
                    Picker(l("语言"), selection: $appLanguage) {
                        Text(verbatim: "简体中文").tag("zh-Hans")
                        Text(verbatim: "English").tag("en")
                        Text(verbatim: "日本語").tag("ja")
                        Text(verbatim: "한국어").tag("ko")
                    }
                }
                Section(l("Mac 信号台")) {
                    TextField(l("http://Mac 的内网地址:18766"), text: $address)
                        .autocorrectionDisabled().textInputAutocapitalization(.never).keyboardType(.URL)
                    SecureField(l("配对码"), text: $token)
                        .autocorrectionDisabled().textInputAutocapitalization(.never)
                }
                Section {
                    Button(l("连接")) {
                        if let server = Server(address: address, token: token) { connect(server) }
                    }
                    .disabled(Server(address: address, token: token) == nil)
                }
                Section {
                    Text(l("同一 Wi-Fi 下使用 Mac 的内网地址。首次连接时，请允许访问本地网络。"))
                }
            }
            .navigationTitle(l("设置"))
            .navigationBarTitleDisplayMode(.inline)
            .toolbar { ToolbarItem(placement: .cancellationAction) { Button(l("关闭")) { dismiss() } } }
        }
    }
}
