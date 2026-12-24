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
  const percent = x => x == null ? "—" : (x * 100).toFixed(2) + "%";
  let lastReport;
  let refreshSeconds = 1;
  let pushOnline = false;
  let refreshTimer;
  let polling = false;

  function display(id, text) {
    const node = get(id);
    if (node.textContent !== text) node.textContent = text;
  }

  const usd = new Intl.NumberFormat("zh-CN", {minimumFractionDigits: 2, maximumFractionDigits: 4});
  const delta = new Intl.NumberFormat("zh-CN", {minimumFractionDigits: 2, maximumFractionDigits: 4, signDisplay: "exceptZero"});
  const signed = value => value == null ? "—" : delta.format(value);
  const stamp = seconds => clock.format(seconds * 1000);
  function forecast(id, f, now) {
    const row = get(id + "-model");
    row.hidden = !f || now >= f.valid_until || !["up","down"].includes(f.side)
      || !(f.confidence > 0.5 && f.confidence <= 1);
    if (row.hidden) { row.replaceChildren(); return; }
    const meta = document.createElement("span");
    meta.textContent = (id === "bn" ? "同方向历史校准" : "TWAP 模型") + " · 仅观察";
    const value = document.createElement("strong");
    value.textContent = (f.side === "up" ? "偏涨 " : "偏跌 ") + percent(f.confidence);
    const progress = document.createElement("progress");
    progress.value = f.confidence;
    progress.setAttribute("aria-label", value.textContent);
    row.replaceChildren(meta, value, progress, "预计到期 " + stamp(f.end) + " · 北京时间");
  }

  let hourlyKey;
  function hourly(r) {
    const key = JSON.stringify(r);
    if (key === hourlyKey) return;
    hourlyKey = key;
    get("hourly").hidden = !r;
    if (!r) return;
    const utc = t => new Date(t * 1000).toISOString().slice(0,10);
    display("hourly-scope", utc(r.start) + " 至 " + utc(r.end - 1) + " UTC · " + r.symbols
      + " 币种 · " + r.book_days + " 个合约日 L2 盘口");
    if (!r.short || !r.long) {
      const state = {fetching:"下载与核对中", verifying:"回放中", retry:"等待网络恢复", paused:"进度暂未更新"};
      display("hourly-verdict", state[r.status] ?? "待验证");
      get("hourly-pair").replaceChildren(...[["真实盘口 · 合约日",r.book_days,r.total],
        ["标记价格 · 数据页",r.marks,r.pages]].map(([title,n,total]) => {
        const box = document.createElement("div");
        const progress = document.createElement("progress");
        progress.max = total;
        progress.value = n;
        progress.setAttribute("aria-label",title);
        box.append(title + "　" + n + " / " + total,progress);
        return box;
      }));
      display("hourly-note","仅下载候选所需盘口 · 完整核对后回放 · 钱包未切换");
      return;
    }
    display("hourly-verdict", r.status === "rejected" ? "未通过 · 钱包未切换" : "待验证 · 钱包未切换");
    get("hourly-pair").replaceChildren(...["short","long"].map(k => {
      const item = r[k];
      const box = document.createElement("div");
      const amount = document.createElement("strong");
      amount.textContent = signed(item.net) + " USDT";
      amount.className = item.net > 0 ? "positive" : item.net < 0 ? "negative" : "";
      const stats = document.createElement("span");
      stats.textContent = "盈利 " + item.wins + "/" + item.trades + " · PF " + (item.pf?.toFixed(2) ?? "—")
        + " · 回撤 " + percent(item.drawdown) + " · 双倍成本 " + signed(item.stress_net) + " U";
      box.append(k === "short" ? "做空候选" : "做多对照", amount, stats);
      return box;
    }));
    display("hourly-note", "各以 1,000 USDT 独立回放 · 不计入钱包" +
      (r.issues.length ? " · " + r.issues.join(" / ") : ""));
  }

  let tape = null;
  function showTape() {
    const now = Date.now() / 1000;
    const current = tape && tape.start <= now && now < tape.end;
    const fresh = current && tape.at <= now && now < tape.expires_at
      && Number.isFinite(tape.price) && Number.isFinite(tape.target);
    const remaining = current ? Math.ceil(tape.end - now) : 0;
    const closing = current && now >= tape.end - 60;
    const side = fresh && !closing && tape.at >= tape.start + 60 ? tape.direction : null;
    display("tape-round", current ? stamp(tape.start) + " – " + stamp(tape.end) + " · 北京时间" : "等待本轮行情");
    display("tape-count", current ? Math.floor(remaining / 60) + ":" + String(remaining % 60).padStart(2,"0") : "--:--");
    get("tape-progress").value = current ? 300 - remaining : 0;
    display("tape-price", fresh ? usd.format(tape.price) : "—");
    display("tape-target", fresh ? usd.format(tape.target) : "—");
    display("tape-gap", fresh ? signed(tape.gap) : "—");
    get("tape-gap").dataset.side = !fresh || !tape.gap ? "" : tape.gap > 0 ? "up" : "down";
    display("tape-bias", side === "up" ? "偏涨" : side === "down" ? "偏跌" : "观望");
    get("tape-bias").dataset.side = side || "";
    display("tape-since", side && tape.since ? "自 " + stamp(tape.since) + " 起" : "");
    forecast("tape", fresh && !closing && tape.forecast, now);
    display("tape-reason", !tape ? "等待连接信号台" : !current ? "等待本轮行情，请核对设备时间"
      : !fresh && tape.at ? "行情已过期，等待 Gate 更新" : fresh && closing ? "最后 60 秒，仅显示行情" : tape.reason);
    display("tape-move", fresh ? "近 15 秒 " + signed(tape.change15) + "  ·  近 30 秒 " + signed(tape.change30) + " USD" : "近 15 秒 — · 近 30 秒 —");
    display("tape-age", fresh ? "采集 " + stamp(tape.at) + " · " + Math.floor(now - tape.at) + " 秒前" : "等待新报价");
    const link = get("tape-link");
    link.hidden = !fresh || !/^[0-9]{1,24}$/.test(tape.event_id);
    if (link.hidden) link.removeAttribute("href");
    else link.href = "https://www.gate.com/zh/trade-events/btc-updown-5m?eventId=" + tape.event_id;
  }
  setInterval(showTape, 250);
  document.addEventListener("visibilitychange", showTape);
  get("tape-link").addEventListener("click", event => {
    showTape();
    if (get("tape-link").hidden) event.preventDefault();
  });

  let binance;
  const eventSide = side => side === "up" ? "看涨" : side === "down" ? "看跌" : "—";
  function showDaily(daily) {
    get("bn-goal").hidden = !daily;
    if (!daily) return;
    display("bn-hits", daily.entries.length + " / " + daily.limit + " 次");
    get("bn-hit-progress").max = daily.limit;
    get("bn-hit-progress").value = daily.entries.length;
    get("bn-entries").replaceChildren(...daily.entries.map(entry => {
      const row = document.createElement("li");
      row.textContent = stamp(entry.reference_at) + " · " + eventSide(entry.side);
      return row;
    }));
  }

  function showBinance() {
    const now = Date.now() / 1000;
    const item = binance;
    const fresh = item && Number.isFinite(item.price) && now >= item.at - 1 && now < item.expires_at;
    const side = fresh && now < item.reference_at ? item.direction : null;
    const trend = !fresh || item.change1 == null || item.change5 == null ? "—"
      : item.change1 > 0 && item.change5 > 0 ? "走高" : item.change1 < 0 && item.change5 < 0 ? "走低" : "分化或持平";
    display("bn-age", fresh ? "指数更新 " + stamp(item.at) + " · " + Math.max(0, Math.floor(now - item.at)) + " 秒前" : "等待指数报价");
    display("bn-price", fresh ? usd.format(item.price) : "—");
    display("bn-trend", trend);
    display("bn-short", fresh ? signed(item.change1) : "—");
    display("bn-long", fresh ? signed(item.change5) : "—");
    display("bn-signal", side === "up" ? "看涨入场提示" : side === "down" ? "看跌入场提示"
      : item?.daily?.entries.length ? "暂无新入场提示" : "今日暂无达标机会");
    get("bn-signal").dataset.side = side || "";
    forecast("bn", fresh && item.forecast, now);
    display("bn-reason", !item ? "等待信号台连接" : !fresh && item.at ? "币安指数已过期"
      : side ? "参考入场 " + stamp(item.reference_at) + " · 北京时间"
      : item.direction ? "参考入场时间已过" : item.reason);
  }
  function showChecks(report) {
    const stat = m => m.samples ? percent(m.accuracy) + "（" + m.hits + "/" + m.samples + "）" : "暂无样本";
    const threshold = report && Math.round(report.target * 100) + "%";
    display("bn-filter", report?.quantile != null ? "10 分钟 · 最强 " + Math.round(100 - report.quantile * 100) + "%" : "10 分钟");
    display("bn-target", report ? "胜率下限 > " + threshold : "等待验证");
    display("bn-policy", report ? "校准、历史验证和实时验证的同方向样本各至少 "
      + report.minimum + " 次，且三段命中率的 95% 置信下限均须高于 " + threshold + "。" : "");
    display("bn-accuracy", percent(report?.overall.accuracy));
    display("bn-count", report ? report.overall.hits + " / " + report.overall.samples + " · 95% 下限 " + percent(report.overall.lower) : "暂无样本外结果");
    display("bn-side", report ? "看涨 " + stat(report.up) + " 下限 " + percent(report.up.lower)
      + " · 看跌 " + stat(report.down) + " 下限 " + percent(report.down.lower) : "");
    display("bn-period", report ? "验证区间 " + date.format(report.test_start * 1000) + " 至 " + date.format(report.test_end * 1000) + "（北京时间）" : "");
    display("bn-forward", report ? "实时验证 " + stat(report.forward) : "");
  }
  setInterval(showBinance, 250);
  document.addEventListener("visibilitychange", showBinance);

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

  function applyReport(report) {
    refreshSeconds = report.refresh_seconds || 1;
    tape = report.gate_twap ?? null;
    binance = report.binance ?? null;
    showTape();
    showBinance();
    showChecks(binance?.report);
    hourly(report.hourly);
    window.updateSwaps(report.swaps, report.trial);
    showDaily(binance?.daily);
    const key = JSON.stringify(report.macro);
    if (key !== lastReport) {
      renderMacro(report.macro);
      lastReport = key;
    }
  }

  function retrying() {
    tape = binance = null;
    window.updateSwaps(null);
    showDaily(null);
    showChecks(null);
    showTape();
    showBinance();
    lastReport = undefined;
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
      retrying();
      refresh();
    };
  }
  refresh();
})();
