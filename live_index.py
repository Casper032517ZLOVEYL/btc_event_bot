import json
import time
from collections import deque
from dataclasses import dataclass
from threading import Condition

from .indicators import CHART_PERIODS
from .market import FeedError, INDEX, number

WS_URL = "wss://ws.okx.com/ws/v5/public"
CHANNEL = {"channel": "index-tickers", "instId": INDEX}
LIVE_AGE_SECONDS = 3


@dataclass(frozen=True)
class Tick:
    price: float
    exchange_at: float
    received_at: float
    source: str


def index_ticks(message, received_at):
    packet = json.loads(message)
    if packet.get("event") == "error":
        raise FeedError(f"OKX WebSocket 错误 {packet.get('code', '')}")
    if packet.get("arg") != CHANNEL or "data" not in packet:
        return
    for row in packet["data"]:
        if row.get("instId") == INDEX:
            yield Tick(number(row["idxPx"], 0.01, 100_000_000),
                       number(row["ts"], 1e12, 1e13) / 1000, received_at, "websocket")


class LiveIndex:
    """Fan out the newest BTC index tick to local dashboard clients."""

    def __init__(self):
        self._ticks = {}
        self._bars = {str(minutes): deque(maxlen=2) for minutes in CHART_PERIODS}
        self._condition = Condition()
        self._version = 0
        self._error = None

    def publish(self, tick):
        with self._condition:
            prior = self._ticks.get(tick.source)
            if prior and (prior.exchange_at > tick.exchange_at
                          or (prior.exchange_at, prior.price) == (tick.exchange_at, tick.price)):
                return
            self._ticks[tick.source] = tick
            if tick.source == "websocket":
                self._error = None
                if tick.exchange_at <= tick.received_at + 2:
                    self._track_bars(tick)
            self._version += 1
            self._condition.notify_all()

    def _track_bars(self, tick):
        for minutes, bars in self._bars.items():
            duration = int(minutes) * 60
            start = int(tick.exchange_at) // duration * duration
            price = tick.price
            if not bars or bars[-1]["start"] != start:
                bars.append({"start": start, "open": price, "high": price, "low": price, "close": price})
                continue
            bar = bars[-1]
            bar.update(high=max(bar["high"], price), low=min(bar["low"], price), close=price)

    def _on_time_websocket(self, now):
        tick = self._ticks.get("websocket")
        return tick if self._error is None and tick and -2 <= now - tick.exchange_at <= LIVE_AGE_SECONDS else None

    def websocket_fresh(self):
        with self._condition:
            return self._on_time_websocket(time.time()) is not None

    def _snapshot(self, now):
        tick = self._on_time_websocket(now)
        is_live = tick is not None
        if tick is None:
            valid = (tick for tick in self._ticks.values() if tick.exchange_at <= now + 2)
            tick = max(valid, key=lambda item: item.exchange_at, default=None)
        return {
            "quote": [tick.price, tick.exchange_at] if tick else None,
            "quote_source": tick.source if tick else None,
            "quote_is_live": is_live,
            "quote_received_at": tick.received_at if tick else None,
            "quote_error": self._error,
        }

    def snapshot(self):
        with self._condition:
            return self._snapshot(time.time())

    def wait_next(self, version):
        with self._condition:
            self._condition.wait_for(lambda: self._version != version, timeout=2)
            state = self._snapshot(time.time())
            state["live_bars"] = {period: [bar.copy() for bar in bars] for period, bars in self._bars.items()}
            return self._version, state

    def _failed(self, message):
        with self._condition:
            if self._error != message:
                self._error = message
                self._version += 1
                self._condition.notify_all()

    def run(self, stop):
        try:
            import websocket
        except ImportError:
            self._failed("缺少 websocket-client")
            return

        reconnect_delay = 1
        while not stop.is_set():
            connection = None
            try:
                connection = websocket.create_connection(WS_URL, timeout=6)
                connection.settimeout(1)
                connection.send(json.dumps({"op": "subscribe", "args": [CHANNEL]}))
                last_message = time.monotonic()
                waiting_for_pong = None
                while not stop.is_set():
                    try:
                        message = connection.recv()
                        received_at = time.time()
                    except websocket.WebSocketTimeoutException:
                        now = time.monotonic()
                        if waiting_for_pong is not None:
                            if now - waiting_for_pong >= 8:
                                raise FeedError("OKX WebSocket 心跳超时")
                        elif now - last_message >= 15:
                            connection.send("ping")
                            waiting_for_pong = now
                        continue
                    if not message:
                        raise FeedError("OKX WebSocket 已断开")
                    last_message = time.monotonic()
                    waiting_for_pong = None
                    if message == "pong":
                        continue
                    for tick in index_ticks(message, received_at):
                        self.publish(tick)
                        reconnect_delay = 1
            except (websocket.WebSocketException, FeedError, OSError, ValueError, KeyError, TypeError) as exc:
                self._failed(str(exc))
                stop.wait(reconnect_delay)
                reconnect_delay = min(15, reconnect_delay * 2)
            finally:
                if connection is not None:
                    connection.close(timeout=0.2)
