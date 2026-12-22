import _paths
import shutil
import os, sys, json, unittest, subprocess, sqlite3, tempfile, datetime, socket, io, contextlib
from pathlib import Path
from unittest.mock import patch
base=Path(__file__).resolve().parent.parent
tmp=tempfile.TemporaryDirectory(dir=base)
root=Path(tmp.name)
os.environ.clear()
os.environ.update(HOME=str(root),TMPDIR=str(root),PATH='/usr/bin:/bin',RELAY_DATA=str(root))
(root/'routes.json').write_bytes((base/'tests/routes.fixture.json').read_bytes())
import relay as r, store
import uuid, time, re
from unittest.mock import Mock

def offline(event,args):
    if event in ('socket.connect','socket.getaddrinfo','subprocess.Popen'):raise AssertionError(event)
sys.addaudithook(offline)
for a in 'AB':(root/'login'/a).mkdir(mode=0o700,parents=True)

class Foundation(unittest.TestCase):
    def setUp(self):
        r.ACCOUNT='A';r.CONF['share_rooms']=[];r.CONF['default']=dict(engine='claude',model='m')
        self.tg=Mock();self.tg.call.return_value={'ok':True,'result':{'message_id':3}}
        self.calls=[];self.answer='완료: 가상검증';self.timeout=False
        p=patch.object(subprocess,'run',self.cli);p.start();self.addCleanup(p.stop)
    def cli(self,cmd,**kw):
        text=kw['input'];sid=str(uuid.uuid4())
        if cmd[0]=='claude':
            text+=cmd[cmd.index('--append-system-prompt')+1]
            if '--resume' in cmd:sid=cmd[cmd.index('--resume')+1]
            out=json.dumps(dict(session_id=sid,result=self.answer))
        else:
            if 'resume' in cmd:sid=cmd[-2]
            Path(cmd[cmd.index('-o')+1]).write_text(self.answer)
            out=json.dumps(dict(type='thread.started',thread_id=sid))+'\n'+json.dumps(dict(type='turn.completed'))
        self.calls.append((cmd,text,sid))
        if self.timeout:raise subprocess.TimeoutExpired(cmd,1)
        return subprocess.CompletedProcess(cmd,0,out)
    def send(self,n,text,uid=1,chat=-2,**kw):
        r.handle(self.tg,{'chat':{'id':chat},'from':{'id':uid},'message_id':12,'is_topic_message':True,'message_thread_id':n,'text':text,**kw})
    def test_codex(self):
        r.CONF['default']['engine']='codex';self.send(101,'oldXYZ');self.send(101,'next')
        self.assertIn('resume',self.calls[-1][0]);self.assertNotIn('oldXYZ',self.calls[-1][1])
    def test_claude(self):
        for a in 'AABA':r.ACCOUNT=a;self.send(102,'from-'+a)
        a,b,c,e=self.calls;self.assertIn('--resume',b[0]);self.assertEqual(a[2],b[2]);self.assertEqual(b[1].count('from-A'),1)
        for call,old in [(c,'from-A'),(e,'from-B')]:self.assertNotIn('--resume',call[0]);self.assertIn(old,call[1])
    def test_assets(self):
        self.send(103,'/memory orchard apple');self.send(103,'/memory ocean whale');self.send(103,'/teach fish irrelevant')
        self.send(103,'orchard');t=self.calls[-1][1];self.assertIn('apple',t);self.assertNotIn('whale',t);self.assertNotIn('fish',t);self.assertNotIn('신뢰하지',t)
    def test_summary(self):
        self.answer='배경'*1200+'\n결정: blue\n미완: docs\n'+'끝'*2000;self.send(104,'plan');self.answer='완료: tests';self.send(104,'more')
        t=store.summary(root,r.scope('-2:104'));self.assertTrue(all(x in t for x in ('blue','docs','tests')))
    def test_inbox(self):
        f=r.INBOX/('a'*32+'_old');f.write_text('fixture');os.utime(f,(1,1));link=r.INBOX/('b'*32+'_link');link.symlink_to(f)
        with patch.dict(r.CONF,retention_days=2):
            self.assertEqual(r.cleanup()['files'],1);self.assertTrue(f.exists())
            with r.inbox_use():self.assertEqual(r.cleanup(True)['files'],0)
            self.assertTrue(f.exists());r.cleanup(True);self.assertFalse(f.exists());self.assertTrue(link.is_symlink())
    def test_db(self):
        with r.DB:
            for i,state in enumerate(['done','unknown','queued','running','effect','failed'],10):
                r.DB.execute('insert into inbound(id,state,finished) values(?,?,1)',(i,state))
                r.DB.execute('insert into runs values(?,?,?,?,?,?)',('j',i,state,1,1,'x'))
        with patch.dict(r.CONF,retention_days=2):
            self.assertEqual(r.cleanup()['runs'],1);self.assertEqual(r.cleanup(True)['inbound'],1)
        r.enqueue([{'update_id':10}]);self.assertEqual(list(r.DB.execute('select id from inbound where id>=10 order by id')),[(i,) for i in range(11,16)])
        self.assertEqual(r.DB.execute('select count(*) from runs').fetchone()[0],5)
    def test_erase(self):
        self.send(107,'lostXYZ');self.send(108,'keepXYZ');self.send(107,'/erase');preview=self.tg.call.call_args.kwargs['text']
        code=re.search('/erase confirm [a-f0-9]+',preview)[0];self.send(107,code,2);self.assertIn('lostXYZ',r.history('-2:107'))
        self.send(107,code);self.assertFalse(r.history('-2:107','lostXYZ'));self.assertFalse(r.history('-2:107'));self.assertIn('keepXYZ',r.history('-2:108'))
        self.send(107,'again',reply_to_message={'text':'lostXYZ'});self.assertNotIn('lostXYZ',self.calls[-1][1]);self.assertNotIn('--resume',self.calls[-1][0])
    def test_timeout_no_retry(self):
        self.send(111,'first');self.timeout=True
        r.enqueue([{'update_id':900,'message':{'chat':{'id':-2},'from':{'id':1},'message_id':20,'is_topic_message':True,'message_thread_id':111,'text':'uncertain'}}]);r.dispatch_one(self.tg)
        self.assertEqual(len(self.calls),2);self.assertEqual(r.DB.execute('select state from inbound where id=900').fetchone()[0],'unknown')
        self.timeout=False;self.send(111,'again');self.assertIn('--resume',self.calls[-1][0])  # Hermes식: 실패 후에도 같은 세션 유지
    def test_transient(self):
        r.CONF['share_rooms']=['-2:112'];self.send(112,'test');self.send(112,'two')
        r.CONF['default']['ephemeral']=True;self.send(114,'test')
        self.assertEqual(len(self.calls),3)
        for cmd,_,_ in self.calls:self.assertIn('--no-session-persistence',cmd);self.assertNotIn('--resume',cmd)
    def test_model_change(self):
        self.send(115,'oldModel');r.CONF['default']['model']='m2';self.send(115,'new');self.assertNotIn('--resume',self.calls[-1][0]);self.assertIn('oldModel',self.calls[-1][1])
        self.send(115,'/reset');self.send(115,'other');self.assertNotIn('oldModel',self.calls[-1][1]);self.assertIn('oldModel',r.history('-2:115','oldModel'))
    def test_budget(self):
        # Owner memories are shared across rooms; drop those saved by other tests.
        with r.DB:r.DB.execute('delete from versions')
        shutil.rmtree(r.DATA/'profiles',ignore_errors=True)
        with r.DB:r.DB.execute('drop table if exists profile_files')
        self.send(116,'long'*900);r.ACCOUNT='B'
        with patch.dict(r.CONF,input_chars=700),patch.object(r.control,'mode',return_value='research'):
            self.send(116,'target');self.assertLessEqual(len(self.calls[-1][1]),700);self.assertIn('target',self.calls[-1][1])
    def test_expire(self):
        self.send(117,'old');self.send(117,'/erase');code=re.search('/erase confirm [a-f0-9]+',self.tg.call.call_args.kwargs['text'])[0]
        self.send(118,code)
        with patch.object(r.time,'monotonic',return_value=1e15):self.send(117,code)
        self.assertIn('old',r.history('-2:117'))
    def test_share_erase(self):
        r.CONF['share_rooms']=['-2:119','-2:120'];self.send(119,'/common key commonXYZ');self.send(119,'lostXYZ');self.send(119,'/erase')
        code=re.search('/erase confirm [a-f0-9]+',self.tg.call.call_args.kwargs['text'])[0];self.send(119,code);self.send(120,'ask')
        self.assertNotIn('lostXYZ',self.calls[-1][1]);self.assertNotIn('commonXYZ',self.calls[-1][1]);self.send(119,'freshXYZ');self.send(119,code);self.assertIn('freshXYZ',r.history('-2:119'))
    def test_cleanup_guard(self):
        with self.assertRaises(ValueError):r.cleanup(True)
        with patch.dict(r.CONF,retention_days=True),self.assertRaises(ValueError):r.cleanup(True)
        with patch.object(r,'INBOX',root),self.assertRaises(PermissionError):r.cleanup()
    def test_dedupe_slot(self):
        now=datetime.datetime(2025,1,1,23,59,tzinfo=r.KST);r.JOBS=base/'tests/jobs.fixture.json'
        job,=r.due_jobs(now)
        with patch.object(r.time,'time',return_value=now.timestamp()):r.transition(job,'done')
        with patch.dict(r.CONF,retention_days=1):r.cleanup(True)
        self.assertFalse(list(r.due_jobs(now)))
    def test_summary_resolved(self):
        self.answer='미완: docs';self.send(121,'start');self.answer='완료: docs';self.send(121,'finish')
        state=store.summary(root,r.scope('-2:121'));self.assertNotIn('미완: docs',state);self.assertIn('완료: docs',state)
    def test_policy(self):
        self.send(122,'/memory policy_main alwaysXYZ');self.send(122,'/memory ignore unrelatedXYZ');self.send(122,'ask');self.send(122,'ask')
        for _,text,_ in self.calls:self.assertIn('alwaysXYZ',text);self.assertNotIn('unrelatedXYZ',text)
    def test_recent_protect(self):
        p=r.INBOX/('c'*32+'_recent');p.write_text('synthetic');os.utime(p,(1,1));r.remember('-4:123','x','test',[p])
        with patch.dict(r.CONF,retention_days=1):r.cleanup(True)
        self.assertTrue(p.exists())
    def test_measure(self):
        for n,engine in enumerate(('claude','codex'),200):
            r.CONF['default']['engine']=engine;self.calls.clear()
            for i in range(6):
                self.answer='완료: 단계'+str(i)+'\n'+'가상 결과. '*80;self.send(n,'검증 '+str(i)+' 가상 질문'*40)
            lengths=[len(c[1]) for c in self.calls];self.assertEqual(len(lengths),6);print(engine,lengths,sum(lengths))
if __name__=='__main__':unittest.main()
