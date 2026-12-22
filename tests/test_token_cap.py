"""Per-task token cap: weighting, mid-run stop and delivery of finished replies."""
import _paths
import json
import subprocess
import unittest
from unittest.mock import patch

from test_phase1 import r
from test_review import Telegram, msg


def call(ident,read,write=1000,out=500,text=None):
    content=[{'type':'text','text':text}] if text else []
    return json.dumps({'type':'assistant','message':{'id':ident,'content':content,'usage':{
        'input_tokens':2,'cache_read_input_tokens':read,'cache_creation_input_tokens':write,'output_tokens':out}}})+'\n'


class TokenCap(unittest.TestCase):
    def setUp(self):
        r.meter.task_tokens=0;r.meter.turn_base_usage=None
        self.job=r.control.Job((r.scope('-2:960'),1))

    def test_weights(self):
        w=r._weighted_tokens
        self.assertEqual(w({'input_tokens':24,'cache_read_input_tokens':1988699,'cache_creation_input_tokens':34034,'output_tokens':15197}),248124)
        self.assertEqual(w({'input_tokens':1000,'cached_input_tokens':900,'output_tokens':10}),200)
        self.assertEqual(w({'input_tokens':50,'cache_read_tokens':60,'output_tokens':10}),66)
        self.assertEqual(w(None),0)

    def test_long_session_is_not_stopped(self):
        cb=r._stream_cb(None,'-2:960',None,self.job,1500000)
        for i in range(12):cb(call(f'm{i}',166000)*3)
        cb(json.dumps({'type':'result','result':'끝','usage':{'input_tokens':9000000}})+'\n')
        self.assertFalse(self.job.token_exceeded)

    def test_runaway_is_stopped_midway_and_keeps_text(self):
        cb=r._stream_cb(None,'-2:960',None,self.job,1500000)
        for i in range(200):
            cb(call(f'm{i}',166000,text=f'중간내용{i}'))
            if self.job.token_exceeded:break
        self.assertTrue(self.job.stop.is_set());self.assertTrue(60<i<100,i)
        self.assertIn(f'중간내용{i}',r._token_limit_text(self.job))

    def test_finished_reply_over_cap_is_delivered(self):
        t=Telegram()
        p=subprocess.CompletedProcess([],0,json.dumps({'result':'다 끝낸 답','usage':{'input_tokens':400,'output_tokens':20}}))
        with patch.object(r,'claude_env',return_value={}),patch.object(r.control,'run',return_value=p),patch.dict(r.CONF,max_task_tokens=50):
            r.handle(t,msg('한도 넘긴 완성 답',961))
        sent=[kw['text'] for m,kw in t.events if m=='sendMessage']
        self.assertTrue(any('다 끝낸 답' in x for x in sent))
        self.assertFalse(any('작업당 토큰 한도' in x for x in sent))


if __name__=='__main__':unittest.main()
