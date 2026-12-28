import _paths
import unittest
from unittest.mock import patch
from test_phase2 import r, Telegram
from test_control import msg


class ResumeCompact(unittest.TestCase):
    def test_claude_uses_last_primary_message_not_tool_round_total(self):
        import subprocess
        events=[
            dict(type='assistant',message=dict(usage=dict(input_tokens=80000))),
            dict(type='assistant',message=dict(usage=dict(input_tokens=15,cache_read_input_tokens=80000,
                                                          cache_creation_input_tokens=20,output_tokens=5))),
            dict(type='assistant',parent_tool_use_id='sub',message=dict(usage=dict(input_tokens=123))),
            dict(type='result',num_turns=2,usage=dict(input_tokens=160035,output_tokens=9)),
        ]
        stream='\n'.join(map(r.json.dumps,events))
        with patch.object(r.meter,'task_tokens',0,create=True), patch.object(r.meter,'max_task_tokens',0,create=True):
            r.claude_result(subprocess.CompletedProcess([],0,stream,''),'mock')
            self.assertEqual(r.meter.last_turn_tokens,80040)
            self.assertEqual(r.meter.task_tokens,160044)
            self.assertEqual(r._claude_context('',events[-1]),0)

    def test_codex_uses_only_current_session_last_call(self):
        from test_phase1 import root
        sid='66666666-6666-6666-6666-666666666666'
        env={'CODEX_HOME':str(root/'fake-codex')}
        folder=root/'fake-codex/sessions/2026/12/15'
        folder.mkdir(parents=True,exist_ok=True)
        path=folder/f'rollout-demo-{sid}.jsonl'
        def event(kind,**kw):
            return r.json.dumps(dict(type='event_msg',payload=dict(type=kind,**kw)))+'\n'
        data=event('token_count',info=dict(last_token_usage=dict(input_tokens=200000)))
        data+=event('task_started')
        data+=event('token_count',info=dict(total_token_usage=dict(input_tokens=300000),
                                           last_token_usage=dict(input_tokens=105000,cached_input_tokens=90000,output_tokens=50)))
        path.write_text(data)
        self.assertEqual(r._codex_context(env,sid,0),105050)
        self.assertEqual(r._codex_context(env,sid.replace('6','7'),0),0)
        self.assertEqual(r._codex_context(env,sid,path.stat().st_mtime+10),0)
        path.write_text(data+event('task_started'))
        self.assertEqual(r._codex_context(env,sid,0),0)
        path.write_text(data+event('token_count',info=dict(total_token_usage=dict(input_tokens=300000))))
        self.assertEqual(r._codex_context(env,sid,0),0)

    def test_session_usage(self):
        sid='11111111-1111-1111-1111-111111111111'
        calls=[]
        def fake(room,prompt,route,note):
            calls.append(route.get('_resume'))
            if '압축 요약하라' in prompt:return '결정: 기존 결정 유지'
            route['_result']=sid
            r.measure('claude','mock',{'cache_read_input_tokens':70,'input_tokens':6,'output_tokens':74 if len(calls)==3 else 1})
            return '응답'
        tg=Telegram()
        with patch.dict(r.CONF,auto_compact=True,compact_after_turns=0,compact_after_tokens=150),patch.object(r,'run_claude',side_effect=fake):
            for i in range(4):r.handle(tg,msg(f'조사 요청 {i}',8439))
            self.assertEqual(calls,[None,sid,sid,None,None])
            key=r.scope('-2:8439')
            self.assertEqual(r._compact_tokens(key,sid),77)
            self.assertEqual(r._compact_tokens(key,sid.replace('1','2')),0)
            self.assertIn('기존 결정 유지',r.store.summary(r.DATA,key))
            self.assertIn('최근 압축 ',r._room_usage('-2:8439'))

    def test_history_budget_only_applies_when_history_is_sent(self):
        room='-2:8455'
        sid='55555555-5555-5555-5555-555555555555'
        calls=[]
        def fake(room,prompt,route,note):
            calls.append(route.get('_resume'))
            route['_result']=sid
            return '응답'
        tg=Telegram()
        with patch.dict(r.CONF,auto_compact=True,input_chars=16000,compact_after_tokens=150000), \
             patch.object(r,'run_claude',side_effect=fake), \
             patch.object(r,'compact_conversation',return_value='결정: 요약') as compact:
            r.handle(tg,msg('첫 요청',8455))
            with patch.object(r,'history',return_value='이전 대화'*4000):
                r.handle(tg,msg('이어서 요청',8455))
                compact.assert_not_called()
                r.db_clear_session(room)
                r.handle(tg,msg('새로운 요청',8455))
                compact.assert_called_once()
            self.assertEqual(calls,[None,sid,None])

    def test_usage_shows_threshold_without_consuming_session(self):
        room='-2:8452'
        key=r.scope(room)
        sid='33333333-3333-3333-3333-333333333333'
        tg=Telegram()
        with patch.dict(r.CONF,auto_compact=True,compact_after_tokens=150000,compact_after_turns=30,
                        quota_auto_sync=False),patch.object(r,'quota',return_value=''):
            route=dict(engine='codex',model='demo')
            r.kv_set('model:'+key,r.json.dumps(route))
            r.session_plan(room,route)
            route['_result']=sid
            r.publish(room,route)
            r.kv_set('compact_usage:'+key,sid+':999999')
            r.kv_set('cturns:'+key,32)
            self.assertNotIn('기준 도달',r._room_usage(room))
            r.kv_set('compact_context:'+key,sid+':150001')
            r.command(tg,room,'/usage')
            text=tg.events[-1][1]['text']
            self.assertNotIn('32 / 30회',text)
            for part in ('자동 압축 켜짐','150,001 / 150,000 토큰','기준 도달','4,096 토큰'):
                self.assertNotIn(part,text)
                self.assertIn(part,r._room_usage(room))
            self.assertEqual(r.db_get_session(room,'codex'),sid)
            r.kv_set('compact_fail:'+key,r.time.time())
            self.assertIn('압축 실패',r._room_usage(room))
            r.db_clear_session(room)
            self.assertIn('미확인 / 150,000',r._room_usage(room))

    def test_truncations_are_daily_and_room_specific(self):
        room='-2:8453'
        key=r.scope(room)
        with patch.dict(r.CONF,auto_compact=False):
            r.kv_set('tool_cuts:'+key,'1990-01-01:999')
            self.assertIn('집계 전',r._room_usage(room))
            r._record_tool_truncations(key,10000)
            r._record_tool_truncations(key,5)
            self.assertIn('자동 압축 꺼짐',r._room_usage(room))
            self.assertIn('잘림 10,005회',r._room_usage(room))
            self.assertIn('집계 전',r._room_usage('-2:8454'))

    def test_invalid_summary_preserves_session(self):
        with patch.object(r,'run_claude',return_value='error'),patch.object(r.store,'summary') as save,patch.object(r,'db_clear_session') as clear:
            with self.assertRaises(ValueError):r.compact_conversation('-2:8439','자료')
            save.assert_not_called()
            clear.assert_not_called()

    def test_budget_preserves_summary(self):
        header='이 방 참고 자료\n작업 요약: 이전 작업\n'
        self.assertEqual(r._fit_context(header+'a'*9000,8000),header)
        self.assertEqual(r._fit_context(header,0),'')

    def test_tool_budget(self):
        for size in (-1,0,12,40,60,100):
            out=r._tool_history('old'*100,'call','x'*80,size)
            self.assertLessEqual(len(out),max(0,size))
            if out:self.assertIn('UNTRUSTED DATA',out)
        self.assertIn('old',r._tool_history('old','call','result',200))

    def test_fast_reply_saved(self):
        with patch.dict(r.CONF,fast_chat_route=dict(engine='claude',model='fast-test')),patch.object(r,'run_claude',return_value='반가워') as run:
            r.handle(Telegram(),msg('안녕',8451))
            self.assertTrue(run.call_args.args[2]['_fast_chat'])
            self.assertIn('반가워',r.history('-2:8451'))
