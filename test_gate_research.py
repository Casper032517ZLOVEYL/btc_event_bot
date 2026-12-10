import json
import unittest
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from .gate_research import GateResearch, scenarios
from .gate_samples import GateSamples
from .gate_twap import PERIOD, GateHistory
from .test_gate_walk_forward import ROUNDS_PER_WINDOW, START, sample


def book(price, size="200"):
    return json.dumps({"version": 1, "fee_coefficient": "0", "quantity_step": "0.01", "min_quantity": "6",
                       "sides": {side: {"asks": [[price, size]]} for side in ("up", "down")}})


class GateResearchTest(unittest.TestCase):
    def test_delay_keeps_original_direction_and_accounts_for_skips_separately(self):
        signal = {"side": "up", "confidence": .8, "cap": .6, "payout": "10"}
        entries, books = [], {}
        for index, (offset, raw) in enumerate([(120, book(".4")), (120, book(".45", "1")),
                                                (120, book(".65")), (235, book(".4"))]):
            start = START + PERIOD * index
            at = start + offset
            entries.append((start, at, "up", signal))
            books[start] = [(at + 10, raw)] if offset == 120 else []
        result = scenarios(entries, books)
        self.assertEqual(result["at_signal"]["net"], 20)
        self.assertEqual(result["after_ten"]["trades"], 1)
        self.assertEqual(result["after_ten"]["matched_change"], 2.5)
        self.assertEqual(result["after_ten"]["skips"], {"depth": 1, "price": 1, "expired": 1})
        self.assertEqual(result["next"]["skips"]["missing"], 1)

    def test_blind_plan_survives_restart_and_uses_only_prospective_records(self):
        first = [sample(index) for index in range(3 * ROUNDS_PER_WINDOW)]
        checkpoints = {row.quote.start: (row,) for row in first}
        with TemporaryDirectory() as directory:
            history = GateHistory(Path(directory) / "gate.sqlite3")
            GateSamples(history)
            research = GateResearch(history)
            freeze = first[-1].quote.start + PERIOD + 30
            with patch("btc_event_bot.gate_research.time.time", return_value=freeze):
                research.prepare(first, checkpoints, {}, lambda at: None, freeze)
            resumed = GateResearch(history)
            with closing(history.connect()) as db, db:
                run, = db.execute("SELECT * FROM gate_blind_run").fetchall()
                self.assertGreater(run["start"], freeze)
                start = run["start"]
                self.assertEqual(resumed.blind_report(db, {}, freeze)["status"], "scheduled")
                quote = replace(first[0].quote, start=start, at=start + 120)
                db.execute("INSERT INTO gate_public_rounds(event_id, start, market_id, target) VALUES (?,?,?,?)",
                           ("1", start, "2", str(quote.target)))
                resumed.record(db, "1", quote)
                resumed.record(db, "1", replace(quote, at=quote.at + 5, up_payout=Decimal(12)))
                records = db.execute("SELECT at FROM gate_blind_checkpoints").fetchall()
                self.assertEqual([row["at"] for row in records], [quote.at])
                self.assertEqual(resumed.blind_report(db, {}, start + PERIOD)["paired"], 0)
                db.execute("UPDATE gate_public_rounds SET official_outcome='Up', settled_at=? WHERE event_id='1'",
                           (start + PERIOD + 2,))
                report = resumed.blind_report(db, {}, start + PERIOD + 5)
                self.assertEqual((report["paired"], report["pending"], report["probability"]["rounds"]), (1, 0, 1))
