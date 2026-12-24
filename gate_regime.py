"""Audit BTC forecasts by the Gate TWAP path visible before each quote."""

from math import log

from .gate_twap import PERIOD, TWAP_WINDOW

PAST_POINTS = 3
MAX_PRICE_AGE = 30
MIN_MOVE_BP = 8
TREND_RATIO = 0.65
RANGE_RATIO = 0.35
MIN_INTRAROUND_COVERAGE = 45
MAX_INTRAROUND_GAP = 20


def classify_regime(quote, price_at):
    past = [price_at(quote.at - step * PERIOD) for step in range(PAST_POINTS, 0, -1)]
    if any(price is None for price in past):
        return "unknown", None
    return classify_path([*past, float(quote.twap)])


def classify_path(prices):
    travel = sum(abs(log(b / a)) for a, b in zip(prices, prices[1:])) * 10000
    move = log(prices[-1] / prices[0]) * 10000
    if travel < MIN_MOVE_BP:
        return "mixed", None
    ratio = abs(move) / travel
    if abs(move) >= MIN_MOVE_BP and ratio >= TREND_RATIO:
        return "trend", "up" if move > 0 else "down"
    return ("range" if ratio <= RANGE_RATIO else "mixed"), None


def entry_trend(db, quote, event_id):
    """Find a TWAP trend that is already on the corresponding side of the target."""
    if quote.twap == quote.target:
        return None
    target_side = "up" if quote.twap > quote.target else "down"
    _, direction = classify_regime(quote, regime_price_reader(db))
    if direction == target_side:
        return direction
    past = db.execute("""SELECT at,twap FROM gate_public_quotes
        WHERE event_id=? AND at>=? AND at<? ORDER BY at""",
                      (event_id, max(quote.start, quote.at - TWAP_WINDOW), quote.at)).fetchall()
    path = [*past, (quote.at, quote.twap)]
    if (quote.at - path[0][0] < MIN_INTRAROUND_COVERAGE
            or any(right[0] - left[0] > MAX_INTRAROUND_GAP for left, right in zip(path, path[1:]))):
        return None
    _, direction = classify_path([float(price) for _, price in path])
    return direction if direction == target_side else None


def regime_review(samples, predictions, official_starts, price_at):
    quotes = {sample.quote.start: sample.quote for sample in samples if sample.quote.source == "gate-preview"}
    counts = {key: {"samples": 0, "hits": 0} for key in ("trend", "range", "mixed", "unknown")}
    trend = {key: {"samples": 0, "hits": 0} for key in ("aligned", "opposed", "follow")}
    latest = None
    for row in predictions:
        quote = quotes.get(row["start"])
        if quote is None or row["method"] != "model":
            continue
        confirmed = row["start"] in official_starts and row["hit"] is not None
        if not confirmed and latest is not None:
            continue
        regime, direction = classify_regime(quote, price_at)
        if latest is None:
            latest = {"at": quote.at, "regime": regime, "direction": direction}
        if not confirmed:
            continue
        stat = counts[regime]
        stat["samples"] += 1
        stat["hits"] += int(row["hit"])
        if regime == "trend":
            relative = "aligned" if row["prediction"] == direction else "opposed"
            trend[relative]["samples"] += 1
            trend[relative]["hits"] += int(row["hit"])
            trend["follow"]["samples"] += 1
            trend["follow"]["hits"] += int(row["actual"] == direction)
    return {"counts": counts, "trend": trend, "latest": latest,
            "minutes": PAST_POINTS * PERIOD // 60, "min_move_bp": MIN_MOVE_BP,
            "trend_ratio": TREND_RATIO, "range_ratio": RANGE_RATIO}


def regime_price_reader(db):
    has_raw_data = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='gate_public_quotes'").fetchone()

    def price_at(at):
        if not has_raw_data:
            return None
        row = db.execute("SELECT twap FROM gate_public_quotes WHERE at BETWEEN ? AND ? "
                         "ORDER BY at DESC LIMIT 1", (at - MAX_PRICE_AGE, at)).fetchone()
        return float(row[0]) if row else None

    return price_at


def audit_regimes(db, samples, predictions, official_starts):
    return regime_review(samples, predictions, official_starts, regime_price_reader(db))
