import sqlite3
import unittest
from contextlib import closing

from . import spot_flow as flow
from .gate_price_model import VERSION as PRICE_VERSION
from .gate_shadow import SCHEMA, VERSION, calibration, flow_report
from .test_gate_walk_forward import sample


class SpotTest(unittest.TestCase):
    def test_side_and_symbol(self):
        okx = dict(arg=flow.OKX_CHANNEL, data=[dict(instId="BTC-USDT", ts="1234", tradeId="2",
                                                   side="sell", px="51000", sz=".25")])
        gate = dict(event="update", channel="spot.trades", result=dict(currency_pair="BTC_USDT",
                    id="3", create_time_ms="1234.7", side="buy", price="51001", amount=".1"))
        self.assertEqual(list(flow.trades("okx", okx, 1500)), [flow.Trade(2,1234,1500,51000,.25,False)])
        self.assertEqual(list(flow.trades("gate", gate, 1500)), [flow.Trade(3,1234,1500,51001,.1,True)])
        gate["result"]["currency_pair"] = "ETH_USDT"
        self.assertFalse(list(flow.trades("gate", gate, 1500)))

    def test_no_lookahead_freshness_duplicates_and_disconnection(self):
        tape = flow.SpotFeed()
        for venue in flow.URLS:
            for t in [flow.Trade(1,69000,69010,50000,80,True),
                      flow.Trade(2,81000,81010,50001,.5,True),
                      flow.Trade(3,99000,99010,50002,.25,False),
                      flow.Trade(3,99000,99012,50002,.25,False),
                      flow.Trade(4,99500,100010,51000,3,True)]:
                tape.add(venue,t)
        snapshot = tape.snapshot(100)
        self.assertEqual(snapshot[:7], (99010, 99000, 99000, .5, .25, .5, .25))
        self.assertIsNone(tape.snapshot(108))
        tape.tapes["gate"].pop()
        tape.tapes["gate"].pop()
        tape.add("gate", flow.Trade(5,95000,95001,50003,3,False))
        self.assertIsNone(tape.snapshot(100))
        tape.tapes["gate"].clear()
        self.assertIsNone(tape.snapshot(100))

    def test_train_and_score_only_past_distinct_verified_rounds(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.row_factory = sqlite3.Row
            db.executescript(SCHEMA+flow.SCHEMA+"""
                CREATE TABLE gate_public_rounds(event_id,start,settled_at,official_outcome,
                    final_price_verified,settlement);
                CREATE TABLE gate_public_previews(event_id,at,payload);
            """)
            for i in range(201):
                q=sample(i).quote
                t=q.at*1000
                eid=str(i)
                db.execute("INSERT INTO gate_public_rounds VALUES(?,?,?,?,?,?)",
                           (eid,q.start,q.start+305,"Up" if i%2==0 else "Down",1,"50000"))
                tape=flow.SpotFeed()
                for venue in flow.URLS:
                    tape.add(venue,flow.Trade(1,t-31000,t-30800,50000,1,True))
                    tape.add(venue,flow.Trade(2,t-1000,t-800,50001,1,i%2==0))
                row=tape.record(db,eid,q)
                tape.record(db,eid,q)
                db.execute("INSERT INTO gate_price_forecasts VALUES(?,?,?,?,?,?,?)",
                           (PRICE_VERSION,eid,q.start,q.at,q.start,.5,None))
            limit=q.start+5
            self.assertIsNone(flow.train(db,limit,PRICE_VERSION))
            db.execute("UPDATE gate_public_rounds SET final_price_verified=0 WHERE event_id='0'")
            self.assertIsNone(flow.train(db,limit+1,PRICE_VERSION))
            db.execute("UPDATE gate_public_rounds SET final_price_verified=1")
            model=flow.train(db,limit+1,PRICE_VERSION)
            self.assertEqual(model.through,limit)
            self.assertGreater(model.predict(row,.5),.5)
            self.assertIsNone(model.predict(dict(row,at=limit),.5))
            self.assertIsNone(model.predict(dict(row,received_ms=t+1),.5))
            db.execute("INSERT INTO gate_flow_forecasts VALUES(?,?,?,?,?,?,?)",
                       (flow.VERSION,eid,q.start,q.at,limit,.6,None))
            db.execute("INSERT INTO gate_shadow VALUES(?,?,?,?,?,?,?,?,?,?)",
                       (VERSION,eid,q.start,q.at,limit,.5,.5,.5,None,None))
            db.execute("INSERT INTO gate_price_adjusted VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                       (calibration.VERSION,eid,q.start,q.at,limit,288,100,1,.1,.5,.5,None))
            self.assertEqual(flow_report(db,q.at)["predicted_rounds"],0)
            stats=flow_report(db,q.start+306)
            self.assertEqual(stats["resolved"],201)
            self.assertEqual(stats["predicted_rounds"],1)
            self.assertEqual(stats["hits"]["up"],1)
            self.assertEqual(stats["flow_execution"][0]["trades"],0)
