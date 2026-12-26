from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from .binance_reminders import ForecastReminders

S = 1800000000


def snapshot(now):
    return dict(
        current=dict(fresh=True, current_at=now - 1),
        sequence=dict(next_at=int(now + 60), entry_interval=450, notice_at=int(now), preview="up", predictions=dict(preview="down")),
    )


class ReminderTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "db.sqlite3"
        self.reminders = ForecastReminders(self.path, available=True)
        self.send = Mock()
        self.reminders.configure(dict(enabled=True))

    def test_eight_possible_entry_windows_per_hour(self):
        for i in range(0, 3600, 450):
            t = S + i - 60
            for offset in (-0.01, 0, 0.7, 4, 210, 420):
                self.reminders.tick(t + offset, snapshot, self.send)
        self.assertEqual(self.send.call_count, 8)
        self.assertTrue(all("符合入场条件" in args.args[0] and "看涨" in args.args[0] for args in self.send.call_args_list))

    def test_screened_out_slot_still_alerts_but_is_labeled_forecast_only(self):
        state = snapshot(S - 60)
        state["sequence"]["preview"] = None
        state["sequence"]["notice_at"] = None
        self.reminders.tick(S - 60, lambda _: state, self.send)
        self.send.assert_called_once()
        self.assertIn("仅预测", self.send.call_args.args[0])
        self.assertNotIn("符合入场条件", self.send.call_args.args[0])

    def test_deduplication_and_disabled_state_survive_restart(self):
        self.reminders.tick(S - 60, snapshot, self.send)
        new = ForecastReminders(self.path, available=True)
        new.tick(S - 59, snapshot, self.send)
        new.configure(dict(enabled=False))
        ForecastReminders(self.path, available=True).tick(S + 390, snapshot, self.send)
        self.send.assert_called_once()
        self.assertRaises(ValueError, new.configure, {"enabled": "1"})

    def test_stale_or_wrong_slot_never_alerts(self):
        t = S - 60
        for key, value in (("next_at",S+210),("entry_interval",210),("current_at",t-6)):
            state = snapshot(t)
            state["current" if key == "current_at" else "sequence"][key] = value
            self.reminders.tick(t, lambda _: state, self.send)
        self.send.assert_not_called()
        self.assertIsNone(self.reminders.last)
        state = snapshot(t)
        state["sequence"]["preview"] = None
        state["sequence"]["notice_at"] = None
        self.reminders.tick(t+0.7, lambda _: state, self.send)
        self.send.assert_called_once()
        self.assertIn("仅预测", self.send.call_args.args[0])

    def test_no_late_catch_up_or_retry_storm(self):
        self.reminders.tick(S - 55, snapshot, self.send)
        self.send.assert_not_called()
        self.send.side_effect = subprocess.TimeoutExpired("osascript", 5)
        self.reminders.tick(S + 390, snapshot, self.send)
        self.reminders.tick(S + 391, snapshot, self.send)
        self.assertTrue(self.reminders.status()["error"])
        self.send.assert_called_once()
