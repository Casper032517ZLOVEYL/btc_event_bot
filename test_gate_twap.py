import json
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from .gate_api import GatePublicIndex, fetch_gate_index
from .gate_model import fit_model, model_probability, pick_model
from .gate_samples import GateSamples, estimate_payout, preview_payout
from .gate_twap import COLUMNS, MODEL_VERSION, GateHistory, MIN_ROUNDS, Quote, Sample, calibrate_entry_model, evaluate, gate_decision
from .market import TWAP_SOURCE, FeedError
from .signals import TARGET, Example

START = 1796659200
VALUES = {
    "round_start": "2026-12-08T00:00:00+08:00", "remaining": "296",
    "target": "47622.38", "twap": "47618.79", "cost": "5", "up_payout": "14.00", "down_payout": "7.20",
}


class GateModelTest(unittest.TestCase):
    def test_entry_selection_skips_zero_fill_forecast_without_lowering_gate(self):
        quote = Quote.parse({**VALUES, "remaining": "120"}, "gate-preview", START + 240)
        quote = replace(quote, up_payout=Decimal(7), down_payout=Decimal(12), up_available=False)
        calibration = [Sample(quote, quote.features(), "up", START + 305)]

        with patch("btc_event_bot.gate_twap.model_candidates", return_value=[("market", []), ("original", [])]), \
             patch("btc_event_bot.gate_twap.model_probability", side_effect=lambda kind, *_: .65 if kind == "market" else .35):
            selected, _ = calibrate_entry_model([], calibration)

        self.assertEqual(selected.kind, "original")
        self.assertEqual(selected.rules["down"][2]["samples"], 1)
        self.assertFalse(selected.rules["down"][2]["qualified"])

    def test_twap_model_learns_a_correction_to_the_market_probability(self):
        positive = (.2, .5, 0., .1, 1., .2)
        negative = (-.2, .5, 0., -.1, 1., .2)
        training = [Example(1, positive, 1.), Example(2, negative, 0.)]
        weights = fit_model("market_twap", training)
        self.assertAlmostEqual(model_probability("market", [], positive), .6)
        self.assertAlmostEqual(model_probability("market_twap", [0.] * len(weights), positive), .6)
        self.assertGreater(model_probability("market_twap", weights, positive), .6)
        self.assertLess(model_probability("market_twap", weights, negative), .6)

    def test_model_selection_ranks_calibration_probability_error_before_directions(self):
        training = [Example(1, (0., .5, 0., 0., 0., 0.), 1.)]
        confirmation = [Example(2, (1., .5, 0., 0., 0., .8), 1.),
                        Example(3, (1., .5, 0., 0., 0., .8), 1.),
                        Example(4, (-1., .5, 0., 0., 0., .02), 0.)]

        def forecast(kind, _, features):
            if kind == "market_twap":
                return .51 if features[0] > 0 else .49
            return model_probability("market", [], features) if kind == "market" else .99

        # The adjusted model gets every direction right, but the market has lower Brier loss.
        with patch("btc_event_bot.gate_model.model_probability", side_effect=forecast):
            (kind, _), _ = pick_model(training, confirmation)
        self.assertEqual(kind, "market")


class GateAlignmentTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.history = GateHistory(Path(folder.name) / "gate.sqlite3")

    def test_gate_snapshot_stays_pending_until_official_result(self):
        sample = self.history.record_quote(VALUES, source="screenshot", now=START + 8)["quote"]
        self.assertEqual(sample["at"], START + 4)
        self.assertAlmostEqual(sample["sides"]["up"]["breakeven"], 5 / 14)
        self.assertAlmostEqual(sample["sides"]["down"]["breakeven"], 5 / 7.2)
        self.assertEqual(self.history.state(now=START + 8)["settled"], 0)
        with self.assertRaisesRegex(ValueError, "0 / " + str(MIN_ROUNDS)):
            self.history.research()
        final = {"round_start": VALUES["round_start"], "settlement_price": "47622.380"}
        with self.assertRaisesRegex(ValueError, "到期后"):
            self.history.record_settlement(final, now=START + 299)
        with self.assertRaisesRegex(ValueError, "目标价.*不符"):
            self.history.record_settlement({**final, "target": "47622.00"}, now=START + 420)
        self.assertEqual(self.history.record_settlement({**final, "target": VALUES["target"]},
                                                        now=START + 420)["winner"], "up")
        self.assertEqual(self.history.state(now=START + 420)["quote"]["settlement"], "47622.38")

    def test_csv_is_atomic_and_duplicate_round_quotes_are_validated(self):
        quote = "2026-12-08T00:00:00+08:00,2026-12-08T00:00:04+08:00,47622.38,47618.79,5,14,7.20,,"
        invalid = quote.replace(",47622.38,", ",47623.38,")
        header = ",".join(COLUMNS) + "\n"
        with self.assertRaisesRegex(ValueError, "同轮 Gate TWAP 目标价冲突"):
            self.history.import_csv(header + quote + "\n" + invalid, now=START + 8)
        self.assertEqual(self.history.state(now=START + 8)["rounds"], 0)
        rows = self.history.import_csv(header + quote + "\n" + quote, now=START + 8)
        self.assertEqual(rows, {"quotes": 1, "settlements": 0})

    def test_live_entry_requires_fresh_gate_quote_and_profitable_price(self):
        quote = Quote.parse(VALUES, "manual", START + 8)
        stage = {"ready": True, "validation_end": START, "weights": [1, 0, 0, 0, 0, 0, 0],
                 "directions": {"up": {"qualified": True, "cutoff": .6, "price_cap": .6},
                                "down": {"qualified": False}}}
        report = {"version": MODEL_VERSION, "target": TARGET, "stages": {"open": stage}}
        self.assertEqual(gate_decision(report, quote, START + 8)["side"], "up")
        self.assertEqual(gate_decision(report, quote, START + 20)["status"], "observe")
        self.assertEqual(gate_decision(report, quote, START + 8, stage_first=quote.at - 1)["status"], "observe")
        late = Quote.parse({**VALUES, "remaining": "241"}, "manual", START + 60)
        self.assertEqual(gate_decision(report, late, START + 59)["expires"], START + 60)
        self.assertEqual(gate_decision(report, late, START + 60)["status"], "observe")
        middle = Quote.parse({**VALUES, "remaining": "61"}, "manual", START + 240)
        middle_report = {**report, "stages": {"middle": stage}}
        self.assertEqual(gate_decision(middle_report, middle, START + 239)["expires"], START + 240)
        self.assertEqual(gate_decision(middle_report, middle, START + 240)["status"], "observe")
        costly = Quote.parse({**VALUES, "up_payout": "7.20"}, "manual", START + 8)
        self.assertEqual(gate_decision(report, costly, START + 8)["status"], "observe")

    def test_final_window_is_archived_but_excluded_from_models(self):
        for remaining, stage, overlap in ((300, "open", 0), (240, "middle", 0), (61, "middle", 0),
                                          (60, "final", 0), (30, "final", 30), (1, "final", 59)):
            data = self.history.record_quote({**VALUES, "remaining": str(remaining)}, now=START + 299)["quote"]
            self.assertEqual((data["stage"], data["overlap"]), (stage, overlap))
        state = self.history.state(now=START + 299)
        self.assertEqual((state["quote"]["at"], state["rounds"]), (START + 239, 1))
        self.assertEqual([stage["key"] for stage in state["stages"]], ["open", "middle"])
        self.assertEqual(state["signal"]["status"], "observe")

    def test_validation_counts_two_disjoint_rounds_with_different_quote_offsets(self):
        late = Quote.parse({**VALUES, "remaining": "10"}, "manual", START + 310)
        early = Quote.parse({**VALUES, "round_start": "2026-12-08T00:05:00+08:00"}, "manual", START + 310)
        result = evaluate([(late, .8, "up"), (early, .8, "down")], "up", .60, .60)
        self.assertEqual((result["samples"], result["hits"], result["net_usdt"]), (2, 1, 4))

    def test_gate_report_trains_on_paired_rounds_and_reports_quote_pnl(self):
        lines = [",".join(COLUMNS)]
        for i in range(440):
            start = START + i * 300
            up = i % 2 == 0
            def iso(timestamp):
                return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()
            settled_at = START + 221 * 300 if i == 219 else start + 305
            for elapsed in (4, 5, 120, 241):
                lines.append(",".join([iso(start), iso(start + elapsed), "50000",
                                      "50400" if up else "49600", "5", "9", "9",
                                      "50100" if up else "49900", iso(settled_at)]))
        self.history.import_csv("\n".join(lines), now=START + 441 * 300)
        report = self.history.research()
        self.assertEqual(report["rounds"], 440)
        self.assertEqual(set(report["stages"]), {"open", "middle"})
        for key in ("open", "middle"):
            stage = report["stages"][key]
            self.assertEqual(stage["training_rounds"], 219)
            self.assertEqual(stage["validation_rounds"], 110)
            self.assertLess(stage["model_brier"], stage["market_brier"])
            for stats in stage["directions"].values():
                self.assertEqual(stats["samples"], 55)
                self.assertTrue(stats["qualified"])
                self.assertEqual(stats["net_usdt"], 220)
        self.assertEqual([stage["paired"] for stage in self.history.state()["stages"]], [440, 440])


class GatePublicIndexTest(unittest.TestCase):
    def test_uses_only_the_btc_usdt_index_field(self):
        with patch("btc_event_bot.gate_api.request_json", return_value=[{
            "contract": "BTC_USDT", "index_price": "47622.38", "mark_price": "47518.79",
        }]):
            self.assertEqual(fetch_gate_index(), 47622.38)
        with patch("btc_event_bot.gate_api.request_json", return_value=[{
            "contract": "ETH_USDT", "index_price": "2480",
        }]):
            with self.assertRaises(FeedError):
                fetch_gate_index()

    def test_failure_keeps_last_quote_with_explicit_error(self):
        feed = GatePublicIndex()
        with patch("btc_event_bot.gate_api.fetch_gate_index", side_effect=[47622.38, FeedError("Gate 不可用")]):
            feed.refresh()
            feed.refresh()
        state = feed.state()
        self.assertEqual(state["price"], 47622.38)
        self.assertEqual(state["error"], "Gate 不可用")


class GateSamplesTest(unittest.TestCase):
    def test_confirms_closed_official_result_even_when_resolution_timeline_lags(self):
        with tempfile.TemporaryDirectory() as folder:
            history = GateHistory(Path(folder) / "gate.sqlite3")
            observed = []

            def notify():
                with closing(history.connect()) as db:
                    observed.append(db.execute("SELECT official_outcome FROM gate_public_rounds").fetchone()[0])

            archive = GateSamples(history, on_settlement=notify)
            market = {"id": "456", "resolution_source": TWAP_SOURCE, "outcomes": ["Up", "Down"], "closed": True,
                      "price_to_beat": "47622.38", "winning_outcome": "Up", "final_price": "47623.25",
                      "timeline": [{"id": "CLOSED", "status": "done", "occurred_at": "2026-12-07 16:05:00"},
                                   {"id": "RESOLVED", "status": "pending"}]}
            event = {"id": "123", "slug": f"btc-updown-5m-{START}", "end_date": START + 300,
                     "start_time": "2026-12-07 16:00:00", "closed": True, "price_type": "TWAP",
                     "recurring_interval_info": {"interval": "5m", "is_twap_source": True}, "markets": [market]}
            wrong_price = {**event, "markets": [{**market, "final_price": "47621.25"}]}
            with patch.object(archive, "request_research") as refresh:
                self.assertEqual(archive.ingest({"events": [wrong_price]}, now=START + 360)["settlements"], 0)
                self.assertEqual(archive.ingest({"events": [event]}, now=START + 361)["settlements"], 1)
                self.assertEqual(archive.ingest({"events": [event]}, now=START + 362)["settlements"], 0)
                refresh.assert_called_once_with()
            self.assertEqual(observed, ["Up"])
            with closing(history.connect()) as db:
                row = db.execute("SELECT official_outcome, settlement, settled_at FROM gate_public_rounds").fetchone()
                self.assertEqual(tuple(row), ("Up", "47623.25", START + 361))

    def test_preview_matches_observed_gate_screen_at_five_usdt(self):
        fee, step = Decimal("0.07"), Decimal("0.01")
        self.assertEqual(preview_payout(Decimal("0.76"), fee, step), Decimal("6.47"))
        self.assertEqual(preview_payout(Decimal("0.21"), fee, step), Decimal("22.56"))

    def test_active_event_is_cached_only_until_round_ends(self):
        def listing(start, event_id):
            return {"list": [{"slug": "btc-updown-5m", "price_type": "TWAP", "start_date": start,
                              "end_date": start + 300, "id": event_id}]}

        with tempfile.TemporaryDirectory() as folder:
            archive = GateSamples(GateHistory(Path(folder) / "gate.sqlite3"))
            with patch("btc_event_bot.gate_samples.fetch_data", side_effect=[listing(START, "123"),
                       listing(START + 300, "124")]) as source:
                with patch("btc_event_bot.gate_samples.time.time", side_effect=[START, START + 1, START + 300]):
                    self.assertEqual([archive.active_id() for _ in range(3)], ["123", "123", "124"])
            self.assertEqual(source.call_count, 2)

    def test_known_next_event_skips_listing_on_rollover(self):
        with tempfile.TemporaryDirectory() as folder:
            archive = GateSamples(GateHistory(Path(folder) / "gate.sqlite3"))
            with patch("btc_event_bot.gate_samples.time.time", side_effect=[START + 299, START + 300]):
                archive.remember_next({"end_date": START + 300, "current_events": [
                    {"event_slug": f"btc-updown-5m-{START + 300}", "event_id": "124"},
                ]})
                with patch("btc_event_bot.gate_samples.fetch_data") as source:
                    self.assertEqual(archive.active_id(), "124")
                    source.assert_not_called()

    def test_public_book_preview_uses_fee_depth_and_public_quantity_minimum(self):
        book = {"market": "condition", "asset_id": "123", "timestamp": str(START * 1000),
                "asks": [{"price": "0.5", "size": "100"}]}
        inputs = {"condition": "condition", "token": "123", "now": START + 1,
                  "fee": Decimal("0.07"), "step": Decimal("0.01"), "min_quantity": Decimal(6)}
        self.assertEqual(estimate_payout(book, **inputs), Decimal("9.66"))
        self.assertIsNone(estimate_payout({**book, "asks": [{"price": "0.9", "size": "100"}]}, **inputs))
        self.assertIsNone(estimate_payout({**book, "asks": [{"price": "0.5", "size": "5"}]}, **inputs))
        with self.assertRaisesRegex(ValueError, "时间戳"):
            estimate_payout(book, **{**inputs, "now": START + 11})

    def test_only_real_time_asks_pair_with_resolved_twap(self):
        with tempfile.TemporaryDirectory() as folder:
            history = GateHistory(Path(folder) / "gate.sqlite3")
            committed = []

            def notify_preview():
                with closing(history.connect()) as db:
                    committed.append(db.execute("SELECT at FROM gate_public_previews").fetchone()[0])

            archive = GateSamples(history, on_preview=lambda *_: True, on_preview_committed=notify_preview)
            market = {"id": "456", "resolution_source": TWAP_SOURCE, "outcomes": ["Up", "Down"],
                      "closed": False, "accepting_orders": True, "price_to_beat": "47622.38",
                      "crypto_current_price": "47618.79", "best_ask": 0.34, "best_ask_token1": 0.67}
            event = {"id": "123", "slug": f"btc-updown-5m-{START}", "end_date": START + 300,
                     "start_time": "2026-12-07 16:00:00", "closed": False, "price_type": "TWAP",
                     "recurring_interval_info": {"interval": "5m", "is_twap_source": True}, "markets": [market]}
            with self.assertRaisesRegex(ValueError, "不匹配"):
                archive.ingest({"events": [{**event, "price_type": "INDEX"}]}, now=START + 120)
            self.assertEqual(archive.ingest({"events": [event]}, now=START + 120)["quotes"], 1)
            self.assertEqual(archive.ingest({"events": [event]}, now=START + 120,
                                            payouts=(Decimal("14"), None))["quotes"], 0)
            archive.ingest({"events": [event]}, now=START + 121)
            self.assertEqual(archive.state()["estimate"]["up_payout"], "14")
            self.assertEqual(archive.state()["latest"]["at"], START + 121)
            self.assertEqual(archive.ingest({"events": [event]}, now=START + 301)["quotes"], 0)
            self.assertEqual(archive.pending(START + 360), ["123"])
            final = {**market, "closed": True, "winning_outcome": "Down", "crypto_current_price": "49999",
                     "timeline": [{"id": "RESOLVED", "status": "done", "occurred_at": "2026-12-07 16:05:23"}]}
            bad = {**event, "closed": True, "markets": [{**final, "winning_outcome": "Unknown"}]}
            with self.assertRaisesRegex(ValueError, "官方结果"):
                archive.ingest({"events": [bad]}, now=START + 360)
            preview = {"sides": {"up": {"price": "0.34", "payout": "14", "available": True},
                                 "down": {"price": "0.67", "payout": "7.20", "available": False}}}
            archive.ingest({"events": [event]}, now=START + 180, preview=preview)
            archive.ingest({"events": [event]}, now=START + 180, preview=preview)
            self.assertEqual(committed, [START + 180])
            with closing(history.connect()) as db:
                payload = db.execute("SELECT payload FROM gate_public_previews").fetchone()[0]
                self.assertEqual(json.loads(payload)["observed_twap"], "47618.79")
            archive.ingest({"events": [{**event, "closed": True, "markets": [final]}]}, now=START + 360)
            self.assertEqual(archive.state()["stages"], {"middle": 1})
            self.assertEqual(archive.state()["matched"], 1)
            self.assertEqual(archive.state()["preview_paired"], 1)
            verified = history.state(now=START + 360)
            self.assertEqual(verified["settled"], 1)
            self.assertEqual(verified["quote"]["winner"], "down")
            self.assertIsNone(verified["quote"]["settlement"])
            self.assertFalse(verified["quote"]["sides"]["down"]["available"])
            self.assertEqual(archive.pending_final_price(START + 360), ["123"])
            inconsistent = {**event, "closed": True, "markets": [{**final, "final_price": "49999"}]}
            archive.ingest({"events": [inconsistent]}, now=START + 360)
            self.assertIsNone(history.state(now=START + 360)["quote"]["settlement"])
            resolved = {**event, "closed": True, "markets": [{**final, "final_price": "47610.25"}]}
            archive.ingest({"events": [resolved]}, now=START + 390)
            self.assertEqual(archive.ingest({"events": [resolved]}, now=START + 390)["settlements"], 0)
            self.assertEqual(archive.pending_final_price(START + 390), [])
            self.assertEqual(archive.state()["final_price_paired"], 1)
            price = history.state(now=START + 390)["quote"]
            self.assertEqual((price["settlement"], price["settlement_source"]), ("47610.25", "gate-final"))
            conflict = {**event, "closed": True, "markets": [{**final, "final_price": "47609.25"}]}
            with self.assertRaisesRegex(ValueError, "最终 TWAP 冲突"):
                archive.ingest({"events": [conflict]}, now=START + 400)
