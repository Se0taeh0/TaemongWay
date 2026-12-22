import _paths
import sys, json, time, unittest
from pathlib import Path
from unittest.mock import patch, Mock
from test_control import msg, Telegram, r, root
import bridge, delivery, work_card
from model_env import codex_env

class Reliability(unittest.TestCase):
    def setUp(self):
        with r._db_lock,r.DB:
            for table in ('reply_queue','tasks','inbound','journal','kv','controls'):
                r.DB.execute('delete from '+table)
        r.meter.update=None
        self.addCleanup(setattr,r.meter,'update',None)
        self.t=Telegram()

    def test_plain_topic_message(self):
        request=msg('/search example')
        with patch.object(r,'history',return_value='example'), patch.object(r,'_check_msg_dedup',return_value=False):
            r.process(self.t,request,True)
        sent=self.t.events[-1][1]
        self.assertEqual(sent['message_thread_id'],request['message_thread_id'])
        self.assertIsNone(sent.get('reply_to_message_id'))

    def test_bridge_edit_617(self):
        raw=dict(chat_id=-2,thread_id=617,user_id=1,message_id=812,text='first')
        edit=dict(raw,text='second',edit_date=123)
        with patch.dict(r.CONF,bridge_enabled=True,bridge_topics=[617]),patch.object(r,'handle') as handle:
            for item in (raw,edit,edit):
                bridge.process_update_sync(item)
            self.assertEqual(handle.call_count,2)
            self.assertTrue(handle.call_args.args[1]['_edited'])
            self.assertEqual(handle.call_args.args[1]['text'],'second')
        nested=bridge.normalize_update({'message':dict(msg('change',617),edit_date=124)})
        self.assertIn('edited_message',nested)

    def test_edit_behind_other_topics(self):
        original=msg('original',617)
        r.enqueue([{'update_id':1,'message':original}]+[
            {'update_id':i,'message':msg('other',700+i)} for i in range(2,25)])
        r.enqueue([{'update_id':25,'edited_message':dict(original,text='changed')}])
        payload=r.DB.execute('select payload from inbound where id=1').fetchone()[0]
        self.assertEqual(json.loads(payload)['message']['text'],'changed')
        self.assertEqual(r.DB.execute('select state from inbound where id=25').fetchone(),('done',))

    def test_cursor(self):
        r.enqueue([{'update_id':10}])
        u=bridge.normalize_update({'message':msg('bridge')})
        r.enqueue([u,u],bridge=True)
        self.assertEqual(r.kv_get('offset'),'11')
        self.assertEqual(r.enqueue([{'update_id':11}]),12)
        self.assertEqual(r.DB.execute('select count(*) from inbound').fetchone(),(3,))
        r.kv_set('offset',1700000000000)
        self.assertEqual(r.enqueue([]),0)

    def test_capture(self):
        r.enqueue([{'update_id':1,'message':msg('ordinary')}])
        with patch.dict(r.CONF,bridge_enabled=True,bridge_topics=[18273]),patch.object(r,'handle') as handle:
            bridge.process_update_sync({'update_id':2,'message':msg('capture',18273)})
            self.assertEqual(handle.call_args.args[1]['text'],'capture')
        self.assertEqual(r.DB.execute('select state from inbound where id=1').fetchone(),('queued',))

    def test_capture_existing_id(self):
        u={'update_id':12,'message':msg('ordinary',18273)}
        r.enqueue([u])
        with patch.dict(r.CONF,bridge_enabled=True,bridge_topics=[18273]),patch.object(r,'handle') as handle:
            self.assertFalse(bridge.process_update_sync(u)['dispatched'])
            handle.assert_not_called()
        self.assertEqual(r.DB.execute('select state from inbound where id=12').fetchone(),('queued',))

    def test_final_draft(self):
        delete=Mock()
        d=work_card.DraftStreamer(Mock(),Mock(return_value=True),delete)
        d.mid=7
        self.assertTrue(d.finalize('finished'))
        d.abort()
        delete.assert_not_called()

    def test_notices(self):
        r.kv_set('restart_notify',json.dumps({'rooms':['-2:1','-2:2'],'ts':time.time()}))
        bot=Mock()
        bot.call.side_effect=[{'ok':True},{'ok':False}]
        self.assertTrue(r._notify_restart(bot))
        self.assertEqual(json.loads(r.kv_get('restart_notify'))['rooms'],['-2:2'])
        self.assertTrue(r._notify_restart(self.t))
        self.assertEqual(len(self.t.events),1)
        self.assertEqual(r.kv_get('restart_notify'),'')

    def test_slot(self):
        d=root/'slot-test'
        with self.assertRaises(PermissionError):codex_env(d,root,'','B','A')
        slot=d/'login'/'B'/'codex'
        slot.mkdir(parents=True,mode=0o700)
        self.assertEqual(codex_env(d,root,'','B','A')['CODEX_HOME'],str(slot))
        self.assertNotIn('CODEX_HOME',codex_env(d,root,'','A','A'))

    def test_retry_suffix(self):
        r.meter.update=8
        uid=delivery.prepare(r,-2,301,1,'가'*4000)
        with patch.object(r,'_send_chunk',side_effect=[{'ok':True},{'ok':False}]):
            with self.assertRaises(RuntimeError):delivery.transmit(r,self.t,uid)
        with r.DB:r.DB.execute('update reply_queue set due=0')
        delivery.retry(r,self.t)
        self.assertEqual(len(self.t.events),1)
        self.assertEqual(len(self.t.events[0][1]['text']),206)
        self.assertIsNone(self.t.events[0][1]['reply_to_message_id'])
        self.assertEqual(r.DB.execute('select count(*) from reply_queue').fetchone(),(0,))

    def test_ambiguous(self):
        r.meter.update=9
        uid=delivery.prepare(r,-2,301,1,'finished')
        with patch.object(r,'_send_chunk',side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):delivery.transmit(r,self.t,uid)
        r.recover_inbound()
        delivery.retry(r,self.t)
        self.assertFalse(self.t.events)
        self.assertEqual(r.DB.execute('select state from reply_queue').fetchone(),('unknown',))

    def test_ready(self):
        r.enqueue([{'update_id':10,'message':msg('question')}])
        with r.DB:
            r.DB.execute("update inbound set state='effect'")
            r.DB.execute("update tasks set state='delivery'")
        r.meter.update=10
        delivery.prepare(r,-2,301,1,'finished')
        r.recover_inbound()
        delivery.retry(r,self.t)
        delivery.retry(r,self.t)
        self.assertEqual(len(self.t.events),1)

        self.assertEqual(r.DB.execute('select state from tasks').fetchone(),('success',))
        self.assertFalse(r.kv_get('interrupted_notify'))

    def test_recover_safe_once(self):
        r.enqueue([{'update_id':22,'message':msg('question')}])
        r.kv_set('mode:'+r.scope('-2:301'),'research')
        for attempt,expected in [(1,'queued'),(2,'unknown')]:
            with r.DB:
                r.DB.execute("update tasks set state='running',mode='research'")
                r.DB.execute("update inbound set state='effect',tries=?",(attempt,))
            r.kv_set('readonly-turn:22',1)
            r.recover_inbound()
            self.assertEqual(r.DB.execute('select state from tasks').fetchone(),(expected,))

    def test_peer_restricted(self):
        with patch.object(r,'peer_name',return_value='peer'),patch.object(r,'route_for',return_value={'engine':'claude'}),patch.object(r,'guest_answer',side_effect=r.RateLimitError()),patch.object(r,'guest_codex_answer',return_value='ok') as guest,patch.object(r,'run_codex') as normal:
            m=msg('hello',617,33)
            m['from']['is_bot']=True
            r.original_handle(self.t,m)
            guest.assert_called_once()
            normal.assert_not_called()

    def test_ephemeral_never_takes_session(self):
        with patch.object(r.control,'managed',True),patch.dict(r.CONF,agy_warm_pool=True),patch.object(r,'_agy_take_session') as take,patch.object(r,'_agy_prewarm_async'),patch.object(r,'_agy_run_warm',side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                r.run_agy('-2:301','question',{'ephemeral':True,'_lane':('x','y')},'note')
            take.assert_not_called()

if __name__=='__main__':
    unittest.main()
