import {clamp, getViewport, mergeBars} from "/chart_data.js";

(() => {
  const byId = id => document.getElementById(id);
  const priceCanvas = byId("chart");
  const macdCanvas = byId("macd-chart");
  const span = byId("chart-range");
  const follow = byId("chart-follow");
  const periods = document.querySelectorAll("[data-period]");
  const dateTime = new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai", month: "numeric", day: "numeric",
    hour: "2-digit", minute: "2-digit", hourCycle: "h23",
  });
  const timeOnly = new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
  });
  const valueFormat = new Intl.NumberFormat("en-US", {maximumFractionDigits: 2, minimumFractionDigits: 2});
  const priceTick = new Intl.NumberFormat("en-US", {maximumFractionDigits: 0});
  const colors = {
    grid: "#2a333b", text: "#a1aeb8", crosshair: "#9eafb9", up: "#52c4a0", down: "#f1838b",
    bollEdge: "#76a8ff", bollMid: "#f6be63", dif: "#f6be63", dea: "#ba9efd",
  };
  const cache = new Map();
  let period = 1;
  let pointer = null;
  let timer;
  let requestId = 0;
  let streamState = null;
  let frame = null;
  let pinnedEnd = null;
  let zoomSlots = null;
  let geometry = null;
  let drag = null;

  const date = (format, at) => format.format(at * 1000);
  const num = value => value == null ? "—" : valueFormat.format(value);
  const show = (id, value) => {
    const node = byId(id);
    if (node.textContent !== value) node.textContent = value;
  };

  function scheduleDraw() {
    if (frame !== null) return;
    frame = requestAnimationFrame(() => {
      frame = null;
      draw();
    });
  }

  function fit(canvas) {
    const width = canvas.clientWidth;
    const height = canvas.clientHeight;
    const scale = window.devicePixelRatio || 1;
    const pixelWidth = Math.round(width * scale);
    const pixelHeight = Math.round(height * scale);
    if (canvas.width !== pixelWidth || canvas.height !== pixelHeight) {
      canvas.width = pixelWidth;
      canvas.height = pixelHeight;
    }
    const ctx = canvas.getContext("2d");
    ctx.setTransform(scale, 0, 0, scale, 0, 0);
    ctx.clearRect(0, 0, width, height);
    ctx.font = "11px SFMono-Regular, Consolas, monospace";
    ctx.textBaseline = "middle";
    return {ctx, width, height};
  }

  function grid(pane, axis, top, bottom, low, high, format) {
    const {ctx} = pane;
    const y = value => bottom - (value - low) / (high - low) * (bottom - top);
    ctx.strokeStyle = colors.grid;
    ctx.fillStyle = colors.text;
    ctx.lineWidth = 1;
    for (const at of axis.ticks) {
      const x = axis.x(at);
      ctx.beginPath();
      ctx.moveTo(x, top);
      ctx.lineTo(x, bottom);
      ctx.stroke();
    }
    ctx.textAlign = "left";
    const divisions = pane.height > 185 ? 4 : 2;
    for (let i = 0; i <= divisions; i++) {
      const value = high - i * (high - low) / divisions;
      const line = y(value);
      ctx.beginPath();
      ctx.moveTo(axis.left, line);
      ctx.lineTo(axis.right, line);
      ctx.stroke();
      ctx.fillText(format(value), axis.right + 8, line);
    }
    return y;
  }

  function plotLine(ctx, rows, x, y, read, color, dashed = false) {
    ctx.beginPath();
    ctx.lineWidth = 1.3;
    ctx.strokeStyle = color;
    ctx.setLineDash(dashed ? [4, 3] : []);
    let previous = null;
    for (const bar of rows) {
      const value = read(bar);
      if (value == null) {
        previous = null;
        continue;
      }
      const method = previous !== null && bar.start - previous === period * 60 ? "lineTo" : "moveTo";
      ctx[method](x(bar.start), y(value));
      previous = bar.start;
    }
    ctx.stroke();
    ctx.setLineDash([]);
  }

  function candle(ctx, bar, x, y, width) {
    const color = bar.close >= bar.open ? colors.up : colors.down;
    const top = y(Math.max(bar.open, bar.close));
    const height = Math.max(1.5, Math.abs(y(bar.open) - y(bar.close)));
    ctx.fillStyle = ctx.strokeStyle = color;
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(x, y(bar.high));
    ctx.lineTo(x, y(bar.low));
    ctx.stroke();
    if (bar.confirmed) {
      ctx.fillRect(x - width / 2, top, width, height);
    } else {
      ctx.globalAlpha = 0.6;
      ctx.fillRect(x - width / 2, top, width, height);
      ctx.globalAlpha = 1;
      ctx.strokeRect(x - width / 2, top, width, height);
    }
  }

  function crosshair(ctx, x, top, bottom) {
    ctx.strokeStyle = colors.crosshair;
    ctx.lineWidth = 1;
    ctx.setLineDash([3, 4]);
    ctx.beginPath();
    ctx.moveTo(x, top);
    ctx.lineTo(x, bottom);
    ctx.stroke();
    ctx.setLineDash([]);
  }

  function timeAxis(pane, axis) {
    const {ctx, height} = pane;
    ctx.fillStyle = colors.text;
    ctx.textAlign = "center";
    axis.ticks.forEach((tick, index) => {
      const format = index === 0 && axis.crossesDate ? dateTime : timeOnly;
      const text = date(format, tick);
      const half = ctx.measureText(text).width / 2;
      const x = Math.max(half + 2, Math.min(axis.right - half + 2, axis.x(tick)));
      ctx.fillText(text, x, height - 8);
    });
  }

  function detail(bar) {
    for (const band of ["upper", "middle", "lower"]) show("boll-" + band, num(bar?.boll?.[band]));
    for (const key of ["dif", "dea", "histogram"]) show("macd-" + key, num(bar?.[key]));
    byId("chart-tip").hidden = pointer == null || !bar;
    if (pointer != null && bar) {
      show("chart-tip", date(dateTime, bar.start) + (bar.confirmed ? "" : " · 形成中")
        + "\n开 " + num(bar.open) + "   高 " + num(bar.high)
        + "\n低 " + num(bar.low) + "   收 " + num(bar.close));
    }
  }

  function draw() {
    const price = fit(priceCanvas);
    const macd = fit(macdCanvas);
    const payload = cache.get(period);
    const duration = period * 60;
    const quote = streamState?.quote_source === "websocket" ? streamState.quote : null;
    const quoteAge = quote ? Date.now() / 1000 - quote[1] : Infinity;
    const livePrice = quoteAge >= -2 && quoteAge < 3 ? quote[0] : null;
    const bars = mergeBars(payload?.bars ?? [], streamState?.live_bars?.[period], duration, livePrice);
    const latest = bars.at(-1);
    const message = payload?.error ? "K 线暂未更新 · " + payload.error : "";
    const empty = byId("empty-chart");
    empty.hidden = !!latest;
    const emptyMessage = message || "正在读取 OKX K 线";
    if (!latest && empty.textContent !== emptyMessage) empty.textContent = emptyMessage;
    if (!latest) {
      geometry = null;
      detail();
      byId("empty-macd").hidden = true;
      show("chart-status", message || "OKX 指数 · USD");
      return;
    }

    const slots = zoomSlots ?? (Number(span.value) ? Math.ceil(Number(span.value) / period) : price.width < 450 ? 36 : 60);
    const view = getViewport(bars, duration, slots, pinnedEnd);
    const {first, end} = view;
    const rows = bars.filter(bar => first <= bar.start && bar.start <= end);
    const left = 8, right = price.width - 68;
    if (right <= left) return;
    const step = (right - left) / view.slots;
    geometry = {...view, left, right, step, duration};
    follow.hidden = pinnedEnd == null;
    priceCanvas.dataset.windowEnd = String(end);
    priceCanvas.dataset.windowSlots = String(view.slots);
    if (!rows.length) {
      detail();
      empty.hidden = false;
      show("empty-chart", "这一段没有可用的 K 线");
      byId("empty-macd").hidden = true;
      return;
    }
    const x = at => left + ((at - first) / duration + 0.5) * step;
    const ticks = Math.min(rows.length, price.width < 400 ? 3 : 5);
    const axis = {
      left, right, x, crossesDate: new Date((first + 28800) * 1000).getUTCDate()
        !== new Date((end + 28800) * 1000).getUTCDate(),
      ticks: Array.from({length: ticks}, (_, i) => rows[Math.round(i * (rows.length - 1) / Math.max(1, ticks - 1))].start),
    };
    const body = Math.max(1, Math.min(13, step * 0.58));
    const low = Math.min(...rows.map(bar => Math.min(bar.low, bar.boll?.lower ?? bar.low)));
    const high = Math.max(...rows.map(bar => Math.max(bar.high, bar.boll?.upper ?? bar.high)));
    const pad = Math.max(4, (high - low) * 0.08);
    const y = grid(price, axis, 12, price.height - 10, low - pad, high + pad, priceTick.format);
    rows.forEach(bar => candle(price.ctx, bar, x(bar.start), y, body));
    for (const band of ["upper", "middle", "lower"]) {
      plotLine(price.ctx, rows, x, y, bar => bar.boll?.[band],
        band === "middle" ? colors.bollMid : colors.bollEdge, band === "lower");
    }

    const values = rows.flatMap(bar => [bar.dif, bar.dea, bar.histogram]).filter(value => value != null);
    const limit = Math.max(0.01, ...values.map(Math.abs)) * 1.15;
    const oscY = grid(macd, axis, 11, macd.height - 23, -limit, limit, limit >= 10 ? priceTick.format : num);
    const zero = oscY(0);
    byId("empty-macd").hidden = values.length > 0;
    for (const bar of rows) {
      if (bar.histogram == null) continue;
      const value = oscY(bar.histogram);
      macd.ctx.fillStyle = bar.histogram >= 0 ? colors.up : colors.down;
      macd.ctx.globalAlpha = bar.confirmed ? 0.65 : 0.42;
      macd.ctx.fillRect(x(bar.start) - body / 2, Math.min(zero, value), body, Math.abs(zero - value));
    }
    macd.ctx.globalAlpha = 1;
    plotLine(macd.ctx, rows, x, oscY, bar => bar.dif, colors.dif);
    plotLine(macd.ctx, rows, x, oscY, bar => bar.dea, colors.dea);
    timeAxis(macd, axis);

    const visibleLast = rows.at(-1);
    const selected = pointer == null ? visibleLast : rows.reduce((closest, bar) =>
      Math.abs(x(bar.start) - pointer) < Math.abs(x(closest.start) - pointer) ? bar : closest);
    if (pointer != null) {
      crosshair(price.ctx, x(selected.start), 12, price.height - 10);
      crosshair(macd.ctx, x(selected.start), 11, macd.height - 23);
    }
    detail(selected);
    show("chart-status", pinnedEnd != null ? "浏览历史 · " + date(dateTime, first) + " 至 " + date(dateTime, end)
      : message || "OKX 指数 · " + period + " 分钟 K 线 · " + date(dateTime, latest.start)
        + (latest.confirmed ? " 已收盘" : latest.live ? " 实时形成中" : " 形成中"));
    priceCanvas.setAttribute("aria-label", "OKX BTC-USD " + period + " 分钟 K 线与 20 周期布林带"
      + "，最新收盘值 " + num(latest.close) + " 美元");
    macdCanvas.setAttribute("aria-label", period + " 分钟 MACD，DIF " + num(latest.dif)
      + "，DEA " + num(latest.dea) + "，柱值 " + num(latest.histogram));
  }

  async function refresh() {
    const id = ++requestId;
    const selected = period;
    clearTimeout(timer);
    try {
      const response = await fetch("/api/chart?minutes=" + selected,
        {cache: "no-store", signal: AbortSignal.timeout(11000)});
      if (!response.ok) throw new Error("K 线接口暂不可用");
      const payload = await response.json();
      if (id !== requestId) return;
      if (payload.bars.length || !cache.has(selected)) cache.set(selected, payload);
    } catch {
      if (id !== requestId) return;
      cache.set(selected, {bars: cache.get(selected)?.bars ?? [], error: "正在重试"});
    }
    scheduleDraw();
    timer = setTimeout(refresh, 10000);
  }

  function pin(end, slots = geometry.slots) {
    const {oldest, latest, duration} = geometry;
    const aligned = oldest + Math.round((end - oldest) / duration) * duration;
    const bounded = clamp(aligned, oldest + (slots - 1) * duration, latest);
    pinnedEnd = bounded === latest ? null : bounded;
    scheduleDraw();
  }

  function zoom(inward, index) {
    const {slots, capacity, first, left, right, duration} = geometry;
    const size = inward ? Math.min(slots - 1, Math.round(slots * 0.82))
      : Math.max(slots + 1, Math.round(slots * 1.22));
    const next = clamp(size, Math.min(slots, 4), capacity);
    if (slots === next) return;
    const fraction = clamp((index - left) / (right - left), 0, 1);
    const anchor = first + (slots - 1) * duration * fraction;
    zoomSlots = next;
    span.value = "custom";
    pin(anchor + (next - 1) * duration * (1 - fraction), next);
  }

  function resetView() {
    pointer = null;
    pinnedEnd = null;
    zoomSlots = null;
    geometry = null;
    scheduleDraw();
  }

  periods.forEach(button => button.addEventListener("click", () => {
    const selected = Number(button.dataset.period);
    if (period === selected) return;
    period = selected;
    periods.forEach(item => item.setAttribute("aria-pressed", String(item === button)));
    if (span.value === "custom") span.value = "0";
    resetView();
    refresh();
  }));
  span.addEventListener("change", resetView);
  follow.addEventListener("click", () => {
    pointer = null;
    pinnedEnd = null;
    scheduleDraw();
  });
  for (const canvas of [priceCanvas, macdCanvas]) {
    canvas.addEventListener("wheel", event => {
      if (!geometry || !event.deltaY) return;
      event.preventDefault();
      zoom(event.deltaY < 0, event.offsetX);
    }, {passive: false});
    canvas.addEventListener("pointerdown", event => {
      if (!geometry || event.button !== 0) return;
      drag = {id: event.pointerId, x: event.clientX, end: geometry.end, step: geometry.step};
      canvas.setPointerCapture(event.pointerId);
      canvas.classList.add("is-dragging");
    });
    canvas.addEventListener("pointermove", event => {
      pointer = event.offsetX;
      if (geometry && drag?.id === event.pointerId) {
        const bars = Math.round((event.clientX - drag.x) / drag.step);
        pin(drag.end - bars * geometry.duration);
      } else {
        scheduleDraw();
      }
    });
    canvas.addEventListener("lostpointercapture", () => {
      drag = null;
      canvas.classList.remove("is-dragging");
    });
    canvas.addEventListener("pointerleave", () => { pointer = null; scheduleDraw(); });
    canvas.addEventListener("dblclick", () => { span.value = "0"; resetView(); });
  }
  window.addEventListener("btc-index-tick", event => {
    streamState = event.detail ?? {...streamState, quote_source: null};
    scheduleDraw();
  });
  new ResizeObserver(scheduleDraw).observe(byId("chart-wrap"));
  refresh();
})();
