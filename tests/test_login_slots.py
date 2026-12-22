import _paths
import json, sys, time, unittest
from pathlib import Path
from unittest.mock import patch
from test_phase1 import r
from test_improvements import Telegram, msg

CHOICES=[{'engine':'codex','model':'gpt-x'},{'engine':'claude','model':'sonnet'},{'engine':'claude','model':'opus'}]


class LoginSlots(unittest.TestCase):
    def setUp(self):
        r.lane_rank._recent.clear()
        self.files={}
        for slot in 'AB':
            d=r.DATA/'login'/slot
            d.mkdir(mode=0o700,parents=True,exist_ok=True)
            f=d/'.credentials.json'
            self.files[slot]=f
            old=f.read_bytes() if f.exists() else None
            self.addCleanup(lambda f=f,old=old:f.write_bytes(old) if old is not None else f.unlink(missing_ok=True))
            f.unlink(missing_ok=True)

    def login(self,slot,**kw):
        self.files[slot].write_text(json.dumps({'claudeAiOauth':kw}))

    def test_directory_without_login_is_unavailable(self):
        self.assertFalse(r._slot_available('claude','B'))
        self.login('B',refreshToken='x',refreshTokenExpiresAt=1)
        self.assertFalse(r._slot_available('claude','B'))
        self.login('B',refreshToken='x',refreshTokenExpiresAt=(time.time()+999)*1000)
        self.assertTrue(r._slot_available('claude','B'))

    def test_failover_skips_logged_out_claude(self):
        with patch.dict(r.CONF,choices=CHOICES,failover_model={},limits={}), \
             patch.object(r,'codex_env',return_value={}), patch.object(r,'_quota_utilization',return_value=None):
            nxt=r._next_failover('-2:8901','A','claude','sonnet',{('A','claude','sonnet')})
            self.assertEqual(nxt[1],'codex')
            tried={('A','codex','gpt-x'),('B','codex','gpt-x')}
            self.assertIsNone(r._next_failover('-2:8901','A','codex','gpt-x',tried))

    def run_turn(self,topic,first,**runs):
        tg=Telegram()
        r.kv_set('model:'+r.scope(f'-2:{topic}'),json.dumps(first))
        with patch.object(r,'ACCOUNT','A'), patch.dict(r.CONF,choices=CHOICES,failover_model={},limits={}), \
             patch.object(r,'_slot_available',return_value=True), patch.object(r,'_quota_utilization',return_value=None), \
             patch.object(r,'run_codex',**runs['codex']) as cx, patch.object(r,'run_claude',**runs['claude']) as cl:
            r.handle(tg,msg('작업을 계속해줘',topic))
        return cx,cl,' '.join(k.get('text','') for _,k in tg.events)

    def test_auth_error_on_failover_target_tries_next(self):
        def codex(room,prompt,route,note,*a,**k):
            if r.active_account(room)=='A':raise r.RateLimitError('429 too many requests')
            return '이어서 답변'
        # Force the order: limited codex A -> broken claude -> codex B.
        order=iter([('A','claude','sonnet'),('B','codex','gpt-x')])
        with patch.object(r,'_next_failover',side_effect=lambda *a,**k:next(order)):
            cx,cl,text=self.run_turn(8902,CHOICES[0],codex={'side_effect':codex},
                                     claude={'side_effect':r.AuthError('OAuth session expired')})
        cl.assert_called_once()
        self.assertIn('이어서 답변',text)

    def test_selected_model_auth_error_names_slot(self):
        cx,cl,text=self.run_turn(8903,CHOICES[1],codex={'side_effect':AssertionError('no failover')},
                                 claude={'side_effect':r.AuthError('OAuth session expired')})
        cx.assert_not_called()
        self.assertIn('Claude 로그인 세션이 만료',text)
        self.assertIn('설치 마법사',text)

    def test_quick_switch(self):
        tg=Telegram();room='-2:8904'
        with patch.object(r,'ACCOUNT','A'), patch.dict(r.CONF,choices=CHOICES):
            self.assertTrue(r.command(tg,room,'/claude'))
            self.assertEqual(json.loads(r.kv_get('model:'+r.scope(room))),{'engine':'claude','model':'sonnet'})
            self.assertIn('로그인이 안 돼',tg.events[-1][1]['text'])
            self.login('A',refreshToken='x')
            self.assertTrue(r.command(tg,room,'/claude opus'))
            self.assertEqual(json.loads(r.kv_get('model:'+r.scope(room)))['model'],'opus')
            self.assertNotIn('⚠️',tg.events[-1][1]['text'])
            r.command(tg,room,'/claude nope')
            self.assertIn('쓸 수 있는 모델',tg.events[-1][1]['text'])
            self.assertEqual(json.loads(r.kv_get('model:'+r.scope(room)))['model'],'opus')
            with patch.object(r,'_provider_keyboard',return_value={}):
                self.assertTrue(r.command(tg,room,"/model'"))


if __name__=='__main__':unittest.main()
