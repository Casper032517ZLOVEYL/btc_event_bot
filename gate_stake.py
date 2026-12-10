"""Reprice archived Gate previews at the fixed 10 USDT paper stake."""

import json
from decimal import Decimal, ROUND_DOWN
from functools import lru_cache

from .gate_samples import depth_payout, preview_payout
from .gate_twap import decimal, stored

STAKE = 10
BUDGET = Decimal(STAKE)

ARCHIVED_BOOKS = """
SELECT r.start, q.at, q.twap, r.target, p.payload, r.settled_at, r.official_outcome
FROM gate_public_previews p JOIN gate_public_quotes q USING (event_id, at)
JOIN gate_public_rounds gr USING (event_id)
JOIN rounds r ON r.start = gr.start AND r.target = gr.target
WHERE q.at - r.start BETWEEN 0 AND ?
ORDER BY r.start, q.at
"""


@lru_cache(maxsize=32768)
def reprice_preview(payload, budget=BUDGET):
    try:
        preview = json.loads(payload)
        if preview.get("version") != 1:
            return None
        fee = decimal(preview["fee_coefficient"], "手续费", Decimal(0))
        step = decimal(preview["quantity_step"], "数量步长")
        minimum = decimal(preview["min_quantity"], "最小数量")
        if fee > 1 or step > 1:
            return None

        payouts = {}
        for side in ("up", "down"):
            levels = tuple((decimal(price, "卖价"), decimal(size, "卖量"))
                           for price, size in preview["sides"][side]["asks"])
            if not 0 < len(levels) <= 5 or any(price >= 1 for price, _ in levels):
                return None
            levels = sorted(levels)
            shares = depth_payout(levels, budget, fee, step, minimum)
            gross = (shares.quantize(Decimal("0.01"), rounding=ROUND_DOWN)
                     if shares is not None else preview_payout(levels[0][0], fee, step, budget=budget))
            if gross <= 0:
                return None
            payouts[side] = stored(gross), shares is not None and gross >= minimum
        return payouts
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


def stake_rows(db, end_offset):
    schema = db.execute("SELECT count(*) FROM sqlite_master WHERE type='table' AND "
                        "name IN ('gate_public_previews', 'gate_public_quotes', 'gate_public_rounds')").fetchone()[0]
    if schema != 3:
        return
    for row in db.execute(ARCHIVED_BOOKS, (end_offset,)):
        payouts = reprice_preview(row["payload"])
        if payouts is None:
            continue
        yield {**dict(row), "settlement": None, "source": "gate-preview", "cost": str(STAKE),
               "up_payout": payouts["up"][0], "up_available": payouts["up"][1],
               "down_payout": payouts["down"][0], "down_available": payouts["down"][1]}
