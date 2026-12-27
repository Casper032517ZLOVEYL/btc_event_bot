"""V20 history research data: cache, parse and causally align new BTC information.

Only research code.  It does not touch the live entry rules, the live database,
the web UI or the iOS app, and it never places an order.

New information, all read *as of* the decision minute ``t = (start - 1) // 60 * 60``
(entry at ``start = t + 60``, label ``index(start) -> index(start + 600)``):

* premium-index 1m klines (USD-M BTCUSDT) -> basis level, mean, change and z-score.
  A premium-index bar with ``open_time = u`` closes at ``u + 59.999s``; the newest
  bar used at ``t`` is therefore the one that opened at ``t - 60``.
* funding: monthly ``fundingRate`` archives exist for 2026-09..11 only.  Daily and
  monthly December archives return HTTP 404 (verified 2026-12-27).  The funding
  feature is therefore the Binance funding formula evaluated on the 8h mean of
  premium-index closes (interest 0.01%, +-0.05% clamp, +-0.75% cap).  Against the
  real ``last_funding_rate`` for 2026-09..11 that proxy has r=0.93 and mean
  absolute error 1.0e-5 (see ``funding_proxy_report``).  The proxy is computed
  the same way for train and holdout so the feature definition does not shift.
* daily metrics (5m rows, shipped in arbitrary order): open interest, top-trader
  and retail long/short ratios and taker long/short volume ratio.  At ``t`` the
  newest snapshot with ``create_time <= t`` is used; changes use snapshots at
  exact 5/15/60/240 minute offsets before that snapshot.
* ETHUSDT spot 1m klines: ETH 1/5/15/60m returns and ETH/BTC relative returns,
  from bars that closed at or before ``t``.
* FRED daily SP500 / VIXCLS (previous calendar trading day) and DTWEXBGS
  (H.10 weekly release; conservative 8-calendar-day availability lag).  All are
  aligned to the UTC calendar date of the *entry* ``start``.

No historical order-book depth exists in these archives; none is imputed.
"""

from __future__ import annotations

import bisect
import csv
import hashlib
import io
import json
import math
import time
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import binance_direction as direction
from . import binance_events as index_events
from .validate_binance_direction import load_spot

VERSION = "binance-v20-20261227"
DATA_ROOT = Path.home() / "Library/Application Support/BTCSignal/data"
DEFAULT_BASE = DATA_ROOT / "binance-direction-20261226"
DEFAULT_CACHE = DATA_ROOT / "binance-v20-20261227"
BASE_URL = "https://data.binance.vision/data"
FRED_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id="
PREMIUM_MONTHS = ("2026-09", "2026-10", "2026-11")
DECEMBER_DAYS = tuple(f"2026-12-{day:02d}" for day in range(1, 26))
FUNDING_MONTHS = ("2026-09", "2026-10", "2026-11")
METRICS_FIRST = date(2026, 9, 1)
METRICS_LAST = date(2026, 12, 25)
MACRO_IDS = ("DTWEXBGS", "SP500", "VIXCLS")
METRIC_COLUMNS = (
    "sum_open_interest",
    "sum_open_interest_value",
    "count_toptrader_long_short_ratio",
    "sum_toptrader_long_short_ratio",
    "count_long_short_ratio",
    "sum_taker_long_short_vol_ratio",
)
FUNDING_INTERVAL = 28800  # 8 hours; 00:00, 08:00 and 16:00 UTC are 8h multiples
FUNDING_CAP = 0.0075
FUNDING_CLAMP = 0.0005
FUNDING_INTEREST = 0.0001
DTWEXBGS_LAG_DAYS = 8  # conservative H.10 publication lag (worst case: obs Mon -> next Mon 21:15 UTC)

# Deterministic, pre-registered feature order of the new information block.
BASIS_FEATURES = (
    "basis_bps",
    "basis_mean_15m_bps",
    "basis_mean_60m_bps",
    "basis_chg_5m_bps",
    "basis_chg_15m_bps",
    "basis_z_60m",
)
FUNDING_FEATURES = ("funding_last_bps", "funding_chg_bps", "since_funding_min")
METRIC_FEATURES = (
    "oi_chg_5m",
    "oi_chg_15m",
    "oi_chg_60m",
    "oi_chg_240m",
    "top_count_ratio",
    "top_sum_ratio",
    "count_ratio",
    "taker_ratio",
    "taker_ratio_15m",
    "top_sum_ratio_chg_60m",
)
ETH_FEATURES = (
    "eth_ret_1m",
    "eth_ret_5m",
    "eth_ret_15m",
    "eth_ret_60m",
    "eth_btc_ret_5m",
    "eth_btc_ret_15m",
    "eth_btc_ret_60m",
)
MACRO_FEATURES = ("spx_ret_1d", "spx_ret_5d", "vix_level", "vix_chg_1d", "dxy_ret_1d", "dxy_ret_5d")
NEW_FEATURES = BASIS_FEATURES + FUNDING_FEATURES + METRIC_FEATURES + ETH_FEATURES + MACRO_FEATURES
FEATURE_GROUPS = {
    "basis": BASIS_FEATURES,
    "funding": FUNDING_FEATURES,
    "open_interest": METRIC_FEATURES,
    "eth": ETH_FEATURES,
    "macro": MACRO_FEATURES,
}
# 15 price/spot features of binance_direction.features(prices, t, spot).
PRICE_FEATURES = (
    "idx_move1",
    "idx_move3",
    "idx_move5",
    "idx_move10",
    "idx_loc",
    "idx_move1_x_vol",
    "idx_move5_x_abs",
    "spot_loc",
    "spot_loc3",
    "spot_fast",
    "spot_slow",
    "spot_relative",
    "spot_activity_x_idx_move1",
    "spot_loc_x_vol",
    "idx_move10_x_abs_slow",
)

GRID_ENTRY = "entry_7.5m"
GRID_PREDICT = "predict_3.5m"
GRID_OFFSETS = {GRID_ENTRY: "start % 450 == 0 and start % 60 == 0 (minute-aligned 7.5m entries)",
                GRID_PREDICT: "start % 600 in (0, 420) (minute-aligned subset of prediction slots 0/210/420)"}


def _nan():
    return float("nan")


# --------------------------------------------------------------------------- downloads


def download_plan():
    """Every archive/CSV this study reads, in a deterministic order."""
    items = []

    def add(group, rel, url, optional=False, checksum=True):
        items.append(dict(group=group, rel=rel, url=url, optional=optional, checksum=checksum))

    for month in PREMIUM_MONTHS:
        add("premium", f"premium/BTCUSDT-1m-{month}.zip",
            f"{BASE_URL}/futures/um/monthly/premiumIndexKlines/BTCUSDT/1m/BTCUSDT-1m-{month}.zip")
    for day in DECEMBER_DAYS:
        add("premium", f"premium/BTCUSDT-1m-{day}.zip",
            f"{BASE_URL}/futures/um/daily/premiumIndexKlines/BTCUSDT/1m/BTCUSDT-1m-{day}.zip")
    for month in FUNDING_MONTHS:
        add("funding", f"funding/BTCUSDT-fundingRate-{month}.zip",
            f"{BASE_URL}/futures/um/monthly/fundingRate/BTCUSDT/BTCUSDT-fundingRate-{month}.zip")
    day = METRICS_FIRST
    while day <= METRICS_LAST:
        stamp = day.isoformat()
        add("metrics", f"metrics/BTCUSDT-metrics-{stamp}.zip",
            f"{BASE_URL}/futures/um/daily/metrics/BTCUSDT/BTCUSDT-metrics-{stamp}.zip")
        day += timedelta(days=1)
    for month in PREMIUM_MONTHS:
        add("eth", f"eth/ETHUSDT-1m-{month}.zip",
            f"{BASE_URL}/spot/monthly/klines/ETHUSDT/1m/ETHUSDT-1m-{month}.zip")
    for day in DECEMBER_DAYS:
        add("eth", f"eth/ETHUSDT-1m-{day}.zip",
            f"{BASE_URL}/spot/daily/klines/ETHUSDT/1m/ETHUSDT-1m-{day}.zip")
    for ident in MACRO_IDS:
        add("macro", f"macro/{ident}.csv", FRED_URL + ident, checksum=False)
    return items


def _fetch(url, timeout=60):
    request = urllib.request.Request(url, headers={"User-Agent": "btc-signal-v20-research/1.0"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def ensure_cache(cache_dir=DEFAULT_CACHE, *, download=True, force=False, log=None):
    """Download missing archives and FRED series, verify ZIP SHA-256, write manifest."""
    cache_dir = Path(cache_dir)
    log = log or (lambda *args: None)
    manifest_path = cache_dir / "manifest.json"
    files = {}
    if manifest_path.is_file():
        try:
            files = json.loads(manifest_path.read_text()).get("files", {})
        except (OSError, ValueError):
            files = {}
    fetched = missing = 0
    for item in download_plan():
        target = cache_dir / item["rel"]
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_file() and target.stat().st_size and not force:
            if item["rel"] not in files:
                raw = target.read_bytes()
                files[item["rel"]] = dict(
                    url=item["url"], bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest(),
                    fetched_at=datetime.fromtimestamp(target.stat().st_mtime, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                )
            continue
        if not download:
            missing += 1
            continue
        try:
            raw = _fetch(item["url"])
            if item["checksum"]:
                check = _fetch(item["url"] + ".CHECKSUM").decode("utf-8", "replace").split()
                digest = hashlib.sha256(raw).hexdigest()
                if len(check) < 2 or check[0] != digest or check[1] != target.name:
                    raise ValueError(f"checksum mismatch for {item['url']}")
        except urllib.error.HTTPError as exc:
            if exc.code == 404 and item["optional"]:
                missing += 1
                log(f"optional archive unavailable: {item['rel']}")
                continue
            raise RuntimeError(f"download failed ({exc.code}): {item['url']}") from exc
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_bytes(raw)
        tmp.replace(target)
        files[item["rel"]] = dict(
            url=item["url"], bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest(),
            fetched_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        fetched += 1
        log(f"fetched {item['rel']} ({len(raw)} bytes)")
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    manifest = dict(
        version=VERSION,
        generated_at=now,
        download_date=now[:10],
        source=BASE_URL,
        files=files,
        unavailable=dict(
            december_funding=(
                "futures/um/daily/fundingRate/BTCUSDT/BTCUSDT-fundingRate-2026-12-*.zip returned HTTP 404 on 2026-12-27; "
                "monthly 2026-12 does not exist yet. Funding features use the premium-index proxy (see module docstring)."
            )
        ),
    )
    if not missing or download:
        manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False))
    return dict(cache=str(cache_dir), fetched=fetched, missing=missing, files=len(files), manifest=manifest)


# --------------------------------------------------------------------------- parsing


def read_zip_rows(path):
    """Read the single CSV member of a Binance public-data ZIP."""
    with zipfile.ZipFile(path) as archive:
        names = [name for name in archive.namelist() if name.lower().endswith(".csv")]
        if len(names) != 1:
            raise ValueError(f"{Path(path).name}: expected exactly one CSV member, got {names}")
        with archive.open(names[0]) as stream:
            return list(csv.DictReader(io.TextIOWrapper(stream, encoding="utf-8-sig")))


def _parse_utc(text):
    try:
        return int(datetime.strptime(text.strip(), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp())
    except ValueError as exc:
        raise ValueError(f"bad UTC timestamp {text!r}") from exc


def load_premium(cache_dir=DEFAULT_CACHE):
    """minute -> premium index close (last value of the closed 1m bar)."""
    premium = {}
    paths = sorted((Path(cache_dir) / "premium").glob("*.zip"))
    if not paths:
        raise FileNotFoundError(f"no premium archives under {cache_dir}")
    for path in paths:
        for row in read_zip_rows(path):
            opened, closed = int(row["open_time"]), int(row["close_time"])
            if opened % 60000 or closed != opened + 59999:
                raise ValueError(f"{path.name}: premium kline not aligned")
            minute = opened // 1000
            value = float(row["close"])
            if not math.isfinite(value) or abs(value) > 0.5:
                raise ValueError(f"{path.name}: suspicious premium close {value}")
            if premium.setdefault(minute, value) != value:
                raise ValueError(f"{path.name}: conflicting premium at {minute}")
    return premium


def load_funding(cache_dir=DEFAULT_CACHE):
    """Sorted (calc_time, last_funding_rate) from the available monthly archives."""
    records = {}
    for path in sorted((Path(cache_dir) / "funding").glob("*.zip")):
        for row in read_zip_rows(path):
            if int(row["funding_interval_hours"]) != 8:
                raise ValueError(f"{path.name}: unexpected funding interval")
            at = int(row["calc_time"]) // 1000
            rate = float(row["last_funding_rate"])
            if at % 60 or not math.isfinite(rate) or abs(rate) > 0.05:
                raise ValueError(f"{path.name}: suspicious funding row {row}")
            if records.setdefault(at, rate) != rate:
                raise ValueError(f"{path.name}: conflicting funding at {at}")
    return sorted(records.items())


def load_metrics(cache_dir=DEFAULT_CACHE):
    """Sorted (create_time, values) 5m snapshots; shipped order is not reliable."""
    rows = {}
    for path in sorted((Path(cache_dir) / "metrics").glob("*.zip")):
        for row in read_zip_rows(path):
            if row["symbol"] != "BTCUSDT":
                raise ValueError(f"{path.name}: unexpected symbol {row['symbol']}")
            stamp = _parse_utc(row["create_time"])
            if stamp % 300:
                raise ValueError(f"{path.name}: metrics not 5m aligned")
            values = tuple(float(row[column]) for column in METRIC_COLUMNS)
            if not all(math.isfinite(value) for value in values):
                raise ValueError(f"{path.name}: non-finite metrics at {stamp}")
            if rows.setdefault(stamp, values) != values:
                raise ValueError(f"{path.name}: conflicting metrics at {stamp}")
    return sorted(rows.items())


def read_zip_rows_raw(path):
    """Headerless Binance spot kline CSV: positional rows of strings."""
    with zipfile.ZipFile(path) as archive:
        names = [name for name in archive.namelist() if name.lower().endswith(".csv")]
        if len(names) != 1:
            raise ValueError(f"{Path(path).name}: expected exactly one CSV member, got {names}")
        with archive.open(names[0]) as stream:
            return list(csv.reader(io.TextIOWrapper(stream, encoding="utf-8-sig")))


def load_eth(cache_dir=DEFAULT_CACHE):
    """minute -> ETHUSDT spot close, from headerless Binance spot 1m klines.

    Spot kline columns: open_time(us), open, high, low, close, volume,
    close_time(us), quote_volume, count, taker_buy_base, taker_buy_quote, ignore.
    """
    closes = {}
    paths = sorted((Path(cache_dir) / "eth").glob("*.zip"))
    if not paths:
        raise FileNotFoundError(f"no ETH archives under {cache_dir}")
    for path in paths:
        for row in read_zip_rows_raw(path):
            if len(row) != 12:
                raise ValueError(f"{path.name}: unexpected spot kline row width {len(row)}")
            opened, closed = int(row[0]), int(row[6])
            if opened % 60_000_000 or closed != opened + 59_999_999:
                raise ValueError(f"{path.name}: ETH spot kline not aligned")
            minute = opened // 1_000_000
            value = float(row[4])
            if not math.isfinite(value) or not 0 < value < 1e9:
                raise ValueError(f"{path.name}: suspicious ETH close {value}")
            if closes.setdefault(minute, value) != value:
                raise ValueError(f"{path.name}: conflicting ETH close at {minute}")
    return closes


def load_macro(cache_dir=DEFAULT_CACHE):
    """series id -> sorted [(observation_date ISO, value)]."""
    macro = {}
    for ident in MACRO_IDS:
        path = Path(cache_dir) / "macro" / f"{ident}.csv"
        if not path.is_file():
            raise FileNotFoundError(path)
        rows = []
        with path.open(newline="", encoding="utf-8-sig") as handle:
            reader = csv.reader(handle)
            header = next(reader)
            if len(header) != 2 or header[0] != "observation_date":
                raise ValueError(f"{path.name}: unexpected header {header}")
            for row in reader:
                if len(row) < 2 or row[1] in (".", "", "NA"):
                    continue
                value = float(row[1])
                if not math.isfinite(value):
                    continue
                rows.append((row[0], value))
        rows.sort()
        macro[ident] = rows
    return macro


# --------------------------------------------------------------------------- causal features


def _clamp(value, low, high):
    return max(low, min(high, value))


def funding_rate_from_premium(premium, at):
    """Binance funding formula on the 8h mean of closed premium bars before ``at``."""
    bars = [premium.get(at - 60 * i) for i in range(1, 481)]
    bars = [value for value in bars if value is not None]
    if len(bars) < 400:
        return None
    average = sum(bars) / len(bars)
    rate = average + _clamp(FUNDING_INTEREST - average, -FUNDING_CLAMP, FUNDING_CLAMP)
    return _clamp(rate, -FUNDING_CAP, FUNDING_CAP)


def funding_proxy(premium):
    """(funding_time, proxy rate) for every 8h boundary covered by premium bars."""
    if not premium:
        return []
    first = min(premium)
    last = max(premium)
    at = first + (-first) % FUNDING_INTERVAL
    rows = []
    while at <= last:
        rate = funding_rate_from_premium(premium, at)
        if rate is not None:
            rows.append((at, rate))
        at += FUNDING_INTERVAL
    return rows


def funding_proxy_report(premium, funding):
    """Compare the proxy with real last_funding_rate where available (Sep-Nov)."""
    diffs = []
    for at, rate in funding:
        proxy = funding_rate_from_premium(premium, at)
        if proxy is not None:
            diffs.append((at, rate, proxy))
    if len(diffs) < 3:
        return dict(samples=len(diffs))
    actual = [item[1] for item in diffs]
    proxy = [item[2] for item in diffs]
    mean_a, mean_p = sum(actual) / len(actual), sum(proxy) / len(proxy)
    cov = sum((a - mean_a) * (p - mean_p) for a, p in zip(actual, proxy)) / len(diffs)
    sd_a = math.sqrt(sum((a - mean_a) ** 2 for a in actual) / len(diffs))
    sd_p = math.sqrt(sum((p - mean_p) ** 2 for p in proxy) / len(diffs))
    errors = [abs(a - p) for a, p in zip(actual, proxy)]
    return dict(
        samples=len(diffs),
        correlation=cov / (sd_a * sd_p) if sd_a and sd_p else None,
        mean_abs_error=sum(errors) / len(errors),
        max_abs_error=max(errors),
        mean_actual=mean_a,
        mean_proxy=mean_p,
        within_2e5=sum(error <= 2e-5 for error in errors) / len(errors),
    )


@dataclass
class MarketData:
    """Loaded base archives plus all V20 new-information series."""

    prices: dict = field(default_factory=dict)
    spot: dict = field(default_factory=dict)
    premium: dict = field(default_factory=dict)
    funding: list = field(default_factory=list)
    metrics: list = field(default_factory=list)
    eth: dict = field(default_factory=dict)
    macro: dict = field(default_factory=dict)
    _funding: list = field(default_factory=list, repr=False)
    _funding_ts: list = field(default_factory=list, repr=False)
    _funding_rates: list = field(default_factory=list, repr=False)
    _metric_ts: list = field(default_factory=list, repr=False)
    _metric_rows: list = field(default_factory=list, repr=False)
    _metric_map: dict = field(default_factory=dict, repr=False)
    _macro_ord: dict = field(default_factory=dict, repr=False)

    def __post_init__(self):
        self.funding = sorted(self.funding)
        self.metrics = sorted(self.metrics)
        self._metric_ts = [row[0] for row in self.metrics]
        self._metric_rows = [row[1] for row in self.metrics]
        self._metric_map = {row[0]: row[1] for row in self.metrics}
        self._funding = funding_proxy(self.premium)
        self._funding_ts = [row[0] for row in self._funding]
        self._funding_rates = [row[1] for row in self._funding]
        self._macro_ord = {}
        for ident, rows in self.macro.items():
            pairs = sorted((date.fromisoformat(stamp).toordinal(), value) for stamp, value in rows)
            self._macro_ord[ident] = ([p[0] for p in pairs], [p[1] for p in pairs])


def build_data(base_dir=DEFAULT_BASE, cache_dir=DEFAULT_CACHE):
    """Load everything needed for the historical study (offline after caching)."""
    base_dir, cache_dir = Path(base_dir), Path(cache_dir)
    return MarketData(
        prices=index_events.read_archives(base_dir / "index"),
        spot=load_spot(base_dir / "spot"),
        premium=load_premium(cache_dir),
        funding=load_funding(cache_dir),
        metrics=load_metrics(cache_dir),
        eth=load_eth(cache_dir),
        macro=load_macro(cache_dir),
    )


def _macro_latest(data, ident, cutoff_ordinal):
    ordinals, values = data._macro_ord.get(ident, ([], []))
    index = bisect.bisect_right(ordinals, cutoff_ordinal) - 1
    if index < 0:
        return None, None, None, values
    return index, values[index], (values[index - 1] if index >= 1 else None), values


def _price_features(t, data):
    bars = [data.spot[stamp] for stamp in range(t - 1800, t, 60) if stamp in data.spot]
    snap = direction.spot_features(bars)
    return direction.features(data.prices, t, snap)


def new_features(t, data):
    """New-information features as of decision minute ``t``; NaN when unavailable.

    Only bars closed by ``t`` (premium, ETH, spot), 5m snapshots with
    ``create_time <= t`` (metrics), the newest 8h funding boundary ``<= t`` and
    daily macro observations published before ``start = t + 60`` are read.
    """
    start = t + 60
    values = {}

    # ---- premium / basis (bars opened at t-60 close at t) ----
    basis = data.premium
    now = basis.get(t - 60)
    tail15 = [basis.get(t - 60 * i) for i in range(15, 0, -1)]
    tail60 = [basis.get(t - 60 * i) for i in range(60, 0, -1)]
    values["basis_bps"] = now * 1e4 if now is not None else _nan()
    values["basis_mean_15m_bps"] = sum(tail15) / 15 * 1e4 if all(v is not None for v in tail15) else _nan()
    if all(v is not None for v in tail60) and now is not None:
        mean60 = sum(tail60) / 60
        var60 = sum((v - mean60) ** 2 for v in tail60) / 60
        values["basis_mean_60m_bps"] = mean60 * 1e4
        values["basis_z_60m"] = _clamp((now - mean60) / math.sqrt(var60), -5.0, 5.0) if var60 > 0 else 0.0
    else:
        values["basis_mean_60m_bps"] = _nan()
        values["basis_z_60m"] = _nan()
    old5, old15 = basis.get(t - 360), basis.get(t - 960)
    values["basis_chg_5m_bps"] = (now - old5) * 1e4 if now is not None and old5 is not None else _nan()
    values["basis_chg_15m_bps"] = (now - old15) * 1e4 if now is not None and old15 is not None else _nan()

    # ---- funding: newest 8h boundary <= t (proxy from premium) ----
    index = bisect.bisect_right(data._funding_ts, t) - 1
    if index >= 0 and t - data._funding_ts[index] < FUNDING_INTERVAL:
        rate = data._funding_rates[index]
        values["funding_last_bps"] = rate * 1e4
        values["funding_chg_bps"] = (rate - data._funding_rates[index - 1]) * 1e4 if index >= 1 else _nan()
        values["since_funding_min"] = (t - data._funding_ts[index]) / 60
    else:
        values["funding_last_bps"] = _nan()
        values["funding_chg_bps"] = _nan()
        values["since_funding_min"] = _nan()

    # ---- daily metrics: newest 5m snapshot <= t ----
    metric_keys = ("oi_chg_5m", "oi_chg_15m", "oi_chg_60m", "oi_chg_240m", "top_count_ratio",
                   "top_sum_ratio", "count_ratio", "taker_ratio", "taker_ratio_15m",
                   "top_sum_ratio_chg_60m")
    index = bisect.bisect_right(data._metric_ts, t) - 1
    if index >= 0 and t - data._metric_ts[index] <= 600:
        stamp = data._metric_ts[index]
        row = data._metric_rows[index]

        def previous(minutes):
            return data._metric_map.get(stamp - minutes * 60)

        def change(field_index, minutes):
            old = previous(minutes)
            return row[field_index] / old[field_index] - 1 if old is not None and old[field_index] else _nan()

        values["oi_chg_5m"] = change(0, 5)
        values["oi_chg_15m"] = change(0, 15)
        values["oi_chg_60m"] = change(0, 60)
        values["oi_chg_240m"] = change(0, 240)
        values["top_count_ratio"] = row[2]
        values["top_sum_ratio"] = row[3]
        values["count_ratio"] = row[4]
        values["taker_ratio"] = row[5]
        taker_bars = [data._metric_map.get(stamp - 300 * i) for i in range(3)]
        values["taker_ratio_15m"] = (
            sum(bar[5] for bar in taker_bars) / 3 if all(bar is not None for bar in taker_bars) else _nan()
        )
        old60 = previous(60)
        values["top_sum_ratio_chg_60m"] = row[3] - old60[3] if old60 is not None else _nan()
    else:
        for key in metric_keys:
            values[key] = _nan()

    # ---- ETH spot vs BTC spot, bars closed at t ----
    edge = t - 60

    def spot_return(minutes):
        newest, oldest = data.eth.get(edge), data.eth.get(edge - minutes * 60)
        return newest / oldest - 1 if newest is not None and oldest is not None else _nan()

    def btc_return(minutes):
        newest, oldest = data.spot.get(edge), data.spot.get(edge - minutes * 60)
        return newest[4] / oldest[4] - 1 if newest is not None and oldest is not None and oldest[4] else _nan()

    eth_ret = {minutes: spot_return(minutes) for minutes in (1, 5, 15, 60)}
    values["eth_ret_1m"] = eth_ret[1]
    values["eth_ret_5m"] = eth_ret[5]
    values["eth_ret_15m"] = eth_ret[15]
    values["eth_ret_60m"] = eth_ret[60]
    for minutes in (5, 15, 60):
        values[f"eth_btc_ret_{minutes}m"] = (
            eth_ret[minutes] - btc_return(minutes) if math.isfinite(eth_ret[minutes]) and math.isfinite(btc_return(minutes))
            else _nan()
        )

    # ---- FRED macro: availability before entry start (UTC date of start) ----
    day = datetime.fromtimestamp(start, timezone.utc).date().toordinal()
    index, last, prev, series = _macro_latest(data, "SP500", day - 1)
    values["spx_ret_1d"] = math.log(last / prev) if index is not None and index >= 1 and prev else _nan()
    values["spx_ret_5d"] = math.log(last / series[index - 5]) if index is not None and index >= 5 else _nan()
    index, last, prev, _ = _macro_latest(data, "VIXCLS", day - 1)
    values["vix_level"] = last if index is not None else _nan()
    values["vix_chg_1d"] = last - prev if index is not None and index >= 1 else _nan()
    index, last, prev, series = _macro_latest(data, "DTWEXBGS", day - DTWEXBGS_LAG_DAYS)
    values["dxy_ret_1d"] = math.log(last / prev) if index is not None and index >= 1 and prev else _nan()
    values["dxy_ret_5d"] = math.log(last / series[index - 5]) if index is not None and index >= 5 else _nan()

    return tuple(values[name] for name in NEW_FEATURES)


def feature_snapshot(t, data):
    """Named new-information features at decision minute ``t`` (for tests/reports)."""
    return dict(zip(NEW_FEATURES, new_features(t, data)))


def price_snapshot(t, data):
    """Existing 15 price/spot features and the 7 index features, or None."""
    return _price_features(t, data), index_events.features(data.prices, t)


# --------------------------------------------------------------------------- sampling grids


def grid_starts(kind, begin, end):
    """Minute-aligned entry starts of a live grid inside [begin, end)."""
    if kind == GRID_ENTRY:
        # Live entries are start % 450 == 0; with 1m index opens only even
        # multiples (start % 900 == 0) can be priced exactly.  Never round.
        first = (int(begin) + 899) // 900 * 900
        return list(range(first, int(end), 900))
    if kind == GRID_PREDICT:
        # Live prediction slots are start % 600 in (0, 210, 420); the 210 slot
        # lands on a half minute and is skipped for 1m index evaluation.
        out = []
        base = (int(begin) + 599) // 600 * 600
        while base < int(end):
            for offset in (0, 420):
                if int(begin) <= base + offset < int(end):
                    out.append(base + offset)
            base += 600
        return out
    raise ValueError(f"unknown grid {kind!r}")


def split_bounds():
    """Strict time split (UTC): train / dev / holdout, end-exclusive."""
    def ts(text):
        return int(datetime.fromisoformat(text).replace(tzinfo=timezone.utc).timestamp())

    return dict(
        train=(ts("2026-09-28"), ts("2026-12-01")),
        dev=(ts("2026-12-01"), ts("2026-12-13")),
        holdout=(ts("2026-12-13"), ts("2026-12-25")),
    )


def is_extreme(price_values):
    """Existing 30m range location in the bottom or top 10% tail.

    ``binance_direction.features`` exposes ``loc = 2 * location - 1`` at index 7,
    so ``location <= 0.10`` is ``loc <= -0.8`` and ``location >= 0.90`` is
    ``loc >= 0.8`` (same tail as ``binance_wave.LOW_ZONE`` / ``HIGH_ZONE``).
    """
    if price_values is None:
        return False
    loc = price_values[7]
    return loc <= -0.8 or loc >= 0.8


def index_model_weights(base_dir=DEFAULT_BASE):
    """Frozen 8-weight index model shipped with the direction snapshot."""
    model = json.loads((Path(base_dir) / "index-model.json").read_text())
    weights = [float(w) for w in model["weights"]]
    if len(weights) != 8 or not all(math.isfinite(w) for w in weights):
        raise ValueError("index-model.json is not the 8-weight index model")
    return weights, model.get("version")


def build_samples(data, kind, begin, end):
    """Grid samples with labels, existing price features and new features.

    Labels require the index open at start and every minute open up to
    start+600 (11 exact opens); ties are skipped; labels must end strictly
    before ``end`` so no label crosses a split boundary.
    """
    samples = []
    for start in grid_starts(kind, begin, end):
        if start + 600 >= end:
            continue
        t = start - 60
        if any(stamp not in data.prices for stamp in range(start, start + 601, 60)):
            continue
        if data.prices[start] == data.prices[start + 600]:
            continue
        price_values, index_values = price_snapshot(t, data)
        if index_values is None:
            continue
        samples.append(dict(
            start=start,
            t=t,
            label=1 if data.prices[start + 600] > data.prices[start] else 0,
            index=tuple(index_values),
            price=tuple(price_values) if price_values is not None else None,
            new=new_features(t, data),
        ))
    return samples


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="下载、校验并缓存 V20 历史研究数据（只读数据准备，不改 live）")
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    parser.add_argument("--no-download", action="store_true")
    args = parser.parse_args()
    summary = ensure_cache(args.cache, download=not args.no_download, log=print)
    print(json.dumps({key: value for key, value in summary.items() if key != "manifest"}, ensure_ascii=False))
