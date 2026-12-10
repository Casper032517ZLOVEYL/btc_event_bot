"use strict";

(() => {
  const get = id => document.getElementById(id);
  const clock = new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai", month: "numeric", day: "numeric",
    hourCycle: "h23", hour: "2-digit", minute: "2-digit", second: "2-digit",
  });
  const price = new Intl.NumberFormat("en-US", {maximumFractionDigits: 5, minimumFractionDigits: 2});
  const percent = value => value == null ? "—" : (value * 100).toFixed(2) + "%";
  const money = value => value == null ? "—" : price.format(Number(value)) + " USDT";
  const time = value => clock.format(value * 1000);
  const localField = value => new Date((value + 8 * 3600) * 1000).toISOString().slice(0, 16);
  const modelNames = {original: "原模型", time_scaled: "剩余时间调整", market_blend: "剩余时间调整＋盘口",
    market: "纯盘口", market_twap: "TWAP 修正盘口"};
  let report;
  let lastReportKey;
  let requested = 0;

  function display(id, value) {
    const node = get(id);
    if (node.textContent !== value) node.textContent = value;
  }

  const stagePicker = get("gate-stage");

  function renderReport() {
    const stage = report?.stages[stagePicker.value];
    const key = JSON.stringify(stage);
    if (key === lastReportKey) return;
    lastReportKey = key;
    get("gate-report").hidden = !report;
    get("gate-report-table").hidden = !stage?.ready;
    const rejections = {depth: "数量或深度不足", confidence: "方向置信度不足", price: "保本线超过上限",
      edge: "置信度与保本线差距不足", congestion: "粘连过滤"};
    const rejected = Object.entries(stage?.rejected || {}).filter(([, rounds]) => rounds > 0);
    display("gate-report-rejected", rejected.length ? "留出段未入场原因 · "
      + rejected.map(([reason, rounds]) => rejections[reason] + " " + rounds + " 轮").join(" · ") : "");
    if (!stage) return;
    display("gate-report-summary", stage.ready
      ? "训练 " + stage.training_rounds + " · 校准 " + stage.calibration_rounds + " · 独立验证 " + stage.validation_rounds
        + " 轮 · " + modelNames[stage.model_kind] + " · 方向命中 " + stage.hits + " / " + stage.validation_rounds
        + " · 同轮原模型 " + stage.original_hits + " / " + stage.validation_rounds
        + " · Brier 模型 " + stage.model_brier.toFixed(3) + " / 盘口 " + stage.market_brier.toFixed(3)
      : stage.reason);
    if (!stage.ready) return;
    get("gate-report-rows").replaceChildren(...["up", "down"].map(side => {
      const row = document.createElement("tr");
      const result = stage.directions[side];
      for (const value of [side === "up" ? "看涨" : "看跌", result.hits + " / " + result.samples,
        percent(result.accuracy), percent(result.lower), percent(result.price_cap), money(result.net_usdt),
        result.qualified ? "达标" : "未达标"]) {
        const td = document.createElement("td");
        td.textContent = value;
        row.append(td);
      }
      return row;
    }));
  }

  function render(state) {
    const {quote} = state;
    if (!stagePicker.options.length) {
      stagePicker.replaceChildren(...state.stages.map(item => new Option(item.label, item.key)));
      stagePicker.value = "middle";
    }
    display("gate-coverage", "含费收益验证已配对 " + state.settled + " 轮 · 各阶段验证起步量 " + state.min_rounds + " 轮 · "
      + state.stages.map(item => item.label + " " + item.paired).join(" / "));
    const collector = state.collector;
    if (collector) {
      const connection = collector.connection;
      display("gate-collector-count", "自动采样 · " + collector.quotes + " 条盘口 / " + collector.quoted_rounds
        + " 轮 · 已配对 " + collector.matched + " 轮 · 待结算 " + collector.pending + " 轮");
      display("gate-collector-status", connection.error ? "后台采样受阻 · " + connection.error
        : connection.at == null ? "等待 Gate 采集器连接"
        : state.now - connection.at > 15 ? "后台采样更新延迟"
        : "后台采样在线 · 每 " + collector.interval + " 秒请求 · " + time(connection.at));
      display("gate-preview-count", "兑付预览已采集 " + collector.preview_rounds + " 轮 · 结算已配对 "
        + collector.preview_paired + " 轮");
      display("gate-final-price-count", "官方最终 TWAP 已核验 " + collector.final_prices + " 轮 · 同轮含费预览已配对 "
        + collector.final_price_paired + " 轮");
      display("gate-collector-report", state.stages.map(item => {
        const result = collector.report[item.key];
        return item.label + " " + (result ? result.hits + "/" + result.samples + " · " + percent(result.accuracy)
          + " · 模拟 " + result.paper_trades + " 笔 " + money(result.paper_net)
          : (collector.stages[item.key] || 0) + "/" + state.min_rounds);
      }).join(" / ") + " · 方向验证");
      const replay = collector.replay;
      if (replay) {
        display("gate-replay-summary", "历史 TWAP 方向回放 · " + replay.bars + " 根分钟线 · " + replay.rounds
          + " 个推定结果 · 官方方向与目标价核对 " + replay.agreements + "/" + replay.audited + " 轮");
        display("gate-replay-results", state.stages.map(item => {
          const result = replay.directions[item.key];
          return item.label + " " + (result ? percent(result.accuracy) + "（" + result.hits + "/" + result.samples + "）" : "样本不足");
        }).join(" / ") + " · 历史盘口、含费兑付待采集");
      }
    }
    const settlementForm = get("gate-settle-form");
    if (quote && !settlementForm.elements.round_start.value) {
      settlementForm.elements.round_start.value = localField(quote.start);
    }
    report = state.report;
    renderReport();
  }

  async function refresh() {
    const id = ++requested;
    try {
      const response = await fetch("/api/gate", {cache: "no-store", signal: AbortSignal.timeout(5000)});
      if (!response.ok) throw new Error("Gate 数据接口暂不可用");
      const state = await response.json();
      if (id === requested) render(state);
    } catch {
      if (id === requested) {
        display("gate-collector-status", "面板连接中断");
      }
    }
  }

  async function submit(path, payload, button, resultMessage) {
    button.disabled = true;
    display("gate-message", "正在处理");
    try {
      const response = await fetch(path, {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify(payload),
        signal: AbortSignal.timeout(30000),
      });
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || "操作失败");
      display("gate-message", resultMessage(data));
      await refresh();
    } catch (error) {
      display("gate-message", error.message);
    } finally {
      button.disabled = false;
    }
  }

  function bindForm(id, path, onSave) {
    const form = get(id);
    form.addEventListener("submit", event => {
      event.preventDefault();
      const values = Object.fromEntries(new FormData(form));
      submit(path, values, form.querySelector("button[type=submit]"), onSave);
    });
    return form;
  }

  const quoteForm = bindForm("gate-quote-form", "/api/gate/quote",
    result => result.added ? "Gate 报价已保存" : "该报价已经保存");
  bindForm("gate-settle-form", "/api/gate/settlement", result => result.added
    ? "Gate 结算已配对 · " + (result.winner === "up" ? "涨" : "跌") : "该结算已经保存");
  quoteForm.closest("details").addEventListener("toggle", () => {
    if (!quoteForm.elements.remaining.value) {
      quoteForm.elements.round_start.value = localField(Math.floor(Date.now() / 300000) * 300);
    }
  });

  const importForm = get("gate-import-form");
  importForm.addEventListener("submit", async event => {
    event.preventDefault();
    const file = importForm.elements.csv.files[0];
    if (!file || file.size > 3 * 1024 * 1024) {
      display("gate-message", "请选择 3 MB 以内的 CSV 文件");
      return;
    }
    try {
      await submit("/api/gate/import", {csv: await file.text()}, importForm.querySelector("button[type=submit]"),
        result => "已新增 " + result.quotes + " 条报价，配对 " + result.settlements + " 轮结算");
    } catch {
      display("gate-message", "无法读取所选 CSV");
    }
  });

  stagePicker.addEventListener("change", renderReport);
  get("gate-research").addEventListener("click", event => submit("/api/gate/research", {}, event.currentTarget,
    result => "已检查 " + result.rounds + " 轮 Gate 样本 · "
      + Object.values(result.stages).filter(stage => stage.ready).length + " 个阶段完成独立验证"));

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
      display("gate-review-summary", data.error ? "账本更新暂不可用" : stats.join(" · "));
      renderOpeningComparison(data.error ? null : data.opening);
      renderRegimeComparison(data.error ? null : data.regimes);
      renderCongestionReview(data.error ? null : data.congestion);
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
        cell.textContent = "此阶段暂无 Gate 样本";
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
  void refreshReview();
  setInterval(refreshReview, 8000);

  refresh();
  function nextRefresh() {
    refresh().finally(() => setTimeout(nextRefresh, 1000));
  }
  setTimeout(nextRefresh, 1000);
})();
