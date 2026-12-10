import json
import unittest
from contextlib import closing
from email.utils import formatdate
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from .gate_macro import GateMacro, feed_items
from .gate_samples import GateSamples
from .gate_twap import MODEL_VERSION, PERIOD, GateHistory, stored
from .test_gate_walk_forward import sample


class GateMacroTest(unittest.TestCase):
    def test_deduplication_and_no_forecast_before_local_receipt(self):
        quote, later = (sample(index).quote for index in range(2))
        address = "https://www.federalreserve.gov/newsevents/pressreleases/test.htm"
        publication = formatdate(quote.at - 10, usegmt=True)
        raw = f"""<rss><channel>
            <item><title>Federal Reserve issues FOMC statement</title>
            <link>{address}</link><pubDate>{publication}</pubDate></item>
            <item><title>Invalid origin</title><link>https://example.com/</link>
            <pubDate>{publication}</pubDate></item></channel></rss>""".encode()
        items = list(feed_items(raw, "fed"))
        self.assertEqual(len(items), 1)
        with TemporaryDirectory() as directory:
            history = GateHistory(Path(directory) / "gate.sqlite3")
            GateSamples(history)
            macro = GateMacro(history)
            macro.save(items, quote.at + 0.1)
            macro.save(items, later.at + 1)
            with closing(history.connect()) as db, db:
                for event_id, row in (("1", quote), ("2", later)):
                    db.execute("INSERT INTO gate_public_rounds(event_id,start,market_id,target) VALUES (?,?,?,?)",
                               (event_id, row.start, event_id, stored(row.target)))
                db.execute("INSERT INTO report VALUES (1,?)",
                           (json.dumps({"version": MODEL_VERSION, "stages": {
                               "middle": {"ready": True, "validation_end": quote.start, "weights": []}}}),))
                with patch("btc_event_bot.gate_macro.model_probability", return_value=.7):
                    macro.record(db, "1", quote)
                    macro.record(db, "2", later)
                    macro.record(db, "2", later)
                self.assertEqual(db.execute("SELECT count(*) FROM gate_macro_events").fetchone()[0], 1)
                rows = db.execute("SELECT original, adjusted, market FROM gate_macro_forecasts").fetchall()
                self.assertEqual([tuple(row) for row in rows], [(.7, .6, .5)])
            self.assertEqual(macro.state(later.at)["pending"], 1)
            with closing(history.connect()) as db, db:
                db.execute("UPDATE gate_public_rounds SET official_outcome='Up', settled_at=? WHERE event_id='2'",
                           (later.start + PERIOD + 1,))
            stats = macro.state(later.start + PERIOD + 2)
            self.assertEqual((stats["paired"], stats["pending"], stats["event_count"]), (1, 0, 1))
            self.assertEqual(stats["stats"]["adjusted"], {"hits": 1, "brier": .16})
            self.assertIs(json.loads(json.dumps(stats))["events"][0]["eligible"], True)
