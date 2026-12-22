import _paths
import sys, os, unittest, time, json, datetime, sqlite3
from pathlib import Path
from unittest.mock import patch, Mock
from test_phase2 import Telegram,r,root,tmp,a,store

class Fixes(unittest.TestCase):
    def setUp(self):
        self.t=Telegram()
        self.now=datetime.datetime(2026,1,1,23,59,tzinfo=r.KST)
        r.CONF['share_rooms']=['-2:10','-2:11','-3:11','-2:4837','-2:6707']
        with r.DB:
            for table in ('inbound','runs','usage','kv','versions','shared'):
                if r.DB.execute('select 1 from sqlite_master where name=?',(table,)).fetchone():
                    r.DB.execute('delete from '+table)
    def send(self,text,room='1:0',uid=1):
        c,i=map(int,room.split(':'))
        r.handle(self.t,{'chat':{'id':c,'type':'private' if c==1 else 'supergroup'},'from':{'id':uid},'message_id':9,'message_thread_id':i,'is_topic_message':bool(i),'text':text})
    def test_poll_restart(self):
        # Production keeps managed policy latched for surviving daemon workers.
        # This test mocks every worker; restore process globals for other tests.
        self.addCleanup(setattr,r.control,'managed',r.control.managed)
        self.addCleanup(setattr,r,'BOT_ID',r.BOT_ID)
        u={'update_id':7,'message':{'text':'x'}}
        class Stop(BaseException):pass
        self.t.call=Mock(side_effect=[{'ok':True,'result':{'id':3}},{'ok':True,'result':[u,u]},Stop()])
        with patch.object(r,'load_token'),patch.object(r,'TG',return_value=self.t),patch.object(r,'listen'),patch.object(r.threading,'Thread'),self.assertRaises(Stop):r.main()
        self.assertEqual(int(r.kv_get('offset')),8)
        with sqlite3.connect(root/'state.db') as db:self.assertEqual(db.execute('select count(*) from inbound').fetchone()[0],1)
        with patch.object(r,'handle') as h:
            r.dispatch_one(self.t);r.enqueue([u]);r.dispatch_one(self.t);h.assert_called_once_with(self.t,u['message'])
    def test_atomic(self):
        with self.assertRaises(KeyError):r.enqueue([{'update_id':3},{}])
        self.assertIsNone(r.kv_get('offset'));self.assertFalse(r.dispatch_one(self.t))
    def test_callback(self):
        r.enqueue([{'update_id':8,'callback_query':{'id':'q'}}])
        with patch.object(r,'callback') as cb:
            r.dispatch_one(self.t,True);r.dispatch_one(self.t,True);cb.assert_called_once()
    def test_late(self):
        self.assertEqual([j['id'] for j in r.due_jobs(self.now+datetime.timedelta(minutes=8))],[r.DAILY])
    def test_backoff(self):
        job,=r.due_jobs(self.now)
        with patch.object(r.time,'time',return_value=self.now.timestamp()),patch.object(r,'run_job',side_effect=ValueError):r.execute_job(self.t,job)
        self.assertFalse(list(r.due_jobs(self.now)))
        self.assertEqual(len(list(r.due_jobs(self.now+datetime.timedelta(minutes=2)))),1)
    def test_ambiguous(self):
        job,=r.due_jobs(self.now);self.t.call=Mock(side_effect=TimeoutError)
        with patch.object(r,'run_codex',return_value='result'):r.execute_job(self.t,job)
        self.assertEqual(r.DB.execute('select state from runs').fetchone()[0],'unknown')
        self.assertFalse(list(r.due_jobs(self.now+datetime.timedelta(minutes=45))))
    def test_daily(self):
        with store.connect(root) as db:
            for i in range(410):store.insert(db,r.scope('-2:5'),'user',f'<{i}>'+('가'*60000 if i==12 else 'x'*420),self.now.timestamp(),str(i))
        with patch.object(r,'run_codex',return_value='partial') as fn:r.run_job(self.t,r.active_jobs()[r.DAILY],self.now)
        prompts=[c.args[1] for c in fn.call_args_list];joined=''.join(prompts)
        self.assertEqual(sum(f'<{i}>' in joined for i in range(410)),410);self.assertEqual(joined.count('가'),60000);self.assertLess(max(map(len,prompts)),50000)
    def test_common(self):
        with patch.object(r,'run_claude',return_value='ok') as f:
            self.send('/common a alphaXYZ','-2:10');self.send('/memory b betaXYZ','-2:10')
            with patch.object(r,'ACCOUNT','B'):self.send('ask','-2:11')
            self.assertIn('alphaXYZ',f.call_args.args[-1]);self.assertNotIn('betaXYZ',f.call_args.args[-1])
            for room in ('-2:4837','-2:6707','-3:11','-2:15'):
                self.send('ask',room);self.assertNotIn('alphaXYZ',str(f.call_args));self.send('/common z forbiddenXYZ',room)
            self.send('/common z forbiddenXYZ','-2:10',2);self.send('ask','-2:11');self.assertNotIn('forbiddenXYZ',str(f.call_args))
    def test_account(self):
        with patch.object(r,'ACCOUNT','A'):r.measure('claude','x',{'input_tokens':473})
        with patch.object(r,'ACCOUNT','B'):self.send('/usage')
        self.assertNotIn('입력 473',str(self.t.events));self.assertIn('미확인',str(self.t.events))
    def test_provider(self):
        p=root/'quota';p.mkdir(exist_ok=True,mode=0o700);f=p/'claude-A.json'
        with patch.object(r,'ACCOUNT','A'),patch.dict(r.CONF,quota_providers=['claude']):
            for age in (0,900):
                f.write_text(json.dumps(dict(provider='claude',account='A',remaining_pct=71,as_of=time.time()-age,reset_at=time.time()+3600)))
                self.send('/usage');self.assertEqual('71%' in self.t.events[-1][1]['text'],age==0)
    def api(self,op,body,status=200):
        with patch.dict(os.environ,GMAIL_ACCESS_TOKEN='dummy',NOTION_TOKEN='dummy'),patch.object(a.http.client,'HTTPSConnection') as h:
            res=h.return_value.getresponse.return_value;res.status=status;res.read.return_value=body
            with patch.object(r,'confirm',return_value=True):self.send('/'+op+' '+('a@example.org|x|y' if op=='gmail' else '1'*32+'|x'))
            self.assertEqual(h.return_value.request.call_count,1);return self.t.events[-1][1]['text']
    def test_gmail_invalid(self):self.assertNotIn('완료',self.api('gmail',b'{"id":true}'))
    def test_notion_invalid(self):self.assertNotIn('완료',self.api('notion',b'{"results":[{}]}'))
    def test_denied(self):self.assertIn('거부',self.api('gmail',b'{}',403))
    def test_delivery(self):
        def call(m,**kw):
            self.t.events.append((m,kw));return {'ok':kw.get('text')!='oops','result':{'message_id':42}}
        self.t.call=call
        with patch.object(r,'run_claude',return_value='oops'):self.send('ask')
        self.assertIn('실패',self.t.events[-1][1]['text'])
    def test_recover_states(self):
        r.enqueue([{'update_id':i,'message':{'id':i}} for i in [1,2]])
        with r.DB:
            r.DB.execute("update inbound set state='running' where id=1")
            r.DB.execute("update inbound set state='effect' where id=2")
        r.recover_inbound()
        with patch.object(r,'handle') as h:
            self.assertTrue(r.dispatch_one(self.t));self.assertFalse(r.dispatch_one(self.t));h.assert_called_once_with(self.t,{'id':1})
        self.assertEqual(list(r.DB.execute('select state,payload from inbound order by id')),[('done',None),('unknown',None)])
    def test_lease_fencing(self):
        first,=r.due_jobs(self.now)
        second,=r.due_jobs(self.now+datetime.timedelta(seconds=121))
        with self.assertRaises(RuntimeError):r.boundary(first)
        with patch.object(r,'run_job') as fn:
            r.execute_job(self.t,second);fn.assert_called_once_with(self.t,second,self.now)
            r.execute_job(self.t,first);self.assertEqual(fn.call_count,1)
        self.assertFalse(list(r.due_jobs(self.now+datetime.timedelta(minutes=12))))
    def test_window(self):
        self.assertFalse(list(r.due_jobs(self.now+datetime.timedelta(minutes=65))))
    def test_partial_send(self):
        job,=r.due_jobs(self.now)
        self.t.call=Mock(side_effect=[{'ok':True},{'ok':False}])
        with patch.object(r,'run_codex',return_value='x'*5000):r.execute_job(self.t,job)
        self.assertEqual(self.t.call.call_count,2)
        self.assertEqual(r.DB.execute('select state from runs').fetchone()[0],'unknown')
    def test_clean_rejection_retry(self):
        job,=r.due_jobs(self.now)
        self.t.call=Mock(return_value={'ok':False,'error_code':429,'parameters':{'retry_after':90}})
        with patch.object(r.time,'time',return_value=self.now.timestamp()),patch.object(r,'run_codex',return_value='x'):r.execute_job(self.t,job)
        self.assertFalse(list(r.due_jobs(self.now+datetime.timedelta(seconds=60))))
        self.assertEqual(len(list(r.due_jobs(self.now+datetime.timedelta(seconds=100)))),1)
    def test_valid_api(self):
        self.assertIn('완료',self.api('gmail',b'{"id":"123abc"}'))
        self.assertIn('완료',self.api('notion',json.dumps({'object':'list','results':[{'object':'block','type':'paragraph','id':'a'*32}]}).encode()))
        self.assertIn('미확인',self.api('gmail',b'not json'))
        self.assertIn('미확인',self.api('notion',b'{}',503))
    def test_quota_source(self):
        p=root/'quota';p.mkdir(exist_ok=True,mode=0o700);f=p/'codex-B.json'
        data=dict(provider='codex',account='B',remaining_pct=41,as_of=time.time(),reset_at=time.time()+3600)
        with patch.object(r,'ACCOUNT','B'),patch.dict(r.CONF,quota_providers=['codex']):
            for bad in ({'account':'A'},{'provider':'claude'},{'reset_at':1},{'remaining_pct':101},{'expires_at':1},{}):
                f.write_text(json.dumps({**data,**bad}));self.send('/usage')
                self.assertEqual('41%' in self.t.events[-1][1]['text'],not bad)
            f.chmod(0o644);self.assertIn('미확인',r.quota('codex'))
    def test_card_fallback(self):
        def call(m,**kw):
            self.t.events.append((m,kw));return {'ok':m!='editMessageText','result':{'message_id':42}}
        self.t.call=call
        with patch.object(r,'run_claude',side_effect=RuntimeError):self.send('ask')
        self.assertEqual(self.t.events[-1][0],'sendMessage');self.assertIn('실패',self.t.events[-1][1]['text'])
    def test_native_failure(self):
        def fake(argv,**kw):
            Path(argv[argv.index('-o')+1]).write_text('partial');return Mock(stdout='',stderr='',returncode=1)
        with patch.object(r.subprocess,'run',fake),self.assertRaises(RuntimeError):r.run_codex('-2:10','x',{},'')
    def test_no_default_share(self):
        self.send('/common x explicit','-2:10')
        with patch.dict(r.CONF,share_rooms=[]):
            self.assertFalse(r.common_note('-2:11'));self.assertFalse(r.common_note('-2:10'))
        with patch.dict(r.CONF,share_rooms=['-2:11']):self.assertFalse(r.common_note('-2:11'))
if __name__=='__main__':
    try:unittest.main(verbosity=2)
    finally:r.DB.close();tmp.cleanup()
