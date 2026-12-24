import unittest
from types import SimpleNamespace
from unittest.mock import patch

try:
    from . import v4_screen as batch
except ModuleNotFoundError as exc:
    if exc.name not in ('numpy', 'sklearn', 'lightgbm'):
        raise
    batch = None


@unittest.skipUnless(batch, 'Install requirements-v3.txt for research tests')
class BatchTests(unittest.TestCase):
    def item(self, at):
        return SimpleNamespace(s=SimpleNamespace(at=at, features=(0,)), outcomes={'split': 1})

    def test_blocks_are_purged_and_disjoint(self):
        rows = [self.item(t) for t in range(batch.START, batch.DEV_END, 300)]
        seen = set()
        for train, cal in batch.folds(rows):
            self.assertLess(train[-1].s.at + 1800, cal[0].s.at)
            times = {e.s.at for e in cal}
            self.assertFalse(seen.intersection(times))
            seen.update(times)
        self.assertLess(max(seen) + 1800, batch.CAL_END)
        self.assertEqual(len(seen), 3 * (3 * 288 - 6))

    def test_sparse_calibration_skips_fit_and_simulation(self):
        rows = [self.item(batch.START)]
        with patch.object(batch, 'fit') as fit, patch.object(batch, 'evaluate') as replay:
            r = batch.screen(rows, [self.item(batch.TRAIN_END)] * 19, [], 'split', 'ridge')
            self.assertEqual(r['status'], '校准未通过')
            fit.assert_not_called()
            replay.assert_not_called()

    def test_cost_failure_cannot_advance(self):
        with patch.object(batch, 'fit', return_value={'slope': 1}), patch.object(
            batch, 'evaluate', return_value=(dict(gaps=0, stress_gaps=0, trades=2,
                                                 net=1, stress_net=-1), [])
        ):
            r = batch.screen([self.item(batch.START)], [self.item(batch.TRAIN_END)] * 20,
                             [], 'split', 'ridge')
            self.assertEqual(r['status'], '选型收益未通过')
