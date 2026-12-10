"""Read the public Gate BTC_USDT futures index as a reference quote."""

import time
from threading import Lock

from .market import FeedError, number, request_json

CONTRACT = "BTC_USDT"
TICKER_URL = f"https://api.gateio.ws/api/v4/futures/usdt/tickers?contract={CONTRACT}"
REFRESH_SECONDS = 5


def fetch_gate_index():
    tickers = request_json(TICKER_URL)
    if not isinstance(tickers, list) or len(tickers) != 1:
        raise FeedError("Gate BTC_USDT 指数返回格式异常")
    row = tickers[0]
    if not isinstance(row, dict) or row.get("contract") != CONTRACT:
        raise FeedError("Gate 返回的指数标的不匹配")
    try:
        return number(row["index_price"], 0.01, 100_000_000)
    except (KeyError, TypeError, ValueError) as exc:
        raise FeedError("Gate 返回的指数价格无效") from exc


class GatePublicIndex:
    def __init__(self):
        self._lock = Lock()
        self._price = None
        self._received_at = None
        self._error = None

    def refresh(self):
        try:
            price = fetch_gate_index()
        except FeedError as exc:
            with self._lock:
                self._error = str(exc)
            return
        with self._lock:
            self._price = price
            self._received_at = time.time()
            self._error = None

    def state(self):
        with self._lock:
            return {
                "source": "gate-futures-index", "contract": CONTRACT, "price": self._price,
                "received_at": self._received_at, "error": self._error,
            }

    def run(self, stop):
        while not stop.is_set():
            started = time.monotonic()
            self.refresh()
            stop.wait(max(0, REFRESH_SECONDS - (time.monotonic() - started)))
