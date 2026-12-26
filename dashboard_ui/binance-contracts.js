"use strict";

(() => {
  const get = id => document.getElementById(id);
  const clock = new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai", hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
  });
  const dateTime = new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit", hourCycle: "h23",
  });
  const usd = new Intl.NumberFormat("en-US", {minimumFractionDigits: 2, maximumFractionDigits: 2});
  const signed = new Intl.NumberFormat("en-US", {minimumFractionDigits: 2, maximumFractionDigits: 2, signDisplay: "exceptZero"});
  const pct = value => value == null ? "—" : (value * 100).toFixed(1) + "%";
  const stamp = seconds => dateTime.format(new Date(seconds * 1000));
  const sideName = side => side === "up" ? "看涨" : side === "down" ? "看跌" : "—";
  const actualName = actual => actual === "up" ? "上涨" : actual === "down" ? "下跌" : actual === "tie" ? "平局" : "—";
  const hitName = hit => hit === 1 ? "✓" : hit === 0 ? "✗" : "—";
  const PAGE = 20;

  function display(id, text) {
    const node = get(id);
    if (node && node.textContent !== text) node.textContent = text;
  }

  let reviewRows = [];
  let reviewPage = 1;

  function showCurrent(state) {
    const cur = state.current;
    const tick = state.tick;
    const now = Date.now() / 1000;
    if (!cur) {
      const next = state.next_start ? stamp(state.next_start) : "下一轮";
      display("bne-round", "等待下一轮 · " + next + "（北京时间）");
      display("bne-price", tick ? usd.format(tick.price) : "—");
      display("bne-entry", "—");
      display("bne-gap", "—");
      display("bne-count", "--:--");
      get("bne-progress").value = 0;
      display("bne-signal", tick ? "等待本轮" : "等待指数");
      get("bne-signal").dataset.side = "";
      display("bne-reason", state.error || "等待币安指数 tick");
      display("bne-model", "模型 —");
      return;
    }
    const fresh = cur.fresh === true;
    const price = cur.current == null ? cur.entry : cur.current;
    display("bne-round", "本轮 " + stamp(cur.start) + "–" + stamp(cur.end) + "（北京时间）");
    display("bne-price", price == null ? "—" : usd.format(price));
    display("bne-entry", cur.entry == null ? "—" : usd.format(cur.entry));
    display("bne-gap", cur.entry == null || price == null ? "—" : signed.format(price - cur.entry));
    const remaining = Math.max(0, Math.ceil(cur.end - now));
    display("bne-count", String(Math.floor(remaining / 60)).padStart(2, "0") + ":" + String(remaining % 60).padStart(2, "0"));
    get("bne-progress").max = 600;
    get("bne-progress").value = Math.max(0, Math.min(600, now - cur.start));

    let text = "等待指数";
    let side = "";
    let reason = state.error || "等待币安指数 tick";
    if (fresh) {
      if (cur.model_up == null) {
        text = "等待模型";
        reason = "模型概率尚未计算（接入预热或近 11 分钟指数不足，下一轮起补齐）";
      } else if (cur.model_side === "up" || cur.model_side === "down") {
        text = cur.model_side === "up" ? "模型偏涨" : "模型偏跌";
        side = cur.model_side;
        const confidence = Math.max(cur.model_up, 1 - cur.model_up);
        reason = "模型概率 " + pct(confidence) + " · 决策 " + stamp(cur.start - 60) + " · 指数入场 "
          + (cur.entry == null ? "—" : usd.format(cur.entry));
      } else {
        text = "模型观望";
        reason = "模型概率正好 50%，没有明确方向";
      }
      if (cur.entry_at != null && cur.entry_at - cur.start > 5) {
        reason += " · 入场为接入后的迟到首条指数，仅供研究";
      }
    }
    display("bne-signal", text);
    get("bne-signal").dataset.side = side;
    display("bne-reason", reason);
    let model = "模型 —";
    if (cur.model_up != null) {
      model = cur.model_side
        ? "模型 " + sideName(cur.model_side) + " " + pct(Math.max(cur.model_up, 1 - cur.model_up))
        : "模型 观望 " + pct(cur.model_up);
    }
    display("bne-model", model);
  }

  function renderReview() {
    const tbody = get("binance-review-rows");
    if (!tbody) return;
    const pages = Math.max(1, Math.ceil(reviewRows.length / PAGE));
    reviewPage = Math.max(1, Math.min(reviewPage, pages));
    const start = (reviewPage - 1) * PAGE;
    const slice = reviewRows.slice(start, start + PAGE);
    tbody.replaceChildren();
    if (!slice.length) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 7;
      td.textContent = "暂无已结算轮次";
      tr.append(td);
      tbody.append(tr);
    } else {
      for (const row of slice) {
        const tr = document.createElement("tr");
        const cells = [
          "10m",
          stamp(row.start),
          row.entry == null ? "—" : usd.format(row.entry),
          row.settle == null ? "—" : usd.format(row.settle),
          row.model_side ? sideName(row.model_side) + " " + pct(row.model_up == null ? null : Math.max(row.model_up, 1 - row.model_up)) : "—",
          actualName(row.actual),
          hitName(row.model_hit),
        ];
        for (const value of cells) {
          const td = document.createElement("td");
          td.textContent = value;
          tr.append(td);
        }
        tbody.append(tr);
      }
    }
    display("binance-review-page", reviewPage + " / " + pages + " 页");
    get("binance-review-prev").disabled = reviewPage <= 1;
    get("binance-review-next").disabled = reviewPage >= pages;
  }

  function showReview(review) {
    reviewRows = Array.isArray(review.rows) ? review.rows : [];
    if (reviewPage < 1) reviewPage = 1;
    const parts = ["已结算 " + (review.resolved || 0) + " 轮"];
    if (review.scored) {
      parts.push("模型命中 " + review.hits + "/" + review.scored + "（" + pct(review.accuracy) + "，95% 下限 " + pct(review.lower) + "）");
    } else {
      parts.push("模型 —");
    }
    if (review.ties) parts.push("平局 " + review.ties);
    if (review.model_available && review.lower != null && review.lower <= review.target) {
      parts.push("未达到 " + Math.round(review.target * 100) + "% 门槛");
    }
    if (!review.model_available) parts.push("无模型");
    display("binance-review-summary", parts.join(" · "));
    const coverage = review.coverage || {};
    const coverageNode = get("binance-review-coverage");
    if (coverage.start != null && coverage.end != null) {
      coverageNode.hidden = false;
      display("binance-review-coverage-text", "回放覆盖 " + stamp(coverage.start) + " → " + stamp(coverage.end) + "；共 " + (review.total || 0) + " 轮（最近 " + (review.row_limit || 0) + " 轮表中显示）。");
    }
    renderReview();
  }

  async function refresh() {
    try {
      const response = await fetch("/api/binance/contracts", {cache: "no-store", signal: AbortSignal.timeout(5000)});
      if (!response.ok) throw new Error("unavailable");
      const data = await response.json();
      showCurrent(data);
      showReview(data.review || {});
    } catch {
      display("binance-review-summary", "币安事件合约暂不可读取（本地服务或指数连接可能正在重连）");
      display("bne-reason", "本地服务或币安指数连接可能正在重连");
      display("bne-signal", "等待连接");
      get("bne-signal").dataset.side = "";
    }
  }

  get("binance-review-prev")?.addEventListener("click", () => { reviewPage -= 1; renderReview(); });
  get("binance-review-next")?.addEventListener("click", () => { reviewPage += 1; renderReview(); });
  void refresh();
  setInterval(refresh, 2000);
})();
