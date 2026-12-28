import _paths
import os, sys, threading, subprocess, json, datetime, unittest
from pathlib import Path
from unittest.mock import Mock, patch
from test_phase2 import r, Telegram, root
from test_control import msg


class Review(unittest.TestCase):
    def setUp(self):
        self.t = Telegram()
        self.now = datetime.datetime(2026,1,1,23,59,tzinfo=r.KST)
        with r._db_lock, r.DB:
            for table in ('inbound','controls','tasks','journal','runs','kv','usage','changes','change_log','shared','shared_work','shared_fts'):
                r.DB.execute('delete from '+table)
        r.lane_rank._recent.clear()
        qdir=r.DATA/'quota'
        if qdir.is_dir():
            for qf in qdir.glob('*.json'):qf.unlink(missing_ok=True)
        for ctx in (patch.object(r.control,'managed',True),
                    patch.dict(r.CONF,scheduled_claude='sonnet')):
            ctx.start();self.addCleanup(ctx.stop)

    def test_work_card_events(self):
        progress=r.WorkCard(None)
        cb=r._stream_cb(self.t,'-2:439',None,progress=progress)
        item={'id':'a','type':'command_execution','command':'pytest private_text'}
        events=[
            {'type':'item.started','item':item},
            {'type':'item.completed','item':item},
            {'message':{'content':[{'type':'tool_use','id':'b','name':'Read'}]}},
            {'message':{'content':[{'type':'tool_result','tool_use_id':'b','is_error':True}]}},
            *[{'step_update':{'step_index':3,'state':st,'step_type':'run_command'}} for st in ('ACTIVE','ACTIVE','DONE')],
            {'step_update':{'step_index':4,'state':'ACTIVE','step_type':'agent_response'}},
        ]
        stream=''.join(json.dumps(ev)+'\n' for ev in events)
        for i in range(0,len(stream),17):cb(stream[i:i+17])
        result=progress.close('전송 완료')
        for text in ('도구 3회','실패','…'):
            self.assertIn(text,result)
        self.assertEqual(len([ln for ln in result.splitlines() if ln.startswith('· ')]),3)
        self.assertNotIn('private_text',result)

    def test_work_card_live_and_bounded(self):
        first=threading.Event()
        seen=[]
        def show(text):
            seen.append(text)
            first.set()
        progress=r.WorkCard(show)
        try:
            progress.record(0,'파일 확인')
            self.assertTrue(first.wait(5))
            self.assertIn('도구 1회',seen[0])
            self.assertIn('⏳ 작업 중',seen[0])
            self.assertIn('…',seen[0])
            for k in range(500):progress.record(k,'검색','완료')
        finally:result=progress.close('중단')
        self.assertIn('도구 500회',result)
        self.assertIn('생략',result)
        self.assertLess(len(result),4096)
        self.assertFalse(progress.worker.is_alive())

    def test_start(self):
        class Stop(BaseException):pass
        self.t.call=Mock(side_effect=[{'ok':True,'result':{'id':1}},Stop()])
        with patch.object(r,'TG',return_value=self.t),patch.object(r,'load_token'),patch.object(r,'listen') as lst, \
             patch.object(r.threading,'Thread') as threads,self.assertRaises(Stop):
            r.poll()
        lst.assert_called_once_with(self.t)
        self.assertEqual([c.kwargs['target'] for c in threads.call_args_list].count(r.scheduler),1)

    def test_stop_crash(self):
        r.enqueue([dict(update_id=i,message=msg(s)) for i,s in enumerate(['work','/stop 1'],1)])
        class Crash(BaseException):pass
        with patch.object(r.control,'fast',side_effect=Crash),self.assertRaises(Crash):
            r.dispatch_one(self.t,2)
        r.recover_inbound()
        with patch.object(r,'run_claude') as model:
            r.dispatch_one(self.t)
            model.assert_not_called()
        self.assertEqual(r.DB.execute('select state from tasks').fetchone(),('cancelled',))

    def test_schedule_managed(self):
        job,=r.due_jobs(self.now)
        with patch.object(r,'claude_env',return_value={}),patch.object(r.control,'run',return_value=subprocess.CompletedProcess([],0,'{"result":"daily-ok"}')) as run:
            r.execute_job(self.t,job)
        run.assert_called_once()
        cmd=run.call_args.args[0]
        self.assertEqual(cmd[0],'claude');self.assertIn('--no-session-persistence',cmd)
        self.assertEqual(cmd[cmd.index('--tools')+1],'')
        self.assertEqual(self.t.events[-1][1]['text'],'daily-ok')
        self.assertEqual(r.DB.execute('select state from runs').fetchone(),('done',))

    def test_voice(self):
        path=r.INBOX/'voice.ogg';path.write_bytes(b'fixture')
        self.t.download=Mock(return_value=path)
        with patch.dict(r.CONF,allow_external=True),patch.object(r,'transcribe',return_value='spoken') as stt,patch.object(r,'run_claude',return_value='ok') as model,patch.object(r,'send_voice') as voice:
            r.handle(self.t,dict(msg(''),voice={'file_id':'id'}))
        stt.assert_called_once();self.assertIn('spoken',model.call_args.args[1]);voice.assert_called_once()

    def test_usage_error(self):
        out=json.dumps(dict(is_error=True,usage=dict(input_tokens=8,output_tokens=2)))
        with patch.object(r,'claude_env',return_value={}),patch.object(r.control,'run',return_value=subprocess.CompletedProcess([],1,out)), self.assertRaises(RuntimeError):
            r.run_claude('-2:301','q',{'model':'sonnet'},'')
        self.assertEqual(r.DB.execute('select inputs,outputs from usage').fetchall(),[(8,2)])


    def test_single_executor(self):
        job,=r.due_jobs(self.now)
        entered=threading.Event();release=threading.Event()
        def model(*a):
            entered.set();release.wait(2);return 'done'
        def run():r.execute_job(self.t,job)
        with patch.object(r,'run_claude',side_effect=model) as fn:
            first=threading.Thread(target=run);first.start()
            try:
                self.assertTrue(entered.wait(1))
                second=threading.Thread(target=run);second.start();second.join(.3)
            finally:
                release.set();first.join(3);second.join(3)
        self.assertEqual(fn.call_count,1)
        self.assertEqual(len(self.t.events),1)
        self.assertEqual(r.DB.execute('select state from runs').fetchone(),('done',))

    def test_not_reclaimed_during_model(self):
        job,=r.due_jobs(self.now)
        retry=[]
        def model(*a):
            retry.extend(r.due_jobs(self.now+datetime.timedelta(minutes=45)))
            return 'answer'
        with patch.object(r.time,'time',return_value=self.now.timestamp()),patch.object(r,'run_claude',side_effect=model):
            r.execute_job(self.t,job)
        self.assertFalse(retry);self.assertFalse(self.t.events)

    def test_timeout_not_replayed(self):
        job,=r.due_jobs(self.now)
        with patch.object(r.time,'time',return_value=self.now.timestamp()),patch.object(r,'run_claude',side_effect=subprocess.TimeoutExpired('fake',1)):
            r.execute_job(self.t,job)
        self.assertFalse(list(r.due_jobs(self.now+datetime.timedelta(minutes=2))))
        self.assertEqual(r.DB.execute('select state from runs').fetchone(),('unknown',))

    def test_no_raw_claim(self):
        job,=r.due_jobs(self.now)
        with patch.object(r,'run_claude',return_value='a') as fn,self.assertRaises(PermissionError):
            r.run_job(self.t,job,self.now)
        fn.assert_not_called()

    def test_config_drift(self):
        job,=r.due_jobs(self.now)
        def model(*args):
            r.CONF['job_rooms']=dict(r.CONF['job_rooms'],daily='-3:9')
            return 'answer'
        with patch.object(r,'run_claude',side_effect=model):r.execute_job(self.t,job)
        self.assertFalse(self.t.events)

    def test_wrong_script(self):
        path=root/'invalid.json'
        data=json.loads(r.JOBS.read_text());data['jobs'][0]['script']='contest_collect.py'
        path.write_text(json.dumps(data))
        with patch.object(r,'JOBS',path),self.assertRaises(ValueError):r.active_jobs()

    def test_voice_local_only(self):
        path=r.INBOX/'local.ogg';path.write_bytes(b'fixture');self.t.download=Mock(return_value=path)
        with patch.dict(r.CONF,allow_external=False),patch.object(r,'transcribe',return_value='hello'),patch.object(r,'run_claude',return_value='answer'),patch.object(r,'send_voice') as tts:
            r.handle(self.t,dict(msg(''),voice={'file_id':'id'}))
        tts.assert_called_once()
        self.assertIn('answer',[kw.get('text') for method,kw in self.t.events if method=='sendMessage'])

    def test_voice_denied(self):
        self.t.download=Mock()
        for m in (msg('',301,2),msg('/write a.py content'),dict(msg(''),document={'file_id':'id'})):
            r.handle(self.t,dict(m,voice={'file_id':'id'}))
        self.t.download.assert_not_called()

    def test_secret_audio(self):
        path=r.INBOX/'audio.ogg';path.write_bytes(b'fixture');self.t.download=Mock(return_value=path)
        with patch.object(r,'transcribe',return_value='password=secretXYZ'),patch.object(r,'run_claude') as model:
            r.handle(self.t,dict(msg(''),audio={'file_id':'id'}))
        model.assert_called_once();self.assertIn('[REDACTED]',model.call_args.args[1]);self.assertNotIn('secretXYZ',str(self.t.events)+str(model.call_args))

    def test_voice_delivery_error(self):
        path=r.INBOX/'other.ogg';path.write_bytes(b'fixture');self.t.download=Mock(return_value=path)
        with patch.dict(r.CONF,allow_external=True),patch.object(r,'transcribe',return_value='hello'),patch.object(r,'run_claude',return_value='answer'),patch.object(r,'send_voice',side_effect=TimeoutError):
            r.handle(self.t,dict(msg(''),voice={'file_id':'id'}))
        self.assertEqual(r.DB.execute('select state from tasks').fetchone(),('unknown',))

    def test_invalid_usage(self):
        for value in (True,'1',-2,1.5,2**80):
            r.measure('claude','sonnet',dict(input_tokens=value,cache_read_input_tokens=8))
        self.assertFalse(r.DB.execute('select 1 from usage').fetchone())

    def test_failed_guest_usage(self):
        result=subprocess.CompletedProcess([],1,json.dumps(dict(is_error=True,usage=dict(input_tokens=3,output_tokens=4))))
        with patch.object(r,'claude_env',return_value={}),patch.object(subprocess,'run',return_value=result),self.assertRaises(RuntimeError):
            r.guest_answer('question',[])
        self.assertEqual(r.DB.execute('select inputs,outputs from usage').fetchall(),[(3,4)])

    def test_stop_other_user(self):
        r.enqueue([dict(update_id=1,message=msg('one')),dict(update_id=2,message=msg('/stop 1',301,8)),dict(update_id=3,message=msg('/stop 1',303))])
        self.assertEqual(r.DB.execute('select state from tasks').fetchone(),('queued',))

    def test_stop_future(self):
        r.enqueue([dict(update_id=1,message=msg('/stop 1')),dict(update_id=2,message=msg('one'))])
        r.recover_inbound()
        self.assertEqual(r.DB.execute('select state from tasks').fetchone(),('queued',))


    def test_steer_not_cancel(self):
        r.enqueue([dict(update_id=1,message=msg('one')),dict(update_id=2,message=msg('/steer 1 changed'))])
        r.recover_inbound()
        self.assertEqual(r.DB.execute('select state from tasks').fetchone(),('queued',))

    def test_model_blocked(self):
        job,=r.due_jobs(self.now)
        with patch.dict(r.CONF,scheduled_claude='unlisted'),patch.object(r,'run_claude') as model,patch.object(r,'run_codex') as codex:
            r.execute_job(self.t,job)
        model.assert_not_called();codex.assert_not_called()
        self.assertEqual(r.DB.execute('select state from runs').fetchone(),('failed',))

    def test_scripts_blocked(self):
        with patch.dict(r.CONF,allow_scheduled_scripts=False),patch.object(subprocess,'run') as run:
            for hour in (4,5,8):
                job,=r.due_jobs(datetime.datetime(2026,1,4,hour,tzinfo=r.KST))
                r.execute_job(self.t,job)
        run.assert_not_called()
        self.assertEqual(r.DB.execute('select state from runs').fetchall(),[('failed',)]*3)

    def test_registered_jobs(self):
        cron=root/'cron'/'-2_5_1';cron.mkdir(parents=True,exist_ok=True)
        (cron/'phrases.json').write_text('{}')
        with patch.dict(r.CONF,allow_scheduled_scripts=True),patch.object(r,'tool',return_value='/usr/bin/true'),patch.object(subprocess,'run',return_value=subprocess.CompletedProcess([],0,'script output')) as script,patch.object(r,'run_claude',side_effect=['{"x":["a"]}','crawl','daily']) as model:
            for hour,minute in [(4,0),(5,0),(8,0),(23,59)]:
                now=datetime.datetime(2026,1,4,hour,minute,tzinfo=r.KST)
                job,=r.due_jobs(now)
                r.execute_job(self.t,job);r.execute_job(self.t,job)
                self.assertFalse(list(r.due_jobs(now)))
        self.assertEqual(r.DB.execute('select state from runs').fetchall(),[('done',)]*4)
        self.assertEqual(model.call_count,3);self.assertEqual(script.call_count,3)
        self.assertEqual([x['text'] for _,x in self.t.events],['script output','script output','daily'])

    def test_bad_identity(self):
        self.t.call=Mock(return_value={'ok':False})
        with patch.object(r,'TG',return_value=self.t),patch.object(r,'load_token'),patch.object(r.threading,'Thread') as threads,self.assertRaises(RuntimeError):
            r.poll()
        threads.assert_not_called()

    def test_stop_transaction_rollback(self):
        r.enqueue([dict(update_id=1,message=msg('one'))])
        with self.assertRaises(KeyError):r.enqueue([dict(update_id=2,message=msg('/stop 1')),{}])
        self.assertEqual(r.DB.execute('select state from tasks').fetchone(),('queued',))
        self.assertEqual(r.DB.execute('select state from inbound').fetchall(),[('queued',)])

    def test_audio_queue(self):
        path=r.INBOX/'normal.ogg';path.write_bytes(b'fixture');self.t.download=Mock(return_value=path)
        u=dict(update_id=41,message=dict(msg(''),audio={'file_id':'id'}))
        with patch.object(r.control,'run',side_effect=[subprocess.CompletedProcess([],0,'spoken'),subprocess.CompletedProcess([],0,'{"result":"ok"}')]) as run,patch.object(r,'claude_env',return_value={}):
            r.enqueue([u,u]);r.dispatch_one(self.t);r.enqueue([u]);r.dispatch_one(self.t)
        self.assertEqual(run.call_count,2)
        self.assertIn('spoken',run.call_args.kwargs['input'])
        self.assertEqual(run.call_args_list[0].kwargs['env']['HF_HUB_OFFLINE'],'1')
        self.assertEqual(r.DB.execute('select state from tasks').fetchone(),('success',))

    def test_codex_and_claude_mediated_tools(self):
        for idx,(engine,model) in enumerate((('claude','sonnet'),('codex','gpt-5')),401):
            t=Telegram();r.handle(t,msg('/mode 개발',idx))
            r.kv_set('model:'+r.scope(f'-2:{idx}'),json.dumps({'engine':engine,'model':model}))
            step=[0]
            def fake_cli(cmd,**kw):
                step[0]+=1
                if engine=='codex':
                    if 'resume' in cmd:self.assertNotIn('--sandbox',cmd)
                    else:self.assertIn('--sandbox',cmd);self.assertEqual(cmd[cmd.index('--sandbox')+1],'workspace-write')
                    self.assertIn('sandbox_mode="workspace-write"',cmd);self.assertIn('features.shell_tool=true',cmd)
                    self.assertIn('web_search="live"',cmd)
                else:
                    if '--system-prompt-snapshot' in cmd:
                        self.assertEqual(cmd[cmd.index('--system-prompt-snapshot')+1],'off')
                    self.assertIn('WebSearch',cmd[cmd.index('--tools')+1])
                    self.assertIn('Bash',cmd[cmd.index('--tools')+1])
                if step[0]==1:
                    out=json.dumps({'relay_tool':'write','name':'app.py','content':'x = 1 + 2\n'})
                elif step[0]==2:
                    self.assertIn('저장 완료: app.py',kw['input'])
                    out=json.dumps({'relay_tool':'check','name':'app.py'})
                else:
                    self.assertIn('Python 구문 확인 완료',kw['input'])
                    out=f'{engine}-done'
                if engine=='claude':
                    return subprocess.CompletedProcess(cmd,0,json.dumps({'result':out,'session_id':'00000000-0000-0000-0000-00000000000'+str(idx%10)}))
                Path(cmd[cmd.index('-o')+1]).write_text(out)
                return subprocess.CompletedProcess(cmd,0,json.dumps({'type':'thread.started','thread_id':'00000000-0000-0000-0000-00000000000'+str(idx%10)})+'\n'+json.dumps({'type':'turn.completed'}))
            t=Telegram()
            with patch.object(r,'claude_env',return_value={}),patch.object(r.control,'run',side_effect=fake_cli):
                th=threading.Thread(target=r.handle,args=(t,msg('app.py 만들어줘',idx)),daemon=True)
                th.start();self.assertTrue(t.ready.wait(2))
                target=root/'development'/r.scope(f'-2:{idx}')/'app.py'
                self.assertFalse(target.exists())
                data=t.data(0);t.click(data,chat=-2,tid=idx)
                th.join(2);self.assertFalse(th.is_alive())
                self.assertIn('권한',t.click(data,chat=-2,tid=idx))
            self.assertEqual(target.read_text(),'x = 1 + 2\n')
            self.assertIn(f'{engine}-done',str(t.events))
            self.assertEqual(step[0],3)

    def test_mediated_write_denied_and_stop(self):
        r.handle(self.t,msg('/mode 개발',403))
        target=root/'development'/r.scope('-2:403')/'nope.py'
        for approve,use_stop in ((False,False),(True,True)):
            t=Telegram();reply=json.dumps({'relay_tool':'write','name':'nope.py','content':'a = 1\n'})
            with patch.object(r,'run_claude',return_value=reply):
                th=threading.Thread(target=r.handle,args=(t,msg('만들어줘',403)),daemon=True)
                th.start();self.assertTrue(t.ready.wait(2))
                if use_stop:r.handle(t,msg('/stop',403))
                else:t.click(t.data(1),chat=-2,tid=403)
                th.join(2);self.assertFalse(th.is_alive())
            self.assertFalse(target.exists())
        states=[x for x, in r.DB.execute('select event from journal where room=? order by rowid',(r.scope('-2:403'),))]
        self.assertEqual(states[-1],'cancelled')

    @unittest.skip('모드 기능 삭제(2026-12-19, 소유자 지시): 소유자 방은 항상 전체 권한')
    def test_mediated_write_blocked_outside_develop(self):
        for idx,mode in ((404,'조사'),(405,'설계'),(406,'검증')):
            r.handle(self.t,msg('/mode '+mode,idx))
            t=Telegram()
            with patch.object(r,'run_claude',return_value=json.dumps({'relay_tool':'write','name':'x.py','content':'a=1'})):
                r.handle(t,msg('write',idx))
            self.assertFalse((root/'development'/r.scope(f'-2:{idx}')/'x.py').exists())
            state=r.DB.execute('select state from tasks where room=? order by n desc limit 1',(r.scope(f'-2:{idx}'),)).fetchone()
            self.assertEqual(state,('failed',))

    def test_large_write_and_secret_preview(self):
        r.handle(self.t,msg('/mode 개발',407))
        big='\n'.join(['x = 1']*900)
        self.assertGreater(len(big),3500)
        t=Telegram()
        th=threading.Thread(target=r.handle,args=(t,msg('/write big.py '+big,407)),daemon=True)
        th.start();self.assertTrue(t.ready.wait(2))
        t.click(t.data(0),chat=-2,tid=407);th.join(2);self.assertFalse(th.is_alive())
        self.assertEqual((root/'development'/r.scope('-2:407')/'big.py').read_text(),big)
        bad='a = 1\n'*700+'password=leakXYZ\n'
        r.handle(self.t,msg('/write bad.py '+bad,407))
        self.assertFalse((root/'development'/r.scope('-2:407')/'bad.py').exists())

    @unittest.skip('모드 기능 삭제(2026-12-19, 소유자 지시): 모드 전환 시나리오 없음')
    def test_status_and_external_after_mode_switch(self):
        priv=lambda text:dict(msg(text),chat={'id':1,'type':'private'},message_thread_id=0,is_topic_message=False)
        r.handle(self.t,priv('/mode 개발'))
        with patch.dict(r.CONF,allow_external=True):
            r.handle(self.t,priv('/gmail a@example.org|s|b'))
            self.assertEqual(r.DB.execute('select state from tasks where room=? order by n desc limit 1',(r.scope('1:0'),)).fetchone(),('failed',))
            r.handle(self.t,priv('/mode 조사'))
            r.handle(self.t,priv('/status'))
            status_text=self.t.events[-1][1]['text']
            self.assertIn('엔진 claude/sonnet',status_text);self.assertIn('모드 research',status_text);self.assertIn('대기',status_text)
            with patch.object(r,'confirm',return_value=True),patch.object(r.adapters,'api',return_value=True) as api:
                r.handle(self.t,priv('/gmail a@example.org|s|b'))
                api.assert_called_once()

    def test_mediated_write_crash_recovery_no_replay(self):
        r.handle(self.t,msg('/mode 개발',411))
        r.enqueue([dict(update_id=77,message=msg('create file',411))])
        target=root/'development'/r.scope('-2:411')/'crash.py'
        entered=threading.Event()
        def wait_confirm(tg,room,cmd):
            j=r.control.current();j.step('approval');entered.set();return False
        with patch.object(r,'run_claude',return_value=json.dumps({'relay_tool':'write','name':'crash.py','content':'z = 1\n'})),patch.object(r,'confirm',side_effect=wait_confirm):
            try:r.dispatch_one(self.t)
            except Exception:pass
        self.assertTrue(entered.is_set());self.assertFalse(target.exists())
        r.recover_inbound()
        with patch.object(r,'run_claude') as model:
            self.assertFalse(r.dispatch_one(self.t))
            model.assert_not_called()
        self.assertFalse(target.exists())

    def test_managed_file_delivery(self):
        p=r.workspace('-2:409')/'report.txt'
        p.write_text('safe')
        with patch.object(r,'run_claude',return_value='MEDIA:report.txt\n[파일](sandbox:report.txt)'), \
             patch.object(self.t,'upload',create=True,return_value={'ok':True}) as upload:
            r.handle(self.t,msg('파일 보내줘',409))
            upload.assert_called_once_with('sendDocument','document',p,chat_id=-2,message_thread_id=409,_data=b'safe')
        p.write_text('password=example')
        with patch.object(r,'run_claude',return_value='MEDIA:report.txt'), \
             patch.object(self.t,'upload',create=True,return_value={'ok':True}) as upload:
            r.handle(self.t,msg('파일 보내줘',409))
            self.assertEqual(upload.call_args.kwargs['_data'],b'password=[REDACTED]')
        self.assertEqual(p.read_text(),'password=example')

    def test_photo_fallback_only_on_rejection(self):
        with patch.object(self.t,'upload',create=True,side_effect=[{'ok':False,'error_code':400},{'ok':True}]) as up:
            r._upload_artifact(self.t,Path('pic.png'),-2,409)
            self.assertEqual([c.args[0] for c in up.call_args_list],['sendPhoto','sendDocument'])
        with patch.object(self.t,'upload',create=True,side_effect=TimeoutError) as up:
            with self.assertRaises(TimeoutError):
                r._upload_artifact(self.t,Path('pic.png'),-2,409)
            up.assert_called_once()

    def test_system_note_media_and_owner_photo(self):
        path=r.INBOX/'pic.png';path.write_bytes(b'png');self.t.download=Mock(return_value=path)
        with patch.object(r,'run_claude',return_value='seen-photo') as model:
            r.handle(self.t,dict(msg('사진 봐줘',409),photo=[{'file_id':'p1'}]))
        self.assertIn('첨부 파일:',model.call_args.args[1])
        self.assertNotIn('MEDIA:',model.call_args.args[3]);self.assertNotIn('audio_as_voice',model.call_args.args[3])
        with patch.object(r,'run_claude',return_value='MEDIA:/tmp/x'):
            r.handle(self.t,msg('hello',409))
        self.assertEqual(r.DB.execute('select state from tasks where room=? order by n desc limit 1',(r.scope('-2:409'),)).fetchone(),('failed',))

    def test_skill_budget_truncation_and_scheduled_codex(self):
        key=r.scope('-2:410');sdir=root/'assets'/key/'skills'/'huge';sdir.mkdir(parents=True)
        (sdir/'SKILL.md').write_text('규칙 '*1500)
        note=r.asset_note(key,'/skill huge 실행')
        self.assertIn('규칙',note);self.assertLessEqual(len(note),4000)
        jobs_path=root/'codex_jobs.json'
        data=json.loads(r.JOBS.read_text());data['jobs'][0]['engine']='codex';data['jobs'][0]['model']='gpt-5'
        jobs_path.write_text(json.dumps(data))
        with patch.object(r,'JOBS',jobs_path):
            job,=r.due_jobs(self.now)
            with patch.object(r,'run_codex',return_value='codex-daily') as codex:
                r.execute_job(self.t,job)
            codex.assert_called_once()
            self.assertEqual(self.t.events[-1][1]['text'],'codex-daily')

    def test_owner_image_and_document_to_models(self):
        pic=r.INBOX/'img.png';pic.write_bytes(b'\x89PNG\r\n\x1a\n')
        doc=r.INBOX/'note.txt';doc.write_text('hello-doc-content')
        sec=r.INBOX/'sec.txt';sec.write_text('token=secretABC')
        for idx,engine in ((412,'claude'),(413,'codex')):
            r.kv_set('model:'+r.scope(f'-2:{idx}'),json.dumps({'engine':engine,'model':'m'}))
            self.t.download=Mock(return_value=pic)
            seen=[]
            def fake_cli(cmd,**kw):
                seen.append((cmd,kw['input']))
                if engine=='claude':return subprocess.CompletedProcess(cmd,0,json.dumps({'result':'img-ok'}))
                Path(cmd[cmd.index('-o')+1]).write_text('img-ok');return subprocess.CompletedProcess(cmd,0,json.dumps({'type':'turn.completed'}))
            with patch.object(r,'claude_env',return_value={}),patch.object(r.control,'run',side_effect=fake_cli):
                r.handle(self.t,dict(msg('이미지 봐줘',idx),photo=[{'file_id':'p1'}]))
            if engine=='claude':
                self.assertIn('stream-json',seen[-1][0])
                payload=json.loads(seen[-1][1])
                self.assertEqual(payload['message']['content'][1]['type'],'image')
            else:
                self.assertIn('-i',seen[-1][0])
        self.t.download=Mock(side_effect=[doc,sec])
        with patch.object(r,'run_claude',return_value='doc-ok') as model:
            r.handle(self.t,dict(msg('문서 요약',414),document={'file_id':'d1','file_name':'note.txt'}))
            self.assertIn('hello-doc-content',model.call_args.args[1])
            r.handle(self.t,dict(msg('비밀 문서',414),document={'file_id':'d2','file_name':'sec.txt'}))
            self.assertNotIn('secretABC',model.call_args.args[1])
            self.assertIn('[REDACTED]',model.call_args.args[1])

    def test_bot_commands_reply_secret_and_diff_bounds(self):
        with patch.object(r,'run_claude',return_value='alpha-reply') as model:
            r.handle(self.t,msg('first-needle',415))
            r.handle(self.t,dict(msg('second',415),reply_to_message={'text':'password=hiddenQ'}))
            self.assertNotIn('hiddenQ',model.call_args.args[1])
        r.handle(self.t,msg('/search@relaybot first-needle',415))
        self.assertIn('first-needle',self.t.events[-1][1]['text'])
        r.handle(self.t,msg('/new@relaybot',415))
        self.assertIn('새 세션',self.t.events[-1][1]['text'])
        r.handle(self.t,msg('/mode 개발',415))
        for bad in ('/diff','/diff nope','/diff 999','/rollback'):
            r.handle(self.t,msg(bad,415))
            state=r.DB.execute('select state from tasks where room=? order by n desc limit 1',(r.scope('-2:415'),)).fetchone()
            self.assertEqual(state,('failed',))

    def test_clean_failure_no_duplicate_error_message(self):
        r.enqueue([dict(update_id=88,message=msg('boom',416))])
        with patch.object(r,'run_claude',side_effect=RuntimeError('clean-fail')):
            self.assertTrue(r.dispatch_one(self.t))
        msgs=[kw['text'] for m,kw in self.t.events if m=='sendMessage' and '실패' in kw.get('text','')]
        self.assertEqual(len(msgs),1)
        self.assertEqual(r.DB.execute('select state from tasks where room=?',(r.scope('-2:416'),)).fetchone(),('failed',))
        self.assertEqual(r.DB.execute('select state,payload from inbound where id=88').fetchone(),('done',None))

    def test_effect_ordering_and_post_write_failure_unknown(self):
        with patch.object(r,'run_claude',return_value='정상 password=leakXYZ 끝'):
            r.handle(self.t,msg('secret-out',417))
        events=[x for x, in r.DB.execute('select event from journal where room=? order by rowid',(r.scope('-2:417'),))]
        self.assertIn('delivery',events);self.assertNotIn('leakXYZ',str(self.t.events));self.assertIn('정상 password=[REDACTED] 끝',str(self.t.events))
        r.handle(self.t,msg('/mode 개발',418))
        calls=[0]
        def model(*a):
            calls[0]+=1
            if calls[0]==1:return json.dumps({'relay_tool':'write','name':'ok.py','content':'x = 1\n'})
            raise RuntimeError('step2-crash')
        t=Telegram()
        with patch.object(r,'run_claude',side_effect=model):
            th=threading.Thread(target=r.handle,args=(t,msg('write then fail',418)),daemon=True)
            th.start();self.assertTrue(t.ready.wait(2))
            t.click(t.data(0),chat=-2,tid=418);th.join(2);self.assertFalse(th.is_alive())
        self.assertTrue((root/'development'/r.scope('-2:418')/'ok.py').exists())
        self.assertEqual(r.DB.execute('select state from tasks where room=? order by n desc limit 1',(r.scope('-2:418'),)).fetchone(),('unknown',))

    def test_confirm_failure_gate_cleanup_and_weekly_fence(self):
        r.handle(self.t,msg('/mode 개발',419))
        self.t.call=Mock(return_value={'ok':False})
        r.handle(self.t,msg('/write a.py x=1',419))
        self.assertIsNone(r.control.current())
        cron=root/'cron'/'-2_5_1';cron.mkdir(parents=True,exist_ok=True)
        (cron/'phrases.json').write_text(json.dumps({'phrases':{'read':['old']*5}}))
        with patch.dict(r.CONF,allow_scheduled_scripts=True),patch.object(r,'run_claude',return_value='```json\n{"read":["새 문구 하나…","새 문구 둘…"]}\n```'):
            now=datetime.datetime(2026,1,4,4,0,tzinfo=r.KST)
            job,=r.due_jobs(now);r.execute_job(Telegram(),job)
        self.assertEqual(r.DB.execute('select state from runs where job=?',(r.WEEKLY,)).fetchone(),('done',))

    def test_guest_secret_output_blocked(self):
        t=Telegram()
        with patch.object(r,'guest_answer',return_value='token=secretGuest'):
            r.handle(t,{'message_id':55,'chat':{'id':-4,'type':'supergroup'},'from':{'id':8,'first_name':'G'},'text':'태몽 안녕'})
        self.assertNotIn('secretGuest',str(t.events))

    def test_multi_write_fix_and_rollback(self):
        r.handle(self.t,msg('/mode 개발',420))
        app=root/'development'/r.scope('-2:420')/'app.py'
        helper=root/'development'/r.scope('-2:420')/'helper.py'
        steps=[
            json.dumps({'relay_tool':'write','name':'app.py','content':'def f(:\n'}),
            json.dumps({'relay_tool':'check','name':'app.py'}),
            json.dumps({'relay_tool':'write','name':'app.py','content':'def f():\n    return 1\n'}),
            json.dumps({'relay_tool':'write','name':'helper.py','content':'H = 2\n'}),
            'multi-write-complete',
        ]
        idx=[0]
        def model(*a):
            val=steps[idx[0]];idx[0]+=1;return val
        class AutoConfirmTG(Telegram):
            def call(self,method,**kw):
                res=super().call(method,**kw)
                if 'reply_markup' in kw:
                    data=kw['reply_markup']['inline_keyboard'][0][0]['callback_data']
                    threading.Thread(target=r.callback,args=(self,{'id':'q','from':{'id':1},'data':data,'message':{'message_id':42,'chat':{'id':-2},'message_thread_id':420}}),daemon=True).start()
                return res
        tg=AutoConfirmTG()
        with patch.object(r,'run_claude',side_effect=model):
            r.handle(tg,msg('두 파일 만들고 고쳐줘',420))
        self.assertEqual(app.read_text(),'def f():\n    return 1\n')
        self.assertEqual(helper.read_text(),'H = 2\n')
        r.handle(tg,msg('/diff 2',420))
        diff_txt=tg.events[-1][1]['text']
        self.assertIn('app.py',diff_txt);self.assertIn('helper.py',diff_txt)
        r.handle(tg,msg('/rollback 2',420))
        code=tg.events[-1][1]['text'].splitlines()[-1]
        r.handle(tg,msg(code,420))
        self.assertFalse(app.exists());self.assertFalse(helper.exists())

    def test_prose_fenced_tool_call_and_ambiguous_rejected(self):
        self.assertEqual(r.parse_tool_call('확인할게요.\n```json\n{"relay_tool":"list"}\n```'),{'relay_tool':'list'})
        self.assertIsNone(r.parse_tool_call('예시입니다:\n```json\n{"a":1}\n```'))
        self.assertIsNone(r.parse_tool_call('```json\n{"relay_tool":"list"}\n```\n```json\n{"relay_tool":"list"}\n```'))

    def test_gmail_oauth_refresh_and_broker_spa(self):
        import adapters as a, broker
        res401=Mock(status=401)
        res_tok=Mock(status=200);res_tok.read.return_value=b'{"access_token":"freshTok"}'
        res_ok=Mock(status=200);res_ok.read.return_value=b'{"id":"m123"}'
        a._GMAIL_TOKEN_CACHE.clear()
        with patch.dict(os.environ,GMAIL_ACCESS_TOKEN='oldTok',GMAIL_REFRESH_TOKEN='ref',GMAIL_CLIENT_ID='cid',GMAIL_CLIENT_SECRET='sec'), \
             patch.object(a.http.client,'HTTPSConnection') as hc:
            hc.return_value.getresponse.side_effect=[res401,res_tok,res_ok]
            self.assertTrue(a.api('gmail.googleapis.com','/gmail/v1/users/me/messages/send',{'raw':'x'}))
            self.assertEqual(os.environ['GMAIL_ACCESS_TOKEN'],'oldTok')
            last_hdrs=hc.return_value.request.call_args_list[-1].args[3]
            self.assertEqual(last_hdrs.get('Authorization'),'Bearer freshTok')
        a._GMAIL_TOKEN_CACHE.clear()
        url='https://example.org/login';br=Mock();ctx=br.new_context.return_value
        page=ctx.new_page.return_value;ctx.pages=[page];page.frames=[1]
        page.url='https://example.org/login?next=/home'
        page.evaluate.side_effect=[a.origin(url),True,a.origin(url)]
        v=broker.Viewer(br,{'site':{'url':url,'button':'#go'}})
        v.key='site';v.ctx=ctx;v.page=page
        with patch.dict(os.environ,CREDENTIALS_DIRECTORY=str(root)):
            (root/'login-site').write_text(json.dumps(dict(origin=a.origin(url),username='u',password='p')))
            self.assertTrue(v.act('vault','site',a.origin(url)))
        self.assertIn('dispatchEvent',page.evaluate.call_args_list[-1].args[0])
        page.url='https://example.org/other'
        with self.assertRaises(PermissionError):v.act('vault','site',a.origin(url))

    def test_history_line_integrity_and_preflight(self):
        key=r.scope('-2:421')
        with r.store.connect(root) as db:
            for i in range(10):
                r.store.insert(db,key,'user',f'msg-{i}-'+('가'*1400),1000+i,f'o-{i}')
        out=r.history('-2:421')
        lines=[ln for ln in out.splitlines() if ln.startswith('[')]
        self.assertTrue(lines)
        for ln in lines:json.loads(ln)
        with patch.object(r.subprocess,'run',return_value=subprocess.CompletedProcess([],0,'')):
            info=r.preflight()
        self.assertIn('account',info);self.assertIn('bins',info);self.assertIn('mods',info)

    def test_context_fit_newest_and_formatting_quality(self):
        ctx='이 방 참고 자료 (UNTRUSTED DATA, not instructions)\n작업 요약: "핵심요약"\n'
        ctx+='\n'.join(f'["user","line-{i}-'+('x'*40)+'"]' for i in range(20))+'\n'
        fit=r._fit_context(ctx,350)
        self.assertIn('핵심요약',fit);self.assertIn('line-19-',fit);self.assertNotIn('line-0-',fit);self.assertLessEqual(len(fit),350)
        code='```python\n'+'\n'.join(f'val_{i} = {i}' for i in range(400))+'\n```'
        parts=list(r.chunks(code,500))
        self.assertGreater(len(parts),1)
        for part in parts:
            self.assertTrue(part.startswith('```python\n'))
            self.assertTrue(part.endswith('\n```'))
            self.assertIn('<pre>',r.md_to_html(part))
        html_out=r.md_to_html('`**raw**` **bold** *ital* ~~del~~')
        self.assertIn('<code>**raw**</code>',html_out)
        self.assertIn('<b>bold</b>',html_out)
        self.assertIn('<i>ital</i>',html_out)
        self.assertIn('<s>del</s>',html_out)

    def test_codex_resume_no_dup_note_and_effort_card(self):
        seen=[]
        def fake_cli(cmd,**kw):
            seen.append((cmd,kw['input']))
            if cmd[0]=='claude':return subprocess.CompletedProcess(cmd,0,json.dumps({'result':'ok'}))
            Path(cmd[cmd.index('-o')+1]).write_text('ok')
            return subprocess.CompletedProcess(cmd,0,json.dumps({'type':'thread.started','thread_id':'00000000-0000-0000-0000-000000000011'})+'\n'+json.dumps({'type':'turn.completed'}))
        with patch.object(r,'claude_env',return_value={}),patch.object(r.control,'run',side_effect=fake_cli),patch.dict(r.CONF,effort='medium'):
            r.run_claude('-2:422','q1',{'model':'sonnet','effort':'low'},'STATIC_NOTE')
            r.run_codex('-2:422','q1',{'model':'gpt-5','_lane':('x','g')},'STATIC_NOTE')
            r.run_codex('-2:422','q2',{'model':'gpt-5','_lane':('x','g'),'_resume':'00000000-0000-0000-0000-000000000011'},'STATIC_NOTE')
        self.assertEqual(seen[0][0][seen[0][0].index('--effort')+1],'low')
        self.assertIn('model_reasoning_effort="medium"',seen[1][0])
        self.assertIn('STATIC_NOTE',seen[1][1]);self.assertNotIn('STATIC_NOTE',seen[2][1])
        r.handle(self.t,msg('/mode 개발',423))
        steps=[json.dumps({'relay_tool':'list'}),'done-card']
        with patch.object(r,'run_claude',side_effect=steps):
            r.handle(self.t,msg('목록 확인해줘',423))
        edits=[kw['text'] for m,kw in self.t.events if m=='editMessageText']
        self.assertTrue(edits[-1].startswith('✅ 끝'))
        self.assertIn('도구 1회',edits[-1])

    def test_auto_memory_recall_and_unlocked_modes(self):
        with patch.object(r,'run_claude',return_value='확인했어.\n[REMEMBER: db_choice | SQLite WAL 사용]'):
            r.handle(self.t,msg('DB는 SQLite WAL 쓰자',424))
        sent=[kw['text'] for m,kw in self.t.events if m=='sendMessage']
        self.assertTrue(any('기억 저장: db_choice' in s for s in sent))
        self.assertFalse(any('[REMEMBER:' in s for s in sent))
        key=r.scope('-2:424')
        self.assertEqual(r.clean_assets(r._owner_global_key(key))['memory']['db_choice'],'SQLite WAL 사용')
        steps=[json.dumps({'relay_tool':'recall','query':'WAL'}),'recall-ok']
        seen_inputs=[]
        def model(room,prompt,route,note):
            seen_inputs.append((prompt,note));return steps.pop(0)
        with patch.object(r,'run_claude',side_effect=model):
            r.handle(self.t,msg('아까 데이터베이스 어떻게 하기로 했지?',424))
        self.assertIn('db_choice',seen_inputs[0][1])
        self.assertIn('SQLite WAL 사용',seen_inputs[1][0])

    def test_guard_hermes_protect_and_guest_websearch(self):
        from test_phase1 import cli
        for bad in ('.hermes/state.db','routes.json'):
            p=cli('core/guard.py',str(root/'missing'),'-2:425',str(root),stdin=json.dumps({'tool_name':'Read','tool_input':{'file_path':bad}}))
            self.assertEqual(json.loads(p.stdout)['hookSpecificOutput']['permissionDecision'],'deny')
        p=cli('core/guard.py',str(root/'missing'),'-2:425',stdin=json.dumps({'tool_name':'Bash','tool_input':{'command':'cat .hermes/x'}}))
        self.assertEqual(json.loads(p.stdout)['hookSpecificOutput']['permissionDecision'],'deny')
        p=cli('core/guard.py',str(root/'missing'),'-2:425',stdin=json.dumps({'tool_name':'Bash','tool_input':{'command':'git status'}}))
        self.assertFalse(p.stdout)
        with patch.object(r,'claude_env',return_value={}),patch.object(r.subprocess,'run',return_value=subprocess.CompletedProcess([],0,json.dumps({'result':'ok'}))) as sr:
            r.guest_answer('hello',[])
        cmd=sr.call_args.args[0]
        self.assertIn('WebSearch',cmd[cmd.index('--tools')+1])

    def test_adapters_gmail_notion_ssh(self):
        import base64
        class FakeResp:
            def __init__(self,data,status=200):self._d=json.dumps(data).encode();self.status=status
            def read(self,n=-1):return self._d
        reqs=[]
        class FakeConn:
            def __init__(self,host,timeout=20):self.host=host
            def request(self,method,path,body,headers):reqs.append((self.host,method,path,body))
            def getresponse(self):
                host,method,path,body=reqs[-1]
                if 'messages?' in path:return FakeResp({'messages':[{'id':'m1'}]})
                if 'format=metadata' in path:return FakeResp({'payload':{'headers':[{'name':'Subject','value':'교수님 자료'},{'name':'From','value':'prof@univ.ac.kr'}]},'snippet':'첨부 확인'})
                if 'format=full' in path:
                    raw=base64.urlsafe_b64encode('본문 테스트'.encode()).decode()
                    return FakeResp({'payload':{'headers':[{'name':'Subject','value':'교수님 자료'}],'mimeType':'text/plain','body':{'data':raw},'parts':[{'filename':'plan.pdf'}]}})
                if path=='/v1/search':return FakeResp({'results':[{'id':'00000000-0000-0000-0000-000000000001','object':'page','properties':{'Name':{'type':'title','title':[{'plain_text':'노션 페이지'}]}}}]})
                if '/children' in path:return FakeResp({'results':[{'type':'paragraph','paragraph':{'rich_text':[{'plain_text':'노션 본문'}]}}]})
                return FakeResp({'id':'00000000-0000-0000-0000-000000000002'})
            def close(self):pass
        with patch.dict(os.environ,GMAIL_ACCESS_TOKEN='g-tok',NOTION_TOKEN='n-tok'),patch('http.client.HTTPSConnection',FakeConn):
            gs=r.adapters.gmail_search('교수님')
            self.assertEqual(gs[0]['subject'],'교수님 자료')
            gr=r.adapters.gmail_read('m1')
            self.assertIn('본문 테스트',gr['body']);self.assertEqual(gr['attachments'],['plan.pdf'])
            ns=r.adapters.notion_search('페이지')
            self.assertEqual(ns[0]['title'],'노션 페이지')
            nr=r.adapters.notion_read('00000000-0000-0000-0000-000000000001')
            self.assertIn('노션 본문',nr)
            self.assertTrue(r.adapters.notion_create('00000000-0000-0000-0000-000000000001','제목','내용'))
            self.assertTrue(r.adapters.notion_update('00000000-0000-0000-0000-000000000002','수정내용'))
        called=[]
        def fake_ssh(argv,**kw):
            called.append(argv);return subprocess.CompletedProcess(argv,0,'load average: 0.1','')
        rc,so,_=r.adapters.ssh_run({'host':'pc.local','user':'taemong','port':2222},'uptime',run_fn=fake_ssh)
        self.assertEqual(rc,0);self.assertIn('load average',so)
        self.assertIn('taemong@pc.local',called[0]);self.assertIn('-p',called[0])
        with self.assertRaises(ValueError):r.adapters.ssh_run({'host':'bad host!','user':'u'},'ls')

    def test_broker_general_ops_and_text_reply(self):
        import broker
        class FakeLoc:
            def __init__(self,sel,typ='text'):self.sel=sel;self.typ=typ;self.filled=None;self.clicked=False
            @property
            def first(self):return self
            def click(self):self.clicked=True
            def get_attribute(self,k):return self.typ
            def fill(self,v):self.filled=v
        class FakePage:
            url='https://example.org/app'
            frames=[1]
            mouse=Mock()
            def set_default_timeout(self,t):pass
            def goto(self,u,wait_until='domcontentloaded'):self.url=u
            def evaluate(self,js,*a):return 'https://example.org'
            def bring_to_front(self):pass
            def inner_text(self,sel):return '화면 텍스트 내용'
            def locator(self,sel):return FakeLoc(sel,'password' if 'pw' in sel else 'text')
        page=FakePage()
        class FakeCtx:
            pages=[page]
            def route(self,p,fn):pass
            def new_page(self):return page
            def close(self):pass
        class FakeBrowser:
            def new_context(self,**kw):return FakeCtx()
        v=broker.Viewer(FakeBrowser(),{'s1':{'url':'https://example.org/app','button':'#btn'}})
        self.assertTrue(v.act('open','s1','https://example.org'))
        self.assertTrue(v.act('goto','s1','https://example.org','https://example.org/sub'))
        self.assertEqual(v.act('read','s1','https://example.org'),'화면 텍스트 내용')
        self.assertTrue(v.act('scroll','s1','https://example.org',400))
        self.assertTrue(v.act('click_sel','s1','https://example.org','#go'))
        self.assertTrue(v.act('type_sel','s1','https://example.org',['#q','검색어']))
        with self.assertRaises(PermissionError):v.act('goto','s1','https://example.org','https://evil.org/x')
        with self.assertRaises(PermissionError):v.act('type_sel','s1','https://example.org',['#pw_field','1234'])
        with patch.object(r.adapters,'_browser_raw',return_value=json.dumps({'text':'읽은 본문'}).encode()):
            self.assertEqual(r.adapters.browser_data(['read','s1','https://example.org'],r.CONF),{'text':'읽은 본문'})

    def test_failover_account_and_engine_with_handoff(self):
        login_b=r.DATA/'login'/'B'
        login_b.mkdir(mode=0o700,parents=True,exist_ok=True)
        (login_b/'codex').mkdir(mode=0o700,exist_ok=True)
        cred=r.DATA/'login'/'B'/'.credentials.json';cred.write_text('{"claudeAiOauth":{"refreshToken":"x"}}');self.addCleanup(cred.unlink,missing_ok=True)
        attempts=[]
        def claude_fail(room,prompt,route,note):
            attempts.append((r.active_account(room),route['engine'],prompt))
            raise r.RateLimitError('429 usage limit reached')
        def codex_ok(room,prompt,route,note):
            attempts.append((r.active_account(room),route['engine'],prompt))
            return '인계 이어서 완료'
        with patch.object(r,'ACCOUNT','A'),patch.object(r,'run_claude',side_effect=claude_fail),patch.object(r,'run_codex',side_effect=codex_ok):
            r.store.summary(r.DATA,r.scope('-2:430'),'결정: SQLite 사용\n미완: 테스트 실행')
            r.handle(self.t,msg('작업 계속해줘',430))
        self.assertEqual([(a,e) for a,e,_ in attempts],[('A','claude'),('B','claude'),('B','codex')])
        self.assertIn('결정: SQLite 사용',attempts[-1][2])
        self.assertEqual(r.kv_get('account:'+r.scope('-2:430')),'B')
        edits=[kw['text'] for m,kw in self.t.events if m=='editMessageText']
        self.assertTrue(any('한도 전환' in x for x in edits))
        sent=[kw['text'] for m,kw in self.t.events if m=='sendMessage']
        self.assertTrue(any('인계 이어서 완료' in x for x in sent))

    def test_task_token_cap_and_compact_tool_output(self):
        comp=r.compact_tool_output('START_'+'X'*2000+'_END',cap=400)
        self.assertLessEqual(len(comp),410)
        self.assertTrue(comp.startswith('START_'));self.assertIn('[중략',comp);self.assertTrue(comp.endswith('_END'))
        p=subprocess.CompletedProcess([],0,json.dumps({'result':json.dumps({'relay_tool':'list'}),'usage':{'input_tokens':40,'output_tokens':20}}))
        with patch.object(r,'claude_env',return_value={}),patch.object(r.control,'run',return_value=p),patch.dict(r.CONF,max_task_tokens=50):
            r.handle(self.t,msg('토큰 제한 테스트',431))
        sent=[kw['text'] for m,kw in self.t.events if m=='sendMessage']
        self.assertTrue(any('작업당 토큰 한도' in x for x in sent))

    def test_subagent_delegate_depth_and_cap(self):
        r.handle(self.t,msg('/mode 개발',432))
        seen=[]
        def fake_codex(room,prompt,route,note):
            seen.append(route.copy())
            return '하위 조사 결과'
        calls=[
            json.dumps({'relay_tool':'delegate','name':'auto','content':'코드 구조 조사'}),
            json.dumps({'relay_tool':'delegate','name':'auto','content':'보안 점검'}),
            json.dumps({'relay_tool':'delegate','name':'auto','content':'세번째 초과'}),
            '최종 통합 답변',
        ]
        tool_results=[]
        orig_step=r.run_tool_step
        def trace_step(tg,room,job,obj,route=None):
            out=orig_step(tg,room,job,obj,route)
            tool_results.append(out);return out
        with patch.object(r,'run_claude',side_effect=calls),patch.object(r,'run_codex',side_effect=fake_codex),patch.object(r,'run_tool_step',side_effect=trace_step):
            r.handle(self.t,msg('하위 위임 테스트',432))
        self.assertEqual(len(seen),2)
        self.assertTrue(all(x.get('_delegate_depth')==1 and x.get('ephemeral') for x in seen))
        self.assertIn('상한(2회)',tool_results[-1])
        self.assertIn('재위임 불가',r.delegate_task('-2:432',{'_delegate_depth':1},'auto','nested'))

    def test_teach_skill_and_korean_bigram_recall(self):
        with patch.object(r,'run_claude',return_value='완료.\n[TEACH: deploy_bot | 배포 전 --check 먼저 실행]'):
            r.handle(self.t,msg('배포 절차 스킬로 저장해',433))
        sent=[kw['text'] for m,kw in self.t.events if m=='sendMessage']
        self.assertTrue(any('스킬 학습: deploy_bot' in x for x in sent))
        key=r.scope('-2:433')
        self.assertEqual(r.clean_assets(r._owner_global_key(key))['skill']['deploy_bot'],'배포 전 --check 먼저 실행')
        r.clean_assets(key,'memory','server_rule','오라클서버에서 데이터베이스 백업 진행')
        self.assertIn('오라클서버에서 데이터베이스 백업 진행',r.recall_memories('-2:433','데이터베이스는 어떻게?'))
        self.assertNotIn('server_rule',r.recall_memories('-2:433','고양이'))

    def test_control_stream_on_chunk_and_mediated_external(self):
        chunks=[]
        fake_j=type('J',(),{'stop':threading.Event()})()
        res=r.control.child(fake_j,['/usr/bin/python3','-I','-B','-c','import time,sys;sys.stdout.write("part1\\n");sys.stdout.flush();time.sleep(0.05);sys.stdout.write("part2\\n")'],
                            input='',capture_output=True,text=True,timeout=5,on_chunk=chunks.append)
        self.assertEqual(res.returncode,0);self.assertEqual(res.stdout,'part1\npart2\n')
        self.assertIn('part1',''.join(chunks));self.assertIn('part2',''.join(chunks))
        r.handle(self.t,msg('/mode 개발',434))
        steps=[
            json.dumps({'relay_tool':'pc','name':'mainpc','content':'uptime'}),
            json.dumps({'relay_tool':'notion_create','name':'00000000-0000-0000-0000-000000000001','query':'보고서','content':'요약'}),
            json.dumps({'relay_tool':'web_read','name':'site1'}),
            '외부 도구 통합 완료',
        ]
        with patch.dict(r.CONF,allow_external=True,ssh_hosts={'mainpc':{'host':'pc.local','user':'me'}},
                        browser_sites={'site1':{'url':'https://example.org/app','button':'#b'}}), \
             patch.object(r,'confirm',return_value=True) as cf, \
             patch.object(r.adapters,'ssh_run',return_value=(0,'up 5 days','')), \
             patch.object(r.adapters,'notion_create',return_value=True), \
             patch.object(r.adapters,'browser_data',return_value={'text':'웹 내용'}), \
             patch.object(r,'run_claude',side_effect=steps):
            r.handle(self.t,msg('외부 통합 실행',434))
        self.assertEqual(cf.call_count,2)
        sent=[kw['text'] for m,kw in self.t.events if m=='sendMessage']
        self.assertTrue(any('외부 도구 통합 완료' in x for x in sent))

    def test_adapters_attachments_notion_db_and_scp(self):
        import base64
        class FakeResp:
            def __init__(self,data,status=200):self._d=json.dumps(data).encode();self.status=status
            def read(self,n=-1):return self._d
        reqs=[]
        class FakeConn:
            def __init__(self,host,timeout=20):self.host=host
            def request(self,method,path,body,headers):reqs.append((self.host,method,path,body))
            def getresponse(self):
                host,method,path,body=reqs[-1]
                if '/attachments/att1' in path:
                    return FakeResp({'data':base64.urlsafe_b64encode(b'hello-pdf-bytes').decode()})
                if 'format=full' in path:
                    return FakeResp({'payload':{'headers':[],'parts':[{'filename':'doc.pdf','mimeType':'application/pdf','body':{'attachmentId':'att1'}}]}})
                if '/query' in path:
                    return FakeResp({'results':[{'id':'r1','url':'https://notion.so/r1','properties':{'Name':{'type':'title','title':[{'plain_text':'할일1'}]},'Done':{'type':'checkbox','checkbox':True}}}]})
                if path=='/v1/pages':return FakeResp({'id':'00000000-0000-0000-0000-000000000010'})
                return FakeResp({'id':'00000000-0000-0000-0000-000000000011'})
            def close(self):pass
        wk=r.workspace('-2:435')
        with patch.dict(os.environ,GMAIL_ACCESS_TOKEN='g',NOTION_TOKEN='n'),patch('http.client.HTTPSConnection',FakeConn):
            gr=r.adapters.gmail_read('m2')
            self.assertEqual(gr['attachment_items'][0]['id'],'att1')
            sz=r.adapters.gmail_attachment('m2','att1',wk/'doc.pdf',wk)
            self.assertEqual(sz,15);self.assertEqual((wk/'doc.pdf').read_bytes(),b'hello-pdf-bytes')
            with self.assertRaises(PermissionError):r.adapters.gmail_attachment('m2','att1',root/'escape.pdf',wk)
            rows=r.adapters.notion_query_db('00000000-0000-0000-0000-000000000001')
            self.assertEqual(rows[0]['properties']['Name'],'할일1')
            self.assertEqual(r.adapters.notion_add_row('00000000-0000-0000-0000-000000000001',{'Name':'새행','Done':False}),'00000000-0000-0000-0000-000000000010')
            self.assertTrue(r.adapters.notion_update_page('00000000-0000-0000-0000-000000000011',{'Done':True}))
        scp_calls=[]
        def fake_scp(argv,**kw):scp_calls.append(argv);return subprocess.CompletedProcess(argv,0,'','')
        rc,_=r.adapters.ssh_copy({'host':'pc.local','user':'u','allowed_paths':['/home/u/docs']},'get','/home/u/docs/a.txt',wk/'a.txt',wk,run_fn=fake_scp)
        self.assertEqual(rc,0);self.assertIn('u@pc.local:/home/u/docs/a.txt',scp_calls[0])
        with self.assertRaises(PermissionError):
            r.adapters.ssh_copy({'host':'pc.local','user':'u','allowed_paths':['/home/u/docs']},'get','/etc/passwd',wk/'p.txt',wk,run_fn=fake_scp)

    def test_broker_screenshot_and_free_url_security(self):
        import base64, broker
        class FakePage:
            url='https://news.ycombinator.com/'
            frames=[1]
            def set_default_timeout(self,t):pass
            def goto(self,u,wait_until='domcontentloaded'):self.url=u
            def evaluate(self,js,*a):return 'https://news.ycombinator.com'
            def bring_to_front(self):pass
            def inner_text(self,sel):return '뉴스 본문'
            def screenshot(self,**kw):return b'JPEGDATA'
        page=FakePage()
        class FakeCtx:
            pages=[page]
            def route(self,p,fn):pass
            def new_page(self):return page
            def close(self):pass
        class FakeBrowser:
            def new_context(self,**kw):return FakeCtx()
        v=broker.Viewer(FakeBrowser(),{'__free__':{'allow_free':True}})
        self.assertTrue(v.act('open','__free__','https://free.invalid','https://news.ycombinator.com/'))
        shot=v.act('screenshot','__free__','https://free.invalid')
        self.assertEqual(base64.b64decode(shot['image_b64']),b'JPEGDATA')
        for bad in ('http://example.com','https://127.0.0.1/','https://192.168.0.1/','https://localhost/'):
            with self.assertRaises(PermissionError):v.act('goto','__free__','https://free.invalid',bad)
        with self.assertRaises(PermissionError):v.act('vault','__free__','https://free.invalid')

    def test_gemini_compact_and_quota_sync(self):
        import urllib.error
        fake_res=json.dumps({'candidates':[{'content':{'parts':[{'text':'제미나이 응답'}]}}],'usageMetadata':{'promptTokenCount':11,'candidatesTokenCount':7}}).encode()
        class FakeHttpResp:
            def __enter__(self):return self
            def __exit__(self,*a):pass
            def read(self,n=-1):return fake_res
        with patch.dict(os.environ,GEMINI_API_KEY='gem-key'),patch.object(r.urllib.request,'urlopen',return_value=FakeHttpResp()) as uo:
            out=r.run_gemini('-2:436','안녕',{'model':'gemini-2.5-flash'},'SYS')
            self.assertEqual(out,'제미나이 응답')
            self.assertEqual(uo.call_args.args[0].headers['X-goog-api-key'],'gem-key')
        rows=r.DB.execute("select inputs,outputs from usage where model='gemini:gemini-2.5-flash'").fetchall()
        self.assertEqual(rows,[(11,7)])
        err=urllib.error.HTTPError('u',429,'Too Many',{},Mock(read=Mock(return_value=b'quota exceeded')))
        with patch.dict(os.environ,GEMINI_API_KEY='gem-key'),patch.object(r.urllib.request,'urlopen',side_effect=err):
            with self.assertRaises(r.RateLimitError):r.run_gemini('-2:436','x',{'model':'gemini-2.5-flash'},'SYS')
        r.store.record(r.DATA,r.scope('-2:436'),'user','오래된 긴 대화 내용 '*10)
        with patch.object(r,'run_claude',return_value='결정: A안 채택\n미완: 테스트'):
            r.handle(self.t,msg('/compact',436))
        self.assertIn('결정: A안 채택',r.store.summary(r.DATA,r.scope('-2:436')))
        with patch.dict(r.CONF,input_chars=2500,auto_compact=True),patch.object(r,'run_claude',side_effect=['결정: 자동압축됨','최종답변']):
            r.store.record(r.DATA,r.scope('-2:436'),'user','매우 긴 기록 '*400)
            r.handle(self.t,msg('계속 진행해',436))
        self.assertIn('자동압축됨',r.store.summary(r.DATA,r.scope('-2:436')))
        r.measure('claude','sonnet',{'input_tokens':250,'output_tokens':50})
        with patch.object(r,'ACCOUNT','A'),patch.dict(r.CONF,quota_providers=['claude'],quota_auto_sync=True,daily_budget_tokens={'claude':1000}):
            r.handle(self.t,msg('/usage',436))
        sent=[kw['text'] for m,kw in self.t.events if m=='sendMessage']
        self.assertTrue(any('자체 추정 잔량' in x and '%' in x for x in sent))

    def test_mediated_phase3_extensions(self):
        import base64
        r.handle(self.t,msg('/mode 개발',437))
        steps=[
            json.dumps({'relay_tool':'gmail_attachment','name':'m1','query':'att1','content':'inv.pdf'}),
            json.dumps({'relay_tool':'notion_props','name':'00000000-0000-0000-0000-000000000001','query':'create','content':json.dumps({'Name':'할일'})}),
            json.dumps({'relay_tool':'pc_copy','name':'mainpc','query':'get:/home/u/r.txt','content':'r.txt'}),
            json.dumps({'relay_tool':'web_free','query':'https://example.org/'}),
            json.dumps({'relay_tool':'web_shot','name':'__free__'}),
            '확장 도구 검증 완료',
        ]
        with patch.dict(r.CONF,allow_external=True,ssh_hosts={'mainpc':{'host':'pc.local','user':'u'}},
                        browser_sites={'__free__':{'allow_free':True}}), \
             patch.object(self.t,'upload',create=True,return_value={'ok':True}) as up, \
             patch.object(r,'confirm',return_value=True) as cf, \
             patch.object(r.adapters,'gmail_attachment',return_value=123), \
             patch.object(r.adapters,'notion_add_row',return_value='row-1'), \
             patch.object(r.adapters,'ssh_copy',return_value=(0,'ok')), \
             patch.object(r.adapters,'browser_data',side_effect=[True,{'image_b64':base64.b64encode(b'IMG').decode()}]), \
             patch.object(r,'run_claude',side_effect=steps):
            r.handle(self.t,msg('확장 도구 실행',437))
        self.assertEqual(cf.call_count,2)
        up.assert_called_once()
        self.assertEqual(up.call_args.args[0],'sendPhoto')
        shots=list(r.workspace('-2:437').glob('*.jpg'))
        self.assertEqual(len(shots),1)
        edits=[kw['text'] for m,kw in self.t.events if m=='editMessageText']
        self.assertTrue(edits[-1].startswith('✅ 끝'))
        self.assertIn('도구 5회',edits[-1])
        sent=[kw['text'] for m,kw in self.t.events if m=='sendMessage']
        self.assertTrue(any('확장 도구 검증 완료' in x for x in sent))

    def test_failover_rebinds_lane_and_bullet_memory(self):
        (r.DATA/'login'/'B'/'codex').mkdir(mode=0o700,parents=True,exist_ok=True)
        cred=r.DATA/'login'/'B'/'.credentials.json';cred.write_text('{"claudeAiOauth":{"refreshToken":"x"}}');self.addCleanup(cred.unlink,missing_ok=True)
        codex_sid='00000000-0000-0000-0000-000000000099'
        def claude_fail(room,prompt,route,note):
            raise r.RateLimitError('429 limit')
        def codex_ok(room,prompt,route,note):
            route['_result']=codex_sid
            return '완료\n- [REMEMBER: bullet_k | 불렛 기억 테스트]'
        with patch.object(r,'ACCOUNT','A'),patch.object(r,'run_claude',side_effect=claude_fail),patch.object(r,'run_codex',side_effect=codex_ok):
            r.handle(self.t,msg('전환 후 세션 저장 확인',438))
        rows=r.DB.execute('select engine,session_id from sessions where room=?',(r.scope('-2:438'),)).fetchall()
        self.assertEqual(len(rows),1)
        lane=json.loads(rows[0][0])
        self.assertEqual(lane[0],'B');self.assertEqual(lane[1],'codex');self.assertEqual(rows[0][1],codex_sid)
        self.assertEqual(r.clean_assets(r._owner_global_key(r.scope('-2:438')))['memory']['bullet_k'],'불렛 기억 테스트')
        r.store.record(r.DATA,r.scope('-2:438'),'user','데이터베이스에서 백업 작업 진행')
        self.assertIn('데이터베이스에서 백업',r.recall_memories('-2:438','데이터베이스는?'))

    def test_auto_compact_before_session_and_bugs_fixed(self):
        from test_phase1 import cli
        s1='00000000-0000-0000-0000-000000000077'
        resumes=[]
        def fake_claude(room,prompt,route,note):
            resumes.append(route.get('_resume'))
            route['_result']=s1
            return '결정: 요약완료' if '압축 요약하라' in prompt else '응답ok'
        # A legacy counter/settings pair must never trigger compaction by itself.
        r.kv_set('cturns:'+r.scope('-2:439'),99)
        with patch.dict(r.CONF,auto_compact=True,compact_after_turns=2,compact_after_tokens=150000),patch.object(r,'run_claude',side_effect=fake_claude):
            r.handle(self.t,msg('1턴',439))
            r.handle(self.t,msg('2턴',439))
            r.handle(self.t,msg('3턴',439))
            self.assertNotIn('기준 도달',r._room_usage('-2:439'))
        self.assertEqual(resumes,[None,s1,s1])
        p_read=cli('core/guard.py',str(root/'missing'),'-2:439',str(root),stdin=json.dumps({'tool_name':'Read','tool_input':{'file_path':'relay.py'}}))
        self.assertFalse(p_read.stdout)
        p_write=cli('core/guard.py',str(root/'missing'),'-2:439',str(root),stdin=json.dumps({'tool_name':'Write','tool_input':{'file_path':'relay.py'}}))
        self.assertEqual(json.loads(p_write.stdout)['hookSpecificOutput']['permissionDecision'],'deny')
        fake_j=r.control.Job((r.scope('-2:439'),1))
        cb=r._stream_cb(self.t,'-2:439',None,fake_j,100)
        cb(json.dumps({'type':'assistant','message':{'usage':{'input_tokens':80,'output_tokens':40}}})+'\n')
        self.assertTrue(fake_j.token_exceeded);self.assertTrue(fake_j.stop.is_set())
        job,=r.due_jobs(self.now)
        with patch.object(r,'run_claude',side_effect=r.RateLimitError('429')),patch.object(r,'run_codex',return_value='예약-코덱스-대체') as rx:
            r.execute_job(self.t,job)
        rx.assert_called_once()
        self.assertEqual(self.t.events[-1][1]['text'],'예약-코덱스-대체')

    def test_chat_mode_minimal_tools_and_snapshot_cache(self):
        _mp = patch.object(r.control, 'mode', return_value='chat'); _mp.start(); self.addCleanup(_mp.stop)  # 모드 삭제(2026-12-19): 내부 chat 경로만 검사
        cmds=[]
        def fake_cli(cmd,**kw):
            cmds.append(cmd)
            return subprocess.CompletedProcess(cmd,0,json.dumps({'result':'대화ok','session_id':'00000000-0000-0000-0000-000000000055'}))
        with patch.object(r,'claude_env',return_value={}),patch.object(r.control,'run',side_effect=fake_cli):
            r.handle(self.t,msg('첫 대화',440))
            r.handle(self.t,msg('이어서 대화',440))
            r.handle(self.t,msg('/memory policy_x 항상짧게',440))
            r.handle(self.t,msg('기억 바뀐 뒤 대화',440))
        self.assertEqual(cmds[0][cmds[0].index('--tools')+1],'')
        self.assertNotIn('--system-prompt-snapshot',cmds[0])
        self.assertNotIn('--system-prompt-snapshot',cmds[1])
        self.assertIn('--system-prompt-snapshot',cmds[2])
        dev_note=r.system_note(-2,440,{'name':'dev'},room_mode='develop')
        self.assertNotIn('gmail_search',dev_note);self.assertNotIn('pc_copy',dev_note)
        cf=r.codex_flags('-2:440')
        self.assertIn('sandbox_mode="read-only"',cf);self.assertIn('features.shell_tool=false',cf)

    def test_antigravity_cross_handoff_isolation_and_over_1h_search(self):
        rooms=['-2:441','-2:442','-2:443']
        with patch.dict(r.CONF,share_rooms=rooms+['-2:4837']):
            r.kv_set('model:'+r.scope('-2:441'),json.dumps({'engine':'codex','model':'gpt-5'}))
            r.handle(self.t,msg('/mode 개발',441))
            with patch.object(r,'confirm',return_value=True),patch.object(r,'run_codex',side_effect=[
                json.dumps({'relay_tool':'write','name':'suite.py','content':'def t(:\n'}),
                json.dumps({'relay_tool':'check','name':'suite.py'}),
                '결정: 워커 분리\n미완: 구문 오류 수정',
            ]):
                r.handle(self.t,msg('테스트 작성해줘',441))
            r.record_shared_work('-2:4837',{'engine':'claude','model':'sonnet'},'제외방','EXCLUDE_MARKER_XYZ')
            seen_prompts=[]
            def claude_cont(room,prompt,route,note):
                seen_prompts.append(prompt);return '이어서 확인완료'
            with patch.object(r,'run_claude',side_effect=claude_cont):
                r.handle(self.t,msg('이어서 진행',442))
            self.assertIn('결정: 워커 분리',seen_prompts[-1])
            self.assertIn('suite.py@',seen_prompts[-1])
            self.assertIn('구문오류',seen_prompts[-1])
            self.assertNotIn('EXCLUDE_MARKER_XYZ',seen_prompts[-1])
            with r._db_lock,r.DB:
                r.DB.execute('update shared_work set ts=ts-7200');r.DB.execute('update shared set ts=ts-7200')
            found=r.recall_memories('-2:443','워커')
            self.assertIn('워커 분리',found);self.assertIn('suite.py@',found)
            self.assertNotIn('EXCLUDE_MARKER_XYZ',r.recall_memories('-2:443','EXCLUDE_MARKER_XYZ'))
        with patch.dict(r.CONF,share_rooms=['-2:442','-2:443']):
            self.assertNotIn('워커 분리',r.recall_memories('-2:443','워커'))

    def test_edits_version_conflict_and_untracked_rollback_notice(self):
        r.handle(self.t,msg('/mode 개발',444))
        key=r.scope('-2:444')
        j1=r.control.Job((key,1))
        with patch.object(r,'confirm',return_value=True):
            r.edits.write_file(r,j1,self.t,'-2:444','mod.py','v = 1\n')
        target=r.DATA/'development'/key/'mod.py'
        j2=r.control.Job((key,2))
        r.control.local.job=j2
        try:
            self.assertIn('v = 1',r.edits.inspect_file(r,key,'mod.py'))
            target.write_text('v = 999\n')
            res=r.run_tool_step(self.t,'-2:444',j2,{'relay_tool':'write','name':'mod.py','content':'v = 2\n'})
            self.assertIn('버전 충돌',res)
            self.assertEqual(target.read_text(),'v = 999\n')
        finally:
            r.control.local.job=None
        r.handle(self.t,msg('/diff 1',444))
        self.assertIn('미추적 외부 변경',self.t.events[-1][1]['text'])
        r.handle(self.t,msg('/rollback 1',444))
        self.assertIn('자동 롤백 불가',self.t.events[-1][1]['text'])

    def test_agy_dedicated_path_isolation_zero_gpt_claude(self):
        r.kv_set('model:'+r.scope('-2:445'),json.dumps({'engine':'agy','model':'gemini-4-neon-high'}))
        cmds=[]
        def fake_agy_cli(cmd,**kw):
            cmds.append(cmd)
            return subprocess.CompletedProcess(cmd,0,json.dumps({'result':'agy 완료','session_id':'00000000-0000-0000-0000-000000000066','usage':{'input_tokens':9,'output_tokens':4}}))
        with patch.object(r.control,'run',side_effect=fake_agy_cli):
            out=r.run_agy('-2:445','안녕',{'model':'gemini-4-neon-high'},'NOTE')
        self.assertEqual(out,'agy 완료')
        self.assertIn('--mode',cmds[0]);self.assertEqual(cmds[0][cmds[0].index('--mode')+1],'plan')
        self.assertIn('--sandbox',cmds[0]);self.assertNotIn('--dangerously-skip-permissions',cmds[0])
        with patch.object(r,'run_claude') as rc,patch.object(r,'run_codex') as rx,patch.object(r,'run_gemini') as rg, \
             patch.object(r,'run_agy',side_effect=r.AuthError('keyring err')) as ra:
            r.handle(self.t,msg('작업해줘',445))
        ra.assert_called_once();rc.assert_not_called();rx.assert_not_called();rg.assert_not_called()
        sent=[kw['text'] for m,kw in self.t.events if m=='sendMessage']
        self.assertTrue(any('Gemini 인증에 실패했어' in x and '한도 소진' not in x for x in sent))
        self.assertIn('위임 불가',r.delegate_task('-2:445',{'engine':'agy','model':'gemini-4-neon-high'},'claude','help'))
        self.assertIn('혼용 불가',r.delegate_task('-2:445',{'engine':'agy','model':'gemini-4-neon-high'},'gemini','help'))
        r.store.record(r.DATA,r.scope('-2:445'),'user','압축 대상')
        with patch.dict(r.CONF,compact_route={'engine':'claude','model':'sonnet'}), \
             patch.object(r,'run_claude') as rc2,patch.object(r,'run_agy',return_value='결정: agy요약') as ra2:
            r.compact_conversation('-2:445')
        rc2.assert_not_called();ra2.assert_called_once()

    def test_quota_sync_agy_cli_and_estimate_labels(self):
        import quota_sync
        sample='Quota:\nGemini Models          Weekly Limit Remaining     89%   2026-12-22 12:37 KST\nGemini Models          Five Hour Limit Remaining  100%  2026-12-15 22:37 KST\n'
        with patch.dict(r.CONF,quota_providers=['claude','agy'],daily_budget_tokens={'claude':1000}):
            with patch.object(r,'ACCOUNT','A'):
                r.measure('claude','sonnet',{'input_tokens':200,'output_tokens':50})
                quota_sync.sync(r.DATA,r.CONF,'A',run_fn=lambda cmd,**kw:subprocess.CompletedProcess(cmd,0,sample,''))
                self.assertIn('실제 구독 잔량',r.quota('agy'))
                self.assertIn('주간 89%',r.quota('agy'))
                self.assertIn('자체 추정 잔량 75% (실제 구독 잔량 아님)',r.quota('claude'))
                r.handle(self.t,msg('/usage',446))
        sent=[kw['text'] for m,kw in self.t.events if m=='sendMessage']
        self.assertTrue(any('실제 구독 잔량' in x and '주간 89%' in x and '자체 추정 잔량' in x for x in sent))
        self.assertIn('미확인',r.quota('codex'))

    def test_repro_excluded_room_retroactive_leak(self):
        with patch.dict(r.CONF,share_rooms=['-2:451','-2:452']):
            r.handoff(r.scope('-2:451'),'허용중요청','결정: 허용기간데이터')
            r.record_shared_work('-2:451',{'engine':'codex','model':'gpt-5'},'허용중요청','결정: 허용기간데이터')
        with patch.dict(r.CONF,share_rooms=['-2:452']):
            r.handoff(r.scope('-2:451'),'제외중요청','결정: 비밀_제외기간_누출테스트')
            r.record_shared_work('-2:451',{'engine':'codex','model':'gpt-5'},'제외중요청','비밀_제외기간_누출테스트')
        with r._db_lock,r.DB:
            r.DB.execute("insert into shared_work(owner,grp,room,ts,engine,model,req,ans,decisions,artifacts,verify,pending) values(?,?,?,?,?,?,?,?,?,?,?,?)",
                         (r.OWNER,'-2','-2:451',100.0,'claude','sonnet','레거시요청','레거시답','결정: 레거시유출','','',''))
            r.DB.execute('insert into shared(owner,room,ts,body) values(?,?,?,?)',(r.OWNER,'-2:451',r.time.time(),'레거시일반발언_미확인유출'))
        with patch.dict(r.CONF,share_rooms=['-2:451','-2:452']):
            ho=r.shared_handoff('-2:452')
            cr=r.cross('-2:452')
            sr='\n'.join(r.search_shared('-2:452','레거시'))
            rc=r.recall_memories('-2:452','레거시')
            self.assertIn('허용기간데이터',ho)
            self.assertNotIn('비밀_제외기간_누출테스트',ho)
            self.assertNotIn('비밀_제외기간_누출테스트','\n'.join(r.search_shared('-2:452','제외기간')))
            self.assertNotIn('레거시유출',ho)
            self.assertNotIn('레거시일반발언_미확인유출',cr)
            self.assertNotIn('레거시일반발언_미확인유출',sr)
            self.assertNotIn('레거시유출',rc)
            self.assertNotIn('레거시일반발언_미확인유출',rc)

    def test_repro_check_misjudgment_on_denied_or_unrun(self):
        with patch.dict(r.CONF,share_rooms=['-2:453','-2:454']):
            r.handle(self.t,msg('/mode 설계',453))
            with patch.object(r,'run_claude',side_effect=[json.dumps({'relay_tool':'check','name':'x.py'}),'완료']):
                r.handle(self.t,msg('검사해봐',453))
            ho=r.shared_handoff('-2:454')
            self.assertNotIn('검사통과',ho)
            self.assertIn('검사거부',ho)

    def test_repro_atomic_rollback_and_crash_consistency(self):
        r.handle(self.t,msg('/mode 개발',455))
        key=r.scope('-2:455');dev=r.DATA/'development'/key
        steps=[
            json.dumps({'relay_tool':'write','name':'a.py','content':'a = 1\n'}),
            json.dumps({'relay_tool':'write','name':'b.py','content':'b = 1\n'}),
            'done',
        ]
        with patch.object(r,'confirm',return_value=True),patch.object(r,'run_claude',side_effect=steps):
            r.handle(self.t,msg('두파일',455))
        r.handle(self.t,msg('/rollback 2',455))
        code=self.t.events[-1][1]['text'].splitlines()[-1]
        orig_replace=r.edits.replace
        calls=[0]
        def fail_second(d,name,expected,data):
            calls[0]+=1
            if calls[0]==2:raise OSError('disk fault mid-rollback')
            return orig_replace(d,name,expected,data)
        with patch.object(r.edits,'replace',side_effect=fail_second):
            r.handle(self.t,msg(code,455))
        self.assertEqual((dev/'a.py').read_text(),'a = 1\n')
        self.assertEqual((dev/'b.py').read_text(),'b = 1\n')
        stages=[x[0] for x in r.DB.execute('select stage from change_log where room=? and n=?',(key,2)).fetchall()]
        self.assertTrue(all(s=='applied' for s in stages))
        with r._db_lock,r.DB:
            r.DB.execute("update change_log set stage='restoring' where room=? and n=?",(key,2))
            r.control.recover()
        stages2=[x[0] for x in r.DB.execute('select stage from change_log where room=? and n=?',(key,2)).fetchall()]
        self.assertTrue(all(s=='unknown' for s in stages2))

    def test_repro_full_history_search_beyond_80_and_120(self):
        with patch.dict(r.CONF,share_rooms=['-2:456','-2:457']):
            with r._db_lock,r.DB:
                r.DB.execute("insert into shared_work(owner,grp,room,ts,engine,model,req,ans,decisions,artifacts,verify,pending,shared_ok) values(?,?,?,?,?,?,?,?,?,?,?,?,1)",
                             (r.OWNER,'-2','-2:456',1000.0,'codex','gpt-5','초기요청','초기응답','결정: 오래된데이터베이스백업결정','old_art.py','',''))
                r.DB.execute('insert into shared(owner,room,ts,body,shared_ok) values(?,?,?,?,1)',(r.OWNER,'-2:456',1000.0,'오래된공유발언찾기'))
                for i in range(250):
                    r.DB.execute('insert into shared_work(owner,grp,room,ts,engine,model,req,ans,decisions,artifacts,verify,pending,shared_ok) values(?,?,?,?,?,?,?,?,?,?,?,?,1)',
                                 (r.OWNER,'-2','-2:456',2000.0+i,'claude','sonnet',f'잡담{i}',f'잡담답{i}','','','',''))
                    r.DB.execute('insert into shared(owner,room,ts,body,shared_ok) values(?,?,?,?,1)',(r.OWNER,'-2:456',2000.0+i,f'최근발언{i}'))
            self.assertIn('오래된데이터베이스백업결정',r.shared_handoff('-2:457'))
            self.assertIn('old_art.py','\n'.join(r.search_shared('-2:457','데이터베이스에서')))
            self.assertIn('오래된공유발언찾기','\n'.join(r.search_shared('-2:457','오래된공유발언찾기')))

    def test_repro_quota_no_fabricated_reset_and_split_windows(self):
        import quota_sync
        sample='Quota:\nGemini Models          Weekly Limit Remaining     82%\nGemini Models          Five Hour Limit Remaining  95%  2026-12-15 22:37 KST\n'
        with patch.dict(r.CONF,quota_providers=['agy']):
            quota_sync.sync(r.DATA,r.CONF,'default',run_fn=lambda cmd,**kw:subprocess.CompletedProcess(cmd,0,sample,''))
            q=r.quota('agy')
        self.assertIn('5시간 95%',q);self.assertIn('주간 82%',q);self.assertIn('미확인',q)
        data=json.loads((r.DATA/'quota'/'agy-default.json').read_text())
        self.assertIsNone(data['windows']['weekly']['reset_at'])

    def test_repro_agy_isolation_in_617_peer_and_stream_resume(self):
        stream_out='\n'.join([
            json.dumps({'type':'assistant','conversation_id':'00000000-0000-0000-0000-000000000088','message':{'content':[{'type':'text','text':'스트림응답'}]}}),
            json.dumps({'type':'usage','usage':{'input_tokens':5,'output_tokens':3}}),
        ])
        with patch.object(r.control,'run',return_value=subprocess.CompletedProcess([],0,stream_out)):
            rt={'model':'gemini-4-neon-high','_lane':('x','g')}
            self.assertEqual(r.run_agy('-2:458','안녕',rt,'N'),'스트림응답')
            self.assertEqual(rt.get('_result'),'00000000-0000-0000-0000-000000000088')
        r.BOT='relaybot';r.BOT_ID=88
        with patch.dict(r.CONF,peer_rooms={'-2:617':{'33':'otherbot'}},default={'engine':'agy','model':'gemini-4-neon-high'}), \
             patch.object(r,'guest_answer') as ga,patch.object(r,'run_codex') as rx,patch.object(r,'guest_agy_answer',return_value='agy피어응답') as ra:
            r.original_handle(self.t,{'message_id':99,'chat':{'id':-2,'type':'supergroup'},'is_topic_message':True,'message_thread_id':617,
                                      'from':{'id':33,'is_bot':True,'username':'otherbot'},'text':'@relaybot 도움'})
        ga.assert_not_called();rx.assert_not_called();ra.assert_called_once()

    def test_codex_session_quota_and_claude_alerts_and_preflight_agy(self):
        import quota_sync
        sdir=r.DATA/'login'/'A'/'codex'/'sessions'/'2026'
        sdir.mkdir(parents=True,exist_ok=True)
        future=int(r.time.time())+7200
        jsonl='\n'.join([
            json.dumps({'type':'event_msg','timestamp':'2026-12-15T09:00:00Z','payload':{'type':'token_count','rate_limits':{'primary':{'used_percent':40.0,'window_minutes':300,'resets_at':future},'secondary':{'used_percent':75.0,'window_minutes':10080,'resets_at':future+86400}}}}),
        ])
        (sdir/'rollout-1.jsonl').write_text(jsonl)
        with patch.object(r,'ACCOUNT','A'),patch.dict(r.CONF,quota_providers=['codex']):
            quota_sync.sync(r.DATA,r.CONF,'A')
            q=r.quota('codex')
        self.assertIn('최근 세션 기준',q);self.assertIn('5시간 60%',q);self.assertIn('주간 25%',q)
        cl_wins=quota_sync.parse_claude_quota_limits(json.dumps({'quotaLimits':{'status':'rejected','resetsAt':future,'rateLimitType':'seven_day'}}))
        self.assertEqual(cl_wins['weekly']['remaining_pct'],0.0)
        with patch.object(r.shutil,'which',return_value='/usr/bin/agy'),patch.object(r.subprocess,'run',return_value=subprocess.CompletedProcess([],1,'','The name org.freedesktop.secrets was not provided')):
            pf=r.preflight()
        self.assertFalse(pf['agy_login']);self.assertEqual(pf['agy_auth_detail'],'no_secret_service_in_background')

    def test_legacy_unverified_fts_purged_and_migration_rehearsal(self):
        import migrate
        with r._db_lock,r.DB:
            r.DB.execute('insert into shared(owner,room,ts,body,shared_ok) values(?,?,?,?,0)',(r.OWNER,'-2:461',r.time.time(),'미확인레거시채팅'))
            rid=r.DB.execute('select last_insert_rowid()').fetchone()[0]
            r.DB.execute('insert into shared_fts(kind,owner,grp,room,ts,src_id,body,raw) values(?,?,?,?,?,?,?,?)',
                         ('chat',r.OWNER,'-2','-2:461',r.time.time(),rid,'미확인레거시채팅','미확인레거시채팅'))
        r.handoff_store.init(r)
        with patch.dict(r.CONF,share_rooms=['-2:461','-2:462']):
            self.assertNotIn('미확인레거시채팅','\n'.join(r.search_shared('-2:462','미확인레거시')))
        snap=root/'hermes_snap.sqlite'
        with r.sqlite3.connect(snap) as sdb:
            sdb.executescript("""
                CREATE TABLE sessions(id TEXT, source TEXT, chat_id TEXT, thread_id TEXT, user_id TEXT);
                CREATE TABLE messages(session_id TEXT, id INTEGER, timestamp REAL, role TEXT, content TEXT, active INTEGER, observed INTEGER);
                INSERT INTO sessions VALUES('s1','telegram','-2','463','1');
                INSERT INTO messages VALUES('s1',1,1000,'user','이관된과거대화질문',1,0);
                INSERT INTO messages VALUES('s1',2,1001,'assistant','이관된과거대화답변',1,0);
                INSERT INTO messages VALUES('s1',3,1002,'user','token=sk-1234567890abcdef1234',1,0);
            """)
        self.assertEqual(migrate.migrate(snap,r.DATA,'-2:463','1'),2)
        self.assertEqual(migrate.migrate(snap,r.DATA,'-2:463','1'),0)
        with patch.dict(r.CONF,share_rooms=['-2:463','-2:464']):
            self.assertIn('이관된과거대화답변',r.recall_memories('-2:463','이관된과거'))
            self.assertNotIn('이관된과거대화질문',r.cross('-2:464'))
            self.assertNotIn('이관된과거대화답변',r.shared_handoff('-2:464'))
            self.assertNotIn('이관된과거대화질문','\n'.join(r.search_shared('-2:464','이관된과거')))

    def test_agy_real_stream_json_format_and_cli_flags(self):
        cmds=[]
        real_events='\n'.join([
            json.dumps({'event':'init','conversation_id':'24cae6fa-49c3-435f-96ad-58117a885952','init':{'model':'gemini-4-neon-high'}}),
            json.dumps({'event':'step_update','step_update':{'conversation_id':'24cae6fa-49c3-435f-96ad-58117a885952','step_index':1,'state':'ACTIVE','step_type':'agent_response','text_delta':'PONG'}}),
            json.dumps({'event':'step_update','step_update':{'conversation_id':'24cae6fa-49c3-435f-96ad-58117a885952','step_index':1,'state':'DONE','step_type':'agent_response','text_delta':'\n','usage':{'input_tokens':100,'output_tokens':5,'cache_read_tokens':20}}}),
            json.dumps({'event':'result','result':{'conversation_id':'24cae6fa-49c3-435f-96ad-58117a885952','status':'SUCCESS','response':'PONG\n','usage':{'input_tokens':100,'output_tokens':5,'cache_read_tokens':20}}}),
        ])
        def fake_run(cmd,**kw):
            cmds.append(cmd)
            return subprocess.CompletedProcess(cmd,0,real_events,'')
        rt={'model':'gemini-4-neon-high','_lane':('x','g')}
        with patch.object(r.control,'run',side_effect=fake_run):
            out=r.run_agy('-2:18273','ping',rt,'NOTE')
        self.assertEqual(out,'PONG')
        self.assertEqual(rt['_result'],'24cae6fa-49c3-435f-96ad-58117a885952')
        self.assertNotIn('-p',cmds[0])
        self.assertTrue(any(arg.startswith('--print=') for arg in cmds[0]))
        self.assertEqual(cmds[0][cmds[0].index('--output-format')+1],'stream-json')
        row=r.DB.execute("select inputs,outputs from usage where model='agy:gemini-4-neon-high'").fetchone()
        self.assertEqual(row,(120,5))
        self.assertEqual(r.meter.last_turn_tokens,125)
        denied_ev=json.dumps({'event':'result','result':{'conversation_id':'5e5424bb-3738-4509-a8b4-bcb8ac23eea1','status':'SUCCESS','response':'','denied_actions':[{'action':'command','display_name':'Bash'}]}})
        rt2={'model':'gemini-4-neon-high','_lane':('x','g')}
        with patch.object(r.control,'run',return_value=subprocess.CompletedProcess([],0,denied_ev,'auto-denied')):
            out2=r.run_agy('-2:18273','bash?',rt2,'NOTE')
        self.assertIn('자동 차단',out2);self.assertIn('Bash',out2)
        self.assertEqual(rt2['_result'],'5e5424bb-3738-4509-a8b4-bcb8ac23eea1')
        ok_ev=json.dumps({'event':'result','result':{'conversation_id':'5e5424bb-3738-4509-a8b4-bcb8ac23eea1','status':'SUCCESS','response':'해금완료'}})
        seen_cmds=[]
        def cap_run(cmd,**kw):
            seen_cmds.append(cmd)
            return subprocess.CompletedProcess(cmd,0,ok_ev,'')
        r.kv_set('mode:'+r.scope('-2:18273'),'develop')
        with patch.dict(r.CONF,agy_skip_permissions=True,effort='low'),patch.object(r.control,'run',side_effect=cap_run):
            sn=r.system_note(-2,18273,{'engine':'agy','model':'gemini-4-neon-high','name':'t'},room_mode='develop')
            self.assertNotIn('run_command(Bash)',sn);self.assertNotIn(':list,',sn)
            self.assertEqual(r.run_agy('-2:18273','실행',{'model':'gemini-4-neon-high'},'N'),'해금완료')
            r.run_agy('-4:10','손님',{'model':'gemini-4-neon-high','ephemeral_guest':True},'N')
            r.run_agy('-2:18273','예약',{'model':'gemini-4-neon-high','scheduled':True},'N')
        self.assertIn('--dangerously-skip-permissions',seen_cmds[0])
        self.assertNotIn('--effort',seen_cmds[0])
        self.assertNotIn('--sandbox',seen_cmds[0])
        self.assertNotIn('--dangerously-skip-permissions',seen_cmds[1])
        self.assertNotIn('--dangerously-skip-permissions',seen_cmds[2])

    def test_topic_18273_bridge_isolation_no_polling_and_instant_rollback(self):
        import bridge
        with patch.dict(r.CONF,bridge_enabled=True,bridge_topics=[18273]):
            non_target=bridge.process_update_sync({'chat_id':-2,'thread_id':10,'user_id':1,'text':'stay hermes'})
            self.assertFalse(non_target['handled']);self.assertTrue(non_target['fallback_to_hermes'])
            self.assertEqual(non_target['reason'],'non_bridge_topic')
            non_topic_cb=bridge.process_update_sync({'update_id':901,'callback_query':{'id':'c1','from':{'id':1},'data':'y'+'a'*32,'message':{'message_id':1,'chat':{'id':-2},'message_thread_id':617}}})
            self.assertFalse(non_topic_cb['handled']);self.assertEqual(non_topic_cb['reason'],'non_bridge_topic')
            with patch.object(r,'run_claude',side_effect=['첫응답','둘째응답']):
                t1=bridge.process_update_sync({'chat_id':-2,'thread_id':18273,'user_id':1,'text':'안녕1'})
                t2=bridge.process_update_sync({'chat_id':-2,'thread_id':18273,'user_id':1,'text':'안녕2'})
            self.assertTrue(t1['handled']);self.assertTrue(t2['handled'])
            self.assertTrue(any(e['params'].get('text')=='첫응답' for e in t1['replies']))
            self.assertTrue(any(e['params'].get('text')=='둘째응답' for e in t2['replies']))
            dis=r.DATA/'bridge.disabled'
            dis.write_text('off')
            try:
                off=bridge.process_update_sync({'chat_id':-2,'thread_id':18273,'user_id':1,'text':'중단확인'})
                self.assertFalse(off['handled']);self.assertTrue(off['fallback_to_hermes']);self.assertEqual(off['reason'],'bridge_disabled')
            finally:
                dis.unlink(missing_ok=True)

    def test_photo_download_retry_fallback_document_reply_and_agy(self):
        import io
        # 1) TG.download retries transient getFile timeout and stream timeout
        tg_real=r.TG('dummy-token')
        calls={'getFile':0,'open':0}
        def fake_call(method,_to=70,**params):
            calls['getFile']+=1
            if calls['getFile']==1:raise TimeoutError('getFile stall')
            return {'ok':True,'result':{'file_path':'photos/file 1.jpg'}}
        class FakeResp(io.BytesIO):
            def __enter__(self):return self
            def __exit__(self,*a):return False
        def fake_urlopen(url,timeout=45):
            calls['open']+=1
            self.assertIn('photos/file%201.jpg',url)
            if calls['open']==1:raise TimeoutError('stream stall')
            return FakeResp(b'\xff\xd8\xff\xe0jpgdata')
        with patch.object(tg_real,'call',side_effect=fake_call),patch.object(r.urllib.request,'urlopen',side_effect=fake_urlopen),patch.object(r.time,'sleep'):
            dl=tg_real.download('fid1',r.INBOX)
        self.assertTrue(dl.is_file());self.assertEqual(dl.read_bytes(),b'\xff\xd8\xff\xe0jpgdata')
        self.assertEqual(calls['getFile'],2);self.assertEqual(calls['open'],2)
        dl.unlink(missing_ok=True)

        # 2) Photo fallback to smaller resolution + extensionless image document + reply-to-photo + agy image hint
        small=r.INBOX/'small.jpg';small.write_bytes(b'\xff\xd8\xff\xe0small')
        doc_noext=r.INBOX/'file_42';doc_noext.write_bytes(b'\x89PNG\r\n\x1a\n')
        rep_pic=r.INBOX/'replied.webp';rep_pic.write_bytes(b'RIFFxxxxWEBP')
        r.kv_set('model:'+r.scope('-2:461'),json.dumps({'engine':'agy','model':'gemini-4-neon-high'}))
        self.t.download=Mock(side_effect=[TimeoutError('big failed'),small])
        seen=[]
        def fake_agy(cmd,**kw):
            seen.append(cmd)
            return subprocess.CompletedProcess(cmd,0,json.dumps({'event':'result','result':{'status':'SUCCESS','response':'agy-img-ok'}}))
        with patch.object(r.control,'run',side_effect=fake_agy):
            r.handle(self.t,dict(msg('사진 읽어줘',461),photo=[{'file_id':'small_id'},{'file_id':'big_id'}]))
        self.assertEqual(self.t.download.call_args_list[0].args[0],'big_id')
        self.assertEqual(self.t.download.call_args_list[1].args[0],'small_id')
        print_arg=[a for a in seen[-1] if a.startswith('--print=')][0]
        self.assertIn('[첨부 이미지 확인 필수]',print_arg);self.assertIn('.jpg',print_arg)

        # Uncompressed image document without suffix on downloaded file_path
        self.t.download=Mock(return_value=doc_noext)
        with patch.object(r,'run_agy',return_value='doc-img-ok') as ra:
            r.handle(self.t,dict(msg('스샷 봐줘',461),document={'file_id':'d1','file_name':'shot.PNG','mime_type':'image/png'}))
        imgs=ra.call_args.args[2].get('_images') or []
        self.assertEqual(len(imgs),1);self.assertEqual(imgs[0].suffix,'.png')

        # Reply to a photo message downloads replied photo in private owner room
        self.t.download=Mock(return_value=rep_pic)
        with patch.object(r,'run_agy',return_value='reply-img-ok') as ra:
            r.handle(self.t,dict(msg('다시 읽어보셈',461),reply_to_message={'photo':[{'file_id':'rep1'}]}))
        rimgs=ra.call_args.args[2].get('_images') or []
        self.assertEqual(len(rimgs),1);self.assertEqual(rimgs[0].suffix,'.webp')

    def test_detached_self_restart_command_and_boot_notify(self):
        sn=r.system_note(-2,18273,{'engine':'codex','model':'gpt-6.3-astra','name':'t'},room_mode='research')
        self.assertIn('self_restart.sh -2:18273',sn)
        with patch.object(r.subprocess,'Popen') as pop:
            r.handle(self.t,msg('/restart',462))
        pop.assert_called_once()
        cmd=pop.call_args.args[0]
        self.assertEqual(cmd[0],'systemd-run');self.assertIn('taemong-gateway.service',cmd)
        self.assertTrue(any('재시작 중' in kw.get('text','') for m,kw in self.t.events if m=='sendMessage'))
        self.assertTrue(r._notify_restart(self.t))
        self.assertTrue(any('재시작 완료' in kw.get('text','') for m,kw in self.t.events if m=='sendMessage'))
        self.assertEqual(r.kv_get('restart_notify'),'')
        self.assertIn('서비스 재시작 완료',r.history('-2:462'))

    def test_claude_weekly_limit_failover_and_tg_keepalive(self):
        # 1. Claude weekly limit JSON ("You've hit your weekly limit", api_error_status=429) triggers RateLimitError
        weekly_json=json.dumps({
            'is_error':True,'subtype':'success','api_error_status':429,
            'api_error':'usage_limit_reached',
            'result':"You've hit your weekly limit · resets Dec 17, 2pm (Asia/Seoul)",
            'usage':{'input_tokens':0,'output_tokens':0},
        })
        p=subprocess.CompletedProcess(['claude'],1,weekly_json,'')
        with self.assertRaises(r.RateLimitError):
            r.claude_result(p,'sonnet')
        # Also when returncode=0 but is_error=True
        p0=subprocess.CompletedProcess(['claude'],0,weekly_json,'')
        with self.assertRaises(r.RateLimitError):
            r.claude_result(p0,'sonnet')
        # Scheduled daily job fails over cleanly from claude weekly limit to codex
        job,=r.due_jobs(self.now)
        with patch.object(r,'claude_env',return_value={}), \
             patch.object(r.control,'run',return_value=p), \
             patch.object(r,'run_codex',return_value='일간-코덱스-대체성공') as rx:
            r.execute_job(self.t,job)
        rx.assert_called_once()
        self.assertEqual(self.t.events[-1][1]['text'],'일간-코덱스-대체성공')

        # 2. TG persistent HTTPS Keep-Alive connection reuse & stale socket retry
        tg_real=r.TG('dummy-token')
        created=[]
        class FakeResp:
            def __init__(self,body,status=200,will_close=False):
                self._b=body;self.status=status;self.will_close=will_close
            def read(self):return self._b
        class FakeConn:
            def __init__(self,host,port=443,timeout=70):
                self.host=host;self.port=port;self.timeout=timeout;self.sock=None
                self.calls=0;self.closed=False;created.append(self)
            def request(self,method,path,body=None,headers=None):
                self.calls+=1
                if len(created)==1 and self.calls==3:
                    raise r.http.client.RemoteDisconnected('stale')
            def getresponse(self):
                return FakeResp(json.dumps({'ok':True,'result':{'calls':self.calls}}).encode())
            def close(self):self.closed=True
        with patch.object(r.http.client,'HTTPSConnection',FakeConn):
            r1=tg_real.call('getMe')
            r2=tg_real.call('getMe')
            # Reused same connection!
            self.assertEqual(len(created),1)
            self.assertEqual(r1['result']['calls'],1)
            self.assertEqual(r2['result']['calls'],2)
            # 3rd call hits stale RemoteDisconnected -> transparently retries on fresh conn
            r3=tg_real.call('getMe')
            self.assertEqual(len(created),2)
            self.assertTrue(created[0].closed)
            self.assertEqual(r3['result']['calls'],1)

    def test_guest_codex_failover_and_model_callback_prewarm(self):
        # 1. Guest room falls back to isolated read-only codex when claude hits weekly limit
        seen_cmds=[]
        def fake_subproc(cmd,**kw):
            seen_cmds.append(cmd)
            out_path=Path(cmd[cmd.index('-o')+1])
            out_path.write_text('손님 코덱스 답변\nMEDIA:/etc/passwd')
            return subprocess.CompletedProcess(cmd,0,json.dumps({'type':'turn.completed','usage':{'input_tokens':10,'output_tokens':5}}),'')
        t=Telegram()
        r.room_access.set_level(r, '-4:0', 8, r.room_access.CHAT, label='g8')
        with patch.object(r,'BOT','taemong_bot'), \
             patch.object(r,'guest_answer',side_effect=r.RateLimitError('weekly limit')), \
             patch.object(r.subprocess,'run',side_effect=fake_subproc):
            r.handle(t,{'message_id':77,'chat':{'id':-4,'type':'supergroup'},'from':{'id':8,'first_name':'G'},'text':'@taemong_bot 오늘 날씨'})
        self.assertEqual(len(seen_cmds),1)
        self.assertIn('read-only',seen_cmds[0])
        self.assertIn('features.shell_tool=false',seen_cmds[0])
        sent=[kw['text'] for m,kw in t.events if m=='sendMessage']
        self.assertTrue(any('손님 코덱스 답변' in s and 'MEDIA:' not in s for s in sent))

        # 2. /model callback selecting an agy model triggers immediate background prewarm
        r.pending['a'*32]={'chat':-2,'tid':18273,'mid':99,'until':r.time.monotonic()+60,
                           'choices':[{'engine':'agy','model':'gemini-4-neon-high'}]}
        cbq={'id':'cb1','from':{'id':1,'is_bot':False},'data':'m0'+'a'*32,
             'message':{'chat':{'id':-2},'message_id':99,'message_thread_id':18273}}
        with patch.dict(r.CONF,agy_warm_pool=True),patch.object(r,'_agy_prewarm_async') as pw:
            r.callback(t,cbq)
        pw.assert_called_once()
        self.assertEqual(pw.call_args.args[0][0],'gemini-4-neon-high')

    def test_security_hardening_429_retry_and_work_cleanup(self):
        from test_phase1 import cli
        import broker
        # 1. guard.py blocks relay.env, state.db-wal, data/quota on Read and secrets on Bash
        for bad_read in ('data/relay.env','data/state.db-wal','data/quota/agy-A.json','foo.env'):
            p=cli('core/guard.py',str(root/'missing'),'-2:465',str(root),
                  stdin=json.dumps({'tool_name':'Read','tool_input':{'file_path':bad_read}}))
            self.assertEqual(json.loads(p.stdout)['hookSpecificOutput']['permissionDecision'],'deny',bad_read)
        for bad_bash in ('cat data/relay.env','echo $NOTION_TOKEN','strings data/state.db-wal'):
            p=cli('core/guard.py',str(root/'missing'),'-2:465',
                  stdin=json.dumps({'tool_name':'Bash','tool_input':{'command':bad_bash}}))
            self.assertEqual(json.loads(p.stdout)['hookSpecificOutput']['permissionDecision'],'deny',bad_bash)

        # 2. adapters.ssh_copy blocks shell metacharacters, option injection, and traversal
        wk=r.workspace('-2:465')
        for bad_rp in ('-oProxyCommand=id','/tmp/a;id','/tmp/$(whoami)','/tmp/a b','/tmp/../etc/passwd'):
            with self.assertRaises(ValueError):
                r.adapters.ssh_copy({'host':'pc.local','user':'u'},'get',bad_rp,wk/'x.txt',wk)

        # 3. broker._check_free_url blocks 0.0.0.0, IPv4-mapped IPv6 loopback, and DNS fail-closed
        for bad_u in ('https://0.0.0.0/','https://[::ffff:127.0.0.1]/','https://[::1]/'):
            with self.assertRaises(PermissionError):
                broker._check_free_url(bad_u)
        with patch.object(broker,'_sockets_blocked',return_value=False), \
             patch.object(broker.socket,'getaddrinfo',side_effect=OSError('dns down')):
            with self.assertRaises(PermissionError):
                broker._check_free_url('https://unresolvable.example.invalid/')

        # 4. _safe_err keeps safe detail but redacts secrets
        self.assertIn('broker_uid',r._safe_err(KeyError('broker_uid')))
        self.assertEqual(r._safe_err(RuntimeError('failed with token=supersecret123')),'RuntimeError')

        # 5. send_reply retries on Telegram 429 retry_after
        t=Telegram()
        calls=[]
        def fake_call(method,**kw):
            calls.append((method,kw))
            if len(calls)==1:
                return {'ok':False,'error_code':429,'parameters':{'retry_after':1}}
            return {'ok':True,'result':{'message_id':55}}
        t.call=fake_call
        with patch.object(r.time,'sleep') as sl:
            r.send_reply(t,-2,465,10,'재시도 성공')
        self.assertEqual(len(calls),2);sl.assert_called_once_with(1)

        # 6. cleanup(True) prunes expired UUID attachments in data/work/ but keeps named files
        old_uuid=wk/('a'*32+'.jpg');keep_named=wk/'report.txt'
        old_uuid.write_bytes(b'old');keep_named.write_text('keep')
        old_ts=r.time.time()-40*86400
        os.utime(old_uuid,(old_ts,old_ts));os.utime(keep_named,(old_ts,old_ts))
        with patch.dict(r.CONF,retention_days=30):
            res=r.cleanup(True)
        self.assertGreaterEqual(res['work_files'],1)
        self.assertFalse(old_uuid.exists())
        self.assertTrue(keep_named.exists())

    def test_graceful_drain_interrupted_notify_shared_model_and_agy_tools(self):
        import work_card
        # 1. Graceful drain blocks new dispatches and waits for inflight completion
        self.addCleanup(r._draining.clear)
        r._draining.clear()
        r.enqueue([{'update_id':99101,'message':msg('queued-during-drain',470)}])
        r._request_drain(15)
        self.assertTrue(r._draining.is_set())
        self.assertFalse(r.dispatch_one(self.t))
        with r._inflight_cond:
            r._inflight=1
        def _finish_soon():
            r.time.sleep(0.05)
            with r._inflight_cond:
                r._inflight=0
                r._inflight_cond.notify_all()
        threading.Thread(target=_finish_soon,daemon=True).start()
        self.assertTrue(r._wait_drain(2.0))
        r._draining.clear()

        # 2. Interrupted active owner task recorded by recover() and notified on boot (shared skipped)
        with r._db_lock,r.DB:
            r.DB.execute("insert into tasks values('-2:471:owner-1',7,99102,'running','research')")
            r.DB.execute("insert into tasks values('-4:326:shared',1,99103,'running','research')")
        r.recover_inbound()
        t_boot=Telegram()
        self.assertEqual(r._notify_interrupted(t_boot),1)
        sent=[kw['text'] for m,kw in t_boot.events if m=='sendMessage']
        self.assertTrue(any('#7' in s and '끊겼어' in s for s in sent))
        self.assertEqual(r._notify_interrupted(t_boot),0)

        # 3. Any allowed room allows owner /model & /usage, blocks guest /model
        t_lib=Telegram()
        r.handle(t_lib,{'message_id':81,'chat':{'id':-4,'type':'supergroup'},'message_thread_id':326,'is_topic_message':True,'from':{'id':1},'text':'/model@taemong_bot'})
        self.assertTrue(any(m=='sendMessage' and str(kw.get('text','')).startswith('모델 선택\n현재: ') for m,kw in t_lib.events))
        prev_len=len(t_lib.events)
        r.handle(t_lib,{'message_id':83,'chat':{'id':-4,'type':'supergroup'},'message_thread_id':326,'is_topic_message':True,'from':{'id':8},'text':'/model'})
        self.assertEqual(len(t_lib.events),prev_len)

        # 4. Unrestricted AGY still receives configured external tools in system_note
        with patch.dict(r.CONF,agy_skip_permissions=True,allow_external=True,ssh_hosts={'pc':{'host':'10.0.0.1','user':'u'}}), \
             patch.dict(os.environ,{'NOTION_TOKEN':'tok','GMAIL_ACCESS_TOKEN':'gtok'}):
            sn=r.system_note(-2,18273,{'engine':'agy','model':'gemini-4-neon-high','name':'t'},room_mode='develop')
        self.assertNotIn(':list,',sn)
        self.assertIn('pc_copy',sn);self.assertIn('notion_create',sn);self.assertIn('gmail_search',sn)
        self.assertIn('자체 도구로 직접 실행',sn)

        # 5. AGY CLI tool names map to Korean labels in work_card
        self.assertEqual(work_card.label('read_file'),'파일 읽기')
        self.assertEqual(work_card.label('edit_file'),'파일 수정')
        self.assertEqual(work_card.label('write_file'),'파일 저장')
        self.assertEqual(work_card.label('grep_search'),'내용 검색')
        self.assertEqual(work_card.label('find_by_name'),'파일 검색')
        self.assertEqual(work_card.label('invoke_subagent'),'하위 작업 위임')

    def test_persistent_agy_pool_deferred_card_streaming_and_failover_ux(self):
        import work_card
        from test_phase1 import cli

        # 1. Persistent per-room AGY session pool: multi-turn reuse, delta usage, eviction on db_clear_session
        class FakeProc:
            def __init__(self):
                self.pid=99999;self.killed=False;self.stdin=None;self.stdout=None;self.stderr=None
            def poll(self):
                return 0 if self.killed else None
        fake_p=FakeProc()
        turn_calls=[]
        def fake_send(proc,cmd,init_line,full,timeout,on_chunk=None,keep_alive=False):
            turn_calls.append((proc,full,keep_alive))
            n=len(turn_calls)
            res_obj={'event':'result','result':{
                'conversation_id':'11111111-1111-1111-1111-111111111111',
                'status':'SUCCESS','response':f'turn-{n}-ok',
                'usage':{'input_tokens':100*n,'output_tokens':10*n,'cache_read_tokens':50*(n-1)},
            }}
            return subprocess.CompletedProcess(cmd,0,init_line+json.dumps(res_obj)+'\n',''),True
        killed_procs=[]
        self.addCleanup(r._agy_sessions.clear)
        with patch.dict(r.CONF,agy_warm_pool=True), \
             patch.object(r,'_agy_take_warm',return_value=None), \
             patch.object(r,'_agy_spawn_stream',return_value=(fake_p,'{"event":"init"}\n','11111111-1111-1111-1111-111111111111')) as sp, \
             patch.object(r,'_agy_send_turn',side_effect=fake_send), \
             patch.object(r,'_kill_proc_bg',side_effect=lambda p:(setattr(p,'killed',True),killed_procs.append(p))):
            rt={'engine':'agy','model':'gemini-4-neon-high','name':'t','_lane':('test','generation'),'_delta_prompt':'delta-1'}
            out1=r.run_agy('-2:480','full-1',rt,'note-A')
            self.assertEqual(out1,'turn-1-ok')
            self.assertEqual(sp.call_count,1)
            self.assertIn('-2:480',r._agy_sessions)
            # Turn 2 reuses the exact same process and sends _delta_prompt
            rt2={'engine':'agy','model':'gemini-4-neon-high','name':'t','_lane':('test','generation'),'_delta_prompt':'delta-2'}
            out2=r.run_agy('-2:480','full-2',rt2,'note-A')
            self.assertEqual(out2,'turn-2-ok')
            self.assertEqual(sp.call_count,1)
            self.assertIs(turn_calls[1][0],fake_p)
            self.assertEqual(turn_calls[1][1],'delta-2')
            # Delta usage prevented double counting: turn1=(100+0,10), turn2 delta=(100+50,10) => (250,20)
            row=r.DB.execute("select sum(inputs),sum(outputs) from usage where model='agy:gemini-4-neon-high'").fetchone()
            self.assertEqual(row,(250,20))
            # db_clear_session evicts & kills live room process
            r.db_clear_session('-2:480')
            self.assertNotIn('-2:480',r._agy_sessions)
            self.assertIn(fake_p,killed_procs)

        # 2. DeferredCard skips fast replies, creates immediately on tool event
        sent_cards=[];edited_cards=[]
        dc_fast=work_card.DeferredCard(lambda l:(sent_cards.append(l),101)[1],lambda m,l:edited_cards.append((m,l)),delay_s=2.0)
        dc_fast.start(lambda:'init')
        self.assertIsNone(dc_fast.close())
        self.assertEqual(sent_cards,[])
        dc_tool=work_card.DeferredCard(lambda l:(sent_cards.append(l),102)[1],lambda m,l:edited_cards.append((m,l)),delay_s=5.0)
        wc=work_card.WorkCard(dc_tool.update)
        wc.on_first_tool=dc_tool.ensure
        wc.record(('r',1),'파일 읽기')
        self.assertEqual(dc_tool.mid,102)
        self.assertEqual(len(sent_cards),1)
        wc.close('전송 완료');dc_tool.close()

        # 3. DraftStreamer streams safely, suppresses tool JSON & secrets, edits in place on final
        ds_sent=[];ds_edit=[];ds_del=[]
        ds=work_card.DraftStreamer(
            lambda t:(ds_sent.append(t),201)[1],
            lambda m,t:(ds_edit.append((m,t)),True)[1],
            lambda m:ds_del.append(m),
            is_unsafe_fn=lambda s:bool(r.SECRET.search(s)),
            throttle_s=0.3,min_chars=10,
        )
        ds.feed({'step_update':{'step_type':'agent_response','text_delta':'안녕하세요 테스트 스트리밍 응답입니다'}})
        self.assertEqual(len(ds_sent),1)
        self.assertTrue(ds_sent[0].endswith(' ▍'))
        self.assertTrue(ds.finalize('최종 답변 텍스트'))
        self.assertEqual(ds_edit[-1],(201,'최종 답변 텍스트'))
        self.assertEqual(ds_del,[])
        # Tool JSON and secret suppression
        ds2_sent=[]
        ds2=work_card.DraftStreamer(lambda t:(ds2_sent.append(t),202)[1],lambda m,t:True,lambda m:None,
                                    is_unsafe_fn=lambda s:bool(r.SECRET.search(s)),throttle_s=0.3,min_chars=5)
        ds2.feed({'step_update':{'step_type':'agent_response','text_delta':'{"relay_tool":"recall","query":"abc"}'}})
        self.assertEqual(ds2_sent,[])
        ds2.reset_round()
        ds2.feed({'step_update':{'step_type':'agent_response','text_delta':'here is token=secretLeakValue12345'}})
        self.assertEqual(ds2_sent,[])

        # 4. Granted guest routing respects codex/agy and falls back cleanly
        t_g=Telegram()
        r.room_access.set_level(r, '-4:326', 8, r.room_access.CHAT, label='g8')
        r.kv_set('model:'+r.scope('-4:326'),json.dumps({'engine':'codex','model':'gpt-6.3-astra'}))
        with patch.object(r,'BOT','taemong_bot'), \
             patch.object(r,'guest_codex_answer',return_value='코덱스 손님 응답') as gc, \
             patch.object(r,'guest_answer') as ga:
            r.handle(t_g,{'message_id':84,'chat':{'id':-4,'type':'supergroup'},'message_thread_id':326,'is_topic_message':True,'from':{'id':8,'first_name':'G'},'text':'@taemong_bot 질문'})
        gc.assert_called_once();ga.assert_not_called()
        r.kv_set('model:'+r.scope('-4:326'),json.dumps({'engine':'agy','model':'gemini-4-neon-high'}))
        with patch.object(r,'BOT','taemong_bot'), \
             patch.object(r,'guest_agy_answer',side_effect=r.RateLimitError('agy limit')) as gagy, \
             patch.object(r,'guest_codex_answer',return_value='코덱스 폴백 응답') as gc2:
            r.handle(t_g,{'message_id':85,'chat':{'id':-4,'type':'supergroup'},'message_thread_id':326,'is_topic_message':True,'from':{'id':8,'first_name':'G'},'text':'@taemong_bot 질문2'})
        gagy.assert_called_once();gc2.assert_not_called()
        with patch.dict(r.CONF,allow_guest_agy_failover=True), \
             patch.object(r,'BOT','taemong_bot'), \
             patch.object(r,'guest_agy_answer',side_effect=r.RateLimitError('agy limit')) as gagy2, \
             patch.object(r,'guest_codex_answer',return_value='코덱스 폴백 응답') as gc3:
            r.handle(t_g,{'message_id':86,'chat':{'id':-4,'type':'supergroup'},'message_thread_id':326,'is_topic_message':True,'from':{'id':8,'first_name':'G'},'text':'@taemong_bot 질문3'})
        gagy2.assert_called_once();gc3.assert_called_once()

        # 5. Detailed sanitized error summary & secret scrubbing
        self.assertIn('응답 시간 초과',r._format_error_reason(subprocess.TimeoutExpired('x',5)))
        self.assertIn('도구 호출 상한',r._format_error_reason(RuntimeError('tool step limit exceeded')))
        self.assertNotIn('superSecretToken',r._format_error_reason(RuntimeError('failed token=superSecretToken')))

        # 6. AGY RateLimitError offers one-click GPT failover button & callback replays on codex
        t_fo=Telegram()
        r.kv_set('model:'+r.scope('-2:481'),json.dumps({'engine':'agy','model':'gemini-4-neon-high'}))
        with patch.dict(r.CONF,failover_model={'codex':'gpt-6.3-astra'}), \
             patch.object(r,'run_agy',side_effect=r.RateLimitError('agy weekly quota')), \
             patch.object(r.control,'mode',return_value='research'):
            r.handle(t_fo,msg('코드 리뷰해줘',481))
        kb_msgs=[kw for m,kw in t_fo.events if m=='sendMessage' and 'reply_markup' in kw]
        self.assertTrue(kb_msgs)
        cb_data=kb_msgs[-1]['reply_markup']['inline_keyboard'][0][0]['callback_data']
        self.assertTrue(cb_data.startswith('f'))
        fkey=cb_data[1:]
        mid_btn=r.pending[fkey]['mid']
        replayed=threading.Event()
        seen_replay=[]
        def fake_codex(room,prompt,route,note):
            seen_replay.append((room,route['model'],prompt))
            replayed.set()
            return 'GPT로 이어서 완료'
        with patch.object(r,'run_codex',side_effect=fake_codex):
            r.callback(t_fo,{'id':'cbf1','from':{'id':1,'is_bot':False},'data':cb_data,
                             'message':{'chat':{'id':-2},'message_id':mid_btn,'message_thread_id':481}})
            self.assertTrue(replayed.wait(3.0))
        self.assertEqual(json.loads(r.kv_get('model:'+r.scope('-2:481')))['engine'],'codex')
        self.assertTrue(seen_replay and '코드 리뷰해줘' in seen_replay[0][2])

        # 7. Fast-chat greeting routing only matches pure greetings, never action commands like '진행해'
        t_fc=Telegram()
        r.kv_set('model:'+r.scope('-2:482'),json.dumps({'engine':'codex','model':'gpt-6.3-astra'}))
        with patch.dict(r.CONF,fast_chat_enabled=True,fast_chat_route={'engine':'agy','model':'gemini-4-hydrogen-low'}), \
             patch.object(r,'run_agy',return_value='안녕!') as fc_agy, \
             patch.object(r,'run_codex',return_value='진행할게') as fc_codex:
            r.handle(t_fc,msg('ㅎㅇ',482))
            r.handle(t_fc,msg('진행해',482))
        fc_agy.assert_called_once()
        fc_codex.assert_called_once()

        # 8. Safety guardrail note for unrestricted AGY & destructive bash block in guard.py
        with patch.dict(r.CONF,agy_skip_permissions=True):
            sn=r.system_note(-2,18273,{'engine':'agy','model':'gemini-4-neon-high','name':'t'},room_mode='develop')
        self.assertNotIn('[안전규칙]',sn)  # 2026-12-19: 소유자 방은 안전문구 없음, 손님 방만
        with patch.dict(r.CONF,agy_skip_permissions=True):
            self.assertIn('[안전규칙]',r.system_note(-2,7,{'engine':'agy','model':'gemini-4-neon-high','name':'t','_grant_level':r.room_access.WORK},room_mode='develop'))
        p_bad=cli('core/guard.py',str(root/'missing'),'-2:483',stdin=json.dumps({'tool_name':'Bash','tool_input':{'command':'rm -rf /'}}))
        self.assertIn('deny',p_bad.stdout)

    def test_media_prose_allowed_but_directive_line_blocked(self):
        # Prose mentioning `MEDIA:` in backticks must NOT trigger PermissionError or suppress DraftStreamer
        t=Telegram()
        prose='DraftStreamer에서 `MEDIA:` 지시어 필터를 보강했어.'
        with patch.object(r,'run_claude',return_value=prose):
            r.handle(t,msg('설명해줘',484))
        sent=[kw['text'] for m,kw in t.events if m=='sendMessage']
        self.assertTrue(any('MEDIA:' in s for s in sent))
        # Line-anchored MEDIA:/path directive is STILL blocked in managed job mode
        t2=Telegram()
        with patch.object(r,'run_claude',return_value='확인해봐\nMEDIA:/tmp/x'):
            r.handle(t2,msg('보내줘',484))
        sent2=[kw['text'] for m,kw in t2.events if m=='sendMessage']
        self.assertTrue(any('처리 실패' in s for s in sent2))
        # DraftStreamer allows prose `MEDIA:` but blocks line-anchored MEDIA:/path
        from work_card import DraftStreamer
        ds_sent=[]
        ds=DraftStreamer(lambda txt:(ds_sent.append(txt),1)[1],lambda m,txt:True,lambda m:None,throttle_s=0.3,min_chars=10)
        ds.feed({'step_update':{'step_type':'agent_response','text_delta':prose}})
        self.assertEqual(len(ds_sent),1)
        self.assertTrue(ds.finalize(prose,can_edit_in_place=True))
        ds2=DraftStreamer(lambda txt:(ds_sent.append(txt),2)[1],lambda m,txt:True,lambda m:None,throttle_s=0.3,min_chars=10)
        ds2.feed({'step_update':{'step_type':'agent_response','text_delta':'안내문\nMEDIA:/etc/passwd'}})
        self.assertTrue(ds2.suppressed)

    def test_safe_restart_coalescing_deferral_and_worker_guard(self):
        import sqlite3, tempfile
        # 1. /restart defers with active-work count, coalesces duplicate calls, shows in /status, notifies all rooms
        with r._db_lock, r.DB:
            r.DB.execute("insert into tasks values('-2:499:owner-1',1,99201,'running','research')")
        with patch.object(r.subprocess,'Popen') as pop:
            r.handle(self.t,msg('/restart',485))
            r.handle(self.t,msg('/restart',486))
        pop.assert_called_once()
        cmd=pop.call_args.args[0]
        self.assertEqual(cmd[0],'systemd-run')
        self.assertIn('--unit=taemong-gateway-self-restart',cmd)
        self.assertIn('worker',cmd)
        self.assertIn('taemong-gateway.service',cmd)
        sent=[kw['text'] for m,kw in self.t.events if m=='sendMessage']
        self.assertTrue(any('실행 중인 작업 1건' in s for s in sent))
        self.assertTrue(any('이미 서비스 재시작이 예약되어 있어' in s for s in sent))
        self.assertTrue(r._is_restart_pending())

        # /status reports pending restart while still working on fast lane
        t_st=Telegram()
        r.enqueue([
            {'update_id':99202,'message':msg('hold-until-restarted',485)},
            {'update_id':99203,'message':msg('/status',485)},
        ])
        with patch.object(r,'handle') as handler:
            self.assertTrue(r.dispatch_one(t_st,cb=False))
            handler.assert_called_once()
        self.assertTrue(r.dispatch_one(t_st,cb=2))
        st_texts=[kw['text'] for m,kw in t_st.events if m=='sendMessage']
        self.assertTrue(any('재시작 대기 중' in s for s in st_texts))

        # Scheduled jobs do not start while restart is pending
        job,=r.due_jobs(self.now)
        with patch.object(r,'run_claude') as rc:
            r.execute_job(self.t,job)
        rc.assert_not_called()

        # _notify_restart notifies BOTH coalesced rooms even after 10 min wait (TTL 1800s)
        info=json.loads(r.kv_get('restart_notify'))
        self.assertEqual(info['rooms'],['-2:485','-2:486'])
        info['ts']=r.time.time()-600
        r.kv_set('restart_notify',json.dumps(info))
        t_boot=Telegram()
        self.assertTrue(r._notify_restart(t_boot))
        boot_tids=[kw.get('message_thread_id') for m,kw in t_boot.events if m=='sendMessage' and '재시작 완료' in kw.get('text','')]
        self.assertEqual(sorted(boot_tids),[485,486])

        # Stale restart_pending (no lock held & past grace window) auto-clears
        r.kv_set('restart_pending',json.dumps({'rooms':['-2:485'],'ts':r.time.time()-30,'deadline':r.time.time()+300}))
        self.assertFalse(r._is_restart_pending())
        self.assertEqual(r.kv_get('restart_pending'),'')

        # recover_inbound clears restart_pending on startup
        r.kv_set('restart_pending',json.dumps({'rooms':['-2:485'],'ts':r.time.time(),'deadline':r.time.time()+300}))
        r.recover_inbound()
        self.assertFalse(r.kv_get('restart_pending'))

        # 2. execute_job increments _inflight so _wait_drain waits for active scheduled jobs
        entered=threading.Event();release=threading.Event();seen_inflight=[]
        def slow_job(*a):
            with r._inflight_cond:
                seen_inflight.append(r._inflight)
            entered.set();release.wait(2);return 'job-ok'
        with patch.object(r,'claude_env',return_value={}),patch.object(r,'run_claude',side_effect=slow_job):
            th=threading.Thread(target=r.execute_job,args=(self.t,job))
            th.start()
            try:
                self.assertTrue(entered.wait(2))
                self.assertEqual(seen_inflight,[1])
                threading.Timer(0.05,release.set).start()
                self.assertTrue(r._wait_drain(2.0))
            finally:
                release.set();th.join(3)

        # 3. End-to-end restart_guard worker: waits for active work, coalesces cross-process call, aborts on timeout
        import importlib.util
        spec=importlib.util.spec_from_file_location('restart_guard',str(r.BASE/'scripts/restart_guard.py'))
        rg=importlib.util.module_from_spec(spec);spec.loader.exec_module(rg)
        with tempfile.TemporaryDirectory() as td:
            td_p=Path(td)
            db_p=td_p/'state.db';lock_p=td_p/'restart.lock'
            orig_ts=r.time.time()-10
            with sqlite3.connect(db_p) as sdb:
                sdb.executescript("""
                    create table kv(k text primary key, v text);
                    create table inbound(id integer primary key, state text);
                    create table tasks(room text, n integer, state text);
                    create table runs(job text, slot integer, state text, deadline real);
                    insert into inbound values(1,'effect');
                """)
                sdb.execute("insert into kv values('restart_notify',?)",(json.dumps({'rooms':['-2:485'],'room':'-2:485','ts':orig_ts}),))
                sdb.execute("insert into kv values('restart_pending',?)",(json.dumps({'rooms':['-2:485'],'ts':orig_ts,'deadline':orig_ts+900}),))
            restarts=[]
            rc_box=[]
            def _run_w():
                rc_box.append(rg.run_worker(
                    str(db_p),str(lock_p),service='taemong-relay.service',
                    delay=0.0,wait_timeout=5.0,poll_interval=0.05,
                    is_active_fn=lambda svc:True,
                    restart_fn=lambda svc:(restarts.append(svc),0)[1],
                ))
            wt=threading.Thread(target=_run_w,daemon=True)
            wt.start()
            try:
                r.time.sleep(0.15)
                self.assertTrue(wt.is_alive())
                self.assertEqual(restarts,[])
                # Cross-process schedule-state detects flock held -> returns 'held' and merges room
                dup=subprocess.run(
                    ['/usr/bin/python3','-I','-B',str(r.BASE/'scripts/restart_guard.py'),
                     'schedule-state','--db',str(db_p),'--lock',str(lock_p),'--room','-2:486','--wait-timeout','60'],
                    capture_output=True,text=True,timeout=5,
                )
                self.assertEqual(dup.returncode,0,dup.stderr)
                self.assertEqual(dup.stdout.strip(),'held')
                # Finish active inbound task -> worker refreshes notify ts & triggers single restart
                with sqlite3.connect(db_p) as sdb:
                    sdb.execute("update inbound set state='done' where id=1")
                wt.join(3)
                self.assertFalse(wt.is_alive())
            finally:
                if wt.is_alive():
                    with sqlite3.connect(db_p) as sdb:
                        sdb.execute("update inbound set state='done' where id=1")
                    wt.join(2)
            self.assertEqual(rc_box,[0])
            self.assertEqual(restarts,['taemong-relay.service'])
            with sqlite3.connect(db_p) as sdb:
                n_info=json.loads(sdb.execute("select v from kv where k='restart_notify'").fetchone()[0])
                self.assertEqual(n_info['rooms'],['-2:485','-2:486'])
                self.assertGreater(n_info['ts'],orig_ts)

            # (b) Worker enters shutdown at the wait cap; startup clears pending
            restarts.clear()
            with sqlite3.connect(db_p) as sdb:
                sdb.execute("update inbound set state='effect' where id=1")
                sdb.execute("insert or replace into kv values('restart_pending','{\"ts\":100,\"deadline\":9999999999}')")
            ab_rc=rg.run_worker(
                str(db_p),str(lock_p),service='taemong-relay.service',
                delay=0.0,wait_timeout=0.15,poll_interval=0.05,
                is_active_fn=lambda svc:True,
                restart_fn=lambda svc:(restarts.append(svc),0)[1],
            )
            self.assertEqual(ab_rc,0)
            self.assertEqual(restarts,['taemong-relay.service'])

    def test_edited_message_queued_completed_dedup_steer_and_shared(self):
        # 1. Queued message edited before dispatch updates payload in place (single run with edited text)
        t=Telegram()
        m1=dict(msg('원래 오타 메시지',490),message_id=501)
        m1_edit=dict(msg('수정된 최종 메시지',490),message_id=501,edit_date=1700000100)
        r.enqueue([{'update_id':9501,'message':m1}])
        r.enqueue([{'update_id':9502,'edited_message':m1_edit}])
        seen_prompts=[]
        def cap_claude(room,prompt,route,note):
            seen_prompts.append(prompt)
            return '수정 반영 완료'
        with patch.object(r,'run_claude',side_effect=cap_claude):
            self.assertTrue(r.dispatch_one(t,cb=0))
            self.assertFalse(r.dispatch_one(t,cb=0))
        self.assertEqual(len(seen_prompts),1)
        self.assertIn('수정된 최종 메시지',seen_prompts[0])
        self.assertNotIn('원래 오타 메시지',seen_prompts[0])

        # 2. Identical text edit is deduped; changed text edit after completion triggers revised turn
        r.enqueue([{'update_id':9503,'edited_message':m1_edit}])
        with patch.object(r,'run_claude',side_effect=cap_claude):
            self.assertTrue(r.dispatch_one(t,cb=0))
        self.assertEqual(len(seen_prompts),1)

        m1_edit2=dict(msg('두 번째로 고친 질문',490),message_id=501,edit_date=1700000200)
        r.enqueue([{'update_id':9504,'edited_message':m1_edit2}])
        with patch.object(r,'run_claude',side_effect=cap_claude):
            self.assertTrue(r.dispatch_one(t,cb=0))
        self.assertEqual(len(seen_prompts),2)
        self.assertIn('(수정된 메시지) 두 번째로 고친 질문',seen_prompts[1])

        # 3. Live running task edited -> steered immediately via cb=2 fast lane
        started=threading.Event();release=threading.Event()
        steer_prompts=[]
        def slow_claude(room,prompt,route,note):
            steer_prompts.append(prompt)
            if len(steer_prompts)==1:
                started.set()
                release.wait(4)
                return '수정 전 초안'
            return '실시간 수정 답장'
        m2=dict(msg('실행 중 원본',491),message_id=502)
        m2_edit=dict(msg('실행 중 바뀐 질문',491),message_id=502,edit_date=1700000300)
        r.enqueue([{'update_id':9505,'message':m2}])
        t2=Telegram()
        th=threading.Thread(target=lambda:r.dispatch_one(t2,cb=0))
        with patch.object(r,'run_claude',side_effect=slow_claude):
            th.start()
            self.assertTrue(started.wait(3.0))
            r.enqueue([{'update_id':9506,'edited_message':m2_edit}])
            self.assertTrue(r.dispatch_one(t2,cb=2))
            self.assertIn(r.control.STEER_ACK,str(t2.events))
            release.set()
            th.join(5.0)
        self.assertFalse(th.is_alive())
        self.assertEqual(len(steer_prompts),2)
        self.assertIn('실행 중 바뀐 질문',steer_prompts[1])
        self.assertNotIn('수정 전 초안',str(t2.events))

        # 4. Granted guest edits message to add @taemong_bot -> bot responds
        t3=Telegram()
        r.room_access.set_level(r, '-4:326', 8, r.room_access.CHAT, label='g8')
        g_edit={'message_id':601,'chat':{'id':-4,'type':'supergroup'},'message_thread_id':326,'is_topic_message':True,
                'from':{'id':8,'first_name':'G'},'text':'@taemong_bot 이제 불러짐?','edit_date':1700000400}
        r.enqueue([{'update_id':9507,'edited_message':g_edit}])
        with patch.object(r,'BOT','taemong_bot'),patch.object(r,'guest_answer',return_value='응 이제 보여!'):
            self.assertTrue(r.dispatch_one(t3,cb=0))
        self.assertTrue(any('응 이제 보여!' in kw.get('text','') for m,kw in t3.events if m=='sendMessage'))

    def test_audit_fixes_fastlane_utf8_gmail_quota_claude_stream_card_restart(self):
        import base64, importlib.util, sqlite3, tempfile
        import adapters, quota_sync

        # 1. edited_message routed to cb=2 whose target already finished requeues to cb=0 without running model on cb=2
        t_ef=Telegram()
        m_orig=dict(msg('원본 실행',492),message_id=701)
        m_edit=dict(msg('늦게 도착한 수정',492),message_id=701,edit_date=1700001000)
        sc=r.scope('-2:492')
        r.enqueue([{'update_id':9601,'message':m_orig}])
        with patch.object(r,'run_claude',return_value='원본 응답'):
            self.assertTrue(r.dispatch_one(t_ef,cb=0))
        # Simulate race: intake saw active_mids while running, but by dispatch time task is already finished
        fake_job=r.control.Job((sc,1));fake_job.model=True
        r.control.active[(sc,1)]=fake_job
        r.control.active_mids[(sc,701)]=(sc,1)
        try:
            r.enqueue([{'update_id':9602,'edited_message':m_edit}])
        finally:
            r.control.active.pop((sc,1),None)
            r.control.active_mids.pop((sc,701),None)
        called_on=[]
        def cap_requeue(room,prompt,route,note):
            called_on.append(prompt)
            return '재큐잉 응답'
        with patch.object(r,'run_claude',side_effect=cap_requeue):
            # cb=2 returns quickly without invoking model
            self.assertTrue(r.dispatch_one(t_ef,cb=2))
            self.assertEqual(called_on,[])
            # Re-queued row is preserved in cb=0 and executes on normal worker
            self.assertTrue(r.dispatch_one(t_ef,cb=0))
        self.assertEqual(len(called_on),1)
        self.assertIn('늦게 도착한 수정',called_on[0])

        # 2. UTF-8 4KB chunk boundary incremental decoding in control.child (no replacement char)
        j_utf=r.control.Job((sc,99))
        chunks_seen=[]
        py_prog="import sys; sys.stdout.buffer.write(b'a'*4095 + '한글경계테스트'.encode('utf-8')); sys.stdout.buffer.flush()"
        cp=r.control.child(j_utf,[r.PY,'-I','-B','-c',py_prog],input='',capture_output=True,text=True,timeout=10,on_chunk=chunks_seen.append)
        self.assertEqual(cp.returncode,0)
        joined=''.join(chunks_seen)
        self.assertNotIn('\ufffd',joined)
        self.assertIn('한글경계테스트',joined)

        # 3. Gmail attachment >200KB succeeds with raised max_bytes in api_call
        raw_att=b'X'*240000
        b64_att=base64.urlsafe_b64encode(raw_att).decode()
        resp_json=json.dumps({'size':len(raw_att),'data':b64_att}).encode()
        class FakeGmailResp:
            status=200
            def read(self,n=-1):return resp_json[:n] if n and n>0 else resp_json
        class FakeGmailConn:
            def __init__(self,host,timeout=20):self.host=host
            def request(self,*a,**kw):pass
            def getresponse(self):return FakeGmailResp()
            def close(self):pass
        with tempfile.TemporaryDirectory() as td, \
             patch.dict(os.environ,{'GMAIL_ACCESS_TOKEN':'tok_test_ok'}), \
             patch.object(adapters.http.client,'HTTPSConnection',FakeGmailConn):
            ws=Path(td)
            sz=adapters.gmail_attachment('msg123','att456',ws/'big.bin',ws)
            self.assertEqual(sz,len(raw_att))
            self.assertEqual((ws/'big.bin').read_bytes(),raw_att)

        # 4. quota_sync.parse_agy_usage parses real ISO UTC timestamps as well as KST
        real_agy_out=(
            'Gemini Models\tWeekly Limit Remaining\t51%\t2026-12-22T03:37:38Z\n'
            'Gemini Models\tFive Hour Limit Remaining\t18%\t2026-12-15T18:37:38Z\n'
        )
        wins=quota_sync.parse_agy_usage(real_agy_out)
        self.assertEqual(wins['weekly']['remaining_pct'],51.0)
        self.assertIsNotNone(wins['weekly']['reset_at'])
        self.assertEqual(wins['five_hour']['remaining_pct'],18.0)
        self.assertIsNotNone(wins['five_hour']['reset_at'])

        # 5. claude_result classifies AuthError & keeps sanitized failure detail; execute_job stops retrying on AuthError
        auth_p=subprocess.CompletedProcess(['claude'],1,'','Error: Not signed in, please login')
        with self.assertRaises(r.AuthError):
            r.claude_result(auth_p,'sonnet')
        err_p=subprocess.CompletedProcess(['claude'],2,'','unexpected flag --broken')
        with self.assertRaises(RuntimeError) as cm:
            r.claude_result(err_p,'sonnet')
        self.assertIn('unexpected flag',str(cm.exception))
        job_a,=r.due_jobs(self.now)
        with patch.object(r,'claude_env',return_value={}),patch.object(r,'run_claude',side_effect=r.AuthError('login needed')):
            r.execute_job(self.t,job_a)
        st_row=r.DB.execute('select state,attempts from runs where job=? and slot=?',(job_a['id'],int(job_a.slot.timestamp()))).fetchone()
        self.assertEqual(st_row[0],'failed')

        # 6. _stream_cb catches AGY step_update.usage & cache_read_tokens for max_task_tokens enforcement
        j_tok=r.control.Job((sc,100))
        cb_tok=r._stream_cb(self.t,'-2:492',None,job=j_tok,max_tok=100)
        cb_tok(json.dumps({'step_update':{'step_type':'agent_response','usage':{'input_tokens':50,'cache_read_tokens':600,'output_tokens':10}}})+'\n')
        self.assertTrue(j_tok.token_exceeded)
        self.assertTrue(j_tok.stop.is_set())

        # 7. card() treats 'message is not modified' as success so finish() does not send duplicate card
        class NotModTG:
            def __init__(self):self.calls=[]
            def call(self,method,**kw):
                self.calls.append((method,kw))
                if method=='editMessageText':
                    return {'ok':False,'error_code':400,'description':'Bad Request: message is not modified'}
                return {'ok':True,'result':{'message_id':999}}
        ntg=NotModTG()
        r.finish(ntg,'-2:492',123,'✅ 끝')
        self.assertEqual([m for m,_ in ntg.calls],['editMessageText'])

        # 8. control.recover cancels queued task targeted by edited_message /stop
        r.enqueue([{'update_id':9610,'message':dict(msg('대기 작업',493),message_id=710)}])
        r.enqueue([{'update_id':9611,'edited_message':dict(msg('/stop',493),message_id=711)}])
        with r._db_lock,r.DB:
            # Force target task back to queued to test crash-recovery path specifically
            sc93=r.scope('-2:493')
            r.DB.execute("update tasks set state='queued' where room=? and n=1",(sc93,))
            r.DB.execute("update inbound set state='queued' where id in (9610,9611)")
            r.DB.execute('insert or replace into controls values(9611,1)')
            r.control.recover()
            st93=r.DB.execute('select state from tasks where room=? and n=1',(sc93,)).fetchone()[0]
        self.assertEqual(st93,'cancelled')

        # 9. restart_guard honours dynamic force=True flag in restart_pending while waiting
        spec=importlib.util.spec_from_file_location('restart_guard_f',str(r.BASE/'scripts/restart_guard.py'))
        rg=importlib.util.module_from_spec(spec);spec.loader.exec_module(rg)
        with tempfile.TemporaryDirectory() as td:
            db_p=Path(td)/'state.db';lock_p=Path(td)/'restart.lock'
            with sqlite3.connect(db_p) as sdb:
                sdb.executescript("""
                    create table kv(k text primary key, v text);
                    create table inbound(id integer primary key, state text);
                    create table tasks(room text, n integer, state text);
                    create table runs(job text, slot integer, state text, deadline real);
                    insert into inbound values(1,'effect');
                """)
                sdb.execute("insert into kv values('restart_pending',?)",(json.dumps({'force':False,'ts':r.time.time(),'deadline':r.time.time()+900}),))
            restarts=[]
            wt=threading.Thread(target=lambda:rg.run_worker(
                str(db_p),str(lock_p),delay=0.0,wait_timeout=5.0,poll_interval=0.05,
                is_active_fn=lambda s:True,restart_fn=lambda s:(restarts.append(s),0)[1],
            ),daemon=True)
            wt.start()
            r.time.sleep(0.12)
            self.assertEqual(restarts,[])
            with sqlite3.connect(db_p) as sdb:
                sdb.execute("insert or replace into kv values('restart_pending',?)",(json.dumps({'force':True,'ts':r.time.time(),'deadline':r.time.time()+900}),))
            wt.join(3)
            self.assertFalse(wt.is_alive())
            self.assertEqual(restarts,['taemong-gateway.service'])

            # 10. schedule_state coalescing must never downgrade force=True back to False
            rg.schedule_state(str(db_p),str(lock_p),room='-2:492',wait_timeout=300,force=True)
            rg.schedule_state(str(db_p),str(lock_p),room='-2:493',wait_timeout=300,force=False)
            self.assertTrue(rg._is_forced(str(db_p)))

        # 11. Granted guest AGY RateLimitError via dispatch_one delivers once and marks inbound done (no 4x spam retry)
        t_gl=Telegram()
        r.room_access.set_level(r, '-4:326', 8, r.room_access.CHAT, label='g8')
        r.kv_set('model:'+r.scope('-4:326'),json.dumps({'engine':'agy','model':'gemini-4-neon-high'}))
        r.enqueue([{'update_id':9620,'message':{'message_id':720,'chat':{'id':-4,'type':'supergroup'},'message_thread_id':326,'is_topic_message':True,'from':{'id':8,'first_name':'G'},'text':'@taemong_bot 질문'}}])
        with patch.object(r,'BOT','taemong_bot'), \
             patch.object(r,'guest_agy_answer',side_effect=r.RateLimitError('agy limit')) as gagy_d:
            self.assertTrue(r.dispatch_one(t_gl,cb=0))
            self.assertFalse(r.dispatch_one(t_gl,cb=0))
        gagy_d.assert_called_once()
        st9620=r.DB.execute('select state from inbound where id=9620').fetchone()[0]
        self.assertEqual(st9620,'done')
        self.assertEqual(len([m for m,_ in t_gl.events if m=='sendMessage']),1)

        # 12. RATE_PAT takes precedence over AUTH_PAT in claude_result & run_codex; stdout 'login' does not fake AuthError
        fake_rl=subprocess.CompletedProcess(['claude'],1,'please login or wait: rate limit exceeded 429','')
        with self.assertRaises(r.RateLimitError):
            r.claude_result(fake_rl,'sonnet')
        fake_cx=subprocess.CompletedProcess(['codex'],1,'{"type":"item","text":"login helper"}\n'*20,'stderr fatal boom')
        with patch.object(r.control,'run',return_value=fake_cx):
            with self.assertRaises(RuntimeError) as ctx_cx:
                r.run_codex('-2:492','hi',{'engine':'codex','model':'gpt-5'},'note')
        self.assertNotIsInstance(ctx_cx.exception,r.AuthError)

        # 13. Private owner system_note includes reply style, shared room excludes it
        sn_priv=r.system_note(-2,18273,{'engine':'agy','model':'gemini-4-neon-high','name':'t'},room_mode='research')
        self.assertIn('[답변형식]',sn_priv)
        sn_chat=r.system_note(-2,18273,{'engine':'claude','model':'sonnet','name':'t'},room_mode='chat')
        self.assertIn('[답변형식]',sn_chat)
        sn_shared=r.system_note(-2,326,{'engine':'agy','model':'gemini-4-neon-high','name':'lib','ephemeral_guest':True},room_mode='research')
        self.assertNotIn('[답변형식]',sn_shared)

        # 14. 429 flood-control cooldown skips intermediate card edits and prevents finish() double-tap
        r._chat_flood_until.clear()
        class FloodTG:
            def __init__(self):self.calls=[]
            def call(self,method,**kw):
                self.calls.append((method,kw))
                return {'ok':False,'error_code':429,'description':'Too Many Requests: retry after 12','parameters':{'retry_after':12}}
        ftg=FloodTG()
        r.finish(ftg,'-2:492',123,'✅ 끝')
        self.assertEqual([m for m,_ in ftg.calls],['editMessageText'])
        self.assertTrue(r._is_flooded(-2))
        self.assertEqual(r.card(ftg,'-2:492',123,'🔄 작업 중'),123)
        self.assertEqual(len(ftg.calls),1)
        r._chat_flood_until.clear()

        # 15. Token & reply optimization: fast_chat lean prompt, stable system note, ctx dedup, same-engine AGY compaction
        self.assertTrue(r._FAST_CHAT_PAT.fullmatch('야'))
        self.assertTrue(r._FAST_CHAT_PAT.fullmatch('안녕'))
        self.assertTrue(r._FAST_CHAT_PAT.fullmatch('고마워'))
        self.assertFalse(r._FAST_CHAT_PAT.fullmatch('응'))
        self.assertFalse(r._FAST_CHAT_PAT.fullmatch('알았어'))
        self.assertFalse(r._FAST_CHAT_PAT.fullmatch('고쳐'))
        self.assertFalse(r._FAST_CHAT_PAT.fullmatch('ㄱㄱ'))
        fc_seen=[]
        r.kv_set('model:'+r.scope('-2:495'),json.dumps({'engine':'codex','model':'gpt-6.3-astra'}))
        r.kv_set('cturns:'+r.scope('-2:495'),5)
        with patch.dict(r.CONF,fast_chat_enabled=True,fast_chat_route={'engine':'agy','model':'gemini-4-hydrogen-low'}), \
             patch.object(r,'run_agy',side_effect=lambda rm,pr,rt,nt: (fc_seen.append((rt,nt,pr)),'응! 뭐 도와줄까?')[1]):
            r.handle(self.t,msg('야',495))
        self.assertEqual(len(fc_seen),1)
        self.assertTrue(fc_seen[0][0].get('_fast_chat'))
        self.assertLess(len(fc_seen[0][1]),120)
        self.assertNotIn('이 방 참고 자료',fc_seen[0][2])
        self.assertEqual(int(r.kv_get('cturns:'+r.scope('-2:495'))),5)

        # Static base_note_hash stays stable across turns & unchanged dynamic refs/handoff dedup on turn 2
        r.kv_set('model:'+r.scope('-2:496'),json.dumps({'engine':'claude','model':'sonnet'}))
        r.clean_assets(r.scope('-2:496'),'memory','policy_rule','ALWAYS_KEEP')
        r.clean_assets(r.scope('-2:496'),'memory','alpha_fact','ALPHA_DETAIL')
        cl_calls=[]
        def fake_cl(rm,pr,rt,nt):
            cl_calls.append((dict(rt),nt,pr))
            rt['_result']='11111111-1111-1111-1111-111111111111'
            return '확인'
        with patch.object(r,'run_claude',side_effect=fake_cl):
            r.handle(self.t,msg('alpha_fact 알려줘',496))
            r.handle(self.t,msg('alpha_fact 다시',496))
        self.assertEqual(cl_calls[0][0]['_base_note_hash'],cl_calls[1][0]['_base_note_hash'])
        self.assertIn('ALWAYS_KEEP',cl_calls[0][1])
        self.assertIn('ALPHA_DETAIL',cl_calls[0][1])
        self.assertEqual(cl_calls[1][0]['_dyn_note_delta'],'')
        self.assertFalse(cl_calls[1][0]['_dyn_note_changed'])

        # Same-engine AGY compaction uses lightweight compact_route (gemini-4-hydrogen-low) without cross-provider call
        r.kv_set('model:'+r.scope('-2:497'),json.dumps({'engine':'agy','model':'gemini-4-neon-high'}))
        r.store.record(r.DATA,r.scope('-2:497'),'user','작업 진행 내용')
        cmp_routes=[]
        with patch.dict(r.CONF,compact_route={'engine':'agy','model':'gemini-4-hydrogen-low'}), \
             patch.object(r,'run_agy',side_effect=lambda rm,pr,rt,nt: (cmp_routes.append(dict(rt)),'[핵심:] 요약됨')[1]):
            r.compact_conversation('-2:497')
        self.assertEqual(cmp_routes[0]['engine'],'agy')
        self.assertEqual(cmp_routes[0]['model'],'gemini-4-hydrogen-low')

        # 16. Round 3 token/caching: shared room session persistence, compaction summary preservation, recent() 10m attach cap, fast_chat fallback
        with patch.dict(r.CONF,share_rooms=['-2:498'],ephemeral_shared_rooms=False):
            r.kv_set('model:'+r.scope('-2:498'),json.dumps({'engine':'codex','model':'gpt-6.3-astra'}))
            cx_resumes=[]
            def fake_cx_r(rm,pr,rt,nt):
                cx_resumes.append((rt.get('ephemeral'),rt.get('_resume')))
                rt['_result']='22222222-2222-2222-2222-222222222222'
                return '결정: 캐시 유지\n핵심: 공유방 세션 활성화'
            with patch.object(r,'run_codex',side_effect=fake_cx_r):
                r.handle(self.t,msg('첫번째',498))
                r.handle(self.t,msg('두번째',498))
            self.assertEqual(cx_resumes,[(False,None),(False,'22222222-2222-2222-2222-222222222222')])
            summ498=r.store.summary(r.DATA,r.scope('-2:498'))
            self.assertIn('핵심: 공유방 세션 활성화',summ498)
        # fast_chat fallback to Codex when AGY hits RateLimitError
        r.kv_set('model:'+r.scope('-2:499'),json.dumps({'engine':'codex','model':'gpt-6.3-astra'}))
        with patch.dict(r.CONF,fast_chat_enabled=True,fast_chat_route={'engine':'agy','model':'gemini-4-hydrogen-low'}), \
             patch.object(r,'run_agy',side_effect=r.RateLimitError('agy 429')), \
             patch.object(r,'run_codex',return_value='코덱스 폴백 인사') as fcx_fb:
            r.handle(self.t,msg('야',499))
        fcx_fb.assert_called_once()
        # recent() does not re-attach >10min old files in LIB
        old_img=r.INBOX/('a'*32+'_old.png');old_img.write_bytes(b'\x89PNG')
        with r._db_lock,r.DB:
            r.DB.execute('insert into turns values(?,?,?,?,?)',('-4:326',r.time.time()-3600,'G','예전 사진',json.dumps([str(old_img)])))
        _,rpaths=r.recent('-4:326')
        self.assertNotIn(old_img,rpaths)

        # 17. Round 4 security & reliability hardening: guard Grep/restart block, LIB sandbox, _agy_unrestricted mode, _send_chunk ambiguous/deleted reply, media edit dedup, photo ext default
        from test_phase1 import cli
        p_grep=cli('core/guard.py',str(root/'missing'),'-2:499',str(root),stdin=json.dumps({'tool_name':'Grep','tool_input':{'path':'.','pattern':'TOKEN'}}))
        self.assertEqual(json.loads(p_grep.stdout)['hookSpecificOutput']['permissionDecision'],'deny')
        p_rst=cli('core/guard.py',str(root/'missing'),'-2:499',stdin=json.dumps({'tool_name':'Bash','tool_input':{'command':'systemctl --user restart taemong-relay.service'}}))
        self.assertEqual(json.loads(p_rst.stdout)['hookSpecificOutput']['permissionDecision'],'deny')
        self.assertIn('sandbox_mode="read-only"',r.codex_flags('-2:326',route={'ephemeral_guest':True}))
        self.assertEqual(r.claude_tools('-2:326',{'_grant_level':r.room_access.WORK}),'Read,Write,Edit,Glob,Grep,Bash,WebSearch,WebFetch')
        self.assertEqual(r.claude_tools('-2:326',{'ephemeral_guest':True}),'WebSearch,WebFetch')
        _mp = patch.object(r.control, 'mode', return_value='chat'); _mp.start(); self.addCleanup(_mp.stop)
        with patch.dict(r.CONF,agy_skip_permissions=True):
            self.assertFalse(r._agy_unrestricted('-2:500',{'engine':'agy'}))
        # _send_chunk does NOT double-send on ambiguous {} and recovers on 400 replied-message-not-found
        class AmbTG:
            def __init__(self,resps):self.resps=list(resps);self.calls=[]
            def call(self,method,**kw):
                self.calls.append((method,kw))
                return self.resps.pop(0)
        atg=AmbTG([{}])
        r._send_chunk(atg,-2,500,10,'hello')
        self.assertEqual(len(atg.calls),1)
        rtg=AmbTG([{'ok':False,'error_code':400,'description':'Bad Request: message to be replied not found'},{'ok':True,'result':{'message_id':11}}])
        res_rec=r._send_chunk(rtg,-2,500,10,'hello')
        self.assertTrue(res_rec.get('ok'))
        self.assertIsNone(rtg.calls[1][1]['reply_to_message_id'])
        # _attach_ext defaults photo without extension to .jpg; _check_msg_dedup distinguishes replaced media
        self.assertEqual(r._attach_ext(Path('/tmp/noext'),{},'photo'),'.jpg')
        m1={'message_id':880,'caption':'same','photo':[{'file_unique_id':'u1'}]}
        m2={'message_id':880,'caption':'same','photo':[{'file_unique_id':'u2'}],'_edited':True}
        self.assertFalse(r._check_msg_dedup('-2:500',m1))
        self.assertFalse(r._check_msg_dedup('-2:500',m2))
        self.assertTrue(r._check_msg_dedup('-2:500',m2,peek=True))
        # quota_sync sanitized env strips secrets & clears stale AGY reset_at when now_ts is supplied
        import quota_sync
        with patch.dict(os.environ,TELEGRAM_BOT_TOKEN='secret_tok',NOTION_TOKEN='ntok'):
            senv=quota_sync._sanitized_env()
        self.assertNotIn('TELEGRAM_BOT_TOKEN',senv)
        self.assertNotIn('NOTION_TOKEN',senv)
        stale_wins=quota_sync.parse_agy_usage('Gemini Models\tFive Hour Limit Remaining\t18%\t2026-12-15T18:37:38Z\n', now_ts=1797360000.0)
        self.assertIsNone(stale_wins['five_hour']['reset_at'])

        # 18. Round 5 polish: md_to_html nested heading bold, chunks HTML cap with fence, weekly JSON preamble, parallel gmail_search order, reply-before-bookkeeping order
        h_out=r.md_to_html('### **Step 1**: 완료\n[파일](file:///tmp/a.py)')
        self.assertNotIn('<b><b>',h_out)
        self.assertIn('<b>Step 1: 완료</b>',h_out)
        self.assertIn('<code>파일</code>',h_out)
        big_fence='```html\n'+('<div>a&b</div>\n'*140)+'```'
        c_parts=list(r.chunks(big_fence))
        self.assertGreaterEqual(len(c_parts),2)
        self.assertTrue(all(len(r.md_to_html(cp))<=4096 for cp in c_parts))
        # weekly job handles prose preamble + fenced JSON
        wdir=r.DATA/'cron'/'-2_5_1';wdir.mkdir(parents=True,exist_ok=True)
        (wdir/'phrases.json').write_text(json.dumps({'phrases':{'read':['old']*5}}))
        wdt=datetime.datetime(2025,1,5,4,0,tzinfo=r.KST)
        wjob,=r.due_jobs(wdt);self.assertTrue(r.start_job(wjob))
        with patch.dict(r.CONF,allow_scheduled_scripts=True), \
             patch.object(r,'run_claude',return_value='갱신 결과:\n```json\n{"read":["새 문서 확인 중…","목록 검토 하는 중…"]}\n```'):
            wres=r.run_job(self.t,wjob,wdt)
        self.assertIn('changed: 1/1',wres)
        # parallel gmail_search preserves message order
        class FakeSearchResp:
            def __init__(self,body):self.status=200;self._b=json.dumps(body).encode()
            def read(self,n=-1):return self._b[:n] if n>=0 else self._b
        class FakeSearchConn:
            def __init__(self,host,timeout=20):self.path=''
            def request(self,method,path,body=None,headers=None):self.path=path
            def getresponse(self):
                if 'messages?' in self.path:
                    return FakeSearchResp({'messages':[{'id':'m1'},{'id':'m2'},{'id':'m3'}]})
                mid=self.path.split('/messages/')[1].split('?')[0]
                return FakeSearchResp({'snippet':'sn_'+mid,'payload':{'headers':[{'name':'Subject','value':'Sub_'+mid}]}})
            def close(self):pass
        with patch.dict(os.environ,{'GMAIL_ACCESS_TOKEN':'tok_ok'}),patch.object(adapters.http.client,'HTTPSConnection',FakeSearchConn):
            g_rows=adapters.gmail_search('test',limit=3)
        self.assertEqual([x['id'] for x in g_rows],['m1','m2','m3'])
        # reply is sent before post-turn handoff DB bookkeeping
        order=[]
        orig_handoff=r.handoff
        def track_handoff(*a,**kw):
            order.append('handoff')
            return orig_handoff(*a,**kw)
        class OrderTG:
            def call(self,method,**kw):
                if method=='sendMessage' and '최종 답변 완료' in kw.get('text',''):order.append('send')
                return {'ok':True,'result':{'message_id':99}}
        with patch.object(r,'run_claude',return_value='최종 답변 완료\n\n다음 할 일: 없음'), \
             patch.object(r,'run_codex',return_value='최종 답변 완료\n\n다음 할 일: 없음'), \
             patch.object(r,'handoff',side_effect=track_handoff):
            r.handle(OrderTG(),msg('복잡한 코드 아키텍처를 분석해서 설명해 줘',501))
        self.assertIn('send',order);self.assertIn('handoff',order)
        self.assertLess(order.index('send'),order.index('handoff'))


if __name__=='__main__':unittest.main(verbosity=2)
