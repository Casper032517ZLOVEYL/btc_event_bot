"""Read-only wallet view of the current public BTC TWAP. No order or balance writes."""

import time
from collections import deque
from threading import Lock

from .gate_samples import unpack_event
from .gate_twap import MODEL_STAGES, PERIOD, decimal

FRESH_SECONDS = 6
MIDDLE = MODEL_STAGES[1]


class WalletTape:
    """Keep only direct responses, never cached payout previews or manually imported rows."""

    def __init__(self, shadow=None):
        self._shadow = shadow
        self._forecast = None
        self._lock = Lock()
        self._market = None
        self._ticks = deque(maxlen=128)
        self._side = self._since = self._requested = None

    def observe(self, event, requested, received):
        event_id, start, _, market = unpack_event(event)
        if not (start <= requested <= received < start + PERIOD and received - requested < FRESH_SECONDS):
            return
        with self._lock:
            if self._requested is not None and requested <= self._requested:
                return
            self._requested = requested
            if event["closed"] is not False or market["closed"] is not False:
                self._market = self._side = self._since = None
                self._ticks.clear()
                return
            try:
                target = decimal(market["price_to_beat"], "目标价")
                price = decimal(market["crypto_current_price"], "TWAP")
            except (ValueError, KeyError):
                self._ticks.clear()
                self._side = self._since = None
                return
            key = (start, event_id, target)
            if self._market != key or (self._ticks and received >= self._ticks[-1][2]):
                self._ticks.clear()
                self._side = self._since = None
            self._market = key
            # Date the observation at receipt but expire from request start, including network latency.
            self._ticks.append(
                (received, price, requested + FRESH_SECONDS, market.get("accepting_orders") is True)
            )
            self._forecast = self._predict() if self._shadow is not None else None
            side = self._summary(received)["direction"]
            if self._side != side:
                self._side, self._since = side, received if side else None

    def _predict(self):
        start, _, target = self._market
        at, price, expires, accepting = self._ticks[-1]
        if not accepting or not MIDDLE.first <= at - start < MIDDLE.last + 1:
            return None
        model, cal = self._shadow.tape_model
        if any(x is None or not 0 < at - x.through <= 3600 for x in (model, cal)):
            return None
        path = [(t, float(p)) for t, p, *_ in self._ticks if at - 60 <= t < at]
        if not path or path[0][0] > at - 45:
            return None
        raw = model.predict(start, at, float(target), float(price), path)
        if raw is None or not 0 < raw < 1:
            return None
        up = cal.direction(raw)
        if not 0 < up < 1 or up == .5:
            return None
        return dict(side="up" if up > .5 else "down", confidence=max(up, 1-up),
                    valid_until=min(expires, start + MIDDLE.last + 1), end=start + PERIOD)

    def _change(self, seconds):
        at, price, *_ = self._ticks[-1]
        prior = next(
            (p for t, p, *_ in reversed(self._ticks) if at - seconds - FRESH_SECONDS < t <= at - seconds),
            None,
        )
        return price - prior if prior is not None else None

    def _summary(self, now):
        start = int(now) // PERIOD * PERIOD
        state = dict(start=start, end=start + PERIOD, direction=None, reason="等待本轮 Gate TWAP")
        if not self._market or self._market[0] != start or not self._ticks:
            return state
        _, event_id, target = self._market
        at, price, expires, accepting = self._ticks[-1]
        if not at <= now < expires:
            return dict(state, reason="行情已过期，等待 Gate 更新")
        gap = price - target
        short, long = self._change(15), self._change(30)
        state.update(
            event_id=event_id,
            at=at,
            expires_at=expires,
            target=float(target),
            price=float(price),
            gap=float(gap),
            change15=None if short is None else float(short),
            change30=None if long is None else float(long),
        )
        if not accepting:
            reason = "本轮已停止接受订单"
        elif now - start >= MIDDLE.last + 1:
            reason = "最后 60 秒，仅显示行情"
        elif at - start < MIDDLE.first:
            reason = "等待开盘满 60 秒后的盘中行情"
        elif short is None or long is None:
            reason = "等待连续 30 秒的本轮报价"
        elif gap > 0 and self._ticks[-2][1] > target and long > short > 0:
            state["direction"] = "up"
            reason = "连续两个约 15 秒时段走高，最近两次报价均高于目标"
        elif gap < 0 and self._ticks[-2][1] < target and long < short < 0:
            state["direction"] = "down"
            reason = "连续两个约 15 秒时段走低，最近两次报价均低于目标"
        else:
            reason = "两段走势与目标价位置暂未一致"
        if self._shadow is not None and accepting and at >= start + MIDDLE.first and now < start + MIDDLE.last + 1:
            f = self._forecast
            if not f or now >= f["valid_until"]:
                state["direction"] = None
                reason = "等待连续 TWAP 与有效校准模型"
            else:
                state["forecast"] = f
                if state["direction"]:
                    if f["side"] != state["direction"] or f["confidence"] < .55:
                        state["direction"] = None
                        reason = "模型与走势分歧或方向概率低于 55%"
                    else:
                        reason = "盘中 TWAP 走势与校准模型同向"
        return dict(state, reason=reason, since=self._since if state["direction"] else None)

    def state(self, now=None):
        with self._lock:
            return self._summary(time.time() if now is None else now)
