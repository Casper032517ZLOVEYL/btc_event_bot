"use strict";

(() => {
  const get = id => document.getElementById("walk-" + id);
  const date = new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai", month: "numeric", day: "numeric",
    hour: "2-digit", minute: "2-digit", hourCycle: "h23",
  });
  const clock = new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai", hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
  });
  const decimal = new Intl.NumberFormat("zh-CN", {minimumFractionDigits: 2, maximumFractionDigits: 2});
  const percent = new Intl.NumberFormat("zh-CN", {style: "percent", maximumFractionDigits: 1});
  const range = ({start, end}) => date.format(start * 1000) + " 至 " + date.format(end * 1000);
  const money = value => value == null ? "—" : decimal.format(value) + " USDT";
  let lastReport;
  let refreshSeconds = 5;
  let pushOnline = false;
  let refreshTimer;
  let polling = false;

  function display(id, text) {
    const node = get(id);
    if (node.textContent !== text) node.textContent = text;
  }

  function renderRechecks(report) {
    get("rechecks").hidden = !report.checkpoint_seconds;
    if (!report.checkpoint_seconds) return;
    display("recheck-coverage", report.rounds_with_rechecks + " / " + report.paired
      + " 轮有多个可核实的盘中时点。每 " + report.checkpoint_seconds
      + " 秒区间取首条预览，使用相同的模型和门槛，每轮只计首次符合条件的入场。");
    const {active, result} = report;
    for (const [key, stats] of [["first", result], ["repeat", result?.rechecks]]) {
      display(key + "-hits", stats ? stats.hits + " / " + stats.trades : "—");
      display(key + "-net", money(stats?.net));
      display(key + "-drawdown", money(stats?.drawdown));
    }
    const checks = active?.rechecks;
    display("recheck-active", checks ? "当前窗口暂计 · 首条 " + active.provisional.trades + " 笔，"
      + money(active.provisional.net) + " · 多时点 " + checks.trades + " 笔，" + money(checks.net) : "");
  }

  function renderPaper(report) {
    if (!report) return;
    const {stats, recent} = report;
    display("paper-stake", report.stake + " USDT");
    display("paper-topups", money(report.topups) + " · " + report.topup_count + " 次");
    display("paper-equity", money(report.equity));
    display("paper-limits", "权益上限 " + money(report.wallet_cap) + " · 可用 " + money(report.cash));
    display("paper-funds", money(report.funds));
    display("paper-total", money(report.total_equity));
    const transfers = report.transfers ?? [];
    get("paper-no-transfers").hidden = transfers.length > 0;
    get("paper-transfer-table").hidden = transfers.length === 0;
    get("paper-transfer-rows").replaceChildren(...transfers.map(transfer => tableRow(
      date.format(transfer.at * 1000),
      [transfer.reason === "opening" ? "已有余额归集" : "结算后划转", "+" + money(transfer.amount)]
    )));
    display("paper-progress", "已记单 " + report.entries + " 笔 · 待结算 " + report.pending + " 笔 · 已结算命中 "
      + stats.hits + " / " + stats.trades + " 笔 · 未入场 " + report.missed + " 轮");
    display("paper-entry-status", report.entry_status ?? "");
    display("paper-profit", money(stats.trades ? stats.profit : null));
    display("paper-loss", money(stats.trades ? (stats.loss ? -stats.loss : 0) : null));
    display("paper-net", money(stats.trades ? stats.net : null));
    display("paper-rate", stats.trades ? percent.format(stats.drawdown_rate) : "—");
    get("paper-net").className = stats.net > 0 ? "positive" : stats.net < 0 ? "negative" : "";
    display("paper-active", "开始时间 " + date.format(report.enabled_at * 1000));
    get("paper-table").hidden = !recent.length;
    get("paper-rows").replaceChildren(...recent.map(entry => {
      const row = document.createElement("tr");
      const values = [clock.format(entry.at * 1000), entry.side === "up" ? "看涨" : "看跌",
        money(Number(entry.cost)) + (Number(entry.cost) === report.max_stake ? " · 加码" : ""),
        Number(entry.topup) > 0 ? "+" + money(Number(entry.topup)) : "—",
        money(Number(entry.payout)), entry.net == null ? "待官方结算" : money(entry.net)];
      for (const value of values) {
        const cell = document.createElement("td");
        cell.textContent = value;
        row.append(cell);
      }
      return row;
    }));
  }

  function tableRow(label, values) {
    const row = document.createElement("tr");
    const heading = document.createElement("th");
    heading.scope = "row";
    heading.textContent = label;
    row.append(heading);
    for (const value of values) {
      const cell = document.createElement("td");
      cell.textContent = value;
      row.append(cell);
    }
    return row;
  }

  const ruleNames = {current: "当前规则", skip_congestion: "跳过粘连", avoid_countertrend: "单边时跳过逆势"};
  const skipNames = {missing: "缺快照", depth: "深度不足", price: "报价超限", expired: "超过盘中时段"};
  const cases = [["at_signal", "触发报价"], ["next", "下一份盘口（10 秒内）"], ["after_ten", "第 10–20 秒首份盘口"]];

  function renderResearch(research) {
    get("research").hidden = !research;
    if (!research) return;
    const {execution, probability, audit, blind, filters, stability} = research;
    const brier = probability.rounds
      ? " · Brier 越低越好，模型 " + probability.model_brier.toFixed(4)
        + " / 盘口 " + probability.market_brier.toFixed(4) : "";
    display("execution-summary", research.windows + " 个完成窗口 · " + probability.rounds
      + " 轮官方配对 · " + research.stake + " USDT/笔 · 每轮固定首个合格信号" + brier);
    get("execution-rows").replaceChildren(...cases.map(([key, label]) => {
      const stats = execution[key];
      const skipped = Object.entries(skipNames).map(([reason, name]) => stats.skips[reason] ? name + " " + stats.skips[reason] : "")
        .filter(Boolean).join(" · ");
      return tableRow(label, [stats.hits + " / " + stats.trades, money(stats.trades ? stats.net : null),
        money(stats.trades ? stats.drawdown : null), key === "at_signal" ? "—" : money(stats.matched_change), skipped || "—"]);
    }));
    display("filter-summary", "历史规则对照 · 延迟约 10 秒 · " + Object.entries(ruleNames).map(([key, label]) => {
      const stats = filters[key];
      return label + " " + stats.trades + " 笔，" + money(stats.trades ? stats.net : null);
    }).join(" · "));
    display("stability", "延迟约 10 秒 · 盈利窗口 " + stability.profitable + " / " + stability.windows
      + " · 去掉最佳窗口后 " + money(stability.without_best)
      + (stability.interval ? " · 窗口重采样 95% 区间 " + stability.interval.map(money).join(" 至 ")
        : " · 窗口重采样待满 " + stability.min_windows + " 个完成窗口"));
    const frozen = audit.frozen_rules_match == null ? "待样本" : audit.frozen_rules_match ? "一致" : "发现异常";
    display("causal-audit", "未来数据自检 · " + audit.checked + " 个时点，特征或粘连判定差异 "
      + audit.mismatches + " · 修改后续结算后的校准结果 " + frozen);
    if (!blind.start) {
      display("blind-progress", "等待足够的训练及校准样本，冻结后开始记录新轮次。");
      get("blind-table").hidden = true;
      return;
    }
    const status = {scheduled: "待开跑", running: "进行中", settling: "等官方结算", completed: "已结束"};
    display("blind-progress", range(blind) + " · " + status[blind.status] + " · 已过 " + blind.elapsed + " / "
      + blind.target_rounds + " 轮 · 已配对 " + blind.paired + " 轮 · 待结算或进行中 " + blind.pending
      + " 轮 · 缺预测 " + blind.missing + " 轮 · 冻结候选 " + ruleNames[blind.selection]);
    get("blind-table").hidden = !blind.paired;
    get("blind-rows").replaceChildren(...Object.entries(ruleNames).map(([key, label]) => {
      const stats = blind.comparisons[key];
      return tableRow(label + (blind.selection === key ? " · 冻结主方案" : ""), [
        stats.hits + " / " + stats.trades, stats.trades ? percent.format(stats.hits / stats.trades) : "—",
        money(stats.trades ? stats.net : null), money(stats.trades ? stats.drawdown : null)]);
    }));
  }

  function render(report) {
    const {active, result, windows} = report;
    const progress = "盘中官方结算已配对 " + report.paired + " 轮 · 已完成 " + windows + " 个可评估窗口";
    display("progress", active ? progress + " · 当前测试窗 " + range(active) : progress);
    get("active").hidden = !active;
    if (active) {
      const totals = active.provisional;
      const details = ["有效报价 " + active.quoted + " 轮", "已配对 " + active.paired + " 轮",
        "待结算 " + (active.quoted - active.paired) + " 轮"];
      if (totals) {
        details.push("已结算模拟入场 " + totals.trades + " 笔", "命中 " + totals.hits + " 笔", "暂计净盈亏 " + money(totals.net),
          "最大回撤 " + money(totals.drawdown));
      }
      if (active.status) details.push(active.status);
      display("provisional", details.join(" · "));
    }
    display("net", money(result?.net));
    get("net").className = result?.net > 0 ? "positive" : result?.net < 0 ? "negative" : "";
    display("trades", result?.trades ?? "—");
    display("profitable", windows ? report.profitable_windows + " / " + windows : "—");
    display("drawdown", money(result?.drawdown));
    display("wfe", report.wfe == null ? "待验证" : percent.format(report.wfe));
    display("wfe-reason", report.wfe_reason ?? "WFE 按等长窗口的样本外净收益除以校准净收益。");
    display("method", "每窗用过去 " + report.train_hours + " 小时训练、" + report.window_hours + " 小时校准，再验证后续 "
      + report.window_hours + " 小时。各段至少 " + report.min_rounds
      + " 轮，每轮用盘中首条 Gate 含费预览及官方胜负。校准结束后固定模型和入场门槛，结果用于研究。");
    get("check").hidden = !result;
    if (result) {
      display("check", "同窗原模型 " + money(result.original.net) + "（" + result.original.trades + " 笔）"
        + " · 去掉收益最高的窗口后 " + (result.without_best_window == null ? "待下一窗口" : money(result.without_best_window)));
    }
    renderRechecks(report);
    renderResearch(report.research);
    renderMacro(report.macro);
    renderPaper(report.paper_live);
    get("table").hidden = !report.recent.length;
    get("rows").replaceChildren(...report.recent.map(window => {
      const row = document.createElement("tr");
      const values = [range(window), window.paired + " / " + window.quoted, money(window.inside?.net),
        window.outside?.trades ?? "—", money(window.outside?.net), money(window.original?.net),
        money(window.outside?.drawdown), window.status];
      for (const value of values) {
        const cell = document.createElement("td");
        cell.textContent = value;
        row.append(cell);
      }
      return row;
    }));
  }

  function renderMacro(macro) {
    document.getElementById("gate-macro").hidden = !macro;
    if (!macro) return;
    display("macro-status", macro.sources.map(source => source.name + " · "
      + (source.error ? "源暂不可用" : source.checked_at ? "已检查 " + clock.format(source.checked_at * 1000) : "等待连接"))
      .join(" ｜ "));
    display("macro-progress", "官方结算已配对 " + macro.paired + " 轮 · 涉及 " + macro.event_count
      + " 条公告 · 待结算 " + macro.pending + " 轮" + (macro.paired ? "" : " · 等待符合条件的新公告"));
    get("macro-table").hidden = !macro.paired;
    const methods = {original: "原模型", adjusted: "宏观窗口调整", market: "仅 Gate 盘口"};
    get("macro-rows").replaceChildren(...Object.entries(methods).map(([key, label]) => {
      const stats = macro.stats[key];
      return tableRow(label, [stats.hits + " / " + macro.paired, stats.brier?.toFixed(4) ?? "—"]);
    }));
    get("macro-news").replaceChildren(...macro.events.map(event => {
      const item = document.createElement("li");
      const meta = document.createElement("span");
      meta.textContent = event.source + " · " + date.format(event.published_at * 1000)
        + (event.eligible ? " · 纳入事件筛选" : "");
      const link = document.createElement("a");
      link.href = event.url;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      link.textContent = event.title;
      item.append(meta, link);
      return item;
    }));
  }

  function applyReport({updated_at: updatedAt, ...report}) {
    if (report.error) throw new Error(report.error);
    refreshSeconds = report.refresh_seconds;
    const lastResult = report.latest_settlement_at;
    display("fresh", updatedAt == null ? "" : (pushOnline ? "实时推送 " : "定时刷新 ") + clock.format(updatedAt * 1000)
      + (lastResult == null ? " · 等待官方结算" : " · 最新配对结算 " + clock.format(lastResult * 1000)));
    if (report.paper_live?.checked_at != null) {
      const {checked_at, ...paper} = report.paper_live;
      display("paper-checked-at", "后台更新 " + clock.format(checked_at * 1000)
        + (paper.last_check ? " · 最近盘中检查 " + clock.format(paper.last_check.at * 1000) : ""));
      report.paper_live = paper;
    }
    const key = JSON.stringify(report);
    if (key !== lastReport) {
      render(report);
      lastReport = key;
    }
  }

  function retrying() {
    lastReport = undefined;
    display("progress", "走步收益数据暂时无法更新，后台将重试。");
    display("paper-checked-at", "连接中断，等待后台恢复");
  }

  async function refresh() {
    if (pushOnline || polling) return;
    polling = true;
    try {
      const response = await fetch("/api/gate/walk-forward", {cache: "no-store", signal: AbortSignal.timeout(5000)});
      if (!response.ok) throw new Error();
      const report = await response.json();
      if (!pushOnline) applyReport(report);
    } catch {
      if (!pushOnline) retrying();
    } finally {
      polling = false;
      if (!pushOnline) refreshTimer = setTimeout(refresh, refreshSeconds * 1000);
    }
  }

  if (typeof EventSource !== "undefined") {
    const stream = new EventSource("/api/gate/walk-forward/stream");
    stream.onmessage = event => {
      pushOnline = true;
      clearTimeout(refreshTimer);
      try {
        applyReport(JSON.parse(event.data));
      } catch {
        retrying();
      }
    };
    stream.onerror = () => {
      if (!pushOnline) return;
      pushOnline = false;
      refresh();
    };
  }
  refresh();
})();
