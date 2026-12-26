import SwiftUI
import UIKit
import UserNotifications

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

@MainActor
final class EntryNotifier: NSObject, ObservableObject, UNUserNotificationCenterDelegate {
    private let center = UNUserNotificationCenter.current()
    private let identifier = "btc-wave-entry-1min"
    private var scheduledNextAt: Double?
    private var scheduledPreview: String?
    private var authorized = false
    private var prepared = false

    override init() {
        super.init()
        center.delegate = self
    }

    func prepare() async {
        guard !prepared else { return }
        prepared = true
        let settings = await center.notificationSettings()
        switch settings.authorizationStatus {
        case .notDetermined:
            authorized = (try? await center.requestAuthorization(options: [.alert, .sound])) ?? false
        case .authorized, .provisional, .ephemeral:
            authorized = true
        default:
            authorized = false
        }
    }

    func update(nextAt: Double?, preview: String?) {
        let side = preview == "up" ? "看涨" : preview == "down" ? "看跌" : nil
        guard authorized, let nextAt, let side, nextAt > Date().timeIntervalSince1970 else {
            clearPending()
            return
        }
        let now = Date().timeIntervalSince1970
        if scheduledNextAt != nextAt {
            clearPending()
            scheduledNextAt = nil
            scheduledPreview = nil
        }
        let delay = nextAt - 60 - now
        guard delay > 1 else { return }
        guard scheduledNextAt != nextAt || scheduledPreview != preview else { return }
        scheduledNextAt = nextAt
        scheduledPreview = side
        clearPending()

        let content = UNMutableNotificationContent()
        content.title = "币安逐笔模拟 · 1 分钟后入场"
        content.body = "方向预览：\(side) · 预计 \(beijingTime(nextAt))（北京时间）"
        content.sound = .default
        let trigger = UNTimeIntervalNotificationTrigger(timeInterval: delay, repeats: false)
        let request = UNNotificationRequest(identifier: identifier, content: content, trigger: trigger)
        center.add(request) { _ in }
    }

    private func clearPending() {
        center.removePendingNotificationRequests(withIdentifiers: [identifier])
    }

    nonisolated func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        willPresent notification: UNNotification
    ) async -> UNNotificationPresentationOptions {
        [.banner, .sound]
    }

    private func beijingTime(_ at: Double) -> String {
        let style = Date.FormatStyle(timeZone: TimeZone(secondsFromGMT: 8 * 3600) ?? .gmt)
            .hour(.twoDigits(amPM: .omitted)).minute(.twoDigits).second(.twoDigits)
        return Date(timeIntervalSince1970: at).formatted(style)
    }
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
    @StateObject private var entryNotifier = EntryNotifier()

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
            await entryNotifier.prepare()
            scheduleEntryAlert()
        }
        .onChange(of: market.walk?.binanceWave?.sequence?.nextAt) { _, _ in
            scheduleEntryAlert()
        }
        .onChange(of: market.walk?.binanceWave?.sequence?.preview) { _, _ in
            scheduleEntryAlert()
        }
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

    private func scheduleEntryAlert() {
        let series = market.walk?.binanceWave?.sequence
        entryNotifier.update(nextAt: series?.nextAt, preview: series?.preview)
    }

    @ViewBuilder
    private var eventPage: some View {
        switch eventTab {
        case .signals:
            content {
                if let panel = market.walk?.binanceWave {
                    waveCard(panel)
                    if let series = panel.sequence { recentCallsCard(series) }
                }
                binanceCard(market.walk?.binance)
                tapeCard(market.walk?.gateTwap)
            }
        case .gate:
            GateReviewView(server: server)
        case .validation:
            content {
                if let score = market.walk?.binanceWave?.waveReview {
                    card {
                        Text(l("币安波浪 · 前瞻验证")).font(.headline)
                        HStack {
                            metric(l("波浪命中"), value: scoreLine(score))
                            metric(l("95% 下限"), value: rate(score.lower))
                        }
                        Text(l("仅统计开盘前锁定的方向，按指数判定。")).font(.caption).foregroundStyle(Palette.detail)
                    }
                }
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

    private func waveLabel(_ side: String?, _ reason: String?) -> String {
        if side == "up" { return "▲ " + l("看涨") }
        if side == "down" { return "▼ " + l("看跌") }
        let labels = ["mixed":"方向分歧", "invalid":"结构失效", "structure":"等待调整浪",
                      "location":"未到区间极值", "volatility":"波动异常", "news":"新闻避让", "news_unknown":"新闻源未同步",
                      "us_open":"美股开盘避让", "cooldown":"连续失误冷却", "stale":"缺有效快照",
                      "boundary":"缺开盘指数"]
        guard let key = labels[reason ?? ""] else { return l("观望") }
        return l(key)
    }

    private func waveColor(_ side: String?) -> Color {
        side == "up" ? Palette.mint : side == "down" ? Palette.rose : Palette.amber
    }

    @ViewBuilder
    private func intervalSummary(_ s: WalkState.WavePanel.Series, now: Double, online: Bool) -> some View {
        let call = s.nextAt > now ? s.current : nil
        let side = call?.side ?? (online && s.nextAt > now ? s.preview : nil)
        HStack {
            metric(call == nil ? l("预测预览") : l("模拟方向"),
                   value: side == nil ? "—" : waveLabel(side,nil), color: waveColor(side))
            metric(l("下次模拟入场"), value: s.nextAt > now ? clock(s.nextAt) : "—", color: Palette.amber)
        }
        if let call {
            HStack {
                metric(l("模拟入场"), value: clock(call.start) + " · " + money(call.entry))
                metric(l("到期时间"), value: clock(call.end))
            }
            if let reason = call.caution {
                Text(l("仅模拟") + " · " + waveLabel(nil,reason))
                    .font(.caption).foregroundStyle(Palette.amber)
            }
        }
        Text(l("逐笔命中率") + "  " + rate(s.accuracy) + "  (\(s.hits)/\(s.samples))")
            .font(.subheadline.bold().monospacedDigit())
    }

    private func recentCallsCard(_ s: WalkState.WavePanel.Series) -> some View {
        TimelineView(.periodic(from: .now, by: 1)) { context in
            let now = context.date.timeIntervalSince1970
            card {
                HStack(alignment: .firstTextBaseline) {
                    VStack(alignment: .leading, spacing: 4) {
                        Text(l("最近模拟记录")).font(.headline)
                        Text(l("逐笔命中率") + "  " + rate(s.accuracy) + "  (\(s.hits)/\(s.samples))")
                            .font(.subheadline.bold().monospacedDigit())
                            .foregroundStyle(s.samples > 0 ? Palette.amber : Palette.detail)
                    }
                    Spacer()
                    Text("\(min(s.rows.count, 12))")
                        .font(.headline.monospacedDigit())
                        .foregroundStyle(Palette.detail)
                }
                if s.rows.isEmpty {
                    Text(l("暂无记录")).font(.subheadline).foregroundStyle(Palette.detail)
                } else {
                    ForEach(Array(s.rows.prefix(12).enumerated()), id: \.element.id) { index, row in
                        VStack(alignment: .leading, spacing: 5) {
                            HStack(alignment: .firstTextBaseline) {
                                Text(clock(row.start) + " → " + clock(row.end))
                                    .font(.subheadline.bold().monospacedDigit())
                                Spacer()
                                Text(waveLabel(row.side, nil))
                                    .font(.subheadline.bold())
                                    .foregroundStyle(waveColor(row.side))
                            }
                            HStack(alignment: .firstTextBaseline) {
                                Text(l("模拟入场") + " " + money(row.entry) + " → " + (row.settle.map(money) ?? "—"))
                                    .font(.caption.monospacedDigit())
                                Spacer()
                                Text(intervalResult(row, now: now))
                                    .font(.caption.bold())
                                    .foregroundStyle(row.hit == 1 ? Palette.mint : row.hit == 0 ? Palette.rose : Palette.detail)
                                Text(rate(row.accuracy))
                                    .font(.caption.monospacedDigit())
                                    .foregroundStyle(Palette.detail)
                            }
                            if let caution = row.caution {
                                Text(l("仅模拟") + " · " + waveLabel(nil, caution))
                                    .font(.caption).foregroundStyle(Palette.amber)
                            }
                        }
                        if index < min(s.rows.count, 12) - 1 { Divider().opacity(0.45) }
                    }
                }
                Text(l("缺入场") + " \(s.skipped) · " + l("缺结算") + " \(s.missing)")
                    .font(.caption).foregroundStyle(Palette.detail)
            }
        }
    }

    private func intervalResult(_ row: WalkState.WavePanel.Series.Call, now: Double) -> String {
        if let hit = row.hit { return hit == 1 ? l("命中") : l("未命中") }
        if row.actual == "tie" { return l("平局") }
        return now >= row.end+1 ? l("缺结算") : l("待到期")
    }

    private func waveCard(_ panel: WalkState.WavePanel) -> some View {
        TimelineView(.periodic(from: .now, by: 1)) { context in
            let now = context.date.timeIntervalSince1970
            let snap = panel.wave
            let cur = panel.current
            let fresh = market.error == nil && snap.fresh && now - min(snap.at, snap.bookAt) < 6
                && now + 1 >= max(snap.at, snap.bookAt)
            let indexTime = cur?.currentAt ?? 0
            let online = cur?.fresh == true && now - indexTime < 6 && now + 1 >= indexTime
                && now < (cur?.end ?? 0) && market.error == nil
            let deadline = panel.sequence?.current?.end ?? cur?.end ?? 0
            let remain = Int(ceil(min(600, max(0, deadline - now))))
            card {
                HStack {
                    Text(l("币安波浪 · BTC 10 分钟")).font(.headline)
                    Spacer()
                    Text(online ? String(format: "%02d:%02d", remain/60, remain%60) : "--:--")
                        .font(.headline.monospacedDigit()).foregroundStyle(Palette.amber)
                }
                ProgressView(value: online ? Double(600-remain)/600 : 0).tint(Palette.amber)
                HStack {
                    metric(l("当前指数"), value: online ? cur?.current.map(money) ?? "—" : "—")
                    metric(l("开盘指数"), value: cur?.entry.map(money) ?? "—")
                }
                if let series = panel.sequence {
                    intervalSummary(series, now: now, online: online)
                } else {
                    Text(l("等待信号台更新")).foregroundStyle(Palette.detail)
                }
                if let series = panel.sequence, let preview = series.preview,
                   series.nextAt > now, series.nextAt - now <= 60 {
                    HStack(spacing: 6) {
                        Image(systemName: "bell.fill")
                        Text(l("下次模拟入场") + " · " + l("1 分钟后") + " · " + waveLabel(preview, nil))
                        Spacer()
                        Text(clock(series.nextAt))
                    }
                    .font(.subheadline.bold())
                    .foregroundStyle(Palette.amber)
                    .padding(10)
                    .background(Palette.amber.opacity(0.12), in: RoundedRectangle(cornerRadius: 10))
                }
                if fresh { waveIndicators(snap) }
                else { Text(l("等待信号台更新")).font(.caption).foregroundStyle(Palette.detail) }
                Text(l("波浪命中") + "  " + scoreLine(panel.waveReview))
                    .font(.subheadline.monospacedDigit())
                Text(l("只在近 30 分钟区间底部 20% 做多、顶部 20% 做空；未到极值不发布。"))
                    .font(.caption).foregroundStyle(Palette.detail)
                Text(l("同向数不代表胜率。仅供指数研究。")).font(.caption).foregroundStyle(Palette.detail)
            }
        }
    }

    @ViewBuilder
    private func waveIndicators(_ snap: WalkState.WavePanel.Snapshot) -> some View {
        if let w = snap.wave {
            HStack {
                let trend = w.trend == 0 ? "" : w.trend > 0 ? "↗ " : "↘ "
                Text(trend + l("候选浪") + " " + w.stage).foregroundStyle(w.failure ? Palette.rose : Palette.blue)
                Spacer()
                Text(l("同向指标") + " " + String(snap.count ?? 0) + "/8")
            }.font(.subheadline.bold())
        }
        Text(l("现货") + " " + (snap.price.map(money) ?? "—") + "  ·  1m   EMA 7/25   EWO")
            .font(.caption.monospacedDigit()).foregroundStyle(Palette.detail)
        waveChart(snap.bars)
        disclosure(l("指标与盘口")) {
            HStack {
                metric("RSI 6 / 14", value: (snap.rsi6.map(money) ?? "—") + " / " + (snap.rsi14.map(money) ?? "—"))
                metric("EWO", value: snap.ewo.map(money) ?? "—")
            }
            HStack {
                metric("MACD", value: snap.macd.map(money) ?? "—")
                metric("CVD 10m · USDT", value: snap.cvd.map(money) ?? "—")
            }
            HStack {
                metric(l("区间位置"), value: snap.loc.map { String(format: "%.1f%%", $0 * 100) } ?? "—")
                metric("ATR 14", value: snap.atr.map(money) ?? "—")
                metric("Fib", value: snap.fib.map(money) ?? "—")
            }
            if let depth = snap.depth {
                Text(l("前 20 档买量") + " " + rate(depth.buy)).font(.caption)
                ProgressView(value: depth.buy).tint(Palette.mint)
            }
        }
    }

    private func waveChart(_ raw: [[Double?]]) -> some View {
        let bars = raw.filter { $0.count == 9 && !$0.prefix(8).contains(nil) }
        return Canvas { ctx, size in
            guard let low = bars.compactMap({ $0[3] }).min(),
                  let high = bars.compactMap({ $0[2] }).max(), high > low else { return }
            let step = size.width / CGFloat(bars.count)
            let maxOsc = max(0.001, bars.compactMap { $0[8].map(abs) }.max() ?? 0)
            func y(_ v: Double) -> CGFloat { CGFloat((high-v)/(high-low)) * size.height * 0.73 }
            var fast = Path(), slow = Path()
            for (i,b) in bars.enumerated() {
                let x = (CGFloat(i)+0.5)*step
                let color = b[4]! >= b[1]! ? Palette.mint : Palette.rose
                var wick = Path()
                wick.move(to: CGPoint(x:x, y:y(b[2]!)))
                wick.addLine(to: CGPoint(x:x, y:y(b[3]!)))
                ctx.stroke(wick, with: .color(color), lineWidth: 0.8)
                let top = y(max(b[1]!, b[4]!))
                let height = max(1,abs(y(b[1]!)-y(b[4]!)))
                ctx.fill(Path(CGRect(x:x-step*0.34, y:top, width:step*0.68, height:height)), with:.color(color))
                let a = CGPoint(x:x,y:y(b[6]!)), z = CGPoint(x:x,y:y(b[7]!))
                if i == 0 { fast.move(to:a); slow.move(to:z) }
                else { fast.addLine(to:a); slow.addLine(to:z) }
                if let value = b[8] {
                    let h = CGFloat(value/maxOsc)*size.height*0.105
                    let bar = CGRect(x:x-step*0.34, y:size.height*0.89-max(0,h), width:step*0.68, height:abs(h))
                    ctx.fill(Path(bar), with:.color(value >= 0 ? Palette.mint : Palette.rose))
                }
            }
            ctx.stroke(fast,with:.color(Palette.amber))
            ctx.stroke(slow,with:.color(.purple))
        }.frame(height:160).clipped()
    }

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
