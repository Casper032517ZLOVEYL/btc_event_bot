function consecutive(rows, index, count, interval) {
  const start = index - count + 1;
  return start >= 0 && rows[index].start - rows[start].start === (count - 1) * interval
    ? rows.slice(start, index + 1) : [];
}

function average(values) {
  return values.reduce((sum, value) => sum + value, 0) / values.length;
}

function nextEma(rows, index, interval, count, valueKey, previous) {
  const value = rows[index][valueKey];
  if (value == null) return;
  if (previous != null) return previous + (value - previous) * 2 / (count + 1);
  const sample = consecutive(rows, index, count, interval).map(row => row[valueKey]);
  if (sample.length && sample.every(item => item != null)) return average(sample);
}

function updateIndicators(rows, index, interval) {
  const bar = rows[index];
  const last = rows[index - 1];
  const previous = last?.start === bar.start - interval ? last : null;
  const closes = consecutive(rows, index, 20, interval).map(item => item.close);
  if (closes.length) {
    const middle = average(closes);
    const spread = 2 * Math.sqrt(average(closes.map(value => (value - middle) ** 2)));
    bar.boll = {upper: middle + spread, middle, lower: middle - spread};
  }
  bar.ema_fast = nextEma(rows, index, interval, 12, "close", previous?.ema_fast);
  bar.ema_slow = nextEma(rows, index, interval, 26, "close", previous?.ema_slow);
  if (bar.ema_fast != null && bar.ema_slow != null) bar.dif = bar.ema_fast - bar.ema_slow;
  bar.dea = nextEma(rows, index, interval, 9, "dif", previous?.dea);
  if (bar.dea != null) bar.histogram = bar.dif - bar.dea;
}

export function mergeBars(official, streamed, interval, livePrice) {
  if (!streamed?.length) return official;
  const series = new Map(official.map(bar => [bar.start, bar]));
  let changedAt = Infinity;
  for (const tickBar of streamed) {
    const native = series.get(tickBar.start);
    if (native?.confirmed) continue;
    const current = tickBar === streamed.at(-1) && livePrice != null;
    const close = current ? livePrice : livePrice != null ? tickBar.close : native?.close ?? tickBar.close;
    series.set(tickBar.start, {
      start: tickBar.start,
      confirmed: false,
      live: !!current,
      open: native?.open ?? tickBar.open,
      high: Math.max(tickBar.high, native?.high ?? tickBar.high, close),
      low: Math.min(tickBar.low, native?.low ?? tickBar.low, close),
      close,
    });
    changedAt = Math.min(changedAt, tickBar.start);
  }
  if (changedAt === Infinity) return official;
  const rows = [...series.values()].sort((a, b) => a.start - b.start);
  for (let index = rows.findIndex(bar => bar.start >= changedAt); index < rows.length; index++) {
    const {start, confirmed, live, open, high, low, close} = rows[index];
    rows[index] = {start, confirmed, live, open, high, low, close};
    updateIndicators(rows, index, interval);
  }
  return rows;
}

export function clamp(value, minimum, maximum) {
  return Math.max(minimum, Math.min(maximum, value));
}

export function getViewport(bars, interval, requested, pinnedEnd) {
  const oldest = bars[0].start;
  const latest = bars.at(-1).start;
  const capacity = (latest - oldest) / interval + 1;
  const slots = clamp(requested, 1, capacity);
  const earliestEnd = oldest + (slots - 1) * interval;
  const end = clamp(pinnedEnd ?? latest, earliestEnd, latest);
  return {oldest, latest, capacity, slots, earliestEnd, first: end - (slots - 1) * interval, end};
}
