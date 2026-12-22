import _paths
import sys, unittest
from pathlib import Path
from unittest.mock import patch
from test_phase1 import r
import lane_rank as rank


class Ranking(unittest.TestCase):
    def setUp(self):
        rank._recent.clear()
        self.a=('B','claude','sonnet')
        self.b=('A','codex','gpt-5')
        self.lanes=[self.a,self.b]

    def test_cooldown(self):
        with patch.object(rank.time,'monotonic',return_value=10):
            rank.observe('x',self.a,0,True)
            self.assertEqual(rank.select('x',self.lanes,{}),self.b)
            self.assertEqual(rank.select('y',self.lanes,{}),self.a)
        with patch.object(rank.time,'monotonic',return_value=71):
            self.assertEqual(rank.select('x',self.lanes,{}),self.a)

    def test_configurable_cooldown(self):
        with patch.object(rank.time,'monotonic',return_value=10):
            rank.observe('x',self.a,0,limited=True,cooldown=180)
            self.assertEqual(rank.select('x',self.lanes,{}),self.b)
        with patch.object(rank.time,'monotonic',return_value=100):
            self.assertEqual(rank.select('x',self.lanes,{}),self.b)
        with patch.object(rank.time,'monotonic',return_value=191):
            self.assertEqual(rank.select('x',self.lanes,{}),self.a)

    def test_missing_quota_ordering_and_per_lane_latency(self):
        # Known healthy (<0.9) beats unknown (ratio is None)
        self.assertEqual(rank.select('x',self.lanes,{self.b:0.4}),self.b)
        # Unknown (ratio is None) beats >= 0.9 and >= 1.0
        self.assertEqual(rank.select('x',self.lanes,{self.a:0.95}),self.b)
        self.assertEqual(rank.select('x',self.lanes,{self.a:1.0}),self.b)
        # Cold-start third lane does not disable latency comparison between measured healthy lanes
        c=('B','agy','gemini')
        for _ in range(3):
            rank.observe('x',self.a,6)
            rank.observe('x',self.b,2)
        self.assertEqual(rank.select('x',[self.a,self.b,c],{self.a:0.2,self.b:0.2}),self.b)

    def test_latency(self):
        for _ in range(3):
            rank.observe('x',self.b,2)
        self.assertEqual(rank.select('x',self.lanes,{}),self.a)
        for _ in range(3):
            rank.observe('x',self.a,6)
        self.assertEqual(rank.select('x',self.lanes,{}),self.b)
        self.assertEqual(rank.select('x',self.lanes,{self.b:1}),self.a)

    def test_limit(self):
        day=str(r.datetime.datetime.now(r.KST).date())
        with r.DB:
            r.DB.execute('insert into usage values(?,?,?,?,?,?,?)',(day,'claude:sonnet','test',0,99,1,'B'))
        with patch.dict(r.CONF,limits={'claude:sonnet':100},failover_model={'codex':'gpt-5'}),patch.object(r,'_slot_available',return_value=True):
            self.assertEqual(r._next_failover('x','A','claude','sonnet',set()),self.b)
            self.assertIsNone(r._next_failover('x','A','claude','sonnet',set(self.lanes+[('B','codex','gpt-5')])))


if __name__=='__main__':
    unittest.main()
