"""Deterministic tests for V22 filters, causal audit boundaries, gates and live-style wiring."""

import sqlite3
import unittest
from collections import Counter
from unittest.mock import patch

from . import binance_intervals as slots
from . import binance_reversal as rev
from . import binance_v21 as v21
from . import binance_v22 as v
from . import validate_binance_v22 as audit
from .test_binance_reversal import S, sample


def snap(t, sign=1, buys=None):
    """A valid up/down snapshot at T-60 / T-6 with three fresh depth updates."""
    f = sample(t, sign)
    f["direction_inputs"].update(close=100, slow=0.01 * sign, asof=t // 60 * 60)
    f["bar"] = sign
    buys = buys or [0.5 + sign * 0.1] * 3
    f["book_history"] = [(t - len(buys) + 1 + i, i + 1, x) for i, x in enumerate(buys)]
    f["depth"]["buy"] = buys[-1]
    return f


def bar_observation(t, sign=1, hit=1, reason=None, accel=None):
    return dict(t=t, key=("wide:up:3" if sign > 0 else "wide:down:3"), base=reason is None,
                accel=reason is None if accel is None else accel, hit=hit, side="up" if sign > 0 else "down",
                reason=reason, accel_reason=None, feats=[0.0] * len(v.MODEL_FEATURES))


class V22Filters(unittest.TestCase):
    def test_primary_threshold_accepts_p056_even_with_slightly_negative_ev(self):
        groups = {"wide:up:3": [18, 30]}  # (18+10)/(30+20) = 0.56 exactly
        key = "wide:up:3"
        taken, p, ev = v.decide("v22_primary", groups, key)
        self.assertAlmostEqual(p, 0.56)
        self.assertLess(ev, 0)  # 0.56 is below the cost-inclusive breakeven 0.56111
        self.assertTrue(taken)
        # original EV>0 rejects the same cohort; p>=0.55 arms accept it too
        self.assertFalse(v.decide("original", groups, key)[0])
        self.assertTrue(v.decide("v22_roll365_p55", groups, key)[0])

    def test_primary_does_not_require_acceleration(self):
        groups = {"wide:up:3": [27, 40]}  # p = 37/60 = 0.6167
        f = snap(S)
        f["direction_inputs"]["slow"] = 0.4  # flow (0.2) is NOT stronger than slow
        f["reversal"]["ema_turn"] = 0  # breaks unanimity too
        self.assertIsNone(rev.classify(f, "up")[1])
        self.assertEqual(v21.classify(f, "up")[1], "acceleration")
        self.assertTrue(v.decide("v22_primary", groups, "wide:up:3")[0])
        self.assertTrue(v.decide("v22_accel_legacy", {"wide:up:3": [27, 40]}, "wide:up:3")[0])
        # run the live-style plan: the acceleration-failing snapshot is still eligible
        d = v.plan(f, "up", {"paused": False}, groups)
        self.assertIsNone(d["reason"])
        self.assertEqual((d["side"], d["cohort"]), ("up", "wide:up:3"))

    def test_estimators_and_sample_guard(self):
        key = "wide:up:3"
        self.assertEqual(v.estimate({key: [19, 19]}, key, "legacy"), (None, 19))
        self.assertAlmostEqual(
            v.estimate({key: [27, 40]}, key, "legacy")[0], rev.estimate(27, 40)[0]
        )
        self.assertAlmostEqual(
            v.estimate({key: [27, 40]}, key, "v21")[0], v21.estimate({key: [27, 40]}, key)[0]
        )
        groups = {key: [27, 40], "wide:down:3": [300, 500], "narrow:up:3": [0, 50], "x": [50, 100]}
        prior = (sum(a for a, _ in groups.values()) + 10) / (sum(b for _, b in groups.values()) + 20)
        p, n = v.estimate(groups, key, "eb16")
        self.assertAlmostEqual(p, (27 + 16 * prior) / (40 + 16))
        self.assertEqual(n, 40)
        self.assertIsNone(v.estimate({"x": [5, 19]}, "x", "eb16")[0])

    def test_primary_window_and_declaration(self):
        self.assertEqual(v.history_window("v22_primary", S), S - 365 * 86400)
        self.assertEqual(v.history_window("original", S), 0)
        self.assertFalse(v.ARMS["v22_primary"]["acceleration"])
        self.assertEqual(v.ARMS["v22_primary"]["threshold"], 0.56)
        self.assertTrue(v.ARMS["v21"]["acceleration"])
        self.assertEqual(set(v.ARMS), {
            "original", "v21", "v22_primary", "v22_roll365_p55", "v22_expand_p55",
            "v22_accel_legacy", "v22_eb16_p57", "v22_confirmed", "v22_logit", "v22_hgb"})

    def test_features_are_signed_and_complete(self):
        lines = []
        for sign in (1, -1):
            f = snap(S, sign)
            f.update(
                atr=1.5, expansion=1.2, rsi6=50.0 - 10.0 * sign, rsi14=50.0 - 5.0 * sign,
                wave={"trend": sign, "stage": "2"},
                loc=0.09 if sign > 0 else 0.91,
            )
            f["direction_inputs"].update(
                close=100.0, prev=99.0, location=0.09 if sign > 0 else 0.91,
                fast=0.2 * sign, slow=0.05 * sign, activity=1.2,
            )
            rows = v.features(f, "up" if sign > 0 else "down")
            self.assertEqual(len(rows), len(v.MODEL_FEATURES))
            self.assertTrue(all(isinstance(x, float) for x in rows))
            lines.append(dict(zip(v.MODEL_FEATURES, rows)))
        for name in v.MODEL_FEATURES:
            if name == "sign":
                self.assertEqual(lines[0][name], 1.0)
                self.assertEqual(lines[1][name], -1.0)
            else:
                self.assertAlmostEqual(lines[0][name], lines[1][name], places=9)


class V22MetricsGates(unittest.TestCase):
    def test_cost_loss_drawdown_and_stress(self):
        m = v.metrics([1, 0, 0, 1, None])
        self.assertEqual((m["samples"], m["hits"]), (4, 2))
        self.assertAlmostEqual(m["net"], 2 * 0.8 - 2 - 4 * 0.01)
        self.assertAlmostEqual(m["loss"], 2 * 1.01)
        self.assertAlmostEqual(m["drawdown"], 2.02)
        self.assertAlmostEqual(m["stress"], m["net"] - 4 * 0.01)
        self.assertEqual(m["accuracy"], 0.5)

    def test_gates_compare_against_original_not_v21(self):
        base = v.metrics([1, 1, 1, 0, 0])       # 5 trades, 3 wins (60%), net +0.35
        good = v.metrics([1, 1, 1, 0, 0, 1])    # 6 trades, 4 wins (66.7%), higher net
        bad_net = v.metrics([1, 1, 0, 0])
        g = v.gates(base, good, [1.0, 1.0, -0.5])
        self.assertTrue(all(g.values()))
        self.assertFalse(v.gates(base, bad_net, [1.0])["net"])
        self.assertFalse(v.gates(base, good, [1.0, -0.5])["quarters"])
        tight = v.metrics([1, 1, 1, 0])
        self.assertFalse(v.gates(tight, v.metrics([1, 1, 0, 0]), [1.0, 1.0])["accuracy"])
        self.assertTrue(v.gates(base, base, [1.0, 1.0])["quarters"])

    def test_gate_boundaries_are_not_strict(self):
        base = dict(samples=10, hits=6, accuracy=0.6, net=1.0, loss=4.04, drawdown=2.0, stress=0.5)
        trial = dict(base)
        self.assertTrue(all(v.gates(base, trial, [0.1, 0.1]).values()))
        worse = dict(base, loss=4.05)
        self.assertFalse(v.gates(base, worse, [0.1, 0.1])["loss"])
        lower_acc = dict(base, accuracy=0.599)
        self.assertFalse(v.gates(base, lower_acc, [0.1, 0.1])["accuracy"])
        zero_stress = dict(base, stress=0.0)
        self.assertFalse(v.gates(base, zero_stress, [0.1, 0.1])["stress"])

    def test_opportunity_gate_is_strictly_more_than_v21_over_all_periods(self):
        self.assertTrue(v.opportunities(117, 105))
        self.assertFalse(v.opportunities(105, 105))
        self.assertFalse(v.opportunities(104, 105))

    def test_combined_requires_every_period_and_opportunity(self):
        def period(arm_stats, gates):
            return dict(arms=arm_stats, gates=gates)
        ok = {k: True for k in ("samples", "accuracy", "net", "loss", "drawdown", "stress", "quarters")}
        arms = {k: dict(samples=10) for k in ("original", "v21", "v22_primary")}
        arms["v22_primary"] = dict(samples=30)
        arms["v21"] = dict(samples=20)
        periods = {"a": period(arms, {k: dict(ok) for k in arms}),
                   "b": period(arms, {k: dict(ok) for k in arms})}
        out = v.combined(periods)
        self.assertTrue(out["v22_primary"]["passed"])
        self.assertEqual(out["v22_primary"]["entries"], 60)
        self.assertEqual(out["v22_primary"]["v21_entries"], 40)
        bad = period(arms, {**{k: dict(ok) for k in arms}, "v22_primary": dict(ok, loss=False)})
        self.assertFalse(v.combined({"a": periods["a"], "b": bad})["v22_primary"]["passed"])
        small = period({**arms, "v22_primary": dict(samples=1), "v21": dict(samples=20)},
                       {k: dict(ok) for k in arms})
        self.assertFalse(v.combined({"a": small, "b": small})["v22_primary"]["opportunities"])


class V22AuditCausality(unittest.TestCase):
    def test_history_embargo_and_window_boundaries(self):
        cutoff = S
        rows = [
            bar_observation(S - 2400, 1, 1),  # t+600 = S-1800 < cutoff -> included
            bar_observation(S - 1800, 1, 0),  # t+600 = S-1200 -> included
            bar_observation(S - 1200, 1, 1),  # t+600 = S-600 -> included
            bar_observation(S - 900, 1, 0),   # t+600 = S-300 -> included
            bar_observation(S - 600, 1, 1),   # t+600 = S exactly -> EXCLUDED (strict)
        ]
        h = audit.history(rows, 0, cutoff, False)
        self.assertEqual(h["wide:up:3"], [2, 4])
        # left boundary is inclusive
        h2 = audit.history(rows, S - 1800, cutoff, False)
        self.assertEqual(h2["wide:up:3"], [1, 3])
        # moving the test start later never sees labels that settle less than GAP early
        self.assertEqual(sum(n for _, n in audit.history(rows, 0, cutoff - 1200, False).values()), 1)

    def test_history_includes_rule_rejected_extremes_but_trial_uses_accel(self):
        rows = [
            bar_observation(S - 2400, 1, 0, reason="price"),
            bar_observation(S - 2400, 1, 1, accel=False),
            bar_observation(S - 1800, 1, 1),
        ]
        self.assertEqual(audit.history(rows, 0, S, False)["wide:up:3"], [2, 3])
        self.assertEqual(audit.history(rows, 0, S, True)["wide:up:3"], [1, 1])

    def test_observations_use_only_closed_bars_and_settle_at_t_plus_600(self):
        bars = {t: (t, 100, 101, 90, 100, 1, 10, 5) for t in range(S - 241 * 60, S + 1201, 60)}
        prices = {t: 100 - (t - S) for t in range(S, S + 601, 60)}  # falling -> down side wins
        a = list(audit.observations(bars, prices, S, S + 900, Counter()))
        self.assertEqual(len(a), 1)
        row = a[0]
        self.assertEqual((row["t"], row["side"], row["hit"]), (S, "down", 1))
        self.assertEqual(len(row["feats"]), len(v.MODEL_FEATURES))
        # the minute starting at S-60 and everything after T-60 never enters features
        bars[S - 60] = None
        bars[S] = None
        bars[S + 60] = None
        self.assertEqual(list(audit.observations(bars, prices, S, S + 900, Counter())), a)
        # settlement needs the t+600 index open; missing it excludes the slot
        del prices[S + 600]
        self.assertEqual(list(audit.observations(bars, prices, S, S + 900, Counter())), [])
        # ties are not counted
        flat = {t: 100 for t in range(S, S + 601, 60)}
        self.assertEqual(list(audit.observations(bars, flat, S, S + 900, Counter())), [])

    def test_unseen_uses_spot_proxy_and_no_2019_index(self):
        self.assertTrue(audit.PERIODS["unseen"]["proxy"])
        self.assertFalse(audit.PERIODS["main"]["proxy"])
        self.assertFalse(audit.PERIODS["replication"]["proxy"])
        self.assertEqual(audit.PERIODS["unseen"]["begin"], 2018)
        self.assertEqual((audit.PERIODS["main"]["begin"], audit.PERIODS["replication"]["begin"]), (2022, 2020))


class V22ModelNoLeakage(unittest.TestCase):
    def test_model_never_trains_on_unmatured_or_future_rows(self):
        rows = []
        train_end = S - 100 * 900
        for i in range(120):
            t = train_end - 60 * 900 + i * 900
            feats = [0.0] * len(v.MODEL_FEATURES)
            feats[0] = (i % 3) - 1.0
            feats[1] = (i % 5) - 2.0
            rows.append(dict(t=t, key="wide:up:3", base=True, accel=True, hit=int(i % 4 != 0),
                             side="up", reason=None, accel_reason=None, feats=feats))
        matured = [r for r in rows if r["t"] + 600 < train_end]
        self.assertGreater(len(matured), audit.MODEL_MIN_TRAIN)
        threshold, model = audit.fit_model(rows, train_end, "logit")
        self.assertIsNotNone(model)
        self.assertIn(threshold, audit.THRESHOLDS + (v.BREAKEVEN,))
        # same fit/prediction when future and unmatured rows are physically absent
        threshold2, model2 = audit.fit_model(matured, train_end, "logit")
        self.assertEqual(threshold, threshold2)
        test = matured[-10:]
        self.assertEqual(audit.predict(model, test), audit.predict(model2, test))
        # labels of rows settling after train_end cannot influence the fit
        poisoned = [dict(r, hit=1 - r["hit"]) for r in rows if r["t"] + 600 >= train_end]
        threshold3, model3 = audit.fit_model(matured + poisoned, train_end, "logit")
        self.assertEqual(threshold, threshold3)
        self.assertEqual(audit.predict(model, test), audit.predict(model3, test))


class V22CandidateLifecycle(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        self.db.executescript(v.SCHEMA)
        self.risk = {"paused": False}
        self.groups = {"wide:up:3": [18, 30]}  # p = 0.56, accepted by primary only
        self.t = S

    def preview(self, t, now, f, side="up", index=100, risk=None, groups=None):
        return v.preview(self.db, t, now, f, index, side, risk or self.risk, groups or self.groups)

    def test_preview_final_mark_accepts_p056_and_records_first_second_prices(self):
        f0 = snap(self.t - 60)
        f0.update(at=self.t - 60, book_at=self.t - 60, asof=self.t - 60)
        row = self.preview(self.t, self.t - 60, f0)
        self.assertIsNone(row["reason"])
        self.assertAlmostEqual(row["probability"], 0.56)
        self.assertEqual(row["samples"], 30)
        f1 = snap(self.t - 1)
        f1.update(at=self.t - 1, book_at=self.t - 1, asof=self.t - 60)
        last = v.final(self.t, self.t - 1, f1, (self.t - 1, 100), "up", self.risk, row)
        self.assertIsNone(last["reason"])
        v.mark(self.db, self.t, self.t, 100, last, False)
        v.mark(self.db, self.t + 600, self.t + 600, 101, None, False)
        saved = v.get_preview(self.db, self.t)
        self.assertEqual((saved["entered"], saved["entry"], saved["settle"]), (1, 100, 101))
        self.assertAlmostEqual(saved["probability"], 0.56)

    def test_t6_checks_keep_depth_fallback_and_pause_controls(self):
        f0 = snap(self.t - 60)
        f0.update(at=self.t - 60, book_at=self.t - 60, asof=self.t - 60)
        row = self.preview(self.t, self.t - 60, f0)
        f1 = snap(self.t - 1)
        f1.update(at=self.t - 1, book_at=self.t - 1, asof=self.t - 60)
        # wrong-way index -> fallback
        self.assertEqual(v.final(self.t, self.t - 1, f1, (self.t - 1, 99), "up", self.risk, row)["reason"], "fallback")
        # last depth update against the direction -> depth
        bad = snap(self.t - 1, buys=[0.4, 0.4, 0.6])
        bad.update(at=self.t - 1, book_at=self.t - 1, asof=self.t - 60)
        self.assertEqual(v.final(self.t, self.t - 1, bad, (self.t - 1, 100), "up", self.risk, row)["reason"], "depth")
        # paused risk vetoes preview and final
        t3 = self.t + 1800
        f0c = snap(t3 - 60)
        f0c.update(at=t3 - 60, book_at=t3 - 60, asof=t3 - 60)
        paused = self.preview(t3, t3 - 60, f0c, risk={"paused": True}, groups=self.groups)
        self.assertEqual(paused["reason"], "paused")
        self.assertEqual(v.final(self.t, self.t - 1, f1, (self.t - 1, 100), "up", {"paused": True}, row)["reason"], "paused")
        # probability below threshold is rejected at preview (p = 0.55)
        t2 = self.t + 900
        f0b = snap(t2 - 60)
        f0b.update(at=t2 - 60, book_at=t2 - 60, asof=t2 - 60)
        self.assertEqual(
            self.preview(t2, t2 - 60, f0b, groups={"wide:up:3": [12, 20]})["reason"], "probability"
        )

    def test_daily_cap_and_opposite_overlap(self):
        f0 = snap(self.t - 60)
        f0.update(at=self.t - 60, book_at=self.t - 60, asof=self.t - 60)
        row = self.preview(self.t, self.t - 60, f0)
        f1 = snap(self.t - 1)
        f1.update(at=self.t - 1, book_at=self.t - 1, asof=self.t - 60)
        last = v.final(self.t, self.t - 1, f1, (self.t - 1, 100), "up", self.risk, row)
        v.mark(self.db, self.t, self.t, 100, last, False)
        self.assertFalse(v.allowed(self.db, self.t + 450, "down"))  # overlap + opposite side
        self.assertTrue(v.allowed(self.db, self.t + 450, "up"))
        with patch.object(slots, "DAILY_ENTRY_CAP", 1):
            self.assertFalse(v.allowed(self.db, self.t + 900, "up"))
        self.assertTrue(v.allowed(self.db, self.t + 900, "up"))

    def add_entered(self, t, win):
        settle = 101 if win else 99
        self.db.execute(
            """INSERT INTO v22_checks (start,version,checked,book_at,bid,reference,anchor,side,cohort,
               probability,samples,ev,reason,final_at,final_book,final_bid,final_index,books,support,
               final_reason,entered,entry,entry_at,settle,settle_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (t, v.VERSION, t - 60, t - 60, 0.6, 100, 100, "up", "wide:up:3", 0.56, 30, -0.002, None,
             t - 1, t - 3, 0.6, 100, 3, 2, None, 1, 100, t, settle, t + 600),
        )

    def test_loss_streak_pause_and_leave_zone_rearm(self):
        self.assertFalse(v.risk_state(self.db)["paused"])
        for i in range(3):
            self.add_entered(self.t + i * 900, False)
        self.assertTrue(v.update_risk(self.db, self.t + 2401)["paused"])
        self.assertTrue(v.risk_state(self.db)["paused"])
        self.assertTrue(v.update_risk(self.db, self.t + 2460, (self.t + 2460, 0.5))["left_zone"])
        self.assertFalse(v.update_risk(self.db, self.t + 2520, (self.t + 2520, 0.1))["paused"])
        self.assertEqual(v.risk_state(self.db)["streak"], 0)

    def test_confirmed_requires_p_ge_056_and_original_bar_checks(self):
        f0 = snap(self.t - 60)
        f0.update(at=self.t - 60, book_at=self.t - 60, asof=self.t - 60)
        row = self.preview(self.t, self.t - 60, f0)
        f1 = snap(self.t - 1)
        f1.update(at=self.t - 1, book_at=self.t - 1, asof=self.t - 60)
        self.assertTrue(v.confirmed(f1, "up", self.risk, row))
        low = dict(row, probability=0.559999)
        self.assertFalse(v.confirmed(f1, "up", self.risk, low))
        narrow = snap(self.t - 1)
        narrow.update(at=self.t - 1, book_at=self.t - 1, asof=self.t - 60)
        narrow["reversal"]["regime"] = "narrow"
        self.assertFalse(v.confirmed(narrow, "up", self.risk, row))


if __name__ == "__main__":
    unittest.main()
