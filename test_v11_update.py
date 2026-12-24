"""Isolated event forecast and archive integrity tests."""

import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from tempfile import TemporaryDirectory
import json
from .binance_events import BinanceEvents, candidate_confidence
from .test_binance_events import T, model, tick
from .gate_wallet import WalletTape
from .test_gate_wallet import event, START


class SignalTests(unittest.TestCase):
    def test_bridge_restarts_only_on_address_change(self):
        from . import mobile_bridge

        server, stopped = Mock(), Mock()
        stopped.wait.return_value = False
        with patch.object(mobile_bridge, "wifi_address", side_effect=[None, "192.168.1.1", "192.168.1.2"]):
            mobile_bridge.follow_wifi(server, "192.168.1.1", stopped)
        self.assertEqual(stopped.wait.call_count, 3)
        server.shutdown.assert_called_once()

    def gate(self, prob=0.69, age=150):
        shadow = Mock()
        snapshot = Mock(through=START + 90 - age)
        snapshot.predict.return_value = prob
        cal = Mock(through=START + 90 - age)
        cal.direction.side_effect = lambda x: x
        shadow.tape_model = (snapshot, cal)
        tape = WalletTape(shadow)
        for i in range(30, 91):
            tape.observe(event(50000 + i), START + i - 0.05, START + i)
        return tape

    def test_gate_direction_requires_agreement(self):
        t = self.gate()
        r = t.state(START + 90)
        self.assertEqual(r["direction"], "up")
        self.assertEqual(r["forecast"]["confidence"], 0.69)
        self.assertNotIn("forecast", t.state(START + 96))
        for p in [0.40, 0.54, 0.5, None, 1]:
            self.assertIsNone(self.gate(p).state(START + 90)["direction"])
        for age in [0, -10, 4000]:
            self.assertNotIn("forecast", self.gate(age=age).state(START + 90))

    def test_gate_disconnected_and_closing(self):
        tape = self.gate()
        tape.observe(event(50500), START + 99.95, START + 100)
        self.assertNotIn("forecast", tape.state(START + 100))
        tape = self.gate(age=100)
        for i in range(91, 240):
            tape.observe(event(50000 + i), START + i - 0.1, START + i)
        self.assertEqual(tape.state(START + 239)["forecast"]["valid_until"], START + 240)
        self.assertNotIn("forecast", tape.state(START + 240))

    def test_binance_observation_is_not_an_alert(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "data"
            settings = model(60)
            path.with_suffix(".binance.json").write_text(json.dumps(settings))
            live = BinanceEvents(path)
            for i in range(11):
                t = T + i * 60
                live.observe(tick(t, 50000 + i), t)
            self.assertAlmostEqual(candidate_confidence(settings, "up"), 0.55)
            view = live.state(t)
            self.assertIsNone(view["direction"])
            self.assertEqual(view["forecast"]["end"], t + 660)
            self.assertNotIn("forecast", live.state(t + 6))
            live.observe(tick(t + 7, 50000), t + 7)
            self.assertNotIn("forecast", live.state(t + 7))
            for i in range(11, 22):
                if i != 14:
                    t = T + i * 60
                    live.observe(tick(t, 50000 + i), t)
            self.assertEqual(live.state(t)["report"]["forward"]["samples"], 0)


class ReplayChecks(unittest.TestCase):
    def test_midnight_crosses_archive_and_future_quote_is_rejected(self):
        import numpy as np
        from . import v11_replay as replay

        day = replay.DAY

        def grid(start):
            buf = np.ones((day, 7))
            buf[:, 0] = np.arange(start, start + day) * 1000
            buf[:, 2] = 2
            return buf

        prior, current = grid(day), grid(day * 2)
        with patch.object(np, "load", side_effect=[prior, current]):
            q = replay.quotes("BTC", 2 * day, 2 * day + 50)
            self.assertEqual(q.shape, (101, 7))
            self.assertEqual(q[51, 0], 2000 * day)
        current[2, 0] += 1000
        with patch.object(np, "load", side_effect=[prior, current]):
            with self.assertRaises(ValueError):
                replay.quotes("BTC", 2 * day, 2 * day + 50)

    def test_flow_prefilter_cannot_include_post_decision_trades(self):
        import numpy as np
        from types import SimpleNamespace
        from .v11_data import possible

        s = SimpleNamespace(side=-1, features=[0] * 8 + [100])
        v = np.zeros((33, 2))
        v[30:, 1] = 100
        self.assertFalse(possible((s,), v))
        v[29, 1] = 2.5
        self.assertTrue(possible((s,), v))
        v[29, 0] = 3
        self.assertFalse(possible((s,), v))
