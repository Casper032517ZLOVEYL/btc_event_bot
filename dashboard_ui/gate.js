"use strict";

(() => {
  const get = id => document.getElementById(id);
  const clock = new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai", month: "numeric", day: "numeric",
    hourCycle: "h23", hour: "2-digit", minute: "2-digit", second: "2-digit",
  });
  const percent = value => value == null ? "—" : (value * 100).toFixed(2) + "%";
  const time = value => clock.format(value * 1000);
  const modelNames = {original: "原模型", time_scaled: "剩余时间调整", market_blend: "剩余时间调整＋盘口",
    market: "纯盘口", market_twap: "TWAP 修正盘口"};

  function display(id, value) {
    const node = get(id);
    if (node.textContent !== value) node.textContent = value;
  }

  const reviewStage = get("gate-review-stage");
  const reviewPrev = get("gate-review-prev");
  const reviewNext = get("gate-review-next");
  let reviewPage = 1;
  let reviewRequest = 0;
  let reviewKey;
  const sideName = side => ({up: "涨", down: "跌"})[side];
  const methodNames = {model: "走步模型", market: "盘口基准"};
  const hitRate = ({hits, samples}) => samples ? percent(hits / samples) + `（${hits}/${samples}）` : "—";

  function renderOpeningComparison(opening) {
    get("gate-opening-comparison").hidden = !opening;
    if (!opening) return;
    const late = opening.late_window.join("–") + " 秒盘口";
    function format({samples, eligible, first_model, first_market, late_market}) {
      if (!samples) return "等待有双时点报价的结算轮次";
      return "已配对 " + samples + "/" + eligible + " 轮 · "
        + "首条模型 " + hitRate({hits: first_model, samples}) + " · "
        + "首条盘口 " + hitRate({hits: first_market, samples}) + " · "
        + late + " " + hitRate({hits: late_market, samples});
    }
    display("gate-opening-history", "历史同轮对照 · " + format(opening.history));
    display("gate-opening-trial", "前瞻跟踪（" + time(opening.trial_start) + " 起） · " + format(opening.trial));
  }

  function renderRegimeComparison(report) {
    get("gate-regime-comparison").hidden = !report;
    if (!report) return;
    const {counts, latest, trend} = report;
    const names = {trend: "单边趋势", range: "来回震荡", mixed: "混合或低波动", unknown: "行情不足"};
    const current = latest?.regime === "trend" ? (latest.direction === "up" ? "单边上涨" : "单边下跌") : names[latest?.regime];
    display("gate-regime-recent", latest ? "最近盘中预测 " + time(latest.at) + " · " + current : "等待盘中模型预测");
    display("gate-regime-counts", Object.keys(names).map(key => names[key] + " " + hitRate(counts[key])).join(" · "));
    display("gate-regime-trend", "单边行情 · 顺势判断 " + hitRate(trend.aligned) + " · 逆势判断 " + hitRate(trend.opposed)
      + " · 单纯跟随趋势 " + hitRate(trend.follow));
    display("gate-regime-method", "用预测时可见的近 " + report.minutes + " 分钟 Gate TWAP 分组。"
      + "净移动至少 " + report.min_move_bp + " bp 且占累计波动 " + percent(report.trend_ratio)
      + " 以上记为趋势。累计波动至少 " + report.min_move_bp + " bp 且该比例不超过 " + percent(report.range_ratio)
      + " 记为震荡。用 Gate 官方胜负复核。");
  }

  function renderCongestionReview(report) {
    get("gate-congestion-review").hidden = !report;
    if (!report) return;
    display("gate-congestion-results", "粘连过滤回放 · 全部 " + hitRate(report.all) + " · 保留 "
      + hitRate(report.kept) + " · 跳过 " + report.skipped.samples + " 轮（其中命中 " + report.skipped.hits + " 轮）");
    display("gate-congestion-method", "距目标不超过 " + report.target_gap_bp + " bp、近 " + report.lookback
      + " 秒 TWAP 波幅不超过 " + report.range_bp + " bp、方向置信度不超过 " + percent(report.low_confidence)
      + " 时观望。贴近目标但波幅数据不足 " + report.unknown.samples + " 轮。");
  }

  async function refreshReview() {
    const id = ++reviewRequest;
    try {
      const params = new URLSearchParams({stage: reviewStage.value, page: reviewPage});
      const response = await fetch("/api/gate/review?" + params, {cache: "no-store", signal: AbortSignal.timeout(5000)});
      if (!response.ok) throw new Error("逐样本结果暂不可读取");
      const data = await response.json();
      if (id !== reviewRequest) return;
      const key = JSON.stringify(data);
      if (reviewKey === key) return;
      reviewKey = key;
      const ready = data.ready !== false;
      reviewPage = data.page;
      reviewPrev.disabled = data.page === 1;
      reviewNext.disabled = data.page === data.pages;
      display("gate-review-page", `${data.page} / ${data.pages} 页`);
      const stats = Object.keys(methodNames).map(method => methodNames[method] + " " + hitRate(data.totals[method]));
      if (data.stage === "middle" && data.comparison.samples) {
        const {samples, model_hits, original_hits} = data.comparison;
        stats[0] = "盘中模型 " + hitRate({hits: model_hits, samples});
        stats.splice(1, 0, "同轮原模型 " + hitRate({hits: original_hits, samples}));
      }
      const summary = data.error ? "账本更新暂不可用" : !ready ? "后台复盘初始化中…" : stats.join(" · ");
      display("gate-review-summary", summary
        + (data.cached === true && !data.error ? " · 显示上次复盘快照，后台刷新中…" : ""));
      renderOpeningComparison(ready && !data.error ? data.opening : null);
      renderRegimeComparison(ready && !data.error ? data.regimes : null);
      renderCongestionReview(ready && !data.error ? data.congestion : null);
      const rows = data.rows.map(sample => {
        const tr = document.createElement("tr");
        const prediction = sample.prediction ? sideName(sample.prediction) + " " + percent(Math.max(sample.up, 1 - sample.up)) : "均势";
        const method = sample.method === "model" && data.stage === "middle" ? modelNames[sample.kind] : methodNames[sample.method];
        const values = [time(sample.start), time(sample.at), prediction, method,
          sideName(sample.actual) ?? "待结算", sample.hit == null ? "—" : sample.hit ? "命中" : "未命中",
          hitRate(sample)];
        for (const [i, value] of values.entries()) {
          const cell = document.createElement("td");
          cell.textContent = value;
          if (i === 5 && sample.hit != null) cell.className = sample.hit ? "positive" : "negative";
          tr.append(cell);
        }
        return tr;
      });
      if (!rows.length) {
        const row = document.createElement("tr");
        const cell = document.createElement("td");
        cell.colSpan = 7;
        cell.textContent = data.error ? "复盘暂不可用：" + data.error : !ready
          ? "后台正在重新计算历史复盘，首次约需数分钟，页面会自动刷新…" : "此阶段暂无 Gate 样本";
        row.append(cell);
        rows.push(row);
      }
      get("gate-review-rows").replaceChildren(...rows);
    } catch (error) {
      if (id === reviewRequest) {
        reviewKey = undefined;
        display("gate-review-summary", error.message);
        renderOpeningComparison(null);
        renderRegimeComparison(null);
        renderCongestionReview(null);
      }
    }
  }

  reviewStage.addEventListener("change", () => { reviewPage = 1; void refreshReview(); });
  reviewPrev.addEventListener("click", () => { reviewPage--; void refreshReview(); });
  reviewNext.addEventListener("click", () => { reviewPage++; void refreshReview(); });

  function shadowBrier(item) {
    let note = `Brier 盘口 ${item.market_brier.toFixed(4)} / market_twap ${item.market_twap_brier.toFixed(4)}`;
    const details = [];
    if (item.delta_brier_vs_market != null) {
      details.push(`Δ ${item.delta_brier_vs_market >= 0 ? "+" : ""}${item.delta_brier_vs_market.toFixed(6)}`);
    }
    if (item.paired_z_vs_market != null) {
      details.push(`z ${item.paired_z_vs_market >= 0 ? "+" : ""}${item.paired_z_vs_market.toFixed(2)}`);
      details.push(item.brier_significant === true
        ? (item.brier_better ? "显著优于盘口" : "显著差于盘口") : "不显著");
    }
    return details.length ? `${note}（${details.join("，")}）` : note;
  }

  const shadowStages = ["open", "middle"];
  const shadowStageNames = {open: "开盘首分钟", middle: "盘中"};
  let shadowRequest = 0;
  async function refreshShadowProgress() {
    const id = ++shadowRequest;
    try {
      const response = await fetch("/api/gate/mt-shadow", {cache: "no-store", signal: AbortSignal.timeout(5000)});
      if (!response.ok) throw new Error("shadow status unavailable");
      const data = await response.json();
      if (id !== shadowRequest) return;
      const milestones = Array.isArray(data.milestones) ? data.milestones : [];
      const targets = milestones.map(item => Number(item.rounds))
        .filter(value => Number.isFinite(value) && value > 0);
      const initial = Number(data.review_target) || 100;
      const lastTarget = targets.length ? Math.max(...targets) : initial;
      const nextKnown = Object.prototype.hasOwnProperty.call(data, "next_target");
      const nextTarget = nextKnown ? (Number(data.next_target) || null) : lastTarget;
      const target = nextTarget || lastTarget;
      let recorded = 0, pending = 0;
      const shownByStage = {};
      for (const stage of shadowStages) {
        const item = (data.stages || {})[stage] || {};
        const done = item.resolved || 0;
        const shown = Math.min(done, target);
        shownByStage[stage] = shown;
        recorded += item.recorded || 0;
        pending += item.pending || 0;
        const bar = get(`gate-shadow-${stage}-progress`);
        bar.max = target;
        bar.value = shown;
        display(`gate-shadow-${stage}-count`, done > target ? `${target} / ${target}（已结算 ${done}）` : `${done} / ${target}`);
        let note = `已记录 ${item.recorded || 0} · 已结算 ${done} · 待结算 ${item.pending || 0}`;
        note += done >= 20 && item.market_twap_brier != null
          ? ` · ${shadowBrier(item)}`
          : " · 结算满 20 条后显示 Brier";
        display(`gate-shadow-${stage}-note`, note);
      }
      const frozen = data.freeze ? clock.format(new Date(data.freeze * 1000)) : "—";
      const counts = shownByStage.open === shownByStage.middle
        ? `${shownByStage.open}/${target}`
        : shadowStages.map(stage => `${shadowStageNames[stage]} ${shownByStage[stage]}/${target}`).join("、");
      let progress;
      if (nextKnown && nextTarget == null) {
        progress = `初始 ${initial} 已过，已到达 ${lastTarget} 检查点，等待人工复核（不自动判定通过）`;
      } else if ((Number(data.evaluated_at) || 0) >= initial) {
        progress = `初始 ${initial} 已过，下一检查点 ${target}`;
      } else {
        progress = `初始 ${initial} 尚未完成，下一检查点 ${target}`;
      }
      const entry = data.entry_evaluation || {};
      let entryNote = "";
      if (entry.available) {
        entryNote = ` · 含费入场：${(entry.qualified_directions || []).length} 个方向合格`;
      } else if (entry.reason) {
        entryNote = " · 含费入场暂不可评估";
      }
      const verdict = data.verdict ? ` · ${data.verdict}` : "";
      display("gate-shadow-status",
        `${progress}；已结算 ${counts} · 冻结于 ${frozen} · 已记录 ${recorded} 条，待结算 ${pending} 条${entryNote}${verdict}`);
    } catch {
      if (id === shadowRequest) display("gate-shadow-status", "影子进度暂不可读取（本地服务或 Gate 采集可能正在重连）");
    }
  }

  void refreshReview();
  void refreshShadowProgress();
  setInterval(refreshReview, 8000);
  setInterval(refreshShadowProgress, 8000);

})();
