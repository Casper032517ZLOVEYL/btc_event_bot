import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from . import binance_intervals as bi
from .binance_contracts import BinanceContracts
from .test_binance_reversal import confirmed_bar, PRIOR
from . import binance_reversal

S = 1800000000


class LedgerSplitTests(TestCase):
    def test_live_entries_are_split_from_pre_v22_legacy_baseline(self):
        cutoff = bi.V22_LIVE_FROM
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        self.addCleanup(db.close)
        db.executescript(bi.SCHEMA)
        db.executemany("INSERT INTO interval_epoch VALUES (?,?)", [(1, cutoff - 4500), (2, cutoff - 1800)])
        rows = [
            # Legacy: win then loss -> net -0.22, drawdown 1.01.
            (cutoff - 1800, "up", 100.0, 101.0),
            (cutoff - 1350, "down", 100.0, 102.0),
            # V22 live: win, loss, loss, win -> net -0.44, drawdown 2.02.
            (cutoff, "up", 100.0, 101.0),
            (cutoff + 450, "down", 100.0, 102.0),
            (cutoff + 900, "down", 100.0, 102.0),
            (cutoff + 1350, "up", 100.0, 101.0),
            (cutoff + 1800, "up", 100.0, None),  # pending, excluded from both ledgers
        ]
        for start, side, entry, settle in rows:
            settle_at = None if settle is None else start + 600.5
            db.execute(
                "INSERT INTO interval_calls VALUES (?,?,?,?,?,?,?,?,?,?)",
                (start, start - 1.0, side, "wave", 5, None, entry, start + 0.5, settle, settle_at),
            )
        review = bi.review(db, cutoff + 2000)
        self.assertEqual((review["samples"], review["hits"], review["live_from"]),
                         (6, 3, cutoff))
        self.assertEqual(review["live"], {
            "samples": 4, "hits": 2, "accuracy": 0.5, "lower": bi.accuracy(4, 2).lower,
            "net": -0.44, "loss": 2.02, "drawdown": 2.02, "stress": -0.48,
        })
        self.assertEqual(review["legacy"], {
            "samples": 2, "hits": 1, "accuracy": 0.5, "lower": bi.accuracy(2, 1).lower,
            "net": -0.22, "loss": 1.01, "drawdown": 1.01, "stress": -0.24,
        })
        # Both ledgers plus the aggregate rows remain available; pending rows are
        # present in ``rows`` but never counted as samples or net P&L.
        self.assertEqual(len(review["rows"]), 7)
        self.assertEqual({r["start"]: r["hit"] for r in review["rows"]}[cutoff + 1800], None)

    def test_boundary_slot_belongs_to_v22_live_and_empty_ledgers_are_json_safe(self):
        cutoff = bi.V22_LIVE_FROM
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        self.addCleanup(db.close)
        db.executescript(bi.SCHEMA)
        db.executemany("INSERT INTO interval_epoch VALUES (?,?)", [(1, cutoff), (2, cutoff)])
        empty = bi.review(db, cutoff + 1)
        self.assertEqual(empty["live"]["samples"], 0)
        self.assertEqual(empty["legacy"]["samples"], 0)
        self.assertIsNone(empty["live"]["accuracy"])
        self.assertEqual((empty["live"]["net"], empty["live"]["stress"]), (0.0, 0.0))
        db.execute(
            "INSERT INTO interval_calls VALUES (?,?,?,?,?,?,?,?,?,?)",
            (cutoff, cutoff - 1.0, "up", "wave", 5, None, 100.0, cutoff + 0.5, 101.0, cutoff + 600.5),
        )
        review = bi.review(db, cutoff + 601)
        self.assertEqual(review["live"]["samples"], 1)
        self.assertEqual(review["legacy"]["samples"], 0)
        self.assertEqual(review["live"]["net"], 0.79)


class IntervalTests(TestCase):
    def setUp(self):
        fixture = patch.object(binance_reversal, "load_calibration", return_value=PRIOR)
        fixture.start()
        self.addCleanup(fixture.stop)
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "index.sqlite3"
        self.c = BinanceContracts(self.path, now=S - 1)

    def snapshot(self, t, price, bias, reason="mixed", fresh=True):
        f = dict(
            **confirmed_bar(bias), asof=t//60*60, fresh=fresh, at=t-1, book_at=t, reason=reason,
            bias=bias,
            side=None,
            count=5,
            loc=0.1 if bias > 0 else 0.9 if bias < 0 else 0.5,
            wave={"stage": "2"},
        )
        with patch.object(self.c.spot, "snapshot", return_value=f):
            self.c.observe(t, price)

    def enter(self, t, price, bias):
        self.snapshot(t - 60, price, bias)
        self.snapshot(t - 1, price+1, bias)
        self.c.observe(t, price)

    def test_slots(self):
        t = S
        for delta in [210, 210, 180] * 4:
            self.assertEqual(bi.slot(t), t)
            self.assertEqual(bi.next_slot(t), t + delta)
            self.assertEqual(bi.slot(t + delta - 0.1), t)
            t += delta

    def test_overlapping_forecasts_and_restart(self):
        self.enter(S, 100, 1)
        self.enter(S + 210, 120, -1)
        self.enter(S + 450, 120, 1)
        self.c = BinanceContracts(self.path, now=S + 530)
        self.assertEqual(self.c.state(S + 531)["sequence"]["current"]["side"], "up")
        self.c.observe(S+600,110)
        self.c.observe(S+810,121)
        self.enter(S+900,130,1)
        self.c.observe(S+1050,121)
        self.c.observe(S+1500,130)
        s = self.c.state(S+1502)["sequence"]
        self.assertEqual((s["hits"],s["samples"],s["ties"]),(2,2,1))
        self.assertEqual([r["start"]-S for r in s["rows"]],[900,450,0])
        self.assertEqual([r["hit"] for r in s["rows"]],[None,1,1])
        self.assertEqual([r["start"]-S for r in s["predictions"]["rows"]],[210,0])
        self.assertEqual(s["rows"][-1]["accuracy"],1)
        self.assertEqual(s["rows"][-2]["accuracy"],1.0)
        self.assertEqual(s["rows"][-2]["settle"],121)
        self.assertEqual(s["groups"]["0"]["accuracy"],1)
        self.assertEqual(s["groups"]["450"]["accuracy"],1)
        self.assertEqual(s["rows"][-1]["method"], "votes")
        self.assertEqual(s["rows"][-1]["caution"], "mixed")
        timeline = s["timeline"]
        self.assertEqual([r["entry_status"] for r in timeline if r["start"] == S + 210], ["仅预测"])
        self.assertTrue(any(r["start"] == S + 450 and r["entry_status"] == "符合入场" for r in timeline))

    def test_opposite_entry_is_skipped_while_previous_is_live_then_allowed(self):
        self.enter(S, 100, 1)
        self.enter(S + 450, 120, -1)
        self.assertEqual([r["start"] - S for r in self.c.state(S + 451)["sequence"]["rows"]], [0])
        self.enter(S + 900, 130, -1)
        self.assertEqual([r["start"] - S for r in self.c.state(S + 901)["sequence"]["rows"]], [900, 0])

    def test_thirty_minute_extreme_zone_is_top_bottom_ten_percent(self):
        self.assertEqual(bi.forecast({"bias": 1, "loc": 0.11}, "up", 90, 100), (None, None))
        self.assertEqual(bi.forecast({"bias": 1, "loc": 0.10}, "up", 90, 100), ("up", "votes"))
        self.assertEqual(bi.forecast({"bias": -1, "loc": 0.89}, "up", 90, 100), (None, None))
        self.assertEqual(bi.forecast({"bias": -1, "loc": 0.90}, "up", 90, 100), ("down", "votes"))

    def test_daily_cap_blocks_the_26th_entry(self):
        with self.c.connect() as db, db:
            for i in range(1, 26):
                db.execute(
                    "INSERT INTO interval_calls VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (S - 450 * i, S - 450 * i - 1, "up", "votes", 7, "mixed", 100.0, S - 450 * i, None, None),
                )
        before = self.c.state(S - 1)["sequence"]
        self.assertEqual((before["daily_entries"], before["daily_cap"]), (25, 25))
        self.enter(S, 100, 1)
        rows = self.c.state(S + 1)["sequence"]["rows"]
        self.assertEqual(len(rows), 25)
        self.assertEqual(self.c.state(S + 1)["sequence"]["daily_entries"], 25)

    def test_rejection_persists_on_restart_and_reversal_is_never_entered(self):
        self.snapshot(S-60,100,0)
        self.c = BinanceContracts(self.path,now=S-59)
        self.snapshot(S-59,101,1)
        self.snapshot(S-1,101,1)
        self.c.observe(S,102)
        self.snapshot(S+390,99,1)
        self.snapshot(S+449,99,-1)
        self.c.observe(S+450,99)
        self.snapshot(S+899,99,1) # no early preview
        self.c.observe(S+900,99)
        s=self.c.state(S+902)["sequence"]
        self.assertEqual(s["rows"],[])
        self.assertEqual(s["unconfirmed"],1)

    def test_restart_preserves_screened_preview_but_stale_input_revokes(self):
        self.snapshot(S-60,99,1)
        self.c = BinanceContracts(self.path,now=S-40)
        self.snapshot(S-1,98,1)
        self.c.observe(S,100)
        self.snapshot(S+390,100,1)
        self.snapshot(S+448,99,1)
        self.snapshot(S+449,101,1,fresh=False)
        self.c.observe(S+450,100)
        s=self.c.state(S+452)["sequence"]
        self.assertEqual([r["start"] for r in s["rows"]],[S])

    def test_old_cadence_cannot_shortcut_or_rewrite(self):
        with self.c.connect() as db:
            db.execute("INSERT INTO interval_calls VALUES (?,?, 'down','votes',6,NULL,100,?,NULL,NULL)",(S-180,S-181,S-180))
        self.enter(S,100,1)
        self.snapshot(S+390,99,1)
        self.c.observe(S+420,90)
        self.snapshot(S+449,99,1)
        self.c.observe(S+450,100)
        s = self.c.state(S+451)["sequence"]
        self.assertEqual([r["start"] for r in s["rows"]],[S+450,S-180])
        self.assertEqual(s["hits"],1)

    def test_news_and_cooldown_block_candidates(self):
        for reason in ("news","news_unknown","us_open","cooldown","stale"):
            f=dict(fresh=True,loc=0.1,bias=1,reason=reason)
            self.assertEqual(bi.eligible(f,"up",100,90,S,0),(None,None))
        self.assertEqual(bi.eligible(dict(fresh=True,loc=0.1,bias=1),"up",100,90,S,S+1),(None,None))

    def test_late_input_not_scored(self):
        self.enter(S, 101, 1)
        self.c.observe(S + 209, 102, received=S + 210)
        self.c.observe(S + 210, 103)
        self.c.observe(S + 602, 120)
        s = self.c.state(S + 603)["sequence"]
        self.assertEqual(len(s["rows"]), 1)
        self.assertIsNone(s["rows"][0]["settle"])
        self.assertEqual((s["samples"], s["missing"]), (0, 1))

    def test_duplicate_cannot_change_direction_or_price(self):
        self.enter(S, 100, -1)
        self.c.observe(S + 0.3, 111)
        r = self.c.state(S + 5)["sequence"]["current"]
        self.assertEqual((r["entry"], r["side"]), (100, "down"))
        self.assertLess(r["captured"], S)

    def test_tiebreaks_and_missing_data(self):
        self.assertEqual(bi.forecast({"bias": 0, "loc": 0.1}, "up", 90, 100), ("up", "index"))
        self.assertEqual(bi.forecast({"loc": 0.9}, None, 90, 100), ("down", "momentum"))
        self.assertEqual(bi.forecast({}, None, 90, 100), (None, None))
        self.assertEqual(bi.forecast({}, None, 90, None), (None, None))
        self.assertEqual(bi.forecast({"bias": 1, "loc": 0.5}, "up", 90, 100), (None, None))
        self.assertEqual(bi.forecast({"bias": 1, "loc": 0.1}, "up", 90, 100), ("up", "votes"))
        self.assertEqual(bi.forecast({"bias": -1, "loc": 0.9}, None, 90, 100), ("down", "votes"))

    def test_location_gate_clears_wave_only_caution_on_extreme_vote(self):
        f = dict(
            **confirmed_bar(-1), asof=S-60, fresh=True, at=S - 2, book_at=S - 1, reason="location",
            bias=-1, side=None, count=7, loc=0.9, wave={"stage": "4"},
        )
        self.snapshot(S-60,101,-1)
        with patch.object(self.c.spot, "snapshot", return_value=f):
            self.c.observe(S - 1, 101)
        self.c.observe(S, 100)
        current = self.c.state(S + 1)["sequence"]["current"]
        self.assertEqual((current["side"], current["method"]), ("down", "votes"))
        self.assertIsNone(current["caution"])
