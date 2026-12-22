import _paths
import sys, threading, time, unittest, os, subprocess, json
from pathlib import Path
from unittest.mock import patch
from test_phase2 import Telegram,r,root,tmp

def msg(text,n=301,uid=1):
    return {'chat':{'id':-2},'message_id':10,'message_thread_id':n,'is_topic_message':True,'from':{'id':uid},'text':text}

class Tests(unittest.TestCase):
    def setUp(self):
        self.t=Telegram()
    def send(self,*args):r.handle(self.t,msg(*args))
    def test_shared_owner_attachments(self):
        path=r.INBOX/'sample.jpg'
        path.write_bytes(b'fixture')
        calls=[]
        def capture(room,prompt,route,note):
            calls.append((prompt,route))
            return 'received'
        with (
            patch.object(self.t,'download',create=True,return_value=path) as download,
            patch.object(r,'transcribe',return_value='spoken sample'),
            patch.object(r,'send_voice'),
            patch.object(r,'engine_fn',return_value=capture),
        ):
            for i,kind in enumerate(('photo','document','voice','audio','video')):
                with self.subTest(kind=kind):
                    item={'file_id':kind}
                    m=msg('',701+i)
                    m.update(chat={'id':int(r.LIB)},caption='태몽 이거 봐줘')
                    m[kind]=[item] if kind=='photo' else item
                    r.handle(self.t,m)
                    download.assert_called_with(kind,r.INBOX)
                    self.assertEqual(len(calls),i+1,self.t.events)
                    prompt,route=calls[-1]
                    self.assertIn(m['caption'],prompt)
                    self.assertIn('spoken sample' if kind in ('voice','audio') else '첨부 파일:',prompt)
                    if kind=='photo':
                        self.assertEqual(route['_images'][0].read_bytes(),b'fixture')
                    self.assertIn('received',str(self.t.events))
            download.reset_mock()
            r.handle(self.t,dict(m,caption='/exec nope',message_thread_id=711))
            download.assert_not_called()

    def test_fast(self):
        with r.room_lock('-2:301'):
            t=threading.Thread(target=self.send,args=('/stop',),daemon=True);t.start();t.join(.4)
            self.assertFalse(t.is_alive(),'stop blocked behind room worker')
        self.assertTrue(self.t.events)

    def states(self,n):
        with r._db_lock:return [x for x, in r.DB.execute('select event from journal where room=? order by rowid',(r.scope(f'-2:{n}'),))]
    def test_lane(self):
        r.enqueue([dict(update_id=i,message=msg(s,302)) for i,s in enumerate(['a','b','/cancel 2','/jobs'],int(r.kv_get('offset',100)))])
        with r.room_lock('-2:302'):
            self.assertTrue(r.dispatch_one(self.t,2));self.assertTrue(r.dispatch_one(self.t,2))
        self.assertIn('#2 대기→취소',str(self.t.events));self.assertIn('#1 대기',str(self.t.events))
        self.send('/cancel 1',302);self.assertFalse(r.dispatch_one(self.t))
    def test_recovery(self):
        with r._db_lock,r.DB:
            for state in ('running','approval','executing'):
                key=r.control.register('-2:303',None);r.control.event(key,state)
        r.recover_inbound();self.send('/status',303)
        self.assertIn('복구필요 2',str(self.t.events));self.assertIn('승인대기→취소',str(self.t.events))
        self.send('/mode 설계',303);self.send('/jobs',303);self.assertIn('#4',str(self.t.events))
    def test_steer(self):self.steer(304,False)
    def test_uncertain(self):self.steer(305,True)
    def steer(self,n,unknown):
        started=threading.Event();release=threading.Event();calls=[]
        def model(room,prompt,*args):
            calls.append(prompt)
            if len(calls)==1:
                started.set();release.wait(3)
                if unknown:raise subprocess.TimeoutExpired('fake',1)
                return 'unpublished draft'
            return 'corrected'
        with patch.object(r,'run_claude',model),patch.object(r,'run_codex',model):
            t=threading.Thread(target=self.send,args=('original',n));t.start();self.assertTrue(started.wait(1))
            self.send('/stop',n,8);self.send('/stop',999);self.send('/stop 7',n);self.assertTrue(t.is_alive())
            try:
                self.send('/steer 1 new-instruction',n)
                j=r.control.active[(r.scope(f'-2:{n}'),1)]
                self.assertFalse(j.stop.is_set())
                self.assertIn(r.control.STEER_ACK,str(self.t.events))
            finally:
                release.set();t.join(2)
            self.assertFalse(t.is_alive())
        self.assertEqual(len(calls),1 if unknown else 2)
        if not unknown:
            for part in ('original','unpublished draft','new-instruction'):
                self.assertIn(part,calls[-1])
            self.assertNotIn('unpublished draft',str(self.t.events))
        self.assertNotIn('stopping',self.states(n))
        self.assertEqual(self.states(n)[-1],'unknown' if unknown else 'success')

    def test_steer_batch_resumes_session_without_executing_stale_tool(self):
        sid='aaaaaaaa-1111-2222-3333-444444444444'
        started=threading.Event();release=threading.Event();calls=[]
        def model(room,prompt,route,note):
            calls.append((prompt,dict(route)))
            if len(calls)==1:
                route['_result']=sid
                started.set();release.wait(3)
                return '{"relay_tool":"list"}'
            return 'adjusted reply'
        with patch.object(r,'engine_fn',return_value=model),patch.object(r,'run_tool_step') as tool:
            t=threading.Thread(target=self.send,args=('first task',318));t.start()
            try:
                self.assertTrue(started.wait(2))
                uid=int(r.kv_get('offset',600))+2
                for i,txt in enumerate(('첫 조건','둘째 조건')):
                    r.enqueue([dict(update_id=uid+i,message=dict(msg(txt,318),message_id=20+i))])
                    self.assertTrue(r.dispatch_one(self.t,2,only_id=uid+i))
                self.assertEqual(str(self.t.events).count(r.control.STEER_ACK),2)
                self.assertEqual(self.states(318),['queued','running'])
            finally:
                release.set();t.join(2)
            self.assertFalse(t.is_alive())
            tool.assert_not_called()
        self.assertEqual(len(calls),2)
        prompt,route=calls[1]
        self.assertEqual(route.get('_resume'),sid)
        self.assertEqual(route.get('_delta_prompt'),prompt)
        self.assertLess(prompt.index('첫 조건'),prompt.index('둘째 조건'))
        self.assertNotIn('first task',prompt)
        self.assertIn('adjusted reply',str(self.t.events))

    def test_stop_after_steer_cancels_pending_continuation(self):
        started=threading.Event();release=threading.Event()
        def model(*args):
            started.set();release.wait(3)
            return 'obsolete reply'
        with patch.object(r,'engine_fn',return_value=model):
            t=threading.Thread(target=self.send,args=('original',319));t.start()
            try:
                self.assertTrue(started.wait(2))
                self.send('/steer 1 new-instruction',319)
                self.send('/stop 1',319)
            finally:
                release.set();t.join(2)
            self.assertFalse(t.is_alive())
        self.assertNotIn('obsolete reply',str(self.t.events))
        self.assertEqual(self.states(319)[-1],'cancelled')

    def test_steer_delayed_past_model_completion_is_queued_once(self):
        uid=int(r.kv_get('offset',600))+2
        parsing=threading.Event();release=threading.Event()
        def model(*args):
            r.enqueue([dict(update_id=uid,message=dict(msg('late addition',320),message_id=33))])
            return 'first answer'
        def parse(_):
            parsing.set();release.wait(3)
        with patch.object(r,'engine_fn',return_value=model),patch.object(r,'parse_tool_call',parse):
            t=threading.Thread(target=self.send,args=('original',320));t.start()
            try:
                self.assertTrue(parsing.wait(2))
                self.assertTrue(r.dispatch_one(self.t,2,only_id=uid))
                with r._db_lock:
                    row=r.DB.execute('select cb,state from inbound where id=?',(uid,)).fetchone()
                self.assertEqual(row,(0,'queued'))
                self.assertNotIn(r.control.STEER_ACK,str(self.t.events))
            finally:
                release.set();t.join(2)
            self.assertFalse(t.is_alive())
        with patch.object(r,'engine_fn',return_value=lambda *args:'second answer'):
            self.assertTrue(r.dispatch_one(self.t,0,only_id=uid))
            self.assertFalse(r.dispatch_one(self.t,0,only_id=uid))
        self.assertEqual(self.states(320).count('success'),2)

    def test_steer_keeps_previous_tool_result_and_masks_draft(self):
        prompts=[]
        def model(room,prompt,route,note):
            prompts.append(prompt)
            if len(prompts)==1:return '{"relay_tool":"list"}'
            if len(prompts)==2:
                r.control.fast(room,'/steer','1 shorten reply',None)
                return 'intermediate password=hiddenXYZ'
            return 'short reply'
        with patch.object(r,'engine_fn',return_value=model),patch.object(r,'run_tool_step',return_value='prior result') as tool:
            self.send('first task',321)
        self.assertEqual(tool.call_count,1)
        self.assertEqual(len(prompts),3)
        for part in ('first task','prior result','intermediate','shorten reply'):
            self.assertIn(part,prompts[-1])
        self.assertNotIn('hiddenXYZ',prompts[-1])
    def test_child(self):
        j=r.control.Job(('fixture',1));done=[];marker=root/'start'
        def run():
            try:r.control.child(j,['/usr/bin/python3','-I','-B','-c',f'import time;open({str(marker)!r},"w").close();time.sleep(4)'],input='x',capture_output=True,text=True,timeout=5)
            except r.control.Halt:done.append(True)
        t=threading.Thread(target=run);t.start()
        for _ in range(80):
            if marker.exists():break
            time.sleep(.01)
        self.assertTrue(marker.exists());j.stop.set();t.join(1);self.assertEqual(done,[True])
    def dev(self,n):
        self.send('/mode 개발',n);return root/'development'/r.scope(f'-2:{n}')/'a.py'
    def write(self,n,body,cancel=False):
        self.t=Telegram();t=threading.Thread(target=self.send,args=('/write a.py '+body,n),daemon=True);t.start();self.assertTrue(self.t.ready.wait(1))
        data=self.t.data();self.assertIn('권한',self.t.click(data,chat=-2,tid=n,uid=8))
        if cancel:self.send('/cancel',n)
        else:self.t.click(data,chat=-2,tid=n)
        t.join(1);self.assertFalse(t.is_alive());self.assertIn('권한',self.t.click(data,chat=-2,tid=n))
    def test_cancel(self):
        p=self.dev(306);self.write(306,'abc',True);self.assertFalse(p.exists());self.assertEqual(self.states(306)[-1],'cancelled')
    def test_restore(self):
        p=self.dev(307);self.write(307,'old');self.write(307,'hidden')
        self.assertEqual(self.states(307)[-4:],['approval','approved','executing','success'])
        self.t.events.clear();self.send('/diff 3',307);self.send('/rollback 3',307)
        code=self.t.events[-1][1]['text'].splitlines()[-1];self.assertNotIn('hidden',str(self.t.events));self.assertIn('confirm',code)
        self.send(code,307,8);self.assertEqual(p.read_text(),'hidden');self.send(code,307);self.assertEqual(p.read_text(),'old')
        self.send(code,307);self.assertEqual(self.states(307)[-1],'failed')
    def test_drift(self):
        p=self.dev(308);self.write(308,'new');self.send('/rollback 2',308);code=self.t.events[-1][1]['text'].splitlines()[-1]
        p.write_text('changed');self.send(code,308);self.assertEqual(p.read_text(),'changed');self.assertEqual(self.states(308)[-1],'failed')
    def test_links(self):
        p=self.dev(309);self.send('/write ../a.py x',309);self.assertEqual(self.states(309)[-1],'failed')
        other=root/'unrelated';other.write_text('keep');p.symlink_to(other);self.send('/write a.py test',309);self.assertEqual(self.states(309)[-1],'failed');self.assertEqual(other.read_text(),'keep')
    def test_policy(self):
        def fake_codex(cmd,**kw):
            self.assertIn('--sandbox',cmd);self.assertEqual(cmd[cmd.index('--sandbox')+1],'read-only')
            self.assertIn('features.shell_tool=false',cmd);self.assertIn('web_search="disabled"',cmd)
            Path(cmd[cmd.index('-o')+1]).write_text('safe-codex')
            return subprocess.CompletedProcess(cmd,0,json.dumps({'type':'turn.completed'}))
        with patch.object(r.control,'managed',True),patch.object(r.subprocess,'Popen') as pop,patch.object(r.control,'run',side_effect=fake_codex):
            self.send('/mode 조사',310);self.assertEqual(r.control.mode('-2:310'),'auto')  # 모드 삭제(2026-12-19)
            self.send('/deploy abc',310);self.assertEqual(self.states(310)[-1],'failed');pop.assert_not_called()
    def test_live_lane_child(self):
        marker=root/'lane_start';other=root/'lane_other'
        def model(room,prompt,*args):
            path=marker if room=='-2:312' else other
            return r.control.run(['/usr/bin/python3','-I','-B','-c',f'import time;open({str(path)!r},"w").close();time.sleep(3 if {path==marker} else .6);print("ok")'],input=prompt,capture_output=True,text=True,timeout=5).stdout
        with patch.object(r.control,'managed',True),patch.object(r,'run_claude',model),patch.object(r,'run_codex',model):
            r.enqueue([dict(update_id=i,message=msg('text',n)) for i,n in ((200,312),(201,313))])
            threads=[threading.Thread(target=r.dispatch_one,args=(self.t,)) for _ in range(2)]
            for t in threads:t.start()
            for _ in range(100):
                if marker.exists() and other.exists():break
                time.sleep(.01)
            self.assertTrue(marker.exists() and other.exists())
            r.enqueue([dict(update_id=202,message=msg('/stop 1',312))]);self.assertTrue(r.dispatch_one(self.t,2))
            for t in threads:t.join(1.5)
            self.assertEqual(self.states(312)[-1],'cancelled');self.assertEqual(self.states(313)[-1],'success')
    def test_secret(self):
        self.send('password=hiddenXYZ',311);self.send('/jobs',311);self.assertNotIn('hiddenXYZ',str(self.t.events)+str(list(r.DB.execute('select * from journal'))))

    def test_stale_live_steer_requeue_no_duplicate_tasks(self):
        sc=r.scope('-2:314')
        key=(sc,1)
        j=r.control.Job(key);j.model=True
        with r._db_lock,r.DB:
            r.DB.execute('insert into tasks values(?,?,?,?,?)',(sc,1,499,'running','research'))
            r.control.active[key]=j
        try:
            uid=int(r.kv_get('offset',500))
            r.enqueue([dict(update_id=uid,message=msg('추가 지시 내용',314))])
            with r._db_lock:
                cb_row=r.DB.execute('select cb,state from inbound where id=?',(uid,)).fetchone()
                ctrl_row=r.DB.execute('select target from controls where uid=?',(uid,)).fetchone()
            self.assertEqual(cb_row,(2,'queued'))
            self.assertEqual(ctrl_row,(1,))
        finally:
            with r._db_lock,r.DB:
                r.control.active.pop(key,None)
                r.DB.execute("update tasks set state='success' where room=? and n=?",key)
        # Original task finished before cb=2 fast lane ran -> re-queues cleanly to cb=0 with 1 tasks row
        self.assertTrue(r.dispatch_one(self.t,2,only_id=uid))
        with r._db_lock:
            cb_row2=r.DB.execute('select cb,state from inbound where id=?',(uid,)).fetchone()
            t_rows=r.DB.execute('select room,state from tasks where uid=?',(uid,)).fetchall()
            ctrl_row2=r.DB.execute('select 1 from controls where uid=?',(uid,)).fetchone()
        self.assertEqual(cb_row2,(0,'queued'))
        self.assertEqual(t_rows,[(sc,'queued')])
        self.assertIsNone(ctrl_row2)

        # Pre-existing tasks row for uid must not raise IntegrityError or duplicate rows on stale re-queue
        uid2=uid+1
        with r._db_lock,r.DB:
            r.DB.execute("insert into inbound(id,payload,cb,state) values(?,?,2,'running')",(uid2,json.dumps(dict(update_id=uid2,message=msg('후속',314)))))
            r.DB.execute('insert or replace into controls values(?,?)',(uid2,1))
            r.DB.execute('insert into tasks values(?,?,?,?,?)',(sc,99,uid2,'cancelled','research'))
        r.meter.update=uid2
        try:
            r.control.handle(self.t,msg('후속',314))
        finally:
            r.meter.update=None
        with r._db_lock:
            self.assertEqual(r.DB.execute('select count(*) from tasks where uid=?',(uid2,)).fetchone(),(1,))
            self.assertEqual(r.DB.execute('select state from inbound where id=?',(uid2,)).fetchone(),('running',))

    def test_deferred_card_late_close_and_draft_streamer_timeout(self):
        import work_card
        entered=threading.Event();release=threading.Event();late_calls=[]
        def slow_send(lbl):
            entered.set();release.wait(2);return 77
        dc=work_card.DeferredCard(slow_send,lambda m,l:True,delay_s=60,late_close_fn=lambda m,lbl:late_calls.append((m,lbl)))
        th=threading.Thread(target=dc.ensure,args=('작업중',),daemon=True);th.start()
        self.assertTrue(entered.wait(1))
        self.assertIsNone(dc.close(final_label='⚠️ 실패'))
        release.set();th.join(1)
        self.assertEqual(late_calls,[(77,'⚠️ 실패')])

        # 1-arg late_close_fn backward compatibility
        late1=[]
        dc1=work_card.DeferredCard(lambda l:88,lambda m,l:True,delay_s=60,late_close_fn=lambda m:late1.append(m))
        dc1.closed=True
        dc1._creating=False
        # Simulate slow send via lock race
        e2=threading.Event();r2=threading.Event()
        dc2=work_card.DeferredCard(lambda l:(e2.set(),r2.wait(2),89)[2],lambda m,l:True,delay_s=60,late_close_fn=lambda m:late1.append(m))
        th2=threading.Thread(target=dc2.ensure,args=('init',),daemon=True);th2.start()
        self.assertTrue(e2.wait(1));dc2.close('⚠️ 오류');r2.set();th2.join(1)
        self.assertEqual(late1,[89])

        # DraftStreamer timeout refuses edit_in_place and deletes mid only after in-flight edit finishes
        edit_entered=threading.Event();edit_release=threading.Event()
        edits=[];deleted=[];deleted_ev=threading.Event()
        def ds_edit(m,t):
            edits.append((m,t))
            if t.endswith(' ▍'):
                edit_entered.set()
                edit_release.wait(10)
            return True
        def ds_del(m):
            deleted.append(m);deleted_ev.set()
        ds=work_card.DraftStreamer(lambda t:301,ds_edit,ds_del,throttle_s=0.3,min_chars=5,async_flush=True)
        # Dead worker reference must be respawned cleanly on feed()
        dead_w=threading.Thread(target=lambda:None)
        dead_w.start();dead_w.join()
        ds._worker=dead_w
        ds.feed({'step_update':{'step_type':'agent_response','text_delta':'첫번째 프리뷰 텍스트'}})
        for _ in range(50):
            if ds.mid==301 and not ds._flushing:break
            time.sleep(.02)
        self.assertEqual(ds.mid,301)
        ds.last_flush=0
        ds.feed({'step_update':{'step_type':'agent_response','text_delta':'두번째 업데이트 텍스트'}})
        self.assertTrue(edit_entered.wait(1))
        fake_now=[0.0]
        def fake_mono():
            fake_now[0]+=6.0
            return fake_now[0]
        with patch.object(work_card.time,'monotonic',side_effect=fake_mono):
            res=ds.finalize('최종 답변')
        self.assertFalse(res)
        self.assertTrue(ds._timed_out)
        self.assertEqual(deleted,[])
        self.assertFalse(any(t=='최종 답변' for _,t in edits))
        edit_release.set()
        self.assertTrue(deleted_ev.wait(2))
        self.assertEqual(deleted,[301])

    def test_quota_sync_ttl_and_claude_session_quota(self):
        import quota_sync, quota_view
        pdir=r.DATA/'login'/'A'/'projects'/'demo'
        pdir.mkdir(parents=True,exist_ok=True)
        future=time.time()+7200
        (pdir/'sess.jsonl').write_text(
            json.dumps({'quotaLimits':{'status':'allowed','utilization':0.25,'resetsAt':future,'rateLimitType':'five_hour'}})+'\n'
        )
        self.addCleanup(lambda: __import__('shutil').rmtree(r.DATA/'login'/'A'/'projects',ignore_errors=True))
        out=quota_sync.sync(r.DATA,{'quota_providers':['claude']},'A')
        self.assertIn('claude',out)
        self.assertEqual(out['claude']['source'],'claude_session')
        self.assertGreaterEqual(out['claude']['expires_at']-out['claude']['as_of'],600)
        qtxt=quota_view.format_quota(r.DATA,{'quota_providers':['claude']},'claude','A',r.KST)
        self.assertIn('최근 세션 기준',qtxt)
        # Must remain valid at +450s (within max_age=600) instead of prematurely expiring at 300s
        with patch.object(quota_view.time,'time',return_value=out['claude']['as_of']+450):
            util=quota_view.read_quota_utilization(r.DATA,'claude','A')
            self.assertAlmostEqual(util,0.25,places=3)

if __name__=='__main__':unittest.main()
