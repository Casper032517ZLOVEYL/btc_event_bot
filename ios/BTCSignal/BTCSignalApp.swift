import SwiftUI

@main
struct BTCSignalApp: App {
    var body: some Scene {
        WindowGroup { DashboardView().preferredColorScheme(.dark) }
    }
}

enum Palette {
    static let background = Color(red: 0.055, green: 0.074, blue: 0.098)
    static let panel = Color(red: 0.086, green: 0.113, blue: 0.149)
    static let detail = Color(red: 0.63, green: 0.70, blue: 0.78)
    static let amber = Color(red: 1.0, green: 0.74, blue: 0.33)
    static let mint = Color(red: 0.39, green: 0.87, blue: 0.72)
    static let rose = Color(red: 1.0, green: 0.51, blue: 0.51)
}

struct DashboardView: View {
    private enum Tab { case simulation, validation }

    @Environment(\.scenePhase) private var phase
    @AppStorage("dashboardAddress") private var address = ""
    @State private var token = PairingToken.load()
    @State private var settings = false
    @State private var selectedTab = Tab.simulation
    @State private var showReview = false
    @StateObject private var market = MarketData()

    private var server: Server? { Server(address: address, token: token) }

    var body: some View {
        TabView(selection: $selectedTab) {
            NavigationStack {
                content {
                    if server == nil {
                        card {
                            Text("连接 Mac 信号台").font(.title2.bold())
                            Text("连接同一个 Wi-Fi 后，填写手机接口地址和配对码。").foregroundStyle(Palette.detail)
                            Button("设置连接", systemImage: "link") { settings = true }
                                .buttonStyle(.borderedProminent).tint(Palette.amber).foregroundStyle(.black)
                        }
                    } else if let paper = market.walk?.paperLive {
                        paperCard(paper)
                    } else {
                        card {
                            Text("Gate 盘中模拟").font(.headline)
                            Text("等待后台返回模拟账户。")
                                .font(.footnote).foregroundStyle(Palette.detail)
                        }
                    }
                }
                .navigationTitle("模拟账户")
                .toolbar { settingsButton }
            }
            .tabItem { Label("模拟账户", systemImage: "wallet.bifold") }
            .tag(Tab.simulation)

            NavigationStack {
                content {
                    Button { showReview = true } label: {
                        card {
                            HStack {
                                Image(systemName: "list.bullet.clipboard").foregroundStyle(Palette.amber)
                                Text("Gate 逐样本命中率").font(.headline)
                                Spacer()
                                Image(systemName: "chevron.right").font(.caption.weight(.semibold))
                                    .foregroundStyle(Palette.detail)
                            }
                        }
                    }
                    .buttonStyle(.plain)
                    validationCard
                    walkCard
                    if let research = market.walk?.research {
                        card { blindRows(research.blind) }
                        card {
                            disclosure("Gate 成交压力测试与自检") { researchRows(research) }
                        }
                    }
                    if let macro = market.walk?.macro { macroCard(macro) }
                }
                .navigationTitle("验证与复盘")
                .toolbar { settingsButton }
                .navigationDestination(isPresented: $showReview) { GateReviewView(server: server) }
            }
            .tabItem { Label("验证与复盘", systemImage: "chart.bar.xaxis") }
            .tag(Tab.validation)
        }
        .tint(Palette.amber)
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
            if env["BTC_DASHBOARD_INITIAL_PAGE"] == "review" {
                selectedTab = .validation
                showReview = true
            }
            #endif
        }
        .task(id: phase == .active ? server : nil) {
            guard phase == .active, let server else { return }
            await market.watch(server)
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
            Button("连接设置", systemImage: "gearshape") { settings = true }
                .labelStyle(.iconOnly)
        }
    }

    private func content<Content: View>(@ViewBuilder _ body: () -> Content) -> some View {
        ScrollView {
            VStack(spacing: 14) {
                if let error = market.error, server != nil {
                    Label(error, systemImage: "wifi.exclamationmark")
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

    private var validationCard: some View {
        let gate = market.gate
        let stage = gate?.report?.stages["middle"]
        return card {
            Text("Gate 盘中独立验证").font(.headline)
            HStack(alignment: .top) {
                metric("正式结算配对", value: gate.map { "\($0.settled) 轮" } ?? "—")
                metric("盘中方向命中率", value: stage.flatMap { stage in
                    guard let hits = stage.hits, let count = stage.validationRounds, count > 0 else { return nil }
                    return percent(Double(hits) / Double(count))
                } ?? "—")
            }
            if let directions = stage?.directions, let limit = gate?.report?.minDirectionSamples {
                ForEach(["up", "down"], id: \.self) { side in
                    if let direction = directions[side] {
                        Divider().overlay(Palette.detail.opacity(0.15))
                        HStack {
                            VStack(alignment: .leading, spacing: 3) {
                                Text(side == "up" ? "看涨" : "看跌").font(.subheadline.bold())
                                Text("校准 \(direction.calibration.samples)/\(limit) · 样本外 \(direction.samples)/\(limit)")
                                    .font(.caption.monospacedDigit()).foregroundStyle(Palette.detail)
                            }
                            Spacer()
                            status(direction.qualified ? "已通过" : "待达标", active: direction.qualified)
                        }
                    }
                }
            }
        }
    }

    private var walkCard: some View {
        let walk = market.walk
        return card {
            HStack {
                Text("盘中走步收益").font(.headline)
                Spacer()
                if let walk { Text("\(walk.windows) 个完成窗口").font(.caption).foregroundStyle(Palette.detail) }
            }
            HStack(alignment: .top) {
                metric("走步效率 WFE", value: walk?.wfe.map(percent) ?? "待验证")
                metric("多时点覆盖", value: walk.map { "\($0.roundsWithRechecks ?? 0)/\($0.paired) 轮" } ?? "—")
            }
            if let result = walk?.result {
                Divider().overlay(Palette.detail.opacity(0.15))
                results("只看首条", result.first)
                if let rechecks = result.rechecks { results("多时点复查", rechecks) }
            }
            if let reason = walk?.wfeReason {
                Text(reason).font(.caption).foregroundStyle(Palette.detail)
            }
            if let active = walk?.active {
                Divider().overlay(Palette.detail.opacity(0.15))
                Text("当前窗口 · 实时暂计").font(.subheadline.bold())
                Text("\(active.paired)/\(active.quoted) 轮已配对 · \(clock(active.end)) 结束")
                    .font(.caption.monospacedDigit()).foregroundStyle(Palette.detail)
                if let provisional = active.provisional { results("首条报价暂计", provisional) }
                if let rechecks = active.rechecks { results("多时点暂计", rechecks) }
                if let status = active.status { Text(status).font(.caption).foregroundStyle(Palette.detail) }
            }
        }
    }

    private func macroCard(_ macro: WalkState.Macro) -> some View {
        card {
            Text("宏观事件 · 涨跌预测对照").font(.headline)
            Text("官方结算已配对 \(macro.paired) 轮 · 涉及 \(macro.eventCount) 条公告 · 待结算 \(macro.pending) 轮")
                .font(.footnote).foregroundStyle(Palette.detail)
            ForEach(macro.sources) { source in
                let connected = source.error == nil && source.checkedAt != nil
                HStack {
                    Text(source.name).font(.subheadline)
                    Spacer()
                    status(source.error != nil ? "源暂不可用" : connected ? "已检查" : "等待连接", active: connected)
                }
            }
            if macro.paired > 0 {
                let methods = [("original", "原模型"), ("adjusted", "宏观窗口调整"), ("market", "仅 Gate 盘口")]
                ForEach(methods.indices, id: \.self) { index in
                    let (key, title) = methods[index]
                    if let score = macro.stats[key], let brier = score.brier {
                        Text(title + " · \(score.hits)/\(macro.paired) · Brier "
                             + brier.formatted(.number.precision(.fractionLength(4))))
                            .font(.footnote.monospacedDigit())
                    }
                }
            }
            disclosure("最近官方公告") {
                ForEach(macro.events) { event in
                    VStack(alignment: .leading, spacing: 3) {
                        Text(event.source + " · " + dateAndTime(event.publishedAt)
                             + (event.eligible ? " · 纳入事件筛选" : ""))
                            .font(.caption2).foregroundStyle(Palette.detail)
                        Link(event.title, destination: event.url).font(.footnote)
                    }
                }
            }
            Text("只使用预测前已收到的公告。发布后 30 分钟内，同轮检验宏观窗口调整。")
                .font(.caption).foregroundStyle(Palette.detail)
        }
    }

    @ViewBuilder
    private func researchRows(_ research: WalkState.Research) -> some View {
        Text("\(research.windows) 个完成窗口 · \(research.stake) USDT/笔")
            .font(.caption).foregroundStyle(Palette.detail)
        if let model = research.probability.modelBrier, let market = research.probability.marketBrier {
            Text("Brier · 模型 " + model.formatted(.number.precision(.fractionLength(4)))
                 + " / 盘口 " + market.formatted(.number.precision(.fractionLength(4))))
                .font(.caption).foregroundStyle(Palette.detail)
        }
        let cases = [("at_signal", "触发报价"), ("next", "下一份盘口"), ("after_ten", "第 10–20 秒首份盘口")]
        let skipLabels = [("missing", "缺快照"), ("depth", "深度不足"), ("price", "报价超限"), ("expired", "超时")]
        ForEach(cases.indices, id: \.self) { index in
            let (key, label) = cases[index]
            if let execution = research.execution[key] {
                results(label, execution.stats)
                let skipped = skipLabels.compactMap { reason, name in execution.skips[reason].map { "\(name) \($0)" } }
                if !skipped.isEmpty {
                    Text(skipped.joined(separator: " · ")).font(.caption).foregroundStyle(Palette.detail)
                }
                if key != "at_signal", let change = execution.matchedChange {
                    Text("同轮盈亏变化 " + money(change) + " USDT").font(.caption).foregroundStyle(Palette.detail)
                }
            }
        }
        let audit = research.audit
        let rules = audit.frozenRulesMatch.map { $0 ? "一致" : "发现异常" } ?? "待样本"
        Text("未来数据自检 · \(audit.checked) 个时点，差异 \(audit.mismatches) · 校准结果\(rules)")
            .font(.caption).foregroundStyle(Palette.detail)
        let stability = research.stability
        Text("延迟约 10 秒 · 盈利窗口 \(stability.profitable)/\(stability.windows) · 去掉最佳窗口后 "
             + (stability.withoutBest.map { money($0) + " USDT" } ?? "—"))
            .font(.caption).foregroundStyle(Palette.detail)
        if let interval = stability.interval {
            Text("窗口重采样 95% 区间 " + interval.map { money($0) + " USDT" }.joined(separator: " 至 "))
                .font(.caption).foregroundStyle(Palette.detail)
        } else {
            Text("窗口重采样待满 \(stability.minWindows) 个完成窗口").font(.caption).foregroundStyle(Palette.detail)
        }
        Text("历史规则对照 · 延迟约 10 秒").font(.subheadline.bold())
        ForEach(rulesToCompare.indices, id: \.self) { index in
            let (key, label) = rulesToCompare[index]
            if let execution = research.filters[key] { results(label, execution.stats) }
        }
    }

    @ViewBuilder
    private func blindRows(_ blind: WalkState.Research.Blind) -> some View {
        let states = ["scheduled": "待开跑", "running": "进行中", "settling": "等官方结算", "completed": "已结束"]
        Text("Gate 盘中前瞻盲测").font(.headline)
        if let start = blind.start {
            Text(states[blind.status, default: "待验证"] + " · 开始 " + clock(start)
                 + " · 已过 \(blind.elapsed ?? 0)/\(blind.targetRounds) 轮")
                .font(.caption).foregroundStyle(Palette.detail)
            Text("已配对 \(blind.paired ?? 0) · 待结算或进行中 \(blind.pending ?? 0) · 缺预测 \(blind.missing ?? 0)")
                .font(.caption).foregroundStyle(Palette.detail)
            ProgressView(value: Double(blind.elapsed ?? 0), total: Double(blind.targetRounds))
            if (blind.paired ?? 0) > 0, let comparisons = blind.comparisons {
                disclosure("规则对照 · 延迟约 10 秒") {
                    ForEach(rulesToCompare.indices, id: \.self) { index in
                        let (key, label) = rulesToCompare[index]
                        if let comparison = comparisons[key] {
                            results(label + (blind.selection == key ? " · 冻结主方案" : ""), comparison.stats)
                        }
                    }
                }
            }
        } else {
            Text("等待足够的训练及校准样本").font(.caption).foregroundStyle(Palette.detail)
        }
    }

    private let rulesToCompare = [("current", "当前规则"), ("skip_congestion", "跳过粘连"),
                                  ("avoid_countertrend", "单边时跳过逆势")]

    private func paperCard(_ paper: WalkState.Paper) -> some View {
        let stats = paper.stats
        let settled = stats.trades > 0
        return card {
            Text("Gate 盘中模拟").font(.headline)
            let available = "可用 " + money(paper.cash) + " USDT"
            let limit = paper.walletCap.map { "上限 \($0) USDT · " } ?? ""
            ViewThatFits(in: .horizontal) {
                HStack(alignment: .top, spacing: 8) {
                    walletBalance("事件合约钱包", value: paper.equity, detail: limit + available, color: Palette.amber)
                    walletBalance("资金钱包", value: paper.funds, detail: "累计转入 · 模拟盈利提现", color: Palette.mint)
                }
                VStack(spacing: 8) {
                    walletBalance("事件合约钱包", value: paper.equity, detail: limit + available, color: Palette.amber)
                    walletBalance("资金钱包", value: paper.funds, detail: "累计转入 · 模拟盈利提现", color: Palette.mint)
                }
            }
            metric("两钱包合计权益", value: money(paper.totalEquity ?? paper.equity) + " USDT")
            HStack(alignment: .top) {
                metric("含费净盈亏", value: settled ? money(stats.net) + " USDT" : "—",
                       color: stats.net < 0 ? Palette.rose : Palette.mint)
                metric("最大回撤率", value: settled ? percent(stats.drawdownRate) : "—")
            }
            Text("已记单 \(paper.entries) · 待结算 \(paper.pending) · 未入场 \(paper.missed) 轮")
                .font(.caption.monospacedDigit()).foregroundStyle(Palette.detail)
            if settled {
                Text("已结算命中 \(stats.hits)/\(stats.trades)")
                    .font(.caption.monospacedDigit()).foregroundStyle(Palette.detail)
            }
            if let entryStatus = paper.entryStatus {
                Text(entryStatus).font(.footnote.weight(.medium)).foregroundStyle(Palette.amber)
            }
            if let updatedAt = paper.checkedAt ?? market.walk?.updatedAt {
                Text("后台更新 " + clock(updatedAt)).font(.caption.monospacedDigit()).foregroundStyle(Palette.detail)
            }
            Divider().overlay(Palette.detail.opacity(0.15))
            disclosure("资金明细") {
                HStack(alignment: .top) {
                    metric("初始本金", value: "\(paper.stake) USDT")
                    metric("待结算占用", value: money(paper.equity - paper.cash) + " USDT")
                }
                metric("补入本金 · \(paper.topupCount) 次", value: money(paper.topups) + " USDT")
                HStack(alignment: .top) {
                    metric("盈利合计", value: settled ? money(stats.profit) + " USDT" : "—")
                    metric("亏损合计", value: settled ? money(-stats.loss) + " USDT" : "—")
                }
            }
            Divider().overlay(Palette.detail.opacity(0.15))
            disclosure("盈利划转记录") {
                Text("结算后把超出上限的可用余额划入资金钱包。资金钱包余额独立留存。")
                    .font(.caption).foregroundStyle(Palette.detail)
                if let transfers = paper.transfers, !transfers.isEmpty {
                    ForEach(transfers) { transfer in
                        HStack {
                            VStack(alignment: .leading, spacing: 3) {
                                Text(transfer.reason == "opening" ? "已有余额归集" : "结算后划转")
                                Text(dateAndTime(transfer.at)).foregroundStyle(Palette.detail)
                            }
                            Spacer()
                            Text("+" + money(transfer.amount) + " USDT").foregroundStyle(Palette.mint)
                        }
                        .font(.caption.monospacedDigit())
                    }
                } else {
                    Text("暂无模拟划转").font(.caption).foregroundStyle(Palette.detail)
                }
            }
            Divider().overlay(Palette.detail.opacity(0.15))
            disclosure("成交明细与记单规则") {
                ForEach(paper.recent) { entry in
                    let raised = paper.maxStake.map { Decimal($0) } == Decimal(string: entry.cost)
                    HStack {
                        VStack(alignment: .leading, spacing: 3) {
                            Text(clock(entry.at) + (entry.side == "up" ? " · 看涨" : " · 看跌"))
                            Text("投入 " + dollars(entry.cost) + " USDT" + (raised ? " · 加码" : ""))
                            if let topup = Double(entry.topup), topup > 0 {
                                Text("补入本金 +" + money(topup) + " USDT").foregroundStyle(Palette.amber)
                            }
                        }
                        Spacer()
                        Text(entry.net.map { money($0) + " USDT" } ?? "待官方结算")
                    }
                    .font(.caption.monospacedDigit()).foregroundStyle(Palette.detail)
                }
                if let base = paper.minStake, let raised = paper.maxStake {
                    Text("默认 \(base) USDT，行情有足够波动且报价有优势时加到 \(raised) USDT。无待结算仓位且余额低于 \(base) USDT 时，下一笔记单前补至 10 USDT。")
                        .font(.caption).foregroundStyle(Palette.detail)
                }
            }
        }
    }

    private func walletBalance(_ title: String, value: Double?, detail: String, color: Color) -> some View {
        VStack(alignment: .leading, spacing: 5) {
            Text(title).font(.subheadline.weight(.semibold))
            Text(value.map { money($0) + " USDT" } ?? "—")
                .font(.system(.title3, design: .monospaced).weight(.semibold))
                .foregroundStyle(color)
            Text(detail).font(.caption2).foregroundStyle(Palette.detail)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(10)
        .background(Palette.background, in: RoundedRectangle(cornerRadius: 10))
    }

    private func results(_ name: String, _ stats: WalkState.TradeStats) -> some View {
        HStack {
            VStack(alignment: .leading, spacing: 3) {
                Text(name).font(.subheadline.bold())
                Text("命中 \(stats.hits)/\(stats.trades) · 回撤 " + money(stats.drawdown))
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
            .overlay { RoundedRectangle(cornerRadius: 18).strokeBorder(.white.opacity(0.065)) }
    }

    private func money(_ value: Double) -> String {
        value.formatted(.number.locale(Locale(identifier: "en_US")).precision(.fractionLength(2)))
    }

    private func dollars(_ text: String) -> String { Double(text).map(money) ?? text }
    private func percent(_ value: Double) -> String { value.formatted(.percent.precision(.fractionLength(1))) }
    private func clock(_ time: Double) -> String {
        Date(timeIntervalSince1970: time).formatted(.dateTime.hour(.twoDigits(amPM: .omitted)).minute(.twoDigits).second(.twoDigits))
    }

    private func dateAndTime(_ time: Double) -> String {
        let style = Date.FormatStyle(timeZone: TimeZone(secondsFromGMT: 8 * 3600) ?? .gmt)
            .month(.twoDigits).day(.twoDigits).hour(.twoDigits(amPM: .omitted)).minute(.twoDigits)
        return Date(timeIntervalSince1970: time).formatted(style)
    }
}

private struct ConnectionSettings: View {
    @Environment(\.dismiss) private var dismiss
    @State var address: String
    @State var token: String
    let connect: (Server) -> Void

    var body: some View {
        NavigationStack {
            Form {
                Section("Mac 信号台") {
                    TextField("http://Mac 的内网地址:18766", text: $address)
                        .autocorrectionDisabled().textInputAutocapitalization(.never).keyboardType(.URL)
                    SecureField("配对码", text: $token)
                        .autocorrectionDisabled().textInputAutocapitalization(.never)
                }
                Section {
                    Button("连接") {
                        if let server = Server(address: address, token: token) { connect(server) }
                    }
                    .disabled(Server(address: address, token: token) == nil)
                }
                Section {
                    Text("同一 Wi-Fi 下使用 Mac 的内网地址。首次连接时，请允许访问本地网络。")
                }
            }
            .navigationTitle("连接设置")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar { ToolbarItem(placement: .cancellationAction) { Button("关闭") { dismiss() } } }
        }
    }
}
