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
final class PredictionNotifier: NSObject, ObservableObject, UNUserNotificationCenterDelegate {
    private let center = UNUserNotificationCenter.current()
    @Published private(set) var pending = 0
    @Published private(set) var denied = false
    @Published private(set) var quiet = false
    @Published var openSignals = false
    private var revision = 0
    private var ready = false

    override init() {
        super.init()
        center.delegate = self
    }

    func sync(enabled: Bool) async {
        ready = false
        revision += 1
        let current = revision
        let requests = await center.pendingNotificationRequests()
        let legacy = requests.map(\.identifier).filter(PredictionReminder.legacy)
        center.removePendingNotificationRequests(withIdentifiers: legacy)
        var state = await center.notificationSettings()
        if enabled && state.authorizationStatus == .notDetermined && current == revision {
            _ = try? await center.requestAuthorization(options: [.alert, .sound])
            state = await center.notificationSettings()
        }
        guard current == revision else { return }
        denied = state.authorizationStatus == .denied
        quiet = state.authorizationStatus == .provisional || state.alertSetting != .enabled
        let remaining = await center.pendingNotificationRequests()
        guard current == revision else { return }
        pending = remaining.filter { PredictionReminder.legacy($0.identifier) }.count
        ready = enabled && !denied && state.authorizationStatus != .notDetermined
        report()
    }

    func check(_ panel: WalkState.WavePanel, strings l: AppStrings) {
        let now = Date().timeIntervalSince1970
        let defaults = UserDefaults.standard
        guard ready, let s = panel.sequence, let side = panel.validPreview(at: now),
              PredictionReminder.shouldNotify(next: s.nextAt, now: now,
                  last: defaults.double(forKey: PredictionReminder.lastKey)) else { return }
        let content = UNMutableNotificationContent()
        content.title = l("币安 BTC · 模拟入场预览")
        let at = Date(timeIntervalSince1970: s.nextAt)
            .formatted(.dateTime.hour(.twoDigits(amPM: .omitted)).minute(.twoDigits).second(.twoDigits))
        content.body = l(side == "up" ? "看涨" : "看跌") + " · " + at + " · " + l("到点复核")
        content.sound = .default
        content.threadIdentifier = "btc-predictions"
        let id = PredictionReminder.prefix + String(Int(s.nextAt))
        defaults.set(s.nextAt, forKey: PredictionReminder.lastKey)
        center.add(UNNotificationRequest(identifier: id, content: content, trigger: nil)) { error in
            if error != nil {
                let storage = UserDefaults.standard
                if storage.double(forKey: PredictionReminder.lastKey) == s.nextAt {
                    storage.removeObject(forKey: PredictionReminder.lastKey)
                }
            }
        }
    }

    private func report() {
        // Local installation check. No pairing or market information.
        guard let dir = FileManager.default.urls(for: .cachesDirectory, in: .userDomainMask).first,
              let data = try? JSONSerialization.data(withJSONObject: [
                  "pending": pending, "denied": denied, "quiet": quiet,
                  "updated": Int(Date().timeIntervalSince1970)
              ]) else { return }
        try? data.write(to: dir.appendingPathComponent("prediction-reminders.json"), options: .atomic)
    }

    nonisolated func userNotificationCenter(
        _ center: UNUserNotificationCenter, willPresent notification: UNNotification
    ) async -> UNNotificationPresentationOptions {
        [.banner, .sound]
    }

    nonisolated func userNotificationCenter(
        _ center: UNUserNotificationCenter, didReceive response: UNNotificationResponse
    ) async {
        guard response.notification.request.identifier.hasPrefix(PredictionReminder.prefix) else { return }
        await MainActor.run { openSignals = true }
    }
}

extension WalkState.WavePanel {
    func validPreview(at now: Double) -> String? {
        guard let s = sequence, s.entryInterval == 450,
              wave.fresh, now - min(wave.at, wave.bookAt) < 6,
              max(wave.at, wave.bookAt) <= now + 1, now < (current?.end ?? 0) else { return nil }
        return PredictionReminder.preview(s.preview, next: s.nextAt, notice: s.noticeAt, now: now,
                                          tick: current?.currentAt, online: current?.fresh == true)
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
    private enum Tab { case signals, gate, review }

    @Environment(\.scenePhase) private var phase
    @AppStorage("dashboardAddress") private var address = ""
    @State private var token = PairingToken.load()
    @State private var settings = false
    @State private var selectedTab = Tab.signals
    @State private var pageEntries = 1
    @State private var pageForecasts = 1
    @State private var chartEma7 = true
    @State private var chartEma25 = true
    @State private var chartEma99 = true
    @State private var chartBoll = false
    @State private var chartKdj = true
    @StateObject private var market = MarketData()
    @StateObject private var reminders = PredictionNotifier()
    @AppStorage("predictionReminders") private var remindersEnabled = true
    @AppStorage("appLanguage") private var reminderLanguage = "zh-Hans"

    private var server: Server? { Server(address: address, token: token) }

    var body: some View {
        TabView(selection: $selectedTab) {
            NavigationStack {
                signalsPage
                    .navigationTitle(l("事件信号"))
                    .navigationBarTitleDisplayMode(.inline)
                    .toolbar { settingsButton }
            }
            .tabItem { Label(l("信号"), systemImage: "waveform.path.ecg") }
            .tag(Tab.signals)

            NavigationStack {
                gatePage
                    .navigationTitle(l("Gate 命中率"))
                    .navigationBarTitleDisplayMode(.inline)
                    .toolbar { settingsButton }
            }
            .tabItem { Label(l("Gate 命中率"), systemImage: "target") }
            .tag(Tab.gate)

            NavigationStack {
                reviewPage
                    .navigationTitle(l("复盘"))
                    .navigationBarTitleDisplayMode(.inline)
                    .toolbar { settingsButton }
            }
            .tabItem { Label(l("复盘"), systemImage: "clock.arrow.circlepath") }
            .tag(Tab.review)
        }
        .tint(Palette.mint)
        .sheet(isPresented: $settings) {
            ConnectionSettings(reminders: reminders, address: address, token: token, connect: save)
        }
        .onOpenURL { if let server = Server.paired($0) { save(server) } }
        .task(id: ReminderConfig(active: phase == .active, paired: server != nil,
                                 enabled: remindersEnabled, language: reminderLanguage)) {
            guard phase == .active else { return }
            await reminders.sync(enabled: remindersEnabled && server != nil)
            checkPreview()
        }
        .onChange(of: market.walk?.updatedAt) { _, _ in checkPreview() }
        .onChange(of: reminders.openSignals, initial: true) { _, open in
            if open {
                settings = false
                selectedTab = .signals
                reminders.openSignals = false
            }
        }
        .task {
            let env = ProcessInfo.processInfo.environment
            if let url = env["BTC_DASHBOARD_ADDRESS"], let code = env["BTC_DASHBOARD_TOKEN"],
               let config = Server(address: url, token: code) {
                save(config)
            }
            #if DEBUG
            if let initial = env["BTC_DASHBOARD_INITIAL_PAGE"] {
                switch initial {
                case "signals": selectedTab = .signals
                case "gate": selectedTab = .gate
                case "review": selectedTab = .review
                default: break
                }
            }
            #endif
        }
        .task(id: phase == .active ? server : nil) {
            guard phase == .active, let server else { return }
            await market.watch(server)
        }
    }

    private func checkPreview() {
        guard phase == .active, remindersEnabled, server != nil, market.error == nil,
              let panel = market.walk?.binanceWave else { return }
        reminders.check(panel, strings: AppStrings(language: reminderLanguage))
    }

    private struct ReminderConfig: Equatable {
        let active, paired, enabled: Bool
        let language: String
    }

    private var connectPage: some View {
        content {
            card {
                Text(l("连接 Mac 信号台")).font(.headline)
                Text(l("连接同一个 Wi-Fi 后，填写手机接口地址和配对码。"))
                Button(l("设置连接"), systemImage: "link") { settings = true }
                    .buttonStyle(.bordered)
            }
        }
    }

    @ViewBuilder
    private var signalsPage: some View {
        if server == nil {
            connectPage
        } else {
            content {
                if let panel = market.walk?.binanceWave {
                    waveCard(panel)
                    if let series = panel.sequence { recentCallsCard(series) }
                }
                binanceCard(market.walk?.binance)
                if let kronos = market.walk?.kronosShadow { kronosCard(kronos) }
                tapeCard(market.walk?.gateTwap)
            }
        }
    }

    @ViewBuilder
    private var gatePage: some View {
        if server == nil {
            connectPage
        } else {
            GateReviewView(server: server)
        }
    }

    @ViewBuilder
    private var reviewPage: some View {
        if server == nil {
            connectPage
        } else {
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

    private func methodLabel(_ method: String) -> String {
        switch method {
        case "spot_index": return l("现货＋指数")
        case "wave": return l("波浪确认")
        case "votes": return l("指标多数")
        case "index": return l("指数模型")
        case "momentum": return l("指数动量")
        default: return method
        }
    }

    @ViewBuilder
    private func intervalSummary(_ s: WalkState.WavePanel.Series, now: Double, online: Bool) -> some View {
        if let full = s.predictions, let next = full.nextAt, next > now {
            let preview = online ? full.preview : nil
            HStack {
                metric(l("预测预览"), value: preview == nil ? "—" : waveLabel(preview, nil), color: waveColor(preview))
                metric(l("下次预测"), value: beijingClock(next), color: Palette.amber)
            }
        }
        let call = s.current.flatMap { $0.start <= now && now < $0.end ? $0 : nil }
        HStack {
            metric(l("模拟入场"), value: call.map { waveLabel($0.side, nil) } ?? l("等待入场"),
                   color: waveColor(call?.side))
            metric(l("今日入场 / 上限"), value: "\(s.dailyEntries ?? 0) / \(s.dailyCap ?? 25)")
        }
        if let call {
            HStack {
                metric(l("锁定指数"), value: beijingClock(call.start) + " · " + money(call.entry))
                metric(l("到期时间"), value: beijingClock(call.end))
            }
            if let reason = call.caution {
                Text(l("仅模拟") + " · " + waveLabel(nil,reason))
                    .font(.caption).foregroundStyle(Palette.amber)
            }
        }
    }

    private func kronosCard(_ k: WalkState.KronosShadow) -> some View {
        card {
            HStack {
                Text(l("Kronos 方向研究 · 影子中")).font(.headline)
                Spacer()
                Text(l("仅研究 · 未放行")).foregroundStyle(Palette.amber)
            }.font(.caption.bold())
            ProgressView(value: Double(min(k.samples, k.required)), total: Double(max(1, k.required)))
            HStack {
                Text(l("已判定预测 {} / {}", k.samples, k.required))
                Spacer()
                if let accuracy = k.accuracy {
                    Text(rate(accuracy) + " (\(k.hits)/\(k.samples))").foregroundStyle(Palette.amber)
                }
            }
            if let brier = k.brier {
                Text("Brier " + String(format: "%.4f", brier) +
                     (k.lower == nil ? "" : " · " + l("95% 下限") + " " + rate(k.lower)))
            }
            if let latest = k.latest {
                let actual = latest.actual == "up" || latest.actual == "down"
                    ? l("实际") + " " + waveLabel(latest.actual, nil) + (latest.hit == 1 ? " ✓" : " ✗")
                    : (latest.actual == "tie" ? l("平局") : l("待到期"))
                Text(l("目标 {} · {}", beijingClock(latest.start), waveLabel(latest.side, nil)) +
                     " · p=" + rate(latest.upProbability) + " · " + actual)
            } else {
                Text(l("等待首次预测"))
            }
            Text(l("Kronos-small 零样本 · 每 10 分钟整点预测 · 仅研究影子，不参与 V22 入场、提醒、暂停或旧账本。"))
                .font(.caption2)
            if let error = k.error, !error.isEmpty {
                Text(l("记录异常") + " " + error).font(.caption2).foregroundStyle(Palette.rose)
            }
        }.foregroundStyle(Palette.detail)
    }

    @ViewBuilder
    private func recentCallsCard(_ s: WalkState.WavePanel.Series) -> some View {
        ledgerCard(l("符合入场条件"), score: rate(s.accuracy) + "  (\(s.hits)/\(s.samples))",
                   rows: s.rows, missing: s.missing, ties: s.ties, page: $pageEntries) {
            if let info = s.strategy, market.error == nil {
                let names = ["uptrend":"单边上涨", "downtrend":"单边下跌", "wide":"宽幅震荡", "narrow":"窄幅横盘"]
                let risk = info.paused ? l(info.leftZone ? "暂停中，等待新极值" : "暂停中，等待离开原极值区")
                    : l("连续失误") + " \(info.streak) / 3"
                Text(l(names[info.regime ?? ""] ?? "等待行情") + " · " + risk)
                    .foregroundStyle(info.paused ? Palette.rose : Palette.detail)
                if let threshold = info.threshold, let window = info.windowDays {
                    Text(l("先验 {} · {} 笔", info.probability == nil ? "—" : rate(info.probability), "\(info.samples)")
                        + " · " + l("阈值") + " " + rate(threshold) + " · " + l("每季初重估") + " \(window) " + l("天滚动"))
                } else if let probability = info.probability, let ev = info.ev, let side = info.side {
                    Text(waveLabel(side, nil) + " · " + l("历史校准") + " " + rate(probability) + " (\(info.samples)) · " + l("模拟净期望") + " " + rate(ev))
                }
            }
            if let v = s.v22, market.error == nil {
                if let m = v.monitor, m.expected > 0 {
                    Text(l("{} 起 · 模拟入场 {}", ledgerTime(m.first), m.entered))
                        .fontWeight(.semibold)
                    Text(l("预检 {}/{} · 漏采 {}", m.observed, m.expected, m.missed))
                        .foregroundStyle(Palette.detail)
                    if m.results.samples > 0 { Text(v22Score(m.results)) }
                }
                v22View(v)
            }
            Text(l("仅模拟入场 · 含历史规则"))
            Text(l("假设赢时净付 80%，每笔预留 1% 成本。三连错暂停，等待新极值。"))
        }
        if let full = s.predictions {
            ledgerCard(l("每轮预测"), score: rate(full.accuracy) + "  (\(full.hits)/\(full.samples))",
                       rows: full.rows, missing: full.missing, ties: full.ties, page: $pageForecasts) {
                Text(l("缺预测") + " \(full.skipped) · " + l("同轮对照"))
                Text(l("现货＋指数") + " " + scoreLine(full.paired.candidate)).foregroundStyle(Palette.blue)
                Text(l("原指数模型") + " " + scoreLine(full.paired.baseline))
            }
        }
    }

    private func v22Score(_ r: WalkState.WavePanel.Series.V22.Result) -> String {
        guard r.samples > 0 else { return l("暂无样本") }
        return "\(r.hits)/\(r.samples) · " + rate(r.accuracy) + " · " +
            l("净收益 {} · 回撤 {}", money(r.net), money(r.drawdown))
    }

    private func v22Reason(_ code: String?) -> String {
        let labels = ["price":"价格未确认反转", "flow":"量能或主动流不足", "momentum":"动量未转向",
                      "location":"未到区间极值", "narrow":"窄幅横盘", "probability":"概率低于 56% 阈值",
                      "paused":"连续失误冷却", "eligibility":"方向或避让条件未通过", "book":"盘口方向不符",
                      "samples":"分组样本不足", "risk":"持仓或日限额限制"]
        return l(labels[code ?? ""] ?? (code ?? "—"))
    }

    @ViewBuilder
    private func samplingDetail(_ v: WalkState.WavePanel.Series.V22) -> some View {
        if let e = v.entries {
            VStack(alignment: .leading, spacing: 3) {
                Text(l("V22 新规则账本（2026-12-27 12:00 上线后）") + "  " + v22Score(e.live))
                    .foregroundStyle(Palette.blue)
                Text(l("旧账本（上线前，历史基线）") + "  " + v22Score(e.legacy))
                    .foregroundStyle(Palette.detail)
            }
        }
        if let m = v.monitor, m.expected > 0 {
            Text(l("未到极值 {} · 反转未确认 {} · 概率或样本不足 {}", m.outside, m.confirmation, m.calibration))
            Text(l("其他限制 {} · 预检通过但未入场 {}", m.other, m.unfilled))
        }
        if let a = v.recent {
            VStack(alignment: .leading, spacing: 5) {
                Text("2025-01-01 – 2026-12-25 UTC · " + l("分钟线回放 · 每笔 1 模拟单位"))
                Text("V22  " + v22Score(a.baseline) + " · " + l("双倍成本净 {}", money(a.baseline.stress)))
                    .fontWeight(.semibold).foregroundStyle(Palette.amber)
                Text("V23  " + (a.candidate.samples > 0 ? v22Score(a.candidate)
                               : l("{} 次技术确认，0 笔入场", a.confirmed)))
                if !a.passed { Text(l("历史验证未通过，仅做研究")) }
                if v.researchError != nil {
                    Text(l("V23 诊断记录异常")).foregroundStyle(Palette.rose)
                } else if v.priorCurrent == false {
                    Text(l("V23 当季校准不可用"))
                } else if let r = v.research {
                    Text(l("V23 新预检 {} · 技术确认 {} · 概率配对 {}", r.seen, r.confirmed, r.paired))
                    if let b = r.brier, b.count == 2 {
                        Text(l("同轮 Brier（越低越好）") + String(format: "  V22 %.4f / V23 %.4f", b[0], b[1]))
                    }
                }
            }.frame(maxWidth: .infinity, alignment: .leading).padding(8)
                .background(Palette.amber.opacity(0.07), in: RoundedRectangle(cornerRadius: 8))
        }
    }

    private func v22View(_ v: WalkState.WavePanel.Series.V22) -> some View {
        return DisclosureGroup {
            VStack(alignment: .leading, spacing: 6) {
                samplingDetail(v)
                Text(v.method).foregroundStyle(Palette.detail)
                ForEach(v.validation?.periods ?? [], id: \.key) { p in
                    VStack(alignment: .leading, spacing: 2) {
                        Text(p.label + (p.settlement == "现货开盘近似" ? "（现货近似）" : ""))
                            .fontWeight(.semibold)
                        Text(l("原版") + "  " + v22Score(p.arms.original)).foregroundStyle(Palette.detail)
                        Text("V22  " + v22Score(p.arms.v22Primary)).foregroundStyle(Palette.blue)
                    }
                }
                if let c = v.current {
                    Text(l("先验 {} · {} 笔", c.probability == nil ? "—" : rate(c.probability), "\(c.samples)")
                        + (c.reason == nil ? "" : " · " + v22Reason(c.reason))
                        + ((c.cohort ?? "").isEmpty ? "" : " · " + (c.cohort ?? "")))
                }
                if let cal = v.calibration {
                    Text(l("历史归档 {} 条 · 已判定实时极值（含未入场）{} 条", cal.rows, cal.liveRows))
                    if let left = cal.left, let quarter = cal.quarterStart {
                        Text(l("本季训练窗 {} 至 {}", utcDate(left), utcDate(quarter)))
                            .foregroundStyle(Palette.detail)
                    }
                }
                if let latest = v.latest {
                    Text(l("目标 {} · 预检 {}", beijingClock(latest.start), beijingClock(latest.checked)))
                    if let side = latest.side {
                        Text(waveLabel(side, nil) + " · " + (latest.cohort ?? "") + " · " +
                             (latest.probability.map { rate($0) } ?? "—") + " · " + v22Reason(latest.reason))
                    }
                }
                ForEach(v.validation?.limits ?? [], id: \.self) { text in
                    Text("· " + text).font(.caption2).foregroundStyle(Palette.detail)
                }
            }.frame(maxWidth: .infinity, alignment: .leading).padding(.vertical, 6)
        } label: {
            VStack(alignment: .leading, spacing: 3) {
                Text(l("V22 概率筛选") + "  " + (v.active ? l("已启用") : l("未启用")))
                    .fontWeight(.semibold).foregroundStyle(Palette.blue)
                Text(l("每季初重估") + " \(v.windowDays) " + l("天滚动") + " · p≥" + rate(v.threshold) + " · " + l("保留现有风控"))
                    .foregroundStyle(Palette.mint)
            }
        }.tint(Palette.blue).padding(10)
            .background(Palette.blue.opacity(0.07), in: RoundedRectangle(cornerRadius: 9))
    }

    private func ledgerCard<Detail: View>(_ title: String, score: String, rows: [WalkState.WavePanel.Series.Call],
                                           missing: Int, ties: Int?, page: Binding<Int>,
                                           @ViewBuilder detail: () -> Detail) -> some View {
        let pageSize = 10
        let pages = max(1, Int(ceil(Double(rows.count) / Double(pageSize))))
        let current = min(max(1, page.wrappedValue), pages)
        let start = (current - 1) * pageSize
        let visible = Array(rows.dropFirst(start).prefix(pageSize))
        return card {
            ViewThatFits(in: .horizontal) {
                HStack { Text(title).font(.headline); Spacer(); Text(score).fixedSize().foregroundStyle(Palette.amber) }
                VStack(alignment: .leading) { Text(title).font(.headline); Text(score).foregroundStyle(Palette.amber) }
            }.font(.subheadline.bold().monospacedDigit())
            VStack(alignment: .leading, spacing: 4, content: detail)
                .font(.caption.monospacedDigit()).foregroundStyle(Palette.detail)
            if visible.isEmpty {
                Text(l("暂无记录")).font(.subheadline).foregroundStyle(Palette.detail)
            } else {
                TimelineView(.periodic(from: .now, by: 1)) { context in
                    VStack(spacing: 10) {
                        ForEach(visible) { row in
                            Divider().opacity(0.5)
                            ledgerRow(row, now: context.date.timeIntervalSince1970)
                        }
                    }
                }
            }
            HStack {
                Text(l("北京时间") + " · " + l("平局") + " \(ties ?? 0) · " + l("缺结算") + " \(missing)")
                    .foregroundStyle(Palette.detail)
                Spacer()
                if rows.count > pageSize {
                    Text(l("第 {} / {} 页", current, pages)).foregroundStyle(Palette.detail)
                }
            }.font(.caption)
            if rows.count > pageSize {
                HStack(spacing: 5) {
                    pagerButton("‹", target: max(1, current - 1), current: current, pages: pages, page: page)
                    ForEach(pagerNumbers(current, pages), id: \.self) { value in
                        if value == 0 {
                            Text("…").font(.caption2).foregroundStyle(Palette.detail)
                        } else {
                            pagerButton("\(value)", target: value, current: current, pages: pages, page: page)
                        }
                    }
                    pagerButton("›", target: min(pages, current + 1), current: current, pages: pages, page: page)
                    Spacer()
                    Text(l("每页 {} 笔 · 共 {} 笔", pageSize, rows.count))
                        .font(.caption2).foregroundStyle(Palette.detail)
                }
            }
        }
    }

    private func pagerNumbers(_ current: Int, _ pages: Int) -> [Int] {
        var values = Set([1, pages])
        for value in max(1, current - 2)...min(pages, current + 2) { values.insert(value) }
        var out: [Int] = []
        var last = 0
        for value in values.sorted() {
            if value - last > 1 { out.append(0) }
            out.append(value)
            last = value
        }
        return out
    }

    private func pagerButton(_ title: String, target: Int, current: Int, pages: Int,
                             page: Binding<Int>) -> some View {
        let disabled = target == current && (title == "‹" || title == "›")
        return Button {
            page.wrappedValue = target
        } label: {
            Text(title)
                .font(.caption.monospacedDigit().weight(target == current && title != "‹" && title != "›" ? .bold : .regular))
                .foregroundStyle(target == current ? Palette.blue : Palette.detail)
                .frame(minWidth: 24, minHeight: 24)
                .padding(.horizontal, 4)
                .background(target == current ? Palette.blue.opacity(0.12) : Palette.panel, in: RoundedRectangle(cornerRadius: 6))
        }
        .buttonStyle(.plain)
        .disabled(disabled)
        .opacity(disabled ? 0.35 : 1)
    }

    private func ledgerRow(_ row: WalkState.WavePanel.Series.Call, now: Double) -> some View {
        VStack(alignment: .leading, spacing: 5) {
            HStack(alignment: .firstTextBaseline) {
                Text(ledgerTime(row.start))
                Spacer()
                Text(waveLabel(row.side, nil)).foregroundStyle(waveColor(row.side))
                Text(intervalResult(row, now: now))
                    .foregroundStyle(row.hit == 1 ? Palette.mint : row.hit == 0 ? Palette.rose : Palette.detail)
            }.font(.subheadline.bold().monospacedDigit())
            HStack {
                Text(money(row.entry) + " → " + (row.settle.map(money) ?? "—"))
                Spacer()
                Text(beijingClock(row.end))
            }
            HStack {
                Text(methodLabel(row.method))
                Spacer()
                Text(l("累计命中率") + " " + rate(row.accuracy))
            }.foregroundStyle(Palette.detail)
            if let caution = row.caution {
                Text(waveLabel(nil, caution)).foregroundStyle(Palette.amber)
            }
        }.font(.caption.monospacedDigit())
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
            let active = panel.sequence?.current.flatMap { $0.start <= now && now < $0.end ? $0 : nil }
            let deadline = active?.end ?? cur?.end ?? 0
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
                    metric(l(active == nil ? "开盘指数" : "锁定指数"), value: (active?.entry ?? cur?.entry).map(money) ?? "—")
                }
                if let series = panel.sequence {
                    intervalSummary(series, now: now, online: online && fresh)
                } else {
                    Text(l("等待信号台更新")).foregroundStyle(Palette.detail)
                }
                if market.error == nil, let series = panel.sequence, let entrySide = panel.validPreview(at: now) {
                    VStack(alignment: .leading, spacing: 5) {
                        HStack {
                            Label(l("到点复核") + " · " + beijingClock(series.nextAt), systemImage: "clock")
                            Spacer()
                            let seconds = Int(ceil(series.nextAt - now))
                            Text(String(format: "%02d:%02d", seconds / 60, seconds % 60))
                                .monospacedDigit()
                        }
                        Text(l("模拟入场") + " · " + waveLabel(entrySide, nil))
                            .foregroundStyle(waveColor(entrySide))
                    }
                    .font(.subheadline.bold())
                    .foregroundStyle(Palette.amber)
                    .padding(10)
                    .background(Palette.amber.opacity(0.12), in: RoundedRectangle(cornerRadius: 10))
                }
                if fresh { waveIndicators(snap) }
                else { Text(l("等待信号台更新")).font(.caption).foregroundStyle(Palette.detail) }
                Text(l("只在近 30 分钟最高/最低 10% 极值区入场；每日最多 25 次，不足不补单。"))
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
                Text(l("指标同向") + " " + String(snap.count ?? 0) + "/8")
            }.font(.subheadline.bold())
        }
        Text(l("现货") + " " + (snap.price.map(money) ?? "—") + "  ·  1m   EMA / BOLL / KDJ")
            .font(.caption.monospacedDigit()).foregroundStyle(Palette.detail)
        ScrollView(.horizontal, showsIndicators: false) {
            HStack(spacing: 5) {
                indicatorChip("EMA7", isOn: $chartEma7, color: Palette.amber)
                indicatorChip("EMA25", isOn: $chartEma25, color: .purple)
                indicatorChip("EMA99", isOn: $chartEma99, color: Palette.blue)
                indicatorChip("BOLL", isOn: $chartBoll, color: Palette.blue)
                indicatorChip("KDJ", isOn: $chartKdj, color: Palette.rose)
            }
        }
        waveChart(snap.bars, ema7: chartEma7, ema25: chartEma25, ema99: chartEma99,
                  boll: chartBoll, showKdj: chartKdj)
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

    private func indicatorChip(_ title: String, isOn: Binding<Bool>, color: Color) -> some View {
        let on = isOn.wrappedValue
        return Button {
            isOn.wrappedValue.toggle()
        } label: {
            HStack(spacing: 5) {
                Circle().fill(color).frame(width: 6, height: 6)
                Text(title).font(.caption2.bold().monospacedDigit())
            }
            .padding(.horizontal, 7).padding(.vertical, 5)
            .foregroundStyle(on ? Color.primary : Palette.detail)
            .background(on ? color.opacity(0.13) : Color.clear, in: Capsule())
            .overlay(Capsule().strokeBorder(on ? color.opacity(0.55) : Palette.border.opacity(0.55), lineWidth: 0.7))
        }
        .buttonStyle(.plain)
        .accessibilityAddTraits(on ? .isSelected : [])
        .accessibilityLabel(title + (on ? " on" : " off"))
    }

    private func emaSeries(_ values: [Double], _ period: Int) -> [Double] {
        guard let first = values.first else { return [] }
        var out = [first]
        let k = 2.0 / Double(period + 1)
        for value in values.dropFirst() {
            out.append(out[out.count - 1] + k * (value - out[out.count - 1]))
        }
        return out
    }

    private func bollingerSeries(_ values: [Double], period: Int = 20, mult: Double = 2) -> [[Double?]] {
        var out = Array(repeating: [Double?](repeating: nil, count: 3), count: values.count)
        guard values.count >= period else { return out }
        for i in (period - 1)..<values.count {
            let window = values[(i - period + 1)...i]
            let mean = window.reduce(0, +) / Double(period)
            let variance = window.reduce(0) { $0 + ($1 - mean) * ($1 - mean) } / Double(period)
            let sd = variance.squareRoot()
            out[i] = [mean, mean + mult * sd, mean - mult * sd]
        }
        return out
    }

    private func kdjSeries(_ highs: [Double], _ lows: [Double], _ closes: [Double], period: Int = 9) -> (k: [Double?], d: [Double?], j: [Double?]) {
        var k = [Double?](repeating: nil, count: closes.count)
        var d = [Double?](repeating: nil, count: closes.count)
        var j = [Double?](repeating: nil, count: closes.count)
        var pk = 50.0, pd = 50.0
        guard closes.count >= period else { return (k, d, j) }
        for i in (period - 1)..<closes.count {
            let hi = (i - period + 1...i).map { highs[$0] }.max() ?? highs[i]
            let lo = (i - period + 1...i).map { lows[$0] }.min() ?? lows[i]
            let rsv = hi > lo ? (closes[i] - lo) / (hi - lo) * 100 : 50
            pk = (2 * pk + rsv) / 3
            pd = (2 * pd + pk) / 3
            k[i] = pk
            d[i] = pd
            j[i] = 3 * pk - 2 * pd
        }
        return (k, d, j)
    }

    private func waveChart(_ raw: [[Double?]], ema7: Bool, ema25: Bool, ema99: Bool,
                           boll: Bool, showKdj: Bool) -> some View {
        let bars = raw.filter { $0.count == 9 && !$0.prefix(8).contains(nil) }
        return Canvas { ctx, size in
            guard bars.count > 2 else { return }
            let closes = bars.map { $0[4]! }
            let highs = bars.map { $0[2]! }
            let lows = bars.map { $0[3]! }
            let visible = Array(bars.suffix(min(84, bars.count)))
            let n = visible.count
            let e7 = emaSeries(closes, 7)
            let e25 = emaSeries(closes, 25)
            let e99 = emaSeries(closes, 99)
            let bands = bollingerSeries(closes)
            let kdj = kdjSeries(highs, lows, closes)
            let mainH = size.height * (showKdj ? 0.57 : 0.78)
            let ewoBase = size.height * (showKdj ? 0.72 : 0.92)
            let ewoHeight = size.height * (showKdj ? 0.065 : 0.09)
            let kdjTop = size.height * 0.77
            let kdjBottom = size.height * 0.955
            var values = visible.flatMap { [$0[2]!, $0[3]!, $0[4]!] }
            if ema7 { values += Array(e7.suffix(n)) }
            if ema25 { values += Array(e25.suffix(n)) }
            if ema99 { values += Array(e99.suffix(n)) }
            if boll {
                for row in bands.suffix(n) {
                    if let upper = row[1], let lower = row[2] { values += [upper, lower] }
                }
            }
            guard let high = values.max(), let low = values.min(), high > low else { return }
            let step = size.width / CGFloat(n)
            func py(_ value: Double) -> CGFloat {
                CGFloat((high - value) / (high - low)) * (mainH - 18) + 8
            }
            func strokeSeries(_ series: [Double?], color: Color, map: (Double) -> CGFloat,
                              dash: [CGFloat] = []) {
                var path = Path()
                var started = false
                for (i, value) in series.enumerated() {
                    guard let value else { started = false; continue }
                    let point = CGPoint(x: (CGFloat(i) + 0.5) * step, y: map(value))
                    if started { path.addLine(to: point) } else { path.move(to: point); started = true }
                }
                ctx.stroke(path, with: .color(color), style: StrokeStyle(lineWidth: 1.3, dash: dash))
            }
            func horizontal(_ y: CGFloat, _ color: Color) {
                var path = Path()
                path.move(to: CGPoint(x: 0, y: y))
                path.addLine(to: CGPoint(x: size.width, y: y))
                ctx.stroke(path, with: .color(color), lineWidth: 0.6)
            }
            let maxOsc = max(0.001, visible.compactMap { $0[8] }.map(abs).max() ?? 0)
            for (i, bar) in visible.enumerated() {
                let x = (CGFloat(i) + 0.5) * step
                let color = bar[4]! >= bar[1]! ? Palette.mint : Palette.rose
                var wick = Path()
                wick.move(to: CGPoint(x: x, y: py(bar[2]!)))
                wick.addLine(to: CGPoint(x: x, y: py(bar[3]!)))
                ctx.stroke(wick, with: .color(color), lineWidth: 0.8)
                let top = py(max(bar[1]!, bar[4]!))
                let height = max(1, abs(py(bar[1]!) - py(bar[4]!)))
                ctx.fill(Path(CGRect(x: x - step * 0.34, y: top, width: step * 0.68, height: height)),
                         with: .color(color))
                if let value = bar[8] {
                    let h = CGFloat(abs(value) / maxOsc) * ewoHeight
                    let rect = CGRect(x: x - step * 0.34, y: ewoBase - (value >= 0 ? h : 0),
                                      width: step * 0.68, height: max(1, h))
                    ctx.fill(Path(rect), with: .color(value >= 0 ? Palette.mint : Palette.rose))
                }
            }
            if ema7 { strokeSeries(e7.suffix(n).map { Optional($0) }, color: Palette.amber, map: py) }
            if ema25 { strokeSeries(e25.suffix(n).map { Optional($0) }, color: .purple, map: py) }
            if ema99 { strokeSeries(e99.suffix(n).map { Optional($0) }, color: Palette.blue, map: py) }
            if boll {
                let rows = Array(bands.suffix(n))
                strokeSeries(rows.map { $0[1] }, color: Palette.blue, map: py, dash: [4, 3])
                strokeSeries(rows.map { $0[2] }, color: Palette.blue, map: py, dash: [4, 3])
                strokeSeries(rows.map { $0[0] }, color: Palette.blue.opacity(0.8), map: py)
            }
            if showKdj {
                let ky: (Double) -> CGFloat = { value in
                    kdjTop + CGFloat((100 - min(120, max(-20, value))) / 120) * (kdjBottom - kdjTop)
                }
                for level in [20.0, 50.0, 80.0] {
                    horizontal(ky(level), level == 50 ? Palette.border : Palette.border.opacity(0.55))
                }
                strokeSeries(kdj.k.suffix(n).map { $0 }, color: Palette.amber, map: ky)
                strokeSeries(kdj.d.suffix(n).map { $0 }, color: .purple, map: ky)
                strokeSeries(kdj.j.suffix(n).map { $0 }, color: Palette.rose, map: ky)
            }
        }.frame(height: showKdj ? 292 : 190).clipped()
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

    private func ledgerTime(_ time: Double) -> String {
        let style = Date.FormatStyle(timeZone: TimeZone(secondsFromGMT: 8 * 3600) ?? .gmt)
            .month(.twoDigits).day(.twoDigits).hour(.twoDigits(amPM: .omitted)).minute(.twoDigits).second(.twoDigits)
        return Date(timeIntervalSince1970: time).formatted(style)
    }

    private func beijingClock(_ time: Double) -> String {
        let style = Date.FormatStyle(timeZone: TimeZone(secondsFromGMT: 8 * 3600) ?? .gmt)
            .hour(.twoDigits(amPM: .omitted)).minute(.twoDigits).second(.twoDigits)
        return Date(timeIntervalSince1970: time).formatted(style)
    }

    private func utcDate(_ time: Double) -> String {
        let style = Date.FormatStyle(timeZone: TimeZone(secondsFromGMT: 0) ?? .gmt)
            .year().month(.twoDigits).day(.twoDigits)
        return Date(timeIntervalSince1970: time).formatted(style)
    }

    private func dateAndTime(_ time: Double) -> String {
        let style = Date.FormatStyle(timeZone: TimeZone(secondsFromGMT: 8 * 3600) ?? .gmt)
            .month(.twoDigits).day(.twoDigits).hour(.twoDigits(amPM: .omitted)).minute(.twoDigits)
        return Date(timeIntervalSince1970: time).formatted(style)
    }
}

private struct ConnectionSettings: View {
    @ObservedObject var reminders: PredictionNotifier
    @AppStorage("predictionReminders") private var remindersEnabled = true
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
                Section(l("币安 BTC · 每轮预测")) {
                    Toggle(l("提前 1 分钟提醒"), isOn: $remindersEnabled)
                    if remindersEnabled {
                        if reminders.denied || reminders.quiet {
                            Button(l("检查系统通知权限")) {
                                if let url = URL(string: UIApplication.openNotificationSettingsURLString) {
                                    UIApplication.shared.open(url)
                                }
                            }
                        }
                        Text(l("只提醒通过初筛的模拟入场。iPhone 需前台刷新，锁屏时请使用 Mac 提醒。"))
                            .font(.caption).foregroundStyle(.secondary)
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
