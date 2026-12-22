import _paths
import sys,os,unittest,threading,json,time,socket,base64
from pathlib import Path
from unittest.mock import patch,Mock
from test_phase1 import root,r,tmp,store
import adapters as a,broker

class Telegram:
    def __init__(self):self.events=[];self.ready=threading.Event()
    def call(self,method,**kw):
        self.events.append((method,kw))
        if 'reply_markup' in kw:self.ready.set()
        return {'ok':True,'result':{'message_id':42}}
    def data(self,index=0):
        return next(k for m,k in self.events if 'reply_markup' in k)['reply_markup']['inline_keyboard'][0][index]['callback_data']
    def click(self,data,uid=1,mid=42,chat=1,tid=0):
        r.callback(self,{'id':'q','from':{'id':uid},'data':data,'message':{'message_id':mid,'chat':{'id':chat},'message_thread_id':tid}})
        return self.events[-1][1]['text']

class Integration(unittest.TestCase):
    def setUp(self):
        self.t=Telegram();r.WAIT=1;r.BOT='relaybot';r.BOT_ID=88
        r.CONF.update(share_rooms=['-2:'+str(n) for n in [10,11,12,13,14,4837,6707]]+['-3:10','-4:10'],
            peer_rooms={'-2:617':{'33':'otherbot'}},browser_sites={'site':'https://example.org/login'},limits={})
        with r._db_lock,r.DB:
            for tab in ('shared','peers','usage','versions','kv'):r.DB.execute('delete from '+tab)
        r.room_access.set_level(r, '-2:617', 33, r.room_access.CHAT, is_bot=True, label='otherbot')
    def send(self,text,chat=1,tid=0,uid=1,bot=False,mid=11):
        r.handle(self.t,{'message_id':mid,'chat':{'type':'private' if chat==1 else 'supergroup','id':chat},
            'from':{'id':uid,'is_bot':bot,'username':'otherbot'},'text':text,'is_topic_message':bool(tid),'message_thread_id':tid})
    def gate(self,text,approve=True):
        thread=threading.Thread(target=self.send,args=(text,));thread.start()
        self.assertTrue(self.t.ready.wait(1))
        data=self.t.data(0 if approve else 1)
        for bad in [dict(uid=9),dict(mid=9),dict(chat=-2),dict(tid=9)]:self.assertIn('권한',self.t.click(data,**bad))
        self.t.click(data);thread.join(2);self.assertFalse(thread.is_alive())
        self.assertIn('권한',self.t.click(data))
    def test_gmail(self):
        with patch.dict(os.environ,GMAIL_ACCESS_TOKEN='dummy'),patch.object(a.http.client,'HTTPSConnection') as h:
            res=h.return_value.getresponse.return_value;res.status=200;res.read.return_value=b'{"id":"1"}'
            self.gate('/gmail test@example.org|hello|body')
            method,path,payload,headers=h.return_value.request.call_args.args
            self.assertEqual(method,'POST');self.assertIn('/messages/send',path)
            self.assertIn(b'To: test@example.org',base64.urlsafe_b64decode(json.loads(payload)['raw']))
            self.assertNotIn('dummy',str(self.t.events))
            self.assertFalse(store.search(root,r.scope('1:0'),'test@example.org'))
    def test_notion(self):
        with patch.dict(os.environ,NOTION_TOKEN='dummy'),patch.object(a.http.client,'HTTPSConnection') as h:
            res=h.return_value.getresponse.return_value;res.status=200;res.read.return_value=b'{"results":[{}]}'
            self.gate('/notion '+'1'*32+'|자료')
            method,path,payload,headers=h.return_value.request.call_args.args
            self.assertEqual(method,'PATCH');self.assertTrue(path.endswith('/children'))
            self.assertEqual(json.loads(payload)['children'][0]['paragraph']['rich_text'][0]['text']['content'],'자료')
    def test_denied(self):
        with patch.object(a,'api') as f:
            self.gate('/gmail a@example.org|s|b',False);f.assert_not_called()
    def test_timeout(self):
        with patch.object(a,'api') as f:
            r.WAIT=0;self.send('/notion '+'a'*32+'|x');f.assert_not_called();self.assertFalse(r.pending)
    def test_no_guest(self):
        with patch.object(a,'api') as f,patch.object(r,'run_claude') as c:
            self.send('/gmail a@example.org|x|y',-2,2);self.send('/vault site',-4,617,8);self.send('/vault site password=fake')
            f.assert_not_called();c.assert_not_called();self.assertNotIn('fake',str(self.t.events))
    def test_vault(self):
        with patch.object(a,'browser',side_effect=RuntimeError('sensitive result')) as f:
            self.gate('/vault site');self.assertEqual(f.call_args.args[0],('vault','site','https://example.org'))
            self.assertNotIn('sensitive result',str(self.t.events))
    def test_model(self):
        self.send('/model',-2,10);prov=self.t.data()
        self.assertIn('권한',self.t.click(prov,chat=-2,tid=11))
        self.t.click(prov,chat=-2,tid=10)
        mod_btn=next(k for m,k in reversed(self.t.events) if m=='editMessageText' and 'reply_markup' in k)['reply_markup']['inline_keyboard'][0][0]['callback_data']
        self.t.click(mod_btn,chat=-2,tid=10);self.assertIn('권한',self.t.click(mod_btn,chat=-2,tid=10))
        self.assertTrue(r.kv_get('model:'+r.scope('-2:10')))
    def test_claude(self):
        r.CONF['limits']={'claude:sonnet':10}
        with patch.object(r,'claude_env',return_value={}),patch.object(r.subprocess,'run',return_value=Mock(returncode=0,stdout=json.dumps({'result':'done','usage':{'input_tokens':8,'output_tokens':2}}))):
            self.send('hello',-2,12);self.send('again',-2,12);self.send('/usage')
        self.assertEqual(str(self.t.events).count('한도 도달'),1);self.assertIn('입력 16 · 출력 4',str(self.t.events));self.assertIn('editMessageText',str(self.t.events))
    def test_codex(self):
        def fake(argv,**kwargs):
            self.assertNotIn('NOTION_TOKEN',kwargs['env']);Path(argv[argv.index('-o')+1]).write_text('ok')
            return Mock(stdout=json.dumps({'type':'turn.completed','usage':{'input_tokens':12,'cached_input_tokens':3,'output_tokens':2}}))
        with patch.dict(os.environ,NOTION_TOKEN='dummy'),patch.object(r.subprocess,'run',fake):
            r.run_codex('-2:10','x',{'model':'demo'},'');self.send('/usage')
        self.assertNotIn('codex:demo',str(self.t.events));self.assertEqual(r.DB.execute("select count(*) from usage where model='codex:demo'").fetchone()[0]>0,True);self.assertIn('입력 12 · 출력 2',str(self.t.events))
    def test_assets(self):
        for s in ('/memory key old','/memory key new','/memory key new','/teach demo procedure'):self.send(s,-2,30)
        with patch.object(r,'run_claude',return_value='done') as f:
            self.send('/skill demo use',-2,30);note=f.call_args.args[-1]
            self.assertIn('procedure',note);self.assertIn('new',note);self.assertNotIn('old',note)
        self.assertEqual(r.DB.execute('select count(*) from versions').fetchone()[0],3)
        self.assertFalse(r.clean_assets(r.scope('-3:30'))['skill'])
    def test_archive(self):
        with patch.object(r.time,'time',return_value=1):r.clean_assets('x','skill','a','abc')
        self.assertFalse(r.clean_assets('x')['skill']);self.assertEqual(r.DB.execute('select count(*) from versions').fetchone()[0],1)
    def test_peers(self):
        with patch.dict(r.CONF,{'peer_any_bot':False}),patch.object(r,'guest_answer',return_value='reply @evil') as f,patch.object(r,'run_claude') as owner:
            for mid,uid,tid,text in [(1,33,617,'x'),(2,34,617,'@relaybot 안녕'),(3,33,618,'@relaybot 안녕'),(4,33,617,'@relaybot [relay:end]')]:
                self.send(text,-2,tid,uid,True,mid)
            f.assert_not_called()
            for mid in (5,5):
                self.send('@relaybot 안녕',-2,617,33,True,mid)
            f.assert_called_once()
            self.send('@relaybot 안녕',-2,617,33,True,6)
            self.assertEqual(f.call_count,2)
            owner.assert_not_called()
            replies=[kw for method,kw in self.t.events if method=='sendMessage']
            self.assertEqual([item['reply_to_message_id'] for item in replies],[5,6])
            for item in replies:
                self.assertTrue(item['text'].startswith('@otherbot '))
                self.assertNotIn('@evil',item['text'])
    def test_peer_pause_after_stop(self):
        with patch.object(r,'guest_answer',return_value='ok') as f:
            r.control.fast('-2:617','/stop','',None)
            self.send('@relaybot 안녕',-2,617,33,True,71)
            f.assert_not_called()
            r.kv_set('peer_pause:-2',0)
            self.send('@relaybot 안녕',-2,617,33,True,72)
            f.assert_called_once()
    def test_share(self):
        with patch.object(r,'run_claude',return_value='forwarded') as f:
            self.send('uniqueSrc',-2,10);self.send('dest',-2,11)
            self.assertIn('uniqueSrc',f.call_args.args[1]);self.assertIn('forwarded',f.call_args.args[1])
            self.send('/reset',-2,10);self.assertNotIn('uniqueSrc',r.cross('-2:11')+r.shared_turns('-2:11'))
    def test_scope(self):
        r.cross('-2:10','allowed')
        for room in ('-2:4837','-2:6707','-2:15','-3:10','-4:10','1:0'):
            self.assertFalse(r.cross(room,'blocked'))
        self.assertNotIn('blocked',r.cross('-2:11'))
        with patch.object(r,'OWNER','2'):self.assertFalse(r.cross('-2:11'))
    def test_budget(self):
        for i in range(10,14):r.cross('-2:'+str(i),'가'*4000,100+i)
        out=r.cross('-2:14',now=200);self.assertLessEqual(len(out),3000);self.assertEqual(out.count('-2:'),3);self.assertNotIn('-2:10',out)
        self.assertFalse(r.cross('-2:14',now=3714))
    def test_malformed_allowlist(self):
        r.CONF['share_rooms']='-2:10,-2:11'
        self.assertFalse(r.sharing('-2:10'))
    def test_no_stale_duplicate(self):
        for n,v in [('a','outdated'),('a','same'),('b','same')]:r.clean_assets('x','memory',n,v)
        self.assertEqual(list(r.clean_assets('x')['memory'].values()),['same'])
    def test_origins(self):
        for url in ['https://example.org@bad.org','http://example.org','https://example.org:81/','https://example.org\\bad.org','https://example.org/?token=fake']:
            with self.assertRaises(ValueError):a.origin(url)
        with self.assertRaises(ValueError):
            a.origin('https://blocked.example.com/login',blocked_hosts=['blocked.example.com'])
        with patch.dict(os.environ,RELAY_BLOCKED_DOMAINS='blocked.example.net'):
            with self.assertRaises(ValueError):
                a.origin('https://sub.blocked.example.net/')
            self.assertEqual(a.origin('https://example.org/ok'),'https://example.org')
    def test_peercred(self):
        x,y=socket.socketpair()
        with x,y:self.assertEqual(a.peer(x),os.getuid())
        with self.assertRaises(PermissionError):a.browser(('open','abc','x'),{'broker_uid':os.getuid()})
    def test_broker(self):
        url='https://example.org/login';browser=Mock();ctx=browser.new_context.return_value
        page=ctx.new_page.return_value;ctx.pages=[page];page.url=url;page.frames=[1];page.evaluate.return_value=a.origin(url)
        v=broker.Viewer(browser,{'site':{'url':url,'button':'#next'}})
        self.assertTrue(v.act('open','site',a.origin(url)));self.assertTrue(v.act('click','site',a.origin(url)))
        page.url='https://example.org.evil.org/login'
        with self.assertRaises(PermissionError):v.act('vault','site',a.origin(url))
        page.url=url;page.evaluate.side_effect=[a.origin(url),True]
        with patch.dict(os.environ,CREDENTIALS_DIRECTORY=str(root)):
            (root/'login-site').write_text(json.dumps(dict(origin=a.origin(url),username='fixture',password='fixture')))
            self.assertTrue(v.act('vault','site',a.origin(url)))

if __name__=='__main__':
    try:unittest.main(verbosity=2)
    finally:r.DB.close();tmp.cleanup()
