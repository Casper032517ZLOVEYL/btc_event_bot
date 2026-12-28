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
  const utcDate = seconds => new Date(seconds * 1000).toISOString().slice(0, 10);
  const sideName = side => side === "up" ? "看涨" : side === "down" ? "看跌" : "—";
  const direction = side => side === "up" ? 1 : side === "down" ? -1 : 0;
  const directionLabel = n => n > 0 ? "▲ 看涨" : n < 0 ? "▼ 看跌" : "观望";
  const actualName = actual => actual === "up" ? "上涨" : actual === "down" ? "下跌" : actual === "tie" ? "平局" : "—";
  const hitName = hit => hit === 1 ? "✓" : hit === 0 ? "✗" : "—";
  const PAGE = 20;

  function display(id, text) {
    const node = get(id);
    if (node && node.textContent !== text) node.textContent = text;
  }

  let reviewRows = [];
  let reviewPage = 1;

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
      td.colSpan = 8;
      td.textContent = "暂无已结算轮次";
      tr.append(td);
      tbody.append(tr);
    } else {
      for (const row of slice) {
        const tr = document.createElement("tr");
        const cells = [
          row.source === "archive" ? "归档" : "实时",
          stamp(row.start),
          row.entry == null ? "—" : usd.format(row.entry),
          row.settle == null ? "—" : usd.format(row.settle),
          row.model_side ? sideName(row.model_side) + " " + pct(row.model_up == null ? null : Math.max(row.model_up, 1 - row.model_up)) : "—",
          row.wave_side ? sideName(row.wave_side) + " · " + row.wave_votes + "/8" : reasons[row.wave_reason] || "—",
          row.actual ? actualName(row.actual) : row.end < Date.now()/1000 ? "缺结算" : "进行中",
          hitName(row.model_hit) + " / " + hitName(row.wave_hit),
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
    parts.push("波浪前瞻 " + score(review.wave), "边界缺失 " + review.missing + " 轮");
    display("binance-review-summary", parts.join(" · "));
    const coverage = review.coverage || {};
    const coverageNode = get("binance-review-coverage");
    if (coverage.start != null && coverage.end != null) {
      coverageNode.hidden = false;
      display("binance-review-coverage-text", "记录范围 " + stamp(coverage.start) + " → " + stamp(coverage.end) + "，共 " + (review.total || 0) + " 轮（最近 " + (review.row_limit || 0) + " 轮表中显示）。");
    }
    renderReview();
  }

  const shadowFeatures = {depth:"深度", agg:"大单", eth:"ETH", funding:"资金费", basis:"基差", oi:"OI"};
  function coverageText(label, item) {
    if (!item || typeof item !== "object" || !item.status) return "—";
    const status = item.status;
    const total = Number.isFinite(item.total) ? item.total : 0;
    const covered = Number.isFinite(item.covered) ? item.covered : 0;
    const count = total ? " " + covered + "/" + total : "";
    if (status === "unavailable") return "不可得";
    if (status === "pending") return "等待";
    if (typeof item.source === "string" && item.source.startsWith("archive")) return "归档" + count;
    if (item.source === "rest") return "实时" + count;
    if (status === "stale") return "延迟" + count;
    if (status === "partial") return covered + "/" + total + " 部分";
    if (status === "missing") return (total ? covered + "/" + total : "0") + " 缺失";
    return count.trim() || "✓";
  }
  function coverageTitle(label, item) {
    if (!item || typeof item !== "object") return label + "：暂无覆盖数据";
    const parts = [label, "状态 " + (item.status || "—"),
      "覆盖 " + (item.covered ?? 0) + "/" + (item.total ?? 0)];
    if (item.source) parts.push("来源 " + item.source);
    if (item.lag_days != null) parts.push("滞后 " + item.lag_days + " 天");
    if (item.last_at != null) parts.push("数据时间 " + stamp(item.last_at));
    if (item.error) parts.push("错误 " + item.error);
    return parts.join(" · ");
  }
  function showShadow(shadow) {
    const s = shadow && typeof shadow === "object" ? shadow : {};
    const required = Number.isFinite(s.required) && s.required > 0 ? s.required : 200;
    const samples = Number.isFinite(s.samples) ? Math.max(0, s.samples) : 0;
    const hits = Number.isFinite(s.hits) ? Math.max(0, s.hits) : 0;
    const starting = !shadow || typeof shadow !== "object" || s.status == null ||
      s.status === "starting" || s.started === false;
    const bar = get("v20-shadow-bar");
    if (bar) {
      bar.max = required;
      bar.value = Math.min(samples, required);
    }
    display("v20-shadow-count", samples + " / " + required);
    const stateNode = get("v20-shadow-state");
    if (stateNode) {
      stateNode.textContent = starting ? "启动中 · 0 / " + required :
        s.ready ? "证据门槛已满足 · 仍仅影子" : "仅影子 · 未放行";
      stateNode.title = [s.error, s.collectors?.snapshot_error, s.collectors?.calls_error].filter(Boolean).join(" · ");
    }
    const legacy = s.legacy && typeof s.legacy === "object" ? s.legacy : null;
    const summary = [];
    if (starting) {
      summary.push("V20 影子采集启动中，样本从 0 开始");
    } else {
      summary.push("每 7.5 分钟记录一次入场检查");
      if (s.started_at != null) summary.push("启动 " + stamp(s.started_at));
    }
    if (legacy && legacy.samples) {
      summary.push("旧账本基线 " + legacy.hits + "/" + legacy.samples + "（" + pct(legacy.accuracy) + "，不计入 200 门）");
    }
    display("v20-shadow-summary", summary.join(" · "));
    if (samples > 0) {
      const parts = ["命中 " + hits + "/" + samples, pct(s.accuracy)];
      if (s.lower != null) parts.push("95% 下限 " + pct(s.lower));
      if (s.target_lower != null) parts.push("门槛 " + pct(s.target_lower));
      if (s.entries && s.entries.pending) parts.push("待到期 " + s.entries.pending);
      if (s.entries && s.entries.ties) parts.push("平局 " + s.entries.ties);
      display("v20-shadow-score", parts.join(" · "));
    } else {
      display("v20-shadow-score", "命中率 —（暂无已判定影子样本）");
    }
    const latest = s.latest && typeof s.latest === "object" ? s.latest : null;
    if (latest && latest.start != null) {
      const entry = latest.is_entry === 1 ? " · 模拟入场 " + sideName(latest.side) : " · 无入场";
      display("v20-shadow-latest", "目标 " + local(latest.start) +
        (latest.book_at ? " · 盘口提前 " + (latest.start-latest.book_at).toFixed(2)+" 秒" : "") +
        (latest.start > Date.now()/1000 ? " · 待复核" : entry));
    } else {
      display("v20-shadow-latest", "等待首次入场检查");
    }
    const checks = s.all_checks && typeof s.all_checks === "object" ? s.all_checks : null;
    const checksNode = get("v20-shadow-allchecks");
    if (checksNode) {
      checksNode.textContent = allChecksText(checks);
      checksNode.title = allChecksTitle(checks);
    }
    const cov = s.coverage && typeof s.coverage === "object" ? s.coverage : {};
    for (const [key, label] of Object.entries(shadowFeatures)) {
      const node = get("v20-cov-" + key);
      if (!node) continue;
      const item = cov[key];
      node.textContent = coverageText(label, item);
      node.dataset.state = item && item.status ? item.status : "pending";
      node.title = coverageTitle(label, item);
    }
  }
  const allCheckNames = {
    depth_buy:"盘口深度方向", agg_net_1m:"主动净流 1m", agg_net_5m:"主动净流 5m",
    agg_large_net_1m:"大单净流 1m", agg_large_net_5m:"大单净流 5m",
    eth_ret_1m:"ETH 1m", eth_ret_5m:"ETH 5m", spot_index_spread_bps:"现货溢价",
    cvd:"CVD", flow_fast:"主动流快", flow_slow:"主动流慢",
  };
  function allChecksText(checks) {
    if (!checks || !Number.isFinite(checks.samples)) return "全检查点研究 —";
    const baseline = checks.baseline && typeof checks.baseline === "object" ? checks.baseline : null;
    const features = checks.features && typeof checks.features === "object" ? checks.features : {};
    const parts = ["10m全检查 " + checks.samples + " 已判定"];
    if (checks.pending) parts.push("待 " + checks.pending);
    if (checks.ties) parts.push("平局 " + checks.ties);
    if (checks.samples > 0) {
      if (baseline && baseline.samples) parts.push("基线 " + baseline.hits + "/" + baseline.samples + " " + pct(baseline.accuracy));
      for (const [key, label] of [["depth_buy","盘口方向"],["agg_large_net_1m","大单1m"]]) {
        const item = features[key];
        if (item && item.samples) parts.push(label + " " + item.hits + "/" + item.samples + " " + pct(item.accuracy));
      }
    }
    return parts.join(" · ");
  }
  function allChecksTitle(checks) {
    if (!checks || !Number.isFinite(checks.samples)) return "10 分钟整点全检查点研究：暂无样本";
    if (checks.samples <= 0) return "10 分钟整点全检查点研究：已判定 0，待判定 " + (checks.pending || 0);
    const baseline = checks.baseline && typeof checks.baseline === "object" ? checks.baseline : null;
    const features = checks.features && typeof checks.features === "object" ? checks.features : {};
    const parts = ["10 分钟整点全检查点研究：非实际入场，不计入 200 门；方向为单变量诊断，样本少且未做多重比较校正"];
    if (baseline && baseline.samples) {
      parts.push("基线 " + baseline.hits + "/" + baseline.samples + " " + pct(baseline.accuracy) +
        (baseline.lower != null ? "（95% 下限 " + pct(baseline.lower) + "）" : ""));
      if (baseline.brier_candidate_up != null) parts.push("candidate_up Brier " + Number(baseline.brier_candidate_up).toFixed(4));
      if (baseline.brier_model_up != null) parts.push("model_up Brier " + Number(baseline.brier_model_up).toFixed(4));
    }
    for (const [key, label] of Object.entries(allCheckNames)) {
      const item = features[key];
      if (!item || !item.samples) continue;
      parts.push(label + " " + item.hits + "/" + item.samples + " " + pct(item.accuracy) +
        (item.lower != null ? "（95% 下限 " + pct(item.lower) + "）" : ""));
    }
    return parts.join(" · ");
  }
  function showKronos(shadow) {
    const s = shadow && typeof shadow === "object" ? shadow : {};
    const required = Number.isFinite(s.required) && s.required > 0 ? s.required : 200;
    const samples = Number.isFinite(s.samples) ? Math.max(0, s.samples) : 0;
    const hits = Number.isFinite(s.hits) ? Math.max(0, s.hits) : 0;
    const starting = !shadow || typeof shadow !== "object" || s.status == null || s.status === "starting";
    const bar = get("kronos-shadow-bar");
    if (bar) { bar.max = required; bar.value = Math.min(samples, required); }
    display("kronos-shadow-count", samples + " / " + required);
    const stateNode = get("kronos-shadow-state");
    if (stateNode) {
      stateNode.textContent = starting ? "启动中 · 0 / " + required :
        s.error ? "研究影子 · 记录异常" :
        s.ready ? "样本门槛已满足 · 仍仅研究" : "仅研究 · 未放行";
      stateNode.title = [s.error, s.calls_error].filter(Boolean).join(" · ");
    }
    display("kronos-shadow-summary", starting ? "Kronos 影子加载中（模型首次加载较慢）" :
      "每 10 分钟整点预测 · 512 根已收盘 1m 现货线 · " + (s.samples_per_forecast || 5) + " 条采样路径" +
      (s.started_at != null ? " · 启动 " + stamp(s.started_at) : ""));
    if (samples > 0) {
      const parts = ["命中 " + hits + "/" + samples, pct(s.accuracy)];
      if (s.lower != null) parts.push("95% 下限 " + pct(s.lower));
      if (s.brier != null) parts.push("Brier " + Number(s.brier).toFixed(4));
      display("kronos-shadow-score", parts.join(" · "));
    } else {
      display("kronos-shadow-score", "命中率 — · Brier —（暂无已判定样本）");
    }
    const latest = s.latest && typeof s.latest === "object" ? s.latest : null;
    if (latest && latest.start != null) {
      const parts = ["目标 " + local(latest.start), sideName(latest.side), "p=" + pct(latest.up_probability)];
      if (latest.pred_return != null) parts.push("预测 " + (latest.pred_return * 100).toFixed(2) + "%");
      if (latest.actual === "up" || latest.actual === "down") parts.push("实际 " + sideName(latest.actual) + (latest.hit === 1 ? " ✓" : " ✗"));
      else if (latest.actual === "tie") parts.push("平局");
      else parts.push("待到期");
      if (latest.inference_ms != null) parts.push("推理 " + Number(latest.inference_ms).toFixed(0) + "ms");
      display("kronos-shadow-latest", parts.join(" · "));
    } else {
      display("kronos-shadow-latest", "等待首次预测");
    }
    display("kronos-shadow-meta", "模型 " + (s.model || "Kronos-small") +
      (s.device ? " · " + s.device : "") +
      " · 待到期 " + (s.pending ?? 0) + " · 平局 " + (s.ties ?? 0) +
      (s.error ? " · 异常 " + s.error : "") + (s.calls_error ? " · 结果库 " + s.calls_error : ""));
  }

  const reasons = {
    stale: "缺有效快照", news: "重要新闻冷静期", news_unknown: "新闻源未同步",
    us_open: "美股开盘避让时段", cooldown: "连续失误冷却中", invalid: "波浪结构失效",
    structure: "等待调整浪", location: "未到区间极值", volatility: "波幅超出范围",
    mixed: "方向或 RSI 未确认", boundary: "缺开盘指数"
  };
  const number = (x, n=2) => x == null ? "—" : x.toFixed(n);
  const price = x => x == null ? "—" : usd.format(x);
  const score = s => s?.samples ? pct(s.accuracy) + " · " + s.hits + "/" + s.samples : "暂无已判定样本";
  const local = t => clock.format(t*1000);
  const tone = n => n > 0 ? "up" : n < 0 ? "down" : "";
  const put = (id, value, n=0) => {
    display("bne-"+id, value);
    get("bne-"+id).dataset.tone = tone(n);
  };
  const stages = ["启动","回撤","主推","整理","延伸","首反","反抽","终段"];
  const steps = Array.from("12345ABC", (name, i) => {
    const step = document.createElement("span");
    const label = document.createElement("b");
    label.textContent = name;
    step.append(label, stages[i]);
    get("bne-steps").append(step);
    return {name,step};
  });
  const factors = ["EWO (5,35)", "RSI (6 / 14)", "MACD 柱 (12,26,9)", "10m 主动净额 · USDT", "ATR (14) · 扩张", "相邻波幅比"].map(label => {
    const box = document.createElement("div");
    const text = document.createElement("b");
    const meter = document.createElement("progress");
    meter.setAttribute("aria-label", label+" 相对幅度");
    box.append(label,text,meter);
    get("bne-factors").append(box);
    return (value, ratio, direction=0) => {
      text.textContent = value;
      text.dataset.tone = tone(direction);
      meter.value = Math.min(1, Math.abs(ratio || 0));
      meter.style.setProperty("--fill", direction ? direction>0 ? "var(--green)" : "var(--red)" : "var(--cyan)");
    };
  });
  const levels = Array.from({length:16}, (_,i) => {
    const node = document.createElement("span");
    if (!(i%2)) node.dataset.tone = i%4 ? "down" : "up";
    get("bne-levels").append(node);
    return node;
  });
  function flow(f) {
    const book = f?.depth;
    if (book) {
      const unit = Math.max(f.atr, 0.0001);
      factors[0](number(f.ewo), f.ewo/(unit*3), f.ewo);
      factors[1](number(f.rsi6,1)+" / "+number(f.rsi14,1), f.rsi14/100, f.rsi6-f.rsi14);
      factors[2](number(f.macd), f.macd/unit, f.macd);
      factors[3](number(f.cvd/1e6)+"M", f.cvd/1e7, f.cvd);
      factors[4](number(f.atr)+" · "+number(f.expansion)+"×", f.expansion/2);
      factors[5](number(f.fib,3), f.fib/2);
    } else factors.forEach(update => update("—",0));
    put("buy","买 "+pct(book?.buy),1);
    put("sell","卖 "+pct(book ? 1-book.buy : null),-1);
    put("spread","价差 "+number(book?.spread));
    get("bne-book").value = book?.buy || 0;
    get("bne-book").hidden = !book;
    levels.forEach((el,i) => {
      const pair = book?.[i%4 < 2 ? "bids" : "asks"][i>>2];
      el.textContent = i%2 ? number(pair?.[1],5) : price(pair?.[0]);
    });
  }

  const methods = {spot_index:"现货＋指数",wave:"波浪确认",votes:"指标多数",index:"指数模型",momentum:"指数动量"};
  const PAGE_SIZE=10;
  function ledger(prefix, entry) {
    const table=get(prefix+"-history"), pager=get(prefix+"-pages");
    let page=1, previous, latest;
    function pageButton(label,target,disabled,current,aria) {
      const button=document.createElement("button");
      button.type="button";
      button.textContent=label;
      if(aria) button.setAttribute("aria-label",aria);
      if(current) button.setAttribute("aria-current","page");
      if(disabled) button.disabled=true;
      else button.onclick=()=>{page=target;render(latest);};
      return button;
    }
    function renderPager(total,pages) {
      if(!pager) return;
      pager.replaceChildren();
      pager.hidden=total===0;
      if(total===0) return;
      pager.append(pageButton("‹ 上一页",Math.max(1,page-1),page<=1,false,"上一页"));
      const numbers=new Set([1,pages]);
      for(let p=Math.max(1,page-2);p<=Math.min(pages,page+2);p++) numbers.add(p);
      let last=0;
      for(const p of [...numbers].sort((a,b)=>a-b)) {
        if(p-last>1) {
          const gap=document.createElement("span");
          gap.className="page-gap"; gap.textContent="…";
          pager.append(gap);
        }
        pager.append(pageButton(String(p),p,false,p===page,"第 "+p+" 页"));
        last=p;
      }
      pager.append(pageButton("下一页 ›",Math.min(pages,page+1),page>=pages,false,"下一页"));
      const info=document.createElement("span");
      info.className="page-info";
      info.textContent="第 "+page+" / "+pages+" 页 · 每页 "+PAGE_SIZE+" 笔 · 共 "+total+" 笔";
      pager.append(info);
    }
    function render(stats) {
      latest=stats;
      const rows=stats?.rows ?? [];
      const pages=Math.max(1,Math.ceil(rows.length/PAGE_SIZE));
      page=Math.min(Math.max(1,page),pages);
      const start=(page-1)*PAGE_SIZE;
      const visible=rows.slice(start,start+PAGE_SIZE);
      const now=Date.now()/1000;
      const key=JSON.stringify([page,visible,rows.length,stats?.samples,stats?.hits,stats?.ties,
        stats?.missing,visible.filter(r=>r.settle==null && r.end+1<=now).length]);
      if (key===previous) return;
      previous=key;
      table.replaceChildren();
      for (const r of visible) {
        const tr=table.insertRow();
        const result=r.hit===1 ? "命中" : r.hit===0 ? "未命中" : r.actual==="tie" ? "平局" :
          r.end+1<=now ? "缺结算" : "待到期";
        const method=[methods[r.method] || "—",r.caution ? (reasons[r.caution] || r.caution) : ""].filter(Boolean).join(" · ");
        const cells=[stamp(r.start)+":"+local(r.start).slice(-2),directionLabel(direction(r.side)),
          price(r.entry),local(r.end),price(r.settle),result,r.samples ? pct(r.accuracy) : "—",method];
        for (const v of cells) tr.insertCell().textContent=v;
        if (r.samples) {
          const count=document.createElement("span");
          count.textContent=" · "+r.hits+"/"+r.samples;
          tr.cells[6].append(count);
        }
        tr.cells[1].dataset.tone=r.side;
        tr.cells[5].dataset.tone=r.hit===1 ? "up" : r.hit===0 ? "down" : "";
      }
      if(!rows.length) {
        const cell=table.insertRow().insertCell();
        cell.colSpan=8;
        cell.textContent=stats ? (entry ? "暂无符合条件的入场" : "暂无预测数据") : "正在连接本地服务";
      }
      renderPager(rows.length,pages);
      display(prefix+"-total",stats ? "命中率 "+score(stats) : "—");
      display(prefix+"-quality",stats ? "平局 "+stats.ties+" · 缺结算 "+stats.missing+
        (entry ? " · 含历史规则" : " · 含未入场预测") : "等待同步");
    }
    return render;
  }
  const entries=ledger("bne-entry",true), forecasts=ledger("bne",false);
  const trialReasons={
    price:"价格未确认反转",flow:"量能或主动流不足",momentum:"动量未转向",
    location:"未到区间极值",narrow:"窄幅横盘",acceleration:"反转力度不足",
    paused:"连续失误暂停",eligibility:"方向或避让条件未通过",book:"盘口方向不符",
    samples:"分组样本不足",ev:"模拟净期望未达标",risk:"持仓或日限额限制",
    recheck:"到点复核未通过",depth:"盘口持续性不足",fallback:"指数逆向",missing:"缺有效快照"
  };
  const v22Reasons = Object.assign({}, trialReasons, {
    probability:"概率低于 56% 阈值", book:"盘口方向不符", samples:"分组样本不足",
  });
  const armLine = r => r && r.samples
    ? r.hits+"/"+r.samples+" · "+pct(r.accuracy)+" · 净 "+signed.format(r.net)+" · 回撤 "+r.drawdown.toFixed(2)
    : "暂无样本";
  function renderMonitor(v) {
    const m=v?.monitor, a=v?.recent, r=v?.research;
    const e=v?.entries;
    get("bne-v22-ledger").hidden=!e;
    if (e) {
      display("bne-v22-live","V22 新规则 "+armLine(e.live));
      display("bne-v22-legacy","旧账本 "+armLine(e.legacy));
    }
    get("bne-coverage").hidden=!m?.expected;
    if (m?.expected) {
      const outcome=m.results.samples ? " · "+armLine(m.results) : "";
      display("bne-window",stamp(m.first)+" 起 · 模拟入场 "+m.entered+outcome);
      display("bne-gaps","预检 "+m.observed+"/"+m.expected+" · 漏采 "+m.missed);
      display("bne-v22-path",[
        "未到极值 "+m.outside, "反转未确认 "+m.confirmation, "概率或样本不足 "+m.calibration,
        "其他限制 "+m.other, "预检通过但未入场 "+m.unfilled
      ].join(" · "));
    } else display("bne-v22-path","");
    get("bne-recent").hidden=!a;
    if (a) {
      display("bne-recent-score","V22 "+armLine(a.baseline)+" · 双倍成本净 "+signed.format(a.baseline.stress));
      const result=a.candidate.samples ? armLine(a.candidate) : a.confirmed+" 次技术确认，0 笔入场";
      display("bne-recent-trial","V23 "+result+(a.passed ? "" : " · 历史验证未通过，仅做研究"));
      const detail = r?.brier ? " · 同轮 Brier（越低越好）V22 "+r.brier[0].toFixed(4)+" / V23 "+r.brier[1].toFixed(4) : "";
      display("bne-research",v.research_error ? "V23 诊断记录异常" : !v.prior_current ? "V23 当季校准不可用" :
        r ? "V23 新预检 "+r.seen+" · 技术确认 "+r.confirmed+" · 概率配对 "+r.paired+detail : "");
    }
  }
  function renderV22(v) {
    renderMonitor(v);
    const box=get("bne-validation");
    box.hidden=!v;
    if (!v) return;
    display("bne-mode", v.error ? "记录异常" : v.active ? "已启用" : "未启用");
    display("bne-progress-label","p≥"+pct(v.threshold)+" · 每季初重估 "+v.window_days+" 天");
    display("bne-v22-rule", v.method || "");
    const hist=get("bne-v22-history");
    const periods=(v.validation?.periods || []);
    const nodes=periods.map(p => {
      const div=document.createElement("div");
      div.className="v22-period";
      const title=document.createElement("span");
      title.textContent=p.label+(p.settlement==="现货开盘近似" ? "（现货近似）" : "");
      const base=document.createElement("b");
      base.textContent="原版 "+armLine(p.arms.original);
      const cand=document.createElement("b");
      cand.textContent="V22 "+armLine(p.arms.v22_primary);
      div.append(title,base,cand);
      return div;
    });
    hist.replaceChildren(...nodes);
    const c=v.current || {};
    const parts=[v.latest ? local(v.latest.start)+" 入场预检已锁定" : "当前行情"];
    if (c.cohort) parts.push(c.cohort);
    if (c.probability != null) parts.push("先验 "+pct(c.probability)+" · "+c.samples+" 笔");
    if (c.reason) parts.push(v22Reasons[c.reason] || c.reason);
    display("bne-trial-latest", parts.join(" · ") || "等待当前极值");
    const meta=v.calibration || {};
    const window = meta.left && meta.quarter_start
      ? " · 本季训练窗 "+utcDate(meta.left)+" 至 "+utcDate(meta.quarter_start)+"（UTC）"
      : "";
    display("bne-trial-summary", "历史归档 "+(meta.rows ?? "—")+" 条 · 已判定实时极值（含未入场） "+(meta.live_rows ?? "—")+
      " 条 · 归档截至 "+(meta.last_label || (meta.until ? local(meta.until) : "—"))+window+
      (v.passed ? " · 原三段验证通过" : ""));
    const limits=get("bne-v22-limits");
    limits.replaceChildren(...((v.validation?.limits || []).map(text => {
      const li=document.createElement("li"); li.textContent=text; return li;
    })));
  }
  function renderCalls(seq) {
    renderV22(seq?.v22);
    entries(seq);
    forecasts(seq?.predictions);
    const info=seq?.strategy, status=get("bne-strategy");
    status.hidden=!info;
    if (info) {
      const regimes={uptrend:"单边上涨",downtrend:"单边下跌",wide:"宽幅震荡",narrow:"窄幅横盘"};
      const pause=info.paused ? (info.left_zone ? "三连错已暂停，等待新极值" : "三连错已暂停，等待离开原极值区") : "连续失误 "+info.streak+" / 3";
      const why={price:"价格未确认反转",flow:"成交量或订单流未确认",momentum:"动量未确认",
        narrow:"窄幅暂停",book:"盘口未确认",samples:"校准样本不足",ev:"模拟净期望未达标",
        probability:"概率低于 56% 阈值",eligibility:"初筛未通过"};
      const prior = info.threshold != null
        ? (info.probability == null
          ? "等待极值 · 每季初重估 "+info.window_days+" 天 · 阈值 "+pct(info.threshold)
          : "先验 "+pct(info.probability)+" · "+info.samples+
            " 笔 · "+info.window_days+" 天（每季初重估）· 阈值 "+pct(info.threshold))
        : (info.probability==null ? "" : sideName(info.side)+"历史校准 "+pct(info.probability)+" · "+
          info.samples+" 笔 · 模拟净期望 "+pct(info.ev));
      display("bne-strategy",[regimes[info.regime] || "等待行情",pause,info.paused ? "" : why[info.reason],
        prior].filter(Boolean).join(" · "));
    }
  }

  const dock=get("bne-dock");
  const dockButtons=[...dock.querySelectorAll("[data-bne-dock]")];
  function setDockTarget(name) {
    dockButtons.forEach(button => {
      if (["forecast","entry"].includes(button.dataset.bneDock)) {
        button.setAttribute("aria-pressed", String(button.dataset.bneDock===name));
      }
    });
  }
  function syncDock() {
    setDockTarget(location.hash==="#bne-entries" ? "entry" : "forecast");
  }
  syncDock();
  window.addEventListener("hashchange",syncDock);
  function scrollToBne(id, block="start") {
    const node=get(id);
    if (node) node.scrollIntoView({behavior:"smooth", block});
  }
  dockButtons.forEach(button => button.addEventListener("click", () => {
    const action=button.dataset.bneDock;
    if (action==="forecast" || action==="entry") {
      const target=action==="entry" ? "bne-entries" : "bne-log";
      history.replaceState(null,"","#"+target);
      setDockTarget(action);
      scrollToBne(target);
    } else if (action==="wave") {
      scrollToBne("binance-event");
    } else if (action==="rules") {
      const details=get("bne-policy")?.closest("details");
      if (details) { details.open=true; details.scrollIntoView({behavior:"smooth", block:"start"}); }
    } else if (action==="alert") {
      const reminder=get("bne-reminder");
      if (reminder && !reminder.hidden) reminder.scrollIntoView({behavior:"smooth", block:"center"});
      else {
        const button=get("bne-alert");
        if (button && !button.hidden) {
          button.scrollIntoView({behavior:"smooth", block:"center"});
          button.focus({preventScroll:true});
        } else scrollToBne("binance-event");
      }
    }
  }));

  const alertButton=get("bne-alert");
  function renderAlert(setting) {
    alertButton.hidden=!setting?.available;
    if (alertButton.hidden) return;
    alertButton.setAttribute("aria-pressed",String(setting.enabled));
    alertButton.title="模拟入场提前 1 分钟提醒，点击"+(setting.enabled ? "关闭" : "开启");
    display("bne-alert",setting.error ? "Mac 提醒异常" : setting.enabled ? "Mac 提醒已开" : "开启 Mac 提醒");
  }
  alertButton.onclick=async()=>{
    alertButton.disabled=true;
    try {
      const enabled=alertButton.getAttribute("aria-pressed")!=="true";
      const response=await fetch("/api/binance/reminders",{
        method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({enabled})
      });
      if(!response.ok) throw new Error("无法更新提醒");
      renderAlert(await response.json());
    } catch {
      display("bne-alert","设置失败，点击重试");
    } finally { alertButton.disabled=false; }
  };

  function showCurrent(state) {
    const cur = state.current;
    const f = state.wave?.fresh ? state.wave : null;
    const live = cur?.fresh && cur.current != null;
    const w = f?.wave;
    put("live", f && live ? "● 现货与指数在线" : !f && !live ? "等待行情" : !f ? "现货重连中" : "指数重连中", f && live ? 1 : 0);
    put("age",live ? local(cur.current_at) : "未同步");
    put("spot",price(f?.price));
    const seq=state.sequence;
    const now=Date.now()/1000;
    const call=seq?.current?.start<=now && now<seq.current.end ? seq.current : null;
    const base=call || cur;
    const gap = live && base?.entry != null ? cur.current-base.entry : null;
    put("price",live ? price(cur.current) : "—",gap);
    put("gap",gap == null ? "—" : signed.format(gap), gap);
    put("entry",price(base?.entry));
    put("round",base ? (call ? "模拟 " : "指数 ")+local(base.start)+" – "+local(base.end) : "等待行情");
    const left = base ? Math.max(0,Math.min(600,Math.ceil(base.end-now))) : 0;
    put("count",base ? [Math.floor(left/60),left%60].map(v=>String(v).padStart(2,"0")).join(":") : "--:--");
    get("bne-progress").value = base ? 600-left : 0;
    if (!alertButton.disabled) renderAlert(state.reminders);
    const seconds=seq ? Math.ceil(seq.next_at-now) : 0;
    const noticeWindow=live && f && seq?.entry_interval===450 && seconds>0 && seconds<=60;
    const upcoming=noticeWindow && seq.notice_at>=seq.next_at-60 && seq.notice_at<seq.next_at-57 && seq.notice_at<=now ? direction(seq.preview) : 0;
    const reminder=get("bne-reminder");
    reminder.hidden=!upcoming;
    put("reminder",upcoming ? "模拟入场预览 "+local(seq.next_at)+" · "+directionLabel(upcoming)+
        " · "+seconds+" 秒后复核" : "",upcoming);
    const locked=direction(call?.side);
    renderCalls(seq);
    const bias = live && f ? f.raw_bias : 0;
    put("position",pct(f?.loc));
    put("expiry",call ? local(call.end) : "—");
    put("locked",call ? local(call.start)+" · "+price(call.entry) : "—");
    put("next",seq ? String(seq.daily_entries ?? "—")+" / "+String(seq.daily_cap ?? 25) : "—");
    put("score",score(seq));
    const stage = w?.stage;
    const index = steps.findIndex(x=>x.name===stage);
    put("stage",index < 0 ? f ? "等待波段确认" : "等待现货快照" :
      (w.trend > 0 ? "上行" : "下行")+" · "+stage+" 浪"+stages[index]+(w.failure ? "失效" : "候选"));
    steps.forEach(({step},i)=>step.className = i===index ? w.failure ? "failed" : "active" : "");
    const checks = w?.checks.length ? ["二浪回撤 "+pct(w.checks[0]),"三浪 / 一浪 "+number(w.checks[1])+"×"] : [];
    if (index===3) checks.push(w.failure ? "四浪重叠" : "四浪未重叠");
    if (!checks.length) checks.push(w?.points.length ? "已确认 "+w.points.length+" 个拐点" : "等待连续数据");
    get("bne-checks").replaceChildren(...checks.map(text => {
      const el = document.createElement("span");
      el.textContent = text;
      return el;
    }));
    put("zone","失效参考 "+price(w?.invalid)+(w?.targets.length ? "　五浪投射 "+w.targets.map(price).join(" – ") : "")
      + (f?.loc == null ? "" : "　区间位置 "+pct(f.loc)));
    const side=locked || upcoming;
    put("signal",side ? directionLabel(side)+(side>0 ? " CALL" : " PUT") : live && f ? "等待入场" : "等待行情",side);
    get("bne-conflict").hidden=!(bias && locked && bias!==locked);
    put("reason",call ? methods[call.method]+" · "+local(call.end)+" 到期"+(call.caution ? " · "+reasons[call.caution] : "") :
        seq?.error ? "记录异常" : upcoming ? local(seq.next_at)+" 复核" : "只记录通过筛选的模拟入场");
    put("asof",call ? "方向已锁定" : upcoming ? "入场预览" : "仅模拟");
    put("vote",f ? f.count+"/8" : "—");
    display("bne-majority", f ? "指标同向" : "待同步");
    get("bne-arc").setAttribute("stroke-dasharray",(f?.count || 0)+" 8");
    get("bne-arc").dataset.tone = tone(f?.raw_bias);
    const detail = f ? f.votes.map((v,i)=>["波浪","EMA","EWO","RSI","MACD","主动净额","深度","实体"][i]+(v>0 ? " ↑" : v<0 ? " ↓" : " —")).join("  ") : "";
    get("bne-verdict").title = detail;
    display("bne-explain",detail || "等待同步");
    const stats = seq;
    const payout=seq?.strategy?.payout ?? .8, cost=seq?.strategy?.cost ?? .01;
    const ev = stats?.samples >= 40 ? "历史等额模拟（含旧规则） "+pct(stats.accuracy*(1+payout)-1-cost) : "模拟样本不足 40 笔，暂不估算期望";
    put("policy","筛选模拟 · 近 30 分钟最高/最低 10% 区 · 每日最多 25 次 · 假设净支付 "+pct(payout)+" · 成本预留 "+pct(cost)+" · 保本命中率 "+((1+cost)/(1+payout)*100).toFixed(2)+"% · "+ev);
    flow(f);
    entryIndex = live ? base.entry : null;
    bars = f?.bars || [];
    draw();
  }
  const canvas = get("bne-chart");
  const ctx = canvas.getContext("2d");
  let entryIndex=null, bars=[], minutes=1, count=88, offset=0, cursor=null, drag=null, stride=7;
  const indicatorState={ema7:true, ema25:true, ema99:true, boll:false, kdj:true};
  const indicatorButtons=[...document.querySelectorAll("#bne-indicators [data-indicator]")];
  function syncIndicatorButtons(){
    indicatorButtons.forEach(button=>button.setAttribute("aria-pressed",String(Boolean(indicatorState[button.dataset.indicator]))));
  }
  indicatorButtons.forEach(button=>button.addEventListener("click",()=>{
    const key=button.dataset.indicator;
    indicatorState[key]=!indicatorState[key];
    syncIndicatorButtons();
    draw();
  }));
  syncIndicatorButtons();

  function emaValues(values, period) {
    if (!values.length) return [];
    const out=[values[0]], k=2/(period+1);
    for (let i=1;i<values.length;i++) out.push(out[i-1]+k*(values[i]-out[i-1]));
    return out;
  }
  function bollingerValues(values, period=20, mult=2) {
    return values.map((_,i)=>{
      if (i<period-1) return {mid:null,up:null,low:null};
      let sum=0, sq=0;
      for (let q=i-period+1;q<=i;q++){sum+=values[q]; sq+=values[q]*values[q];}
      const mid=sum/period, variance=Math.max(0,sq/period-mid*mid), sd=Math.sqrt(variance);
      return {mid,up:mid+mult*sd,low:mid-mult*sd};
    });
  }
  function kdjValues(highs, lows, closes, period=9) {
    const k=[], d=[], j=[]; let pk=50, pd=50;
    for (let i=0;i<closes.length;i++) {
      if (i<period-1){k.push(null); d.push(null); j.push(null); continue;}
      let hi=-Infinity, lo=Infinity;
      for (let q=i-period+1;q<=i;q++){hi=Math.max(hi,highs[q]); lo=Math.min(lo,lows[q]);}
      const rsv=hi>lo ? (closes[i]-lo)/(hi-lo)*100 : 50;
      pk=(2*pk+rsv)/3; pd=(2*pd+pk)/3;
      k.push(pk); d.push(pd); j.push(3*pk-2*pd);
    }
    return {k,d,j};
  }

  function draw() {
    const width = canvas.clientWidth, height = canvas.clientHeight;
    if (!width || !height) return;
    const scale = window.devicePixelRatio || 1;
    canvas.width = Math.round(width*scale);
    canvas.height = Math.round(height*scale);
    ctx.scale(scale,scale);
    ctx.font = "11px monospace";
    const muted="#899ab0", grid="#1b2636", green="#20d79a", red="#fb566d", gold="#ffc943";
    const cyan="#50dfec", violet="#b196ff", blue="#74b9ff", pink="#ff9c93";
    function label(x,y,text,color=muted) { ctx.fillStyle=color; ctx.fillText(text,x,y); }
    function line(x,y,x1,y1,color=grid) {
      ctx.strokeStyle=color;
      ctx.beginPath();ctx.moveTo(x,y);ctx.lineTo(x1,y1);ctx.stroke();
    }
    if (!bars.length) {
      put("legend","等待连续行情");
      label(18,35,"暂无实时快照");
      return;
    }
    const showKdj=indicatorState.kdj;
    const mainH=height*(showKdj ? 0.53 : 0.69);
    const volHeight=height*(showKdj ? 0.08 : 0.14);
    const ewoBase=height*(showKdj ? 0.71 : 0.85);
    const ewoHeight=height*(showKdj ? 0.07 : 0.08);
    const kdjTop=height*0.77, kdjBottom=height*0.955;
    const W=width-76;
    const n=Math.min(bars.length,Math.max(12,Math.round(count*Math.min(1,W/580))));
    offset=Math.min(Math.max(0,offset),bars.length-n);
    const startIndex=bars.length-offset-n;
    const visible=bars.slice(startIndex,bars.length-offset);
    const closes=bars.map(b=>b[4]);
    const ema7=emaValues(closes,7), ema25=emaValues(closes,25), ema99=emaValues(closes,99);
    const boll=bollingerValues(closes,20,2);
    const kdj=kdjValues(bars.map(b=>b[2]),bars.map(b=>b[3]),closes,9);
    const range=[];
    visible.forEach(b=>range.push(b[2],b[3],b[4]));
    if (indicatorState.ema7) range.push(...ema7.slice(startIndex,startIndex+n));
    if (indicatorState.ema25) range.push(...ema25.slice(startIndex,startIndex+n));
    if (indicatorState.ema99) range.push(...ema99.slice(startIndex,startIndex+n));
    if (indicatorState.boll) boll.slice(startIndex,startIndex+n).forEach(v=>{if(v.up!=null) range.push(v.up,v.low,v.mid);});
    const hi=Math.max(...range), lo=Math.min(...range);
    const vol=Math.max(.001,...visible.map(b=>b[5]));
    const osc=Math.max(.001,...visible.map(b=>Math.abs(b[8]||0)));
    stride=(W-8)/n;
    const x=i=>6+stride*(i+.5);
    const y=v=>14+(hi-v)*(mainH-32)/Math.max(.001,hi-lo);
    const barWidth=Math.max(1,stride*.72);
    for (let i=0;i<5;i++) {
      const v=lo+(hi-lo)*i/4;
      line(0,y(v),W,y(v));
      label(W+5,y(v)+4,price(v));
    }
    line(0,mainH+2,width,mainH+2);
    label(8,mainH+volHeight+11,"VOL",muted);
    label(8,ewoBase-5,"EWO (5,35)",muted);
    visible.forEach((b,i)=>{
      const px=x(i), color=b[4]>=b[1] ? green : red;
      if (i%Math.ceil(n/Math.max(2,Math.floor(W/94)))===0) {
        line(px,0,px,height-21);
        label(Math.max(4,px-16),height-6,local(b[0]).slice(0,5));
      }
      line(px,y(b[2]),px,y(b[3]),color);
      ctx.fillStyle=color;
      ctx.fillRect(px-barWidth/2,y(Math.max(b[1],b[4])),barWidth,Math.max(1,Math.abs(y(b[1])-y(b[4]))));
      ctx.fillStyle=color+"42";
      ctx.fillRect(px-barWidth/2,mainH+2,barWidth,-volHeight*b[5]/vol);
      if (b[8] != null) {
        ctx.fillStyle=(b[8]>=0 ? green : red)+"b8";
        ctx.fillRect(px-barWidth/2,ewoBase,barWidth,-ewoHeight*b[8]/osc);
      }
    });
    function strokeSeries(series, color, mapper, dash=[]) {
      ctx.save(); ctx.strokeStyle=color; ctx.lineWidth=1.45; ctx.setLineDash(dash); ctx.beginPath();
      let started=false;
      for (let i=0;i<n;i++) {
        const value=series[startIndex+i];
        if (value==null || !Number.isFinite(value)) { started=false; continue; }
        const px=x(i), py=mapper(value);
        if (!started) { ctx.moveTo(px,py); started=true; } else ctx.lineTo(px,py);
      }
      ctx.stroke(); ctx.restore();
    }
    if (indicatorState.ema7) strokeSeries(ema7,gold,y);
    if (indicatorState.ema25) strokeSeries(ema25,violet,y);
    if (indicatorState.ema99) strokeSeries(ema99,cyan,y);
    if (indicatorState.boll) {
      strokeSeries(boll.map(v=>v.up),blue,y,[4,3]);
      strokeSeries(boll.map(v=>v.low),blue,y,[4,3]);
      strokeSeries(boll.map(v=>v.mid),blue,v=>y(v),[]);
    }
    if (showKdj) {
      const ky=v=>kdjTop+(100-Math.max(-20,Math.min(120,v)))*(kdjBottom-kdjTop)/120;
      line(0,kdjTop,W,kdjTop,grid);
      [20,50,80].forEach(v=>{ line(0,ky(v),W,ky(v),v===50?"#26364a":grid); label(W+4,ky(v)+4,String(v),muted); });
      label(8,kdjTop+12,"KDJ (9,3,3)",pink);
      strokeSeries(kdj.k,gold,ky);
      strokeSeries(kdj.d,violet,ky);
      strokeSeries(kdj.j,pink,ky);
    }
    ctx.lineWidth=1;
    const last=visible.at(-1), color=last[4]>=last[1] ? green : red;
    ctx.setLineDash([4,4]);
    if (!offset && entryIndex != null && entryIndex >= lo && entryIndex <= hi) {
      const ref=y(entryIndex);
      line(0,ref,W,ref,gold);
      ctx.fillStyle="#111a26";
      ctx.fillRect(3,ref-15,132,15);
      label(7,ref-4,"参考起点 "+price(entryIndex),gold);
    }
    line(0,y(last[4]),W,y(last[4]),color);
    ctx.fillStyle=color;
    ctx.fillRect(W,y(last[4])-9,75,18);
    label(W+5,y(last[4])+4,price(last[4]),"#07101a");
    let b=last, index=n-1;
    if (cursor) {
      index=Math.max(0,Math.min(n-1,Math.floor((cursor.x-6)/stride)));
      b=visible[index];
      line(x(index),0,x(index),height-18,muted);
      line(0,cursor.y,W,cursor.y,muted);
    }
    const at=startIndex+index;
    const legendParts=[];
    if (indicatorState.ema7) legendParts.push("EMA7 "+number(ema7[at]));
    if (indicatorState.ema25) legendParts.push("EMA25 "+number(ema25[at]));
    if (indicatorState.ema99) legendParts.push("EMA99 "+number(ema99[at]));
    if (indicatorState.boll && boll[at]?.mid != null) legendParts.push("BOLL "+number(boll[at].up)+"/"+number(boll[at].mid)+"/"+number(boll[at].low));
    if (showKdj) legendParts.push("K "+number(kdj.k[at],1)+" D "+number(kdj.d[at],1)+" J "+number(kdj.j[at],1));
    put("legend",local(b[0]).slice(0,5)+"　O "+price(b[1])+"　H "+price(b[2])+"　L "+price(b[3])+"　C "+price(b[4])+"　VOL "+number(b[5])+"　EWO "+number(b[8])+"　"+legendParts.join(" "));
    const active=[];
    if (indicatorState.ema7) active.push("EMA 7");
    if (indicatorState.ema25) active.push("EMA 25");
    if (indicatorState.ema99) active.push("EMA 99");
    if (indicatorState.boll) active.push("BOLL (20,2)");
    if (showKdj) active.push("KDJ (9,3,3)");
    put("indicator-legend",active.join(" · ")+"　VOL　EWO (5,35)");
  }
  canvas.addEventListener("wheel", e=>{
    e.preventDefault();
    count=Math.max(18,Math.min(180,count+(e.deltaY>0 ? 8 : -8)));
    draw();
  },{passive:false});
  canvas.onpointerdown=e=>{
    drag={x:e.clientX,offset};
    canvas.setPointerCapture(e.pointerId);
  };
  canvas.onpointermove=e=>{
    cursor={x:e.offsetX,y:e.offsetY};
    if (drag) offset=drag.offset+Math.round((e.clientX-drag.x)/stride);
    draw();
  };
  canvas.onpointerleave=canvas.onpointercancel=canvas.onpointerup=()=>{cursor=drag=null;draw();};
  new ResizeObserver(draw).observe(canvas);

  let request, lastTable;
  async function refresh() {
    const page=document.body.dataset.page;
    if (request || document.hidden || !["signals","review"].includes(page)) return;
    const token=request=new AbortController();
    const timer=setTimeout(()=>token.abort(),4000);
    try {
      const response=await fetch("/api/binance/contracts?minutes="+minutes,{cache:"no-store",signal:token.signal});
      if (!response.ok) throw new Error("服务不可用");
      const data=await response.json();
      if (request!==token) return;
      showCurrent(data);
      const key=JSON.stringify([data.review.rows[0],data.review.scored,data.review.missing]);
      if (lastTable!==key) {showReview(data.review);lastTable=key;}
      showShadow(data.v20_shadow);
      showKronos(data.kronos_shadow);
    } catch (error) {
      if (request!==token) return;
      showCurrent({});
      display("binance-review-summary","本地服务连接中断，等待重新同步");
      showShadow(undefined);
      showKronos(undefined);
      lastTable=null;
      console.warn(error.message);
    } finally {
      clearTimeout(timer);
      if (request===token) request=null;
    }
  }
  function reload() {
    if (document.hidden) showCurrent({});
    request?.abort();
    request=null;
    void refresh();
  }
  get("bne-tabs").onclick=e=>{
    if (e.target.tagName!=="BUTTON") return;
    offset=0;count=88;cursor=null;
    if (e.target.id==="bne-reset") {draw();return;}
    minutes=parseInt(e.target.textContent,10);
    get("bne-tabs").querySelectorAll("[aria-pressed]").forEach(el=>el.setAttribute("aria-pressed",String(el===e.target)));
    bars=[];draw();reload();
  };
  get("binance-review-prev").onclick=()=>{reviewPage--;renderReview();};
  get("binance-review-next").onclick=()=>{reviewPage++;renderReview();};
  window.addEventListener("hashchange",reload);
  document.addEventListener("visibilitychange",reload);
  void refresh();
  setInterval(refresh,1000);
})();
