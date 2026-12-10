"""Detect short-range Gate TWAP congestion from quotes visible before entry."""

LOOKBACK = 45
MIN_COVERAGE = 30
MAX_GAP = 20
TARGET_GAP_BP = 3
RANGE_BP = 5
LOW_CONFIDENCE = 0.55


def classify_congestion(quote, observed):
    target = float(quote.target)
    current = float(quote.twap)
    if abs(current - target) * 10000 > target * TARGET_GAP_BP:
        return "away"
    prices = [(at, float(twap)) for at, twap in observed(quote.at - LOOKBACK, quote.at)]
    prices.append((quote.at, current))
    if (len(prices) < 3 or quote.at - prices[0][0] < MIN_COVERAGE
            or any(right[0] - left[0] > MAX_GAP for left, right in zip(prices, prices[1:]))):
        return "unknown"
    values = [price for _, price in prices]
    return "compressed" if (max(values) - min(values)) * 10000 <= target * RANGE_BP else "moving"


def congestion_reader(db):
    available = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='gate_public_quotes'").fetchone()

    def observed(start, end):
        if not available:
            return ()
        return db.execute("SELECT at, twap FROM gate_public_quotes WHERE at >= ? AND at < ? ORDER BY at",
                          (start, end))

    return lambda quote: classify_congestion(quote, observed)


def skip_congested(congestion, up):
    return congestion == "compressed" and max(up, 1 - up) <= LOW_CONFIDENCE


def congestion_review(samples, predictions, official_starts):
    states = {row.quote.start: row.congestion for row in samples if row.quote.source == "gate-preview"}
    result = {key: {"samples": 0, "hits": 0} for key in ("all", "compressed", "skipped", "kept", "unknown")}
    for row in predictions:
        if (row["method"] != "model" or row["hit"] is None or row["start"] not in official_starts
                or row["start"] not in states):
            continue
        congestion = states[row["start"]]
        key = "skipped" if skip_congested(congestion, row["up"]) else "kept"
        for label in ("all", key, congestion):
            if label in result:
                result[label]["samples"] += 1
                result[label]["hits"] += int(row["hit"])
    return {**result, "lookback": LOOKBACK, "target_gap_bp": TARGET_GAP_BP,
            "range_bp": RANGE_BP, "low_confidence": LOW_CONFIDENCE}
