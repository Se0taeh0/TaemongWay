import _paths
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
r.JOBS=base/'tests/jobs.fixture.json'

def offline(event,args):
    if event in ('socket.connect','socket.getaddrinfo'):raise RuntimeError('network forbidden')
    if event=='subprocess.Popen' and args[0] not in ('/usr/bin/python3',str(root/'ffmpeg')):raise RuntimeError('external tool forbidden')
sys.addaudithook(offline)
r.PY='/usr/bin/python3'

class TG:
    def __init__(self):self.sent=[]
    def call(self,method,**kw):
        if method=='sendMessage':self.sent.append(kw['text'])
        return {'ok':True}
    def upload(self,method,field,path,**kw):return {'ok':path.read_bytes()==b'fake'}

def cli(*args,stdin=''):
    return subprocess.run(['/usr/bin/python3','-I','-B',*args],input=stdin,capture_output=True,text=True,cwd=base,timeout=8)

class Offline(unittest.TestCase):
    def test_file_rule(self):
        work=r.workspace('-2:31');other=r.workspace('-2:32');(work/'link').symlink_to(other)
        for path in ['ok.txt','../other','link/escape',str(other/'data'),'.claude/config']:
            p=cli('core/guard.py','missing','-2:31',str(work),stdin=json.dumps({'tool_name':'Read','tool_input':{'file_path':path}}))
            self.assertEqual(p.returncode,0,p.stderr)
            self.assertEqual('deny' in p.stdout,path!='ok.txt')
    def test_guard(self):
        for raw in ['{', '{}', *[json.dumps({'tool_input':{'command':cmd}}) for cmd in ('rm -rf /','pwd; echo x','pwd\n','$(id)','ls -R','unknown',None,'pwd')]]:
            p=cli('core/guard.py',str(root/'missing'),'1:0',stdin=raw)
            self.assertEqual(p.returncode,0,p.stderr)
            if raw.endswith('"pwd"}}'):self.assertFalse(p.stdout)
            else:self.assertEqual(json.loads(p.stdout)['hookSpecificOutput']['permissionDecision'],'deny')
    def test_history_migration(self):
        path=root/'sample.db'
        db=sqlite3.connect(path)
        db.executescript("""CREATE TABLE sessions(id,source,chat_id,thread_id,user_id);
        CREATE TABLE messages(session_id,id,timestamp,role,content,active,observed);
        INSERT INTO sessions VALUES(1,'telegram',-2,9,1),(2,'telegram',-3,9,1),(3,'telegram',-2,9,2);
        INSERT INTO messages VALUES(1,1,1,'user','needle',1,0),(1,2,2,'assistant','token=fake',1,0),
        (2,3,3,'user','foreign',1,0),(3,4,4,'user','guest',1,0),(1,5,5,'user','hidden',1,1);""")
        db.close(); original=path.read_bytes()
        args=['--dest',root,'history',path,'--room=-2:9','--owner','1']
        self.assertNotEqual(cli('core/migrate.py',*args).returncode,0)
        for count in (1,0):
            p=cli('core/migrate.py','--apply',*args);self.assertEqual(p.stdout.strip(),f'imported: {count}',p.stderr)
        self.assertEqual(path.read_bytes(),original)
        self.assertEqual(store.search(root,r.scope('-2:9')),[('user','needle')])
        self.assertIn('needle',r.history('-2:9','NEEDLE'))
        self.assertFalse(r.history('-2:9','%'))
    def test_handoff(self):
        tg=TG();seen=[]
        def engine(room,prompt,route,note):
            seen.append(prompt);return 'phase-A-done' if r.ACCOUNT=='A' else 'response'
        def send(text,chat=-2,tid=6):
            r.handle(tg,{'chat':{'id':chat},'from':{'id':1},'message_id':11,'is_topic_message':True,'message_thread_id':tid,'text':text})
        with patch.object(r,'run_claude',engine):
            r.ACCOUNT='A';send('work-A')
            r.ACCOUNT='B';self.assertIsNone(r.db_get_session('-2:6','claude'));send('continue')
            self.assertIn('work-A',seen[-1]);self.assertIn('작업 요약:',seen[-1]);self.assertIn('최근 결과·인계: phase-A-done',seen[-1])
            send('other',-3);self.assertNotIn('work-A',seen[-1]);send('topic',tid=7);self.assertNotIn('work-A',seen[-1]);self.assertEqual(len(seen),4)
            with patch.object(r,'OWNER','8'):self.assertFalse(r.history('-2:6'))
            self.assertFalse(store.search(root,'-2:6:shared'))
            send('/search work-A');self.assertIn('work-A',tg.sent[-1]);send('/reset');self.assertFalse(r.history('-2:6'))
    def test_bidirectional_equal_policy(self):
        seen=[];tg=TG();key=r.scope('-2:21');assets=root/'assets'/key
        for folder,filename,body in [('skills/sample','SKILL.md','instruction-Z'),('memories','MEMORY.md','memory-Z')]:
            directory=assets/folder;directory.mkdir(parents=True);(directory/filename).write_text(body)
        for label in 'AB':(root/'login'/label).mkdir(mode=0o700,parents=True)
        def model(argv,**kw):
            env=kw['env'].copy();login=env.pop('CLAUDE_CONFIG_DIR');work=Path(kw['cwd'])
            seen.append((argv,work,env,login,kw['input']))
            return subprocess.CompletedProcess(argv,0,json.dumps({'result':'finished-'+r.ACCOUNT}))
        with patch.object(subprocess,'run',model):
            for label in 'ABA':
                r.ACCOUNT=label
                msg={'chat':{'id':-2},'from':{'id':1},'message_id':12,'is_topic_message':True,'message_thread_id':21,'text':'/skill sample next'}
                r.handle(tg,msg);r.handle(tg,dict(msg,**{'from':{'id':8}}))
                file=seen[-1][1]/'artifact.txt'
                if len(seen)>1:self.assertEqual(file.read_text(),'B' if label=='A' else 'A')
                file.write_text(label)
        a,b,c=seen
        self.assertEqual(a[:3],b[:3]);self.assertEqual(b[:3],c[:3]);self.assertNotEqual(a[3],b[3]);self.assertEqual(a[3],c[3])
        self.assertIn('instruction-Z',a[0][-1]);self.assertIn('memory-Z',b[0][-1]);self.assertIn('guard.py',str(a[0]));self.assertNotIn('--resume',a[0])
        self.assertIn('최근 결과·인계: finished-A',b[-1]);self.assertIn('최근 결과·인계: finished-B',c[-1]);self.assertFalse((r.workspace('-3:21')/'artifact.txt').exists())
        self.assertFalse(store.context(root/'assets'/r.scope('-3:21')))
    def test_shared(self):
        r.remember('-4:1','x','guest-one');self.assertNotIn('guest-one',r.recent('-4:2')[0]);self.assertIn('guest-one',r.recent('-4:1')[0]);self.assertFalse(r.recent('-2:1')[0])
    def test_assets(self):
        for rel,text in [('memories/MEMORY.md','memoXY'),('memories/USER.md','prefXY'),('skills/demo/SKILL.md','demoXY')]:
            src=root/'sample.md';src.write_text(text)
            p=cli('core/migrate.py','--apply','--dest',root,'asset','--room=-2:15','--owner','1',src,rel);self.assertEqual(p.returncode,0,p.stderr)
            self.assertIn(text,store.context(root/'assets'/r.scope('-2:15'),'demo' if rel.startswith('skills') else None))
        self.assertNotIn('demoXY',store.context(root/'assets'/r.scope('-2:15')))
        with self.assertRaises(ValueError):store.context(root/'assets'/r.scope('-2:15'),'../demo')
    def test_jobs(self):
        jobs=r.active_jobs();self.assertEqual(len(jobs),4);tg=TG()
        now=datetime.datetime(2025,1,5,8,tzinfo=r.KST)
        for k,hr,m in [(r.DAILY,23,59),(r.WEEKLY,4,0),(r.COLLECT,5,0),(r.REPORT,8,0)]:
            dt=now.replace(hour=hr,minute=m);self.assertEqual(list(r.due_jobs(dt)),[jobs[k]]);self.assertFalse(list(r.due_jobs(dt)))
        folder=root/'cron/-2_5_1';folder.mkdir(parents=True)
        (folder/'phrases.json').write_text(json.dumps({'phrases':{'read':['old']*5}}))
        real=subprocess.run
        def fake(args,**opts):
            if str(args[-1]).endswith('contest_collect.py'):
                self.assertEqual(opts['cwd'],folder);return subprocess.CompletedProcess(args,0,'fixture data')
            if str(args[-1]).endswith('contest_report_9am.py'):
                return subprocess.CompletedProcess(args,0,'summary')
            return real(args,**opts)
        def model(room,prompt,route,note):
            if 'old' in prompt:return json.dumps({'read':['가상 문서 읽는 중…','목록 내용 확인 중…']})
            return 'summary' if 'fixture data' in prompt else 'diary'
        with patch.object(r,'run_codex',model),patch.object(subprocess,'run',fake),patch.dict(os.environ,RELAY_CHROMIUM='/usr/bin/true'):
            self.assertEqual(r.run_job(tg,jobs[r.DAILY],now),'diary')
            self.assertIn('changed: 1/1',r.run_job(tg,jobs[r.WEEKLY],now))
            self.assertEqual(r.run_job(tg,jobs[r.COLLECT],now),'summary');self.assertEqual(len(tg.sent),2)
            self.assertEqual(r.run_job(tg,jobs[r.REPORT],now),'summary');self.assertEqual(len(tg.sent),3)
    def test_contest_context(self):
        folder=root/'context'
        folder.mkdir(exist_ok=True)
        (folder/'2026-12-17_05-00-00.md').write_text('## Response\n🟢 신규 1건\n이전공고')
        (folder/'2026-12-18_05-00-00.md').write_text('## Response\n[SILENT]')
        notes=folder/'Notes'
        notes.mkdir(exist_ok=True)
        (notes/'할일-목록.md').write_text('## 과제\n- 테스트 해커톤\n## 할 것\n- 무관함\n## 완료\n- 테스트 해커톤 완료표시')
        rows=[dict(line='테스트 해커톤 | 주최',event=i==1,url=f'https://daker.ai/{i}') for i in range(1,12)]
        raw=json.dumps(dict(head='수집',rows=rows,omitted=0))
        with patch.dict(os.environ,OBSIDIAN_VAULT_PATH=str(folder)),patch.object(subprocess,'run') as run:
            run.return_value.stdout='상세 열람 실패'
            result=r.contest_context(raw,folder,lambda _: '[1,2,2,3,4,5,6,7,8,9,10,11,99]',base/'scripts/contest_collect.py',folder,{},'2026-12-18')
            self.assertEqual([i for i,_ in json.loads(run.call_args.kwargs['input'])],list(range(2,10)))
            self.assertIn('이전공고',result)
            self.assertIn('상세 열람 실패',result)
            self.assertIn('대조 후보]\n테스트 해커톤',result)
            self.assertNotIn('완료표시',result)
            self.assertNotIn('무관함',result)

    def test_collect_retry_on_transient_error(self):
        now=datetime.datetime(2026,2,2,5,0,tzinfo=r.KST)
        with r.DB:
            r.DB.execute('delete from runs where job=?',(r.COLLECT,))
        self.addCleanup(lambda: __import__('shutil').rmtree(root/'cron', ignore_errors=True))
        job,=r.due_jobs(now)
        self.assertEqual(job['id'],r.COLLECT)
        fake_cp=subprocess.CompletedProcess(['python'],0,'fixture data')
        with patch.object(subprocess,'run',return_value=fake_cp),patch.object(r,'run_codex',side_effect=RuntimeError('temp')),patch.object(r,'_next_failover',return_value=None),patch.dict(os.environ,RELAY_CHROMIUM='/usr/bin/true'):
            r.execute_job(TG(),job)
        row=r.DB.execute('select state from runs where job=? and slot=?',(r.COLLECT,int(now.timestamp()))).fetchone()
        self.assertEqual(row[0],'retry')

    def test_audio(self):
        exe=root/'ffmpeg';exe.write_text('#!/bin/sh\nfor x do :; done; printf fake > "$x"\n');exe.chmod(0o700)
        with patch.dict(os.environ,FFMPEG=str(exe)):
            if '.hermes' not in exe.parts:
                r.send_voice(TG(),1,0,1,path=root/'sample.wav')
            else:
                # Scratch itself is under .hermes. Assert rejection, then exercise
                # the real resolver with a system path; substitute only at spawn.
                with self.assertRaises(FileNotFoundError):r.tool('FFMPEG','ffmpeg')
                real=subprocess.run
                def launch(args,**kw):
                    self.assertEqual(args[0],'/usr/bin/true')
                    self.assertEqual(args[args.index('-protocol_whitelist')+1],'file,pipe')
                    return real([str(exe),*args[1:]],**kw)
                with patch.dict(os.environ,FFMPEG='/usr/bin/true'),patch.object(subprocess,'run',side_effect=launch) as run:
                    r.send_voice(TG(),1,0,1,path=root/'sample.wav')
                    run.assert_called_once()
        with patch.dict(os.environ,FFMPEG=str(root/'none')):
            with self.assertRaises(FileNotFoundError):r.tool('FFMPEG','ffmpeg')

if __name__=='__main__':
    try: unittest.main(verbosity=2)
    finally:r.DB.close();tmp.cleanup()
