import json
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from math import isfinite, log
from statistics import stdev
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .strategy import Book, SIDES, Snapshot

GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
OKX = ("https://openapi.okx.com/api/v5/market", "https://www.okx.com/api/v5/market")
INDEX = "BTC-USD"
TWAP_SOURCE = "https://data.chain.link/streams/btc-usd-twap-60s-streams"


class FeedError(Exception):
    pass


class Unavailable(FeedError):
    """The window or its inputs are temporarily unavailable."""


def request_json(url: str, body=None, *, allow_404=False, timeout=8):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Accept": "application/json", "User-Agent": "BTCEventPaperBot/1.0",
               "Cache-Control": "no-cache"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    try:
        with urlopen(Request(url, data, headers), timeout=timeout) as response:
            return json.load(response)
    except HTTPError as exc:
        if allow_404 and exc.code == 404:
            return None
        raise FeedError(f"{url.split('/')[2]} 返回 HTTP {exc.code}") from exc
    except (URLError, OSError, ValueError) as exc:
        raise FeedError(f"{url.split('/')[2]} 请求失败（{exc}）") from exc


def number(raw, minimum: float, maximum: float) -> float:
    value = float(raw)
    if not isfinite(value) or not minimum <= value <= maximum:
        raise ValueError(f"数值超出范围 [{minimum}, {maximum}]")
    return value


def epoch(raw: str) -> float:
    parsed = datetime.fromisoformat(raw)
    if parsed.tzinfo is None:
        raise ValueError("接口时间缺少时区")
    return parsed.timestamp()


def utc(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(
        timespec="seconds"
    ).replace("+00:00", "Z")


def json_array(raw) -> list:
    values = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(values, list):
        raise ValueError("接口返回的数组无效")
    return values


def okx_rows(endpoint: str, **params) -> list:
    query = urlencode({"instId": INDEX, **params})
    for i, host in enumerate(OKX):
        try:
            raw = request_json(f"{host}/{endpoint}?{query}", timeout=4)
            break
        except FeedError as exc:
            cause = exc.__cause__
            if i == len(OKX) - 1 or not isinstance(cause, (URLError, OSError)):
                raise
            if isinstance(cause, HTTPError) and cause.code not in (500, 502, 503, 504):
                raise
    if raw.get("code") != "0":
        raise FeedError(f"OKX 接口返回错误码 {raw.get('code')}")
    return json_array(raw["data"])


def window(minutes: int, now: float) -> tuple[str, int, int]:
    if minutes not in (5, 15):
        raise ValueError("只支持 BTC 5 分钟与 15 分钟合约")
    duration = 60 * minutes
    start = int(now) // duration * duration
    return f"btc-updown-{minutes}m-{start}", start, start + duration


@dataclass(frozen=True)
class Market:
    condition_id: str
    tokens: dict[str, str]
    price_to_beat: float
    fee_rate: float


def parse_market(event, slug: str, start: int, end: int,
                 cached_opening: tuple[str, float] | None = None) -> Market:
    if event is None:
        raise Unavailable(f"市场暂未发布（{slug}）")
    if event["slug"] != slug or len(event["markets"]) != 1:
        raise FeedError("事件标识或市场数量不匹配")
    market = event["markets"][0]
    if epoch(market["eventStartTime"]) != start or epoch(market["endDate"]) != end:
        raise FeedError("市场起止时间与 BTC 合约窗口不匹配")
    if event.get("resolutionSource") != TWAP_SOURCE:
        raise FeedError("市场结算价格源已变更")
    rules = market.get("description") or event.get("description") or ""
    if "60-second" not in rules or "greater than or equal" not in rules:
        raise FeedError("市场结算规则不符合已支持的 BTC 合约")
    if market.get("acceptingOrders") is not True or market.get("closed") is not False:
        raise Unavailable("当前市场暂停报价或已关闭")

    outcomes = json_array(market["outcomes"])
    token_ids = json_array(market["clobTokenIds"])
    if sorted(outcomes) != sorted(SIDES) or len(set(token_ids)) != 2:
        raise FeedError("合约缺少唯一的 Up、Down 交易标的")
    condition_id = market["conditionId"]
    if not isinstance(condition_id, str) or len(condition_id) != 66 or not condition_id.startswith("0x"):
        raise FeedError("合约标识无效")
    int(condition_id[2:], 16)
    if not all(isinstance(token, str) and token.isascii() and token.isdecimal() for token in token_ids):
        raise FeedError("合约标的标识无效")

    opening = (event.get("eventMetadata") or {}).get("priceToBeat")
    if opening is None and cached_opening is not None and cached_opening[0] == condition_id:
        opening = cached_opening[1]
    if opening is None:
        raise Unavailable("等待平台发布开盘基准价")
    if market.get("feesEnabled") is False:
        fee_rate = 0.0
    elif market.get("feesEnabled") is True and (market.get("feeSchedule") or {}).get("exponent") == 1:
        fee_rate = number(market["feeSchedule"]["rate"], 0, 1)
    else:
        raise FeedError("平台未提供可识别的费率")
    return Market(condition_id, dict(zip(outcomes, token_ids)),
                  number(opening, 0.01, 100_000_000), fee_rate)


def parse_books(raw, market: Market) -> dict[str, Book]:
    books = {}
    side_by_token = {token: side for side, token in market.tokens.items()}
    for row in raw:
        side = side_by_token.get(row["asset_id"])
        if side is None or side in books or row["market"] != market.condition_id:
            raise FeedError("盘口标的与合约不匹配")
        tick = number(row["tick_size"], 0.000001, 0.1)
        asks = sorted(
            [number(level["price"], tick, 1 - tick + 1e-12),
             number(level["size"], 0, 1_000_000_000)]
            for level in row["asks"] if float(level["size"]) > 0
        )[:10]
        bid = max((number(level["price"], tick, 1 - tick + 1e-12)
                   for level in row["bids"] if float(level["size"]) > 0), default=None)
        books[side] = Book(
            timestamp=number(row["timestamp"], 1e12, 1e13) / 1000,
            bid=bid, asks=asks, min_shares=number(row["min_order_size"], 0.01, 1_000_000),
            tick=tick,
        )
    if set(books) != set(SIDES):
        raise Unavailable("盘口缺少一个方向")
    return books


class MarketFeed:
    def __init__(self):
        self.pool = ThreadPoolExecutor(max_workers=3)
        self.candles = {}
        self.candle_end = 0
        self.candle_retry_at = 0.0
        self.last_opening: tuple[str, float] | None = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.pool.shutdown(cancel_futures=True)

    def load_candles(self, cutoff: int):
        raw = okx_rows("index-candles", bar="1m", limit=80)
        return parse_index_candles(raw, cutoff)

    def snapshot(self, minutes: int) -> Snapshot:
        fetched_at = time.time()
        slug, start, end = window(minutes, fetched_at)
        # Allow a few seconds for the previous minute's candle to be published.
        cutoff = int(fetched_at - 4) // 60 * 60
        try:
            return self._snapshot(fetched_at, slug, start, end, cutoff)
        except (KeyError, TypeError, ValueError, IndexError, OverflowError) as exc:
            raise FeedError(f"接口数据格式无法解析（{exc}）") from exc

    def _snapshot(self, fetched_at, slug, start, end, cutoff) -> Snapshot:
        event_request = self.pool.submit(request_json, f"{GAMMA}/events/slug/{slug}", allow_404=True)
        candle_request = None
        if self.candle_end != cutoff and fetched_at >= self.candle_retry_at:
            self.candle_retry_at = fetched_at + 10
            candle_request = self.pool.submit(self.load_candles, cutoff)

        market = parse_market(event_request.result(), slug, start, end, self.last_opening)
        self.last_opening = market.condition_id, market.price_to_beat
        book_request = self.pool.submit(
            request_json, f"{CLOB}/books", [{"token_id": token} for token in market.tokens.values()]
        )
        ticker_request = self.pool.submit(okx_rows, "index-tickers")
        if candle_request is not None:
            candles = candle_request.result()
            if candles:
                latest_end = max(candles) + 60
                if latest_end >= self.candle_end:
                    self.candles, self.candle_end = candles, latest_end

        if start - 60 not in self.candles or not cutoff - 60 <= self.candle_end <= cutoff:
            raise Unavailable("等待 OKX 开盘参考或最新分钟线")
        opening_proxy = sum(self.candles[start - 60]) / 4
        returns = [
            log(self.candles[t][3] / self.candles[t - 60][3])
            for t in range(self.candle_end - 60 * 60, self.candle_end, 60)
            if t in self.candles and t - 60 in self.candles
        ]
        if len(returns) < 30:
            raise Unavailable("已完成的 OKX BTC 分钟线不足")
        books = parse_books(book_request.result(), market)
        ticker, = ticker_request.result()
        if ticker["instId"] != INDEX:
            raise FeedError("OKX 返回的指数标的不匹配")
        spot = number(ticker["idxPx"], 0.01, 100_000_000)
        spot_time = number(ticker["ts"], 1e12, 1e13) / 1000
        observed = time.time()
        if not start <= observed < end:
            raise Unavailable("合约窗口已切换，等待下一轮采样")
        return Snapshot(
            slug, market.condition_id, start, end, observed, market.price_to_beat,
            opening_proxy, spot, spot_time, max(stdev(returns), 0.00015), market.fee_rate, books
        )

    def resolutions(self, events):
        futures = {
            self.pool.submit(request_json, f"{CLOB}/markets/{event['condition_id']}"): event
            for event in events
        }
        for future, event in futures.items():
            try:
                side = parse_resolution(future.result(), event["condition_id"])
                yield event, side, None
            except (FeedError, KeyError, TypeError, ValueError) as exc:
                yield event, None, str(exc)


def parse_index_candles(raw, cutoff: int, lookback: int = 75):
    candles = {}
    for row in raw:
        timestamp = int(row[0]) // 1000
        if row[5] == "1" and cutoff - lookback * 60 <= timestamp <= cutoff - 60:
            candles[timestamp] = tuple(number(value, 0.01, 100_000_000) for value in row[1:5])
    return candles


def parse_resolution(raw, condition_id: str) -> str | None:
    if raw["condition_id"] != condition_id:
        raise FeedError("结算合约标识不匹配")
    if raw.get("closed") is not True or raw.get("accepting_orders") is not False:
        return None
    tokens = raw["tokens"]
    if sorted(token["outcome"] for token in tokens) != sorted(SIDES):
        raise FeedError("结算结果标的不匹配")
    winners = [token["outcome"] for token in tokens if token.get("winner") is True]
    return winners[0] if len(winners) == 1 else None
