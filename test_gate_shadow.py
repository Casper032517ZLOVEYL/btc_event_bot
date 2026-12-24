import json
import unittest
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from .gate_paper import DUAL_POLICY, GatePaper
from .gate_samples import GateSamples
from .gate_shadow import (
    HISTORY,
    Forecast,
    Shadow,
    acceptable,
    confirmation,
    early_confirmation,
    execution,
    features,
    report,
    summarize,
    train,
)
from .gate_twap import GateHistory
from .test_gate_walk_forward import sample


def book(at, price=".5"):
    return json.dumps(
        {
            "version": 1,
            "fee_coefficient": "0",
            "quantity_step": "0.01",
            "min_quantity": "6",
            "sides": {s: {"asks": [[price, "100"]], "book_at_ms": at * 1000} for s in ("up", "down")},
        }
    )


class ShadowTest(unittest.TestCase):
    def test_dual_wallet_only_opens_on_the_immediate_confirming_book(self):
        for second_after, should_enter in ((4, True), (11, False)):
            with self.subTest(second_after=second_after), TemporaryDirectory() as folder:
                q = sample(0).quote
                history = GateHistory(Path(folder) / "gate.db")
                GateSamples(history)
                shadow = Shadow(history)
                paper = GatePaper(history, now=q.start, shadow=shadow)
                shadow.model = Forecast(q.start, (1,))
                with closing(history.connect()) as db, db:
                    db.execute("UPDATE gate_paper_run SET entry_policy=?", (DUAL_POLICY,))
                    db.execute("""INSERT INTO gate_public_rounds
                                  (event_id,start,market_id,target) VALUES ('1',?,'1','50000')""", (q.start,))
                    with patch.object(paper, "forecast", return_value=(.64, .62)):
                        for delay, expected in ((0, False), (second_after, should_enter), (second_after+3, False)):
                            tick = replace(q, at=q.at + delay)
                            payload = book(tick.at)
                            db.execute("INSERT INTO gate_public_previews VALUES ('1',?,?)", (tick.at, payload))
                            self.assertEqual(paper.record(db, "1", tick, payload), expected)
                    entries = [tuple(row) for row in db.execute("SELECT at,cost,entry_policy FROM gate_paper_entries")]
                    self.assertEqual(entries, [(q.at + second_after, "5", DUAL_POLICY)] if should_enter else [])
                self.assertEqual(paper.state(q.at + 15)["entry_policy"], DUAL_POLICY)

    def test_extra_snapshot_cannot_overwrite_an_earlier_book_or_retry_after_rejection(self):
        row = dict(start=0, at=120, baseline=.55, candidate=.63, candidate_side="up")
        later = dict(row, at=126)
        books = [(120, book(120)), (126, book(126))]
        probe = dict(row, at=123, trigger_at=120, payload=book(123))
        self.assertEqual(early_confirmation([row, later], books, probe), probe)
        for changed in (dict(probe, candidate_side=None), dict(probe, baseline=.49),
                        dict(probe, payload=book(120)), dict(probe, payload=book(123, ".70"))):
            self.assertIsNone(early_confirmation([row, later], books, changed))
        self.assertIsNone(early_confirmation([row], [books[0], (122, book(122))], probe))
        self.assertEqual(early_confirmation([row, later], books, dict(probe, at=126)), later)

    def test_fast_probe_is_separate_from_regular_sampling_and_wallet(self):
        q = sample(0).quote
        with TemporaryDirectory() as folder:
            history = GateHistory(Path(folder) / "gate.db")
            GateSamples(history)
            shadow = Shadow(history)
            paper = GatePaper(history, now=q.start, shadow=shadow)
            shadow.model = Forecast(q.start, (1,))
            paper._model = q.start, (1,)
            with closing(history.connect()) as db, db:
                db.execute("""INSERT INTO gate_public_rounds
                           (event_id,start,market_id,target) VALUES ('1',?,'1','50000')""", (q.start,))
                db.execute("INSERT INTO gate_public_previews VALUES ('1',?,?)", (q.at, book(q.at)))
                shadow.record(db, "1", q, book(q.at), .62)
            self.assertTrue(shadow._requested.is_set())
            market = {"closed": False, "accepting_orders": True, "price_to_beat": "50000",
                      "crypto_current_price": "50400"}
            snap = json.loads(book(q.at + 2))
            for side in snap["sides"].values():
                side["payout"] = "10"
            with patch("btc_event_bot.gate_shadow.fetch_data", return_value={"closed": False}) as get, \
                    patch("btc_event_bot.gate_shadow.unpack_event", return_value=("1", q.start, "1", market)), \
                    patch("btc_event_bot.gate_shadow.market_preview", return_value=snap), \
                    patch("btc_event_bot.gate_shadow.time.time", return_value=q.at + 2):
                shadow.probe("1", q, paper.forecast)
                get.assert_called_once()
            with closing(history.connect()) as db, db:
                self.assertEqual(db.execute("SELECT count(*) FROM gate_public_previews").fetchone()[0], 1)
                self.assertEqual(db.execute("SELECT count(*) FROM gate_shadow_probe").fetchone()[0], 1)
                self.assertEqual(report(db, q.at + 3)["settled_probes"], 0)
                db.execute("""UPDATE gate_public_rounds SET official_outcome='Down', settlement='49990',
                           final_price_verified=1, settled_at=?""", (q.start + 301,))
                stats = report(db, q.start + 310)
                self.assertEqual(stats["candidate"][0]["trades"], 0)
                self.assertEqual(stats["accelerated"][0]["net"], -5)
                self.assertEqual(stats["added"]["loss"], 5)
                self.assertEqual(stats["accelerated"][1]["unfilled"], 1)
                self.assertFalse(stats["accelerated_passed"])
            self.assertEqual(paper.state(q.start + 310)["entries"], 0)

    def test_future_rows_cannot_change_fit(self):
        rows = [(i, 0.5, (i % 3,), i % 2) for i in range(HISTORY)]
        self.assertIsNone(train(rows, HISTORY - 1))
        self.assertEqual(train(rows, HISTORY), train(rows + [(HISTORY, 0.9, (3,), 0)], HISTORY))

    def test_recheck_never_skips_bad_book_or_reverses_side(self):
        row = dict(at=120, baseline=0.55, candidate=0.63, candidate_side="up")
        second = dict(row, at=125)
        books = [(120, book(120)), (125, book(125))]
        self.assertEqual(confirmation([row, second], books), second)
        for altered in (
            dict(second, baseline=0.5),
            dict(second, baseline=0.4),
            dict(second, candidate_side="down"),
            dict(second, candidate_side=None),
        ):
            self.assertIsNone(confirmation([row, altered], books))
        for bad in (book(120), book(123, ".70"), book(123, ".49"), "{}"):
            self.assertIsNone(confirmation([row, second], [books[0], (123, bad), books[1]]))
        self.assertIsNone(confirmation([row, dict(second, at=131)], [books[0], (131, book(131))]))

    def test_higher_hit_rate_cannot_override_pnl_or_drawdown(self):
        base = dict(trades=50, hits=25, net=5, mean=0.1, loss=125, drawdown=15, without_best=1)
        better = dict(base, hits=40, net=10, mean=0.2, loss=50)
        self.assertTrue(acceptable(base, better))
        for change in (
            dict(net=-1),
            dict(mean=0.09),
            dict(loss=130),
            dict(drawdown=16),
            dict(without_best=-1),
            dict(trades=39),
        ):
            self.assertFalse(acceptable(base, {**better, **change}))

    def test_execution_is_fixed_stake_and_first_eligible_time(self):
        trigger = (100, book(100))
        books = [(105, book(105)), (110, book(110, ".60")), (115, book(115))]
        self.assertIsNone(execution(trigger, books, "up", 0.6, 10))
        self.assertEqual(execution(trigger, books, "up", 0.7, 10), (110, Decimal("8.33")))
        stats = summarize([(0, True, Decimal(8)), (21600, False, Decimal(-5))], 0)
        self.assertEqual((stats["mean"], stats["without_best"], stats["drawdown"]), (1.5, -5, 5))

    def test_recording_and_settling_does_not_move_the_wallet(self):
        q = sample(0).quote
        with TemporaryDirectory() as folder:
            history = GateHistory(Path(folder) / "gate.db")
            GateSamples(history)
            shadow = Shadow(history)
            paper = GatePaper(history, now=q.start, shadow=shadow)
            self.assertIsNone(shadow.model)
            shadow.model = Forecast(q.start, (1,))
            with closing(history.connect()) as db, db:
                db.execute(
                    "INSERT INTO gate_public_rounds (event_id,start,market_id,target) VALUES ('1',?,'1','50000')",
                    (q.start,),
                )
                self.assertIsNone(features(db, "1", q, book(q.at + 1)))
                for t in (q.at, q.at + 5, q.at + 10):
                    db.execute("INSERT INTO gate_public_previews VALUES ('1',?,?)", (t, book(t)))
                    shadow.record(db, "1", replace(q, at=t), book(t), 0.62)
                    shadow.record(db, "1", replace(q, at=t), book(t), 0.34)
                self.assertEqual(db.execute("SELECT count(*) FROM gate_shadow").fetchone()[0], 3)
                db.execute("UPDATE gate_public_rounds SET official_outcome='Up', settled_at=?", (q.start + 305,))
                self.assertEqual(report(db, q.start + 310)["rounds"], 0)
                db.execute("UPDATE gate_public_rounds SET final_price_verified=1,settlement='50500'")
                self.assertEqual(report(db, q.start + 304)["rounds"], 0)
                stats = report(db, q.start + 310)
                self.assertFalse(stats["passed"])
                self.assertEqual(stats["candidate"][0]["net"], 5)
                self.assertEqual(stats["candidate"][1]["matched_change"], 0)
                self.assertEqual(stats["candidate"][10]["unfilled"], 1)
            self.assertEqual(paper.state(q.start + 310)["total_equity"], 25)

    def test_calibration_reports_first_eligible_quote_per_round_and_phase(self):
        q = sample(0).quote
        with TemporaryDirectory() as folder:
            history = GateHistory(Path(folder) / "gate.db")
            GateSamples(history)
            Shadow(history)
            with closing(history.connect()) as db, db:
                db.execute("""INSERT INTO gate_public_rounds
                    (event_id,start,market_id,target,official_outcome,settlement,final_price_verified,settled_at)
                    VALUES ('1',?,'1','50000','Down','49990',1,?)""", (q.start, q.start + 305))
                for offset, baseline in ((120, .5), (123, .5), (126, .505), (129, .508), (185, .506)):
                    at = q.start + offset
                    snapshot = {**json.loads(book(at)), "observed_twap": "50400"}
                    for side in snapshot["sides"].values():
                        side["payout"] = "10"
                    payload = json.dumps(snapshot)
                    db.execute("INSERT INTO gate_public_previews VALUES ('1',?,?)", (at, payload))
                    db.execute("""INSERT INTO gate_shadow VALUES
                               ('book-path-v1','1',?,?,?,.5,?,.52,NULL,'up')""", (q.start, at, q.start, baseline))
                self.assertEqual(report(db, q.start + 304, audit=True)["entry_calibration"], [])
                stats = report(db, q.start + 310, audit=True)["entry_calibration"]
                by_bucket = {(r["model"], r["seconds_after_open"][0], r["edge_band"]): r for r in stats}
                near = by_bucket["baseline", 120, "0_to_1_pp"]
                self.assertEqual((near["rounds"], near["observed_net"], near["observed_win_rate"]), (1, -5, 0))
                self.assertEqual(near["expected_net"], .05)
                self.assertEqual(by_bucket["candidate", 180, "1_to_3_pp"]["rounds"], 1)
