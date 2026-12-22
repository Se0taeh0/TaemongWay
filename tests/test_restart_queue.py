"""In-memory recovery tests. No Telegram client or production configuration."""
import _paths
import json
import sqlite3
import threading
import time
import unittest
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import delivery
import recovery


class RestartQueue(unittest.TestCase):
    def setUp(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        self.r = SimpleNamespace(DB=db, _db_lock=threading.Lock(), control=Mock(),
                                 _send_chunk=Mock(), ALLOWED_CHATS={'1'}, OWNER='2',
                                 LIB='3', scope=str, store=Mock(), DATA=None)
        self.r.control.current.return_value = None
        delivery.init(db)
        db.execute('create table kv(k text primary key,v text)')
        db.execute("""insert into reply_queue values(1,'1:0',1,0,4,?,'ready',3,0,?)""",
                   (json.dumps(['first','next']),time.time()))

    def state(self):
        return self.r.DB.execute('select state,attempts from reply_queue').fetchone()

    def test_chunk_has_own_retry_budget(self):
        self.r._send_chunk.side_effect = [{'ok':True},{'ok':False,'parameters':{'retry_after':'bad'}}]
        with self.assertRaises(RuntimeError):
            delivery.transmit(self.r,None,1)
        self.assertEqual(self.state(),('retry',1))
        raw,reply = self.r.DB.execute('select parts,reply from reply_queue').fetchone()
        self.assertEqual((json.loads(raw),reply),(['next'],None))

    def test_uncertain_edit(self):
        with self.assertRaises(TimeoutError):
            delivery.transmit(self.r,None,1,Mock(side_effect=TimeoutError))
        delivery.recover(self.r)
        self.assertEqual(self.state()[0],'unknown')
        self.r._send_chunk.assert_not_called()

    def test_missing_response(self):
        self.r._send_chunk.return_value = None
        with self.assertRaises(RuntimeError):
            delivery.transmit(self.r,None,1)
        self.assertEqual(self.state()[0],'unknown')

    def test_invalid_markers_do_not_prevent_startup(self):
        for value in ['bad','1:2','9'*19,'9'*5000]:
            self.r.DB.execute('insert into kv values(?,?)',('readonly-turn:'+value,'1'))
        recovery.resume_read_only(self.r)
        self.assertEqual(self.r.DB.execute('select count(*) from kv').fetchone(),(0,))

    def test_bad_notice_does_not_block_valid_room(self):
        raw = json.dumps([dict(room='1:1',ts='bad',n=1),dict(room='1:2',ts=time.time(),n=2)])
        self.r.kv_get = lambda key: raw
        tg = Mock()
        tg.call.return_value = {'ok':True}
        self.assertEqual(recovery.notify(self.r,tg,True),1)
        self.assertEqual(tg.call.call_args.kwargs['message_thread_id'],2)

    def test_negative_bridge_marker(self):
        self.r.DB.executescript("""
            create table tasks(uid,room,n,mode,state);
            create table inbound(id,state,tries,payload);
            insert into tasks values(-42,'room',1,'research','running');
            insert into inbound values(-42,'effect',1,'valid');
            insert into kv values('readonly-turn:-42','1'),('mode:room','research');
        """)
        recovery.resume_read_only(self.r)
        self.r.control.event.assert_called_once_with(('room',1),'queued')
        self.assertEqual(self.r.DB.execute('select state from inbound').fetchone(),('queued',))

    def test_blocked_rooms_do_not_starve_next_batch(self):
        r=self.r
        r._draining=threading.Event()
        r._inflight_cond=threading.Condition()
        r._inflight=0
        blocked=threading.Lock()
        blocked.acquire()
        r.room_lock=lambda room: blocked if room=='1:0' else threading.Lock()
        r.DB.execute("update reply_queue set state='retry'")
        for uid in range(2,10):
            chat=2 if uid==9 else (1 if uid%2 else 4)
            r.DB.execute("insert into reply_queue values(?,?,?,0,null,?,'retry',0,?,?)",
                         (uid,f'{chat}:0',chat,'["body"]',uid,time.time()))
        with unittest.mock.patch.object(delivery,'transmit') as send:
            delivery.retry(r,None)
            send.assert_not_called()
            delivery.retry(r,None)
            send.assert_called_once_with(r,None,9,recovered=True)


class RestartGuard(unittest.TestCase):
    def test_only_confirmed_inactivity_bypasses_drain(self):
        from scripts import restart_guard as guard
        from unittest.mock import patch
        for code, output, wait in (
            (0, b'active', True), (1, b'', True), (4, b'unknown', True),
            (3, b'deactivating', True), (3, b'inactive\n', False),
            (3, b'failed', False), (1, b'inactive', True),
        ):
            with self.subTest(code=code, output=output), patch.object(
                guard.subprocess, 'run', return_value=Mock(returncode=code, stdout=output)
            ):
                self.assertEqual(guard._service_is_active('fake.service'), wait)


if __name__ == "__main__":
    unittest.main()
