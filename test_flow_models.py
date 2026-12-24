import json
import sqlite3
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

from . import flow_models as models, gate_price_model as price, gate_shadow, spot_flow as flow, spot_history as hist
from .flow_replay import historical_training, prior_chain, compare
from .gate_samples import GateSamples
from .gate_twap import GateHistory
from .test_gate_shadow import book
from .test_gate_walk_forward import sample


def gate_trade(uid, ms):
    return dict(currency_pair="BTC_USDT", side="buy", id=uid, create_time_ms=ms, amount="1", price="49000")


def okx_trade(uid, ms):
    return dict(instId="BTC-USDT", side="sell", tradeId=uid, ts=ms, sz=".1", px="49001")


class ArchiveTest(unittest.TestCase):
    def test_skip_cutoff_and_future_duplicate_gap(self):
        c = Mock()
        c.get.return_value = [gate_trade(1, 69500), gate_trade(2, 98000), gate_trade(2, 98000),
                              gate_trade(3, 99000), gate_trade(6, 103000)]
        result = hist.historical_summary(hist.historical_tape(c, "gate", 100), 100)
        self.assertEqual(result, (98000, 1., 0., 49000., 0., 1, 2, 1))
        c.get.return_value = [gate_trade(1, 69500), gate_trade(3, 98000)]
        with self.assertRaises(hist.ArchiveError):
            hist.historical_tape(c, "gate", 100)
        self.assertIsNone(hist.historical_summary([(1, 63999, 100, 2, True), (2,97000,101,1,True)],100))

    def test_okx_pagination_and_skew(self):
        client = Mock()
        client.get.side_effect = [[okx_trade(2,98000)], [okx_trade(1,69000)]]
        tape = hist.historical_tape(client, "okx", 100)
        self.assertEqual([t[0] for t in tape], [1,2])
        self.assertEqual(client.get.call_args.args[1]["after"],2)
        client.get.side_effect = [[gate_trade(1,70000), gate_trade(2,94000)],
                                  [okx_trade(1,70000),okx_trade(2,98000)]]
        self.assertEqual(hist.match(client,100), (None,"skew"))

    def test_live_priority_verified_and_loaded_boundaries(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.row_factory = sqlite3.Row
            db.executescript(gate_shadow.SCHEMA + flow.SCHEMA + """
                CREATE TABLE gate_public_rounds(event_id,start,settled_at,official_outcome,
                    final_price_verified,settlement);
                CREATE TABLE gate_public_previews(event_id,at,payload);
                INSERT INTO gate_public_rounds VALUES ('e',0,308,'Up',1,'49000');
                INSERT INTO gate_public_previews VALUES ('e',100,'{}');
            """)
            c = Mock()
            c.get.side_effect = [[gate_trade(1,70000),gate_trade(2,98000)],
                                 [okx_trade(1,70000),okx_trade(2,98000)]]
            pair = (("e",0,100,"recorded",0,.6),hist.match(c,100)[0])
            self.assertEqual(hist.save(db,[pair],308),0)
            self.assertEqual(hist.save(db,[pair,pair],500),1)
            self.assertEqual(len(historical_training(db,308)),0)
            self.assertEqual(len(historical_training(db,309)),1)
            self.assertFalse(flow.training_rows(db,500,price.VERSION))
            self.assertEqual(flow.training_rows(db,501,price.VERSION)[0]["available_at"],500)
            db.execute("UPDATE gate_public_rounds SET final_price_verified=0")
            self.assertFalse(flow.training_rows(db,501,price.VERSION))
            db.execute("UPDATE gate_public_rounds SET final_price_verified=1")
            db.execute("INSERT INTO gate_price_forecasts VALUES(?,?,0,100,0,.65,NULL)",(price.VERSION,"e"))
            db.execute("INSERT INTO gate_spot_flow VALUES(?,?,0,100,99000,98000,98000,1,0,0,1,1,1,0,0,0)",
                       (flow.VERSION,"e"))
            records = flow.training_rows(db,501,price.VERSION)
            self.assertEqual([(r["origin"],r["up"]) for r in records],[("live",.65)])


class ModelTest(unittest.TestCase):
    def test_markov_missing_edges_and_no_future_ticks(self):
        path = [(51,99),(61,101),(120,100),(240,101),(241,99)]
        self.assertEqual(list(models.states(0,100,path)),[0,None,1,None,None,None,2])
        probs = models.chain([([2]*len(models.MARKS),True)]*80 + [([0]*len(models.MARKS),False)]*80)
        self.assertGreater(probs[0][2],.5)
        self.assertAlmostEqual(probs[-1][0],1/82)
        self.assertLess(probs[0][2],probs[-1][2])
        broken = models.chain([([None]*6+[2],True)]*80 + [([None]*6+[0],False)]*80)
        self.assertAlmostEqual(broken[0][0], broken[0][2])

    def test_tree_depth_leaf_size_and_shrinkage(self):
        rows = [((i,), .4 if i<30 else -.4) for i in range(60)]
        tree = models.fit_tree(rows)
        self.assertEqual(tree.split[2].count,30)
        self.assertAlmostEqual(tree.predict((1,)),.2)
        self.assertAlmostEqual(tree.predict((59,)),-.2)
        self.assertFalse(models.fit_tree(rows[:-1]).split)
        self.assertFalse(models.fit_tree(rows,depth=0).split)
        self.assertFalse(models.fit_tree([((1,), y) for x,y in rows]).split)

    def test_forward_timing(self):
        q = sample(0).quote
        signals = dict(at=q.at,start=q.start,received_ms=q.at*1000,gate_buy=2,gate_sell=1,
                       okx_buy=1,okx_sell=1,gate_move_bp=1,okx_move_bp=0,spread_bp=0)
        def bundle(through):
            return models.Models(through,models.chain([]),models.Node(0,60))
        self.assertEqual(bundle(q.at-1).predict(signals,.6,q),(.5,.6))
        self.assertIsNone(bundle(q.at).predict(signals,.6,q))
        self.assertIsNone(bundle(q.at-1).predict(dict(signals, received_ms=q.at*1000+1),.6,q))
        self.assertIsNone(bundle(q.at-1).predict(dict(signals, start=q.start-300),.6,q))

    def test_walk_does_not_fit_on_late_settlements(self):
        prior = [(i,[i%2*2]*len(models.MARKS),bool(i%2)) for i in range(201)]
        self.assertIsNone(prior_chain(prior,199))
        self.assertEqual(prior_chain(prior,200),prior_chain(prior[:-1],200))
        self.assertNotEqual(prior_chain(prior,201),prior_chain(prior,200))

    def test_live_comparison_needs_recorded_verified_round_and_deduplicates(self):
        q = sample(0).quote
        with TemporaryDirectory() as folder:
            history = GateHistory(Path(folder)/"gate.db")
            GateSamples(history)
            shadow = gate_shadow.Shadow(history)
            shadow.model = gate_shadow.Forecast(q.start,(0,))
            shadow.price_model = price.PriceModel(q.start,.001,(0,.4,0,0))
            shadow.calibration = gate_shadow.calibration.Calibration(q.start,288,100,1.,.4)
            shadow.flow_bundle = (flow.FlowModel(q.start,(0,)*6),
                                  models.Models(q.start,models.chain([]),models.Node(.02,60)))
            with closing(history.connect()) as db,db:
                db.execute("""INSERT INTO gate_public_rounds(event_id,start,market_id,target)
                              VALUES ('e',?,'e','50000')""",(q.start,))
                db.executemany("""INSERT INTO gate_public_quotes(event_id,at,stage,twap,up_ask,down_ask)
                              VALUES('e',?,'middle','50400','.5','.5')""",[(t,) for t in range(q.at-65,q.at+10,5)])
                for venue in flow.URLS:
                    for idx, sec in enumerate([-31,-27,-2,2]):
                        t = (q.at + sec)*1000
                        shadow.spot.add(venue,flow.Trade(idx,t,t,50400,1,True))
                for at in [q.at,q.at+4]:
                    preview = json.dumps(dict(json.loads(book(at)),observed_twap="50400"))
                    data = json.loads(preview)
                    for side in data["sides"].values():
                        side["payout"] = "10"
                    preview = json.dumps(data)
                    db.execute("INSERT INTO gate_public_previews VALUES ('e',?,?)",(at,preview))
                    shadow.record(db,"e",replace(q,at=at),preview,.7)
                    shadow.record(db,"e",replace(q,at=at),preview,.4)
                self.assertEqual(db.execute("SELECT count(*) FROM gate_flow_challengers").fetchone()[0],2)
                self.assertEqual(compare(db,q.start+310,forward=True)["rounds"],0)
                db.execute("""UPDATE gate_public_rounds SET official_outcome='Up',settlement='50100',
                              final_price_verified=1,settled_at=?""",(q.start+305,))
                self.assertEqual(compare(db,q.start+304,forward=True)["rounds"],0)
                result = compare(db,q.start+306,forward=True)
                self.assertEqual((result["rounds"],result["snapshots"]),(1,2))
                self.assertEqual(result["markov"]["neutral"],1)
                self.assertEqual(result["tree"]["execution"][0]["net"],5.)
                self.assertEqual(compare(db,q.start+306,forward=False)["rounds"],0)
