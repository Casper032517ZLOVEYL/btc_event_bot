import SwiftUI
import Charts

struct SwapView: View {
    typealias Row = WalkState.Swap
    @Environment(\.appStrings) private var l
    @AppStorage("swapSelection") private var symbol = "BTC"
    let rows: [Row]
    let connected: Bool
    var trial: WalkState.Trial? = nil
    var onSelect: ((Bool) -> Void)? = nil
    @State private var filter = "all"
    @State private var search = ""
    private var current: Row? { rows.first { $0.symbol == symbol } ?? rows.first }
    private let reasons = [
        "stale":"报价已过期，等待更新", "sync":"正在同步合约数据", "offline":"合约暂不可用",
        "mixed":"周期方向不一致或持平", "flat":"均线粘连或波动过小", "cost":"预估成本相对波动过高",
        "wide":"买卖价差过大", "invalid":"已触及止盈或止损区间，等待下一周期",
        "watch":"等待报价进入区间", "ready":"当前盘口已在入场区间内"
    ]
    private let names = ["SNDK":"闪迪", "INTC":"英特尔", "GOOGL":"谷歌", "SOXL":"半导体 ETF", "MU":"美光",
                         "ORCL":"甲骨文", "NVDA":"英伟达", "AMD":"超微", "TSLA":"特斯拉", "AAPL":"苹果"]

    private func price(_ x: Double?, _ row: Row) -> String {
        guard let x, let tick = row.tick, tick > 0 else { return "—" }
        let digits = max(0, Int(ceil(-log10(tick))))
        return x.formatted(.number.locale(Locale(identifier:"en_US")).precision(.fractionLength(digits)))
    }

    private func stamp(_ t: Double) -> String {
        let date = Date(timeIntervalSince1970: t)
        return date.formatted(Date.FormatStyle(locale: Locale(identifier: "en_GB"), timeZone: TimeZone(secondsFromGMT: 28800) ?? .gmt)
            .hour(.twoDigits(amPM: .omitted)).minute(.twoDigits).second(.twoDigits))
    }

    private func valid(_ row: Row, _ now: Double) -> Bool {
        connected && (row.expiresAt ?? 0) > now && (row.at ?? 0) <= now + 1 && (row.until ?? .infinity) > now
    }

    private func title(_ row: Row, _ live: Bool) -> String {
        guard live, let side = row.side else { return l("观望") }
        if row.status == "ready" { return l(side == 1 ? "做多" : "做空") }
        return l(side == 1 ? "等待做多" : "等待做空")
    }

    private func tint(_ row: Row, _ live: Bool) -> Color {
        guard live, let side = row.side else { return Palette.amber }
        return side == 1 ? Palette.mint : Palette.rose
    }

    var body: some View {
        if let select = onSelect {
            overview(trial, select:select)
        } else if let row = current {
            TimelineView(.periodic(from: .now, by: 1)) { context in
                let now = context.date.timeIntervalSince1970
                let live = valid(row, now)
                VStack(spacing: 12) {
                    Picker(l("市场"), selection: Binding(get: { row.group }, set: { group in
                        symbol = rows.first { $0.group == group }?.symbol ?? "BTC"
                    })) {
                        Text(l("主流币")).tag("crypto")
                        Text(l("美股及 ETF")).tag("stock")
                    }.pickerStyle(.segmented)
                    selector(row, now)
                    quoteCard(row, live)
                    planCard(row, live)
                }
            }
        } else {
            Label(l("正在同步合约数据"), systemImage: "arrow.triangle.2.circlepath").foregroundStyle(Palette.detail)
        }
    }

    @ViewBuilder
    func overview(_ trial: WalkState.Trial?, select: @escaping (Bool) -> Void) -> some View {
        TimelineView(.periodic(from: .now, by: 1)) { context in
            let now = context.date.timeIntervalSince1970
            let live = rows.filter { valid($0, now) }
            let ready = live.filter { $0.status == "ready" }
            let watch = live.filter { $0.status == "watch" }
            let grid = [GridItem(.flexible()),GridItem(.flexible())]
            VStack(spacing: 10) {
                HStack {
                    Label(l("量化交易监控台"), systemImage: "waveform").font(.headline)
                    Spacer()
                    Text((live.isEmpty ? "○ " : "● LIVE  ")+stamp(now))
                        .font(.caption2.monospaced().bold()).foregroundStyle(live.isEmpty ? Palette.detail : Palette.mint)
                }
                LazyVGrid(columns: grid, spacing: 8) {
                    kpi("实时覆盖","\(live.count) / \(rows.count)",.primary)
                    kpi("已进入场区间",String(ready.count),Palette.mint)
                    kpi("等待入场",String(watch.count),Palette.blue)
                    kpi("观望与暂停",String(rows.count-ready.count-watch.count),Palette.amber)
                }
                if let trial {
                    Button { select(true) } label: {
                        HStack {
                            VStack(alignment: .leading, spacing: 4) {
                                Text(l("OKX 模拟钱包")+" · 72h").font(.caption.bold())
                                Text(price(trial.equity, 2)+" USDT").font(.headline.monospacedDigit())
                            }
                            Spacer()
                            VStack(alignment: .trailing, spacing: 4) {
                                Text(trial.equity.map { ($0/trial.principal-1).formatted(.percent.precision(.fractionLength(2))) } ?? "—")
                                    .foregroundStyle((trial.equity ?? trial.principal) < trial.principal ? Palette.rose : Palette.mint)
                                    .font(.headline.monospacedDigit())
                                Text(l("盈利率")+" "+(trial.winRate?.formatted(.percent.precision(.fractionLength(1))) ?? "—")).font(.caption)
                            }
                            Image(systemName:"chevron.right").font(.caption)
                        }.padding(12).background(Palette.mint.opacity(0.09), in: RoundedRectangle(cornerRadius: 12))
                        .overlay { RoundedRectangle(cornerRadius: 12).stroke(Palette.mint.opacity(0.35)) }
                    }.buttonStyle(.plain)
                }
                LazyVGrid(columns: grid, spacing: 8) {
                    ForEach(["BTC","ETH","SNDK","SOXL"],id: \.self) { s in
                        if let r = rows.first(where: { $0.symbol == s }) {
                            Button { symbol = s; select(false) } label: {
                                miniCard(r,valid(r,now))
                            }.buttonStyle(.plain)
                        }
                    }
                }
                overviewList(now,select)
            }
        }
    }

    private func price(_ n: Double?, _ digits: Int) -> String {
        n?.formatted(.number.precision(.fractionLength(digits))) ?? "—"
    }

    private func kpi(_ key: String, _ text: String, _ color: Color) -> some View {
        VStack(alignment:.leading,spacing:4) {
            Text(l(key)).font(.caption).foregroundStyle(Palette.detail)
            Text(text).font(.title3.bold().monospaced()).foregroundStyle(color)
        }.frame(maxWidth:.infinity,alignment:.leading).padding(11).boardTile()
    }

    private func miniCard(_ r: Row, _ live: Bool) -> some View {
        VStack(alignment:.leading,spacing:6) {
            HStack {
                Text(r.symbol).font(.subheadline.bold())
                Spacer()
                Text(title(r,live)).font(.caption2.bold()).foregroundStyle(tint(r,live))
            }
            HStack {
                Text(live ? price(r.last,r) : "—").bold()
                Spacer()
                if live, let x=r.change {
                    Text(x.formatted(.percent.precision(.fractionLength(2))))
                        .font(.caption2).foregroundStyle(x < 0 ? Palette.rose : Palette.mint)
                }
            }.font(.subheadline.monospacedDigit())
            MiniLine(values: live ? r.series ?? [] : []).frame(height:32)
            HStack {
                Text("4h")
                Spacer()
                Text(live ? stamp(r.at ?? 0) : "—")
            }.font(.caption2.monospacedDigit()).foregroundStyle(Palette.detail)
        }.lineLimit(1).minimumScaleFactor(0.7).padding(10).boardTile()
        .overlay { RoundedRectangle(cornerRadius:12).stroke(live && r.status == "ready" ? Palette.mint : .clear) }
    }

    private func overviewList(_ now: Double, _ select: @escaping (Bool)->Void) -> some View {
        let rank = { (r:Row) in !valid(r,now) ? 3 : r.status == "ready" ? 0 : r.status == "watch" ? 1 : 2 }
        let filtered = rows.filter { r in
            (filter == "all" || r.group == filter || (valid(r,now) && r.status == filter))
                && (search.isEmpty || (r.symbol+l(names[r.symbol] ?? "")).localizedCaseInsensitiveContains(search))
        }.sorted { rank($0) < rank($1) }
        return VStack(spacing:10) {
            HStack {
                Text(l("OKX 永续")).font(.headline)
                Spacer()
                Text("5m / 15m · USDT").font(.caption).foregroundStyle(Palette.detail)
            }
            Picker(l("市场"),selection:$filter) {
                Text(l("全部")).tag("all")
                Text(l("已到位")).tag("ready")
                Text(l("主流币")).tag("crypto")
                Text(l("美股及 ETF")).tag("stock")
            }.pickerStyle(.segmented)
            TextField(l("搜索代码或名称"),text:$search).textFieldStyle(.roundedBorder)
            if filtered.isEmpty { Text(l("暂无记录")).font(.caption).foregroundStyle(Palette.detail) }
            ForEach(filtered) { r in
                let live = valid(r,now)
                Button { symbol = r.symbol; select(false) } label: {
                    HStack {
                        Text(r.symbol).font(.subheadline.bold()).frame(width:64,alignment:.leading)
                        Text(title(r,live)).font(.caption.bold()).foregroundStyle(tint(r,live))
                        Spacer()
                        Text(live ? price(r.last,r) : "—").font(.subheadline.monospacedDigit())
                        Image(systemName:"chevron.right").font(.caption2).foregroundStyle(Palette.detail)
                    }.padding(.vertical,5).contentShape(Rectangle())
                }.buttonStyle(.plain)
                Divider()
            }
        }.padding(12).boardTile()
    }

    private func selector(_ selected: Row, _ now: Double) -> some View {
        ScrollViewReader { proxy in
            ScrollView(.horizontal, showsIndicators: false) {
                HStack(spacing: 8) {
                    ForEach(rows.filter { $0.group == selected.group }) { row in
                        let live = valid(row, now)
                        let active = selected.id == row.id
                        Button {
                            symbol = row.symbol
                        } label: {
                            VStack(alignment: .leading, spacing: 4) {
                                Text(row.symbol).font(.subheadline.bold())
                                Text(title(row, live)).font(.caption.weight(row.status == "ready" ? .bold : .regular))
                                    .foregroundStyle(tint(row, live))
                            }
                            .frame(minWidth: 62, alignment: .leading).padding(10)
                            .background(active ? Palette.amber.opacity(0.11) : Palette.panel, in: RoundedRectangle(cornerRadius: 12))
                            .overlay { RoundedRectangle(cornerRadius: 12).strokeBorder(active ? Palette.amber : .clear) }
                        }.buttonStyle(.plain).id(row.id)
                    }
                }
            }
            .onChange(of: selected.id, initial: true) { _, id in proxy.scrollTo(id, anchor: .center) }
        }
    }

    private func quoteCard(_ r: Row, _ live: Bool) -> some View {
        VStack(alignment: .leading, spacing: 9) {
            HStack {
                Text(r.inst).font(.subheadline.bold())
                Spacer()
                if let name = names[r.symbol] { Text(l(name)).font(.caption).foregroundStyle(Palette.detail) }
            }
            HStack(alignment: .firstTextBaseline) {
                Text(live ? price(r.last, r) : "—").font(.largeTitle.weight(.semibold)).monospacedDigit()
                if live, let change = r.change {
                    Text(change.formatted(.percent.precision(.fractionLength(2)).sign(strategy: .always())) + "  24h")
                        .font(.subheadline.bold()).foregroundStyle(change >= 0 ? Palette.mint : Palette.rose)
                }
            }.lineLimit(1).minimumScaleFactor(0.65)
            if live, let series = r.series, let low = series.min(), let high = series.max(), high > low {
                let color = (series.last ?? 0) >= (series.first ?? 0) ? Palette.mint : Palette.rose
                Chart(series.indices, id: \.self) { i in
                    AreaMark(x: .value("5m", i), yStart: .value("Low", low), yEnd: .value("USDT", series[i]))
                        .foregroundStyle(LinearGradient(colors: [color.opacity(0.25), color.opacity(0)], startPoint: .top, endPoint: .bottom))
                    LineMark(x: .value("5m", i), y: .value("USDT", series[i])).foregroundStyle(color)
                }
                .chartYScale(domain: low...high).chartXAxis(.hidden).chartYAxis(.hidden).frame(height: 82)
                .accessibilityLabel(l("近 4 小时 · 5 分钟收盘价"))
            }
            if live {
                HStack {
                    Text(l("买一") + " " + price(r.bid,r))
                    Spacer()
                    Text(l("卖一") + " " + price(r.ask,r))
                }.font(.footnote.monospacedDigit())
                HStack {
                    if r.series != nil { Text(l("近 4 小时 · 5 分钟收盘价")) }
                    Spacer()
                    Text(stamp(r.at ?? 0) + " UTC+8")
                }.font(.caption2).foregroundStyle(Palette.detail)
            }
        }.swapPanel()
    }

    private func planCard(_ r: Row, _ live: Bool) -> some View {
        let status = live || r.at == nil ? r.status : "stale"
        return VStack(alignment: .leading, spacing: 12) {
            HStack {
                Text(title(r, live)).font(.title2.bold()).foregroundStyle(tint(r,live))
                Spacer()
                if live, let until = r.until {
                    Text(l("{} 更新", stamp(until))).font(.caption.monospacedDigit()).foregroundStyle(Palette.detail)
                }
            }
            Text(l(reasons[status] ?? "正在同步合约数据")).font(.subheadline).foregroundStyle(Palette.detail)
            Divider()
            band("入场区间", live ? r.entry : nil, r, Palette.amber)
            band("止盈区间", live ? r.take : nil, r, Palette.mint)
            band("止损区间", live ? r.stop : nil, r, Palette.rose)
            if live, let ratio = r.ratio {
                HStack {
                    Text(l("估计盈亏比"))
                    Spacer()
                    Text(ratio.formatted(.number.precision(.fractionLength(2))) + " : 1")
                }.foregroundStyle(Palette.detail).font(.footnote)
            }
            Divider()
            if live, let fast = r.short, let slow = r.long {
                HStack {
                    Text("5m " + trend(fast))
                    Spacer()
                    Text("15m " + trend(slow))
                    Spacer()
                    Text("ATR " + price(r.atr,r))
                }.font(.caption).foregroundStyle(Palette.detail)
            }
            Text(l("仅供研究 · 无自动下单或止损")).font(.caption).foregroundStyle(Palette.detail)
            DisclosureGroup(l("信号依据与风险")) {
                Text(l("两个周期 EMA 9/21 同向时，等待价格回到 5 分钟快线附近。做多看卖一，做空看买一。区间按 ATR 计算，每 5 分钟重算，不跟踪持仓。估计盈亏比按不利端和往返成本 0.12% 计算，未计资金费。美股及 ETF 永续价格可能偏离现货。盈利能力未经验证。"))
                    .font(.footnote).foregroundStyle(Palette.detail).padding(.top, 6)
            }.font(.subheadline)
        }.swapPanel()
    }

    private func trend(_ n: Int) -> String { n == 0 ? "—" : l(n > 0 ? "偏多" : "偏空") }

    private func band(_ key: String, _ values: [Double]?, _ r: Row, _ color: Color) -> some View {
        HStack {
            Text(l(key)).font(.subheadline)
            Spacer()
            Text(values?.map { price($0, r) }.joined(separator: " – ") ?? "—")
                .font(.body.weight(.semibold).monospacedDigit()).foregroundStyle(color)
                .lineLimit(1).minimumScaleFactor(0.65)
        }
    }
}

private extension View {
    func swapPanel() -> some View {
        self.frame(maxWidth: .infinity, alignment: .leading).padding(16)
            .background(Palette.panel, in: RoundedRectangle(cornerRadius: 18))
            .overlay { RoundedRectangle(cornerRadius: 18).strokeBorder(Palette.border.opacity(0.35)) }
    }
}

struct TrialWallet: View {
    typealias Trial = WalkState.Trial
    @Environment(\.appStrings) private var l
    let t: Trial
    let hourly: WalkState.Hourly?
    private func comparison(_ r: WalkState.Hourly.Run, _ key: String) -> some View {
        VStack(alignment: .leading, spacing: 5) {
            Text(l(key)).font(.subheadline.bold())
            Text(amount(r.net) + " U").font(.headline).foregroundStyle(tone(r.net))
            Text(l("盈利 {} / {}",r.wins,r.trades))
            Text("PF " + amount(r.pf))
            Text(l("最大回撤") + " " + pct(r.drawdown))
            Text(l("双倍成本 {} U",amount(r.stressNet)))
        }.font(.caption.monospacedDigit()).frame(maxWidth: .infinity, alignment: .leading)
    }

    private func hourlyPanel(_ r: WalkState.Hourly) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            Text(l("1 小时趋势回踩 · 独立复核")).font(.headline)
            let status = ["retry":"等待网络恢复","fetching":"下载与核对中","paused":"进度暂未更新",
                          "verifying":"回放中","rejected":"未通过 · 钱包未切换"]
            Text(l(status[r.status] ?? "待验证 · 钱包未切换"))
                .font(.caption.bold()).foregroundStyle(Palette.amber)
            Text(l("{} 天 · {} 币种 · {} 个合约日 L2 盘口",Int((r.end-r.start)/86400),r.symbols,r.bookDays))
                .font(.caption).foregroundStyle(Palette.detail)
            if let short = r.short, let long = r.long {
                HStack(alignment: .top) {
                    comparison(short, "做空候选")
                    Divider()
                    comparison(long, "做多对照")
                }
                Text(l("各以 1,000 USDT 独立回放 · 不计入钱包")).font(.caption).foregroundStyle(Palette.detail)
            } else if let total = r.total, let n = r.marks, let pages = r.pages, total > 0, pages > 0 {
                ProgressView(value: Double(r.bookDays), total: Double(total)) {
                    Text(l("盘口合约日 {} / {}",r.bookDays,total)).font(.caption.monospacedDigit())
                }
                ProgressView(value: Double(n), total: Double(pages)) {
                    Text(l("标记价格页 {} / {}",n,pages)).font(.caption.monospacedDigit())
                }
                Text(l("待验证 · 钱包未切换")).font(.caption).foregroundStyle(Palette.detail)
            }
            if !r.issues.isEmpty {
                Text(r.issues.map { l($0) }.joined(separator: " / ")).font(.caption).foregroundStyle(Palette.amber)
            }
        }.swapPanel()
    }

    @State private var section = 0

    private func amount(_ x: Double?, _ digits: Int = 2) -> String {
        guard let x else { return "—" }
        return x.formatted(.number.precision(.fractionLength(2...max(2,digits))))
    }

    private func pct(_ x: Double?) -> String {
        x?.formatted(.percent.precision(.fractionLength(2))) ?? "—"
    }

    private func date(_ time: Double) -> String {
        let f = Date.FormatStyle(locale: Locale(identifier: "en_GB"), timeZone: TimeZone(secondsFromGMT: 28800) ?? .gmt)
            .month(.twoDigits).day(.twoDigits).hour(.twoDigits(amPM: .omitted)).minute(.twoDigits).second(.twoDigits)
        return Date(timeIntervalSince1970: time).formatted(f)
    }

    private func tone(_ x: Double?) -> Color {
        guard let x, x != 0 else { return .primary }
        return x > 0 ? Palette.mint : Palette.rose
    }

    private func stat(_ key: String, _ text: String, _ color: Color = .primary) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(l(key)).font(.caption).foregroundStyle(Palette.detail)
            Text(text).font(.headline.monospacedDigit()).foregroundStyle(color)
        }.frame(maxWidth: .infinity, alignment: .leading)
    }

    var body: some View {
        VStack(spacing: 12) {
            VStack(alignment: .leading, spacing: 12) {
                HStack {
                    Text("\(Int(t.principal)) USDT · 72h").font(.headline)
                    Spacer()
                    TimelineView(.periodic(from: .now, by: 1)) { tick in
                        Text(l(t.status != "已结束" && tick.date.timeIntervalSince1970 - t.asOf > 8 ? "等待信号台更新" : t.status))
                            .font(.caption.bold()).foregroundStyle(Palette.amber)
                    }
                }
                HStack {
                    Text(amount(t.equity)).font(.largeTitle.bold().monospacedDigit())
                    Text("USDT").font(.caption).foregroundStyle(Palette.detail)
                    Spacer()
                    Text(pct(t.equity.map { $0 / t.principal - 1 })).bold().foregroundStyle(tone(t.equity.map { $0 - t.principal }))
                }
                ProgressView(value: min(1,max(0,(t.asOf-t.start)/(t.end-t.start))))
                Text(date(t.start)+" → "+date(t.end)+" UTC+8").font(.caption2).foregroundStyle(Palette.detail)
                Divider()
                HStack {
                    stat("已平仓净盈亏", amount(t.net), tone(t.net))
                    stat("浮动净额", amount(t.equity.map { $0-t.balance }))
                    stat("最大回撤", pct(t.drawdown))
                }
                HStack {
                    stat("盈利率", pct(t.winRate), Palette.mint)
                    stat("亏损率", pct(t.lossRate), Palette.rose)
                    stat("胜 / 负 / 平", "\(t.wins) / \(t.losses) / \(t.count-t.wins-t.losses)")
                }
                Text(l("保证金 {} · 已平仓手续费 {}",amount(t.margin),amount(t.fees,4))).font(.caption)
                Text(l("采样中断 {} 次 · 费用待核 {} 笔",t.gaps,t.unverified)).font(.caption).foregroundStyle(Palette.detail)
            }.swapPanel()
            if let hourly { hourlyPanel(hourly) }
            Picker(l("OKX 模拟钱包"), selection: $section) {
                Text(l("持仓")+" \(t.positions.count)/\(t.maxPositions ?? 4)").tag(0)
                Text(l("平仓")+" \(t.count)").tag(1)
                Text(l("统计")).tag(2)
            }.pickerStyle(.segmented)
            if section == 2 {
                VStack(spacing: 12) {
                    ForEach(t.directions + t.groups) { g in
                        HStack {
                            Text(l(g.symbol)).bold()
                            if let lev = g.leverage { Text("\(lev)×").foregroundStyle(Palette.detail) }
                            Spacer()
                            Text("\(g.wins)/\(g.count) · "+pct(g.winRate))
                            Text(amount(g.net)).foregroundStyle(tone(g.net))
                        }.font(.footnote.monospacedDigit())
                    }
                }.swapPanel()
            } else {
                let trades = section == 0 ? t.positions : t.history
                if trades.isEmpty { Text(l("暂无记录")).font(.subheadline).foregroundStyle(Palette.detail) }
                ForEach(trades) { p in
                    VStack(alignment: .leading, spacing: 8) {
                        HStack {
                            Text(p.symbol+" · "+l(p.side > 0 ? "做多" : "做空")+" \(p.leverage)×").bold()
                            Spacer()
                            Text(amount(p.net ?? p.floating,4)+" U").foregroundStyle(tone(p.net ?? p.floating)).bold()
                        }
                        Text(date(p.opened) + (p.closed.map { " → "+date($0) } ?? "")).font(.caption).foregroundStyle(Palette.detail)
                        HStack {
                            Text(amount(p.entry,6)+" → "+amount(p.exit ?? p.current,6))
                            Spacer()
                            Text(pct((p.net ?? p.floating).map { $0/p.margin }))
                        }.font(.subheadline.monospacedDigit())
                        if let reason = p.reason { Text(l(reason)).font(.caption) }
                        else { Text(l("止盈 {} · 止损 {}",amount(p.take,6),amount(p.stop,6))).font(.caption) }
                    }.swapPanel()
                }
                if section == 1 && t.count > t.history.count {
                    Text(l("显示最近 30 笔，完整账本见信号台")).font(.caption)
                }
                if section == 0 && !t.reasons.isEmpty {
                    ForEach(t.reasons.keys.sorted(), id: \.self) { symbol in
                        Text(symbol+" · "+l(t.reasons[symbol] ?? "")).font(.caption).foregroundStyle(Palette.detail)
                    }
                }
            }
            Text(l("实时行情模拟 · 币种杠杆参考币安历史首档 · 不使用真实资金"))
                .font(.caption).foregroundStyle(Palette.detail)
        }
    }
}

private extension View {
    func boardTile() -> some View {
        self.background(Palette.panel, in: RoundedRectangle(cornerRadius:12))
            .overlay { RoundedRectangle(cornerRadius:12).strokeBorder(Palette.border.opacity(0.65)) }
    }
}

private struct MiniLine: View {
    let values:[Double]
    var body: some View {
        Canvas { context,size in
            guard let low=values.min(),let high=values.max(),values.count>1 else { return }
            let color=(values.last ?? 0)>=(values.first ?? 0) ? Palette.mint : Palette.rose
            var line=Path()
            for (i,x) in values.enumerated() {
                let p=CGPoint(x:Double(i)*size.width/Double(values.count-1),
                              y:2+(size.height-4)*(high-x)/max(high-low,1e-12))
                if i==0 { line.move(to:p) } else { line.addLine(to:p) }
            }
            context.stroke(line,with:.color(color),lineWidth:1.4)
            line.addLine(to:CGPoint(x:size.width,y:size.height))
            line.addLine(to:CGPoint(x:0,y:size.height))
            line.closeSubpath()
            context.fill(line,with:.linearGradient(Gradient(colors:[color.opacity(0.24),.clear]),startPoint:.zero,endPoint:CGPoint(x:0,y:size.height)))
        }
    }
}
