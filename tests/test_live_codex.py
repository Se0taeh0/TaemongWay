import _paths
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import control
import live_codex


class LiveCodexTest(unittest.TestCase):
    def setUp(self):
        self.job = control.Job(('fixture', 1))
        self.job.model = True
        lock = patch.object(control, 'lock', threading.RLock(), create=True)
        lock.start()
        self.addCleanup(lock.stop)
        self.rpc = []
        self.turn = live_codex.Turn(self.job, {'threadId': 'thread'}, [], '', None)
        self.receive(id=1, result={})
        self.receive(id=2, result={'thread': {'id': 'thread'}})

    def send(self, **message):
        self.rpc.append(message)

    def receive(self, **message):
        self.turn.receive(message, self.send)

    def start(self):
        self.receive(id=3, result={'turn': {'id': 'active'}})

    def test_steer_order_and_target(self):
        self.job.pending_steers.extend(['first', 'second'])
        self.turn.steer(self.send)
        self.assertEqual([m['method'] for m in self.rpc], ['initialized','thread/resume','turn/start'])
        self.start()
        self.turn.steer(self.send)
        self.assertEqual(self.rpc[-1]['params'], dict(threadId='thread', expectedTurnId='active',
                          input=[dict(type='text', text='first\nsecond')]))
        self.job.pending_steers.append('third')
        self.turn.steer(self.send)
        self.assertEqual(len(self.rpc), 4)
        self.receive(id=4, result={'turnId': 'active'})
        self.turn.steer(self.send)
        self.assertEqual(self.rpc[-1]['params']['input'][0]['text'], 'third')
        self.receive(id=5, result={'turnId': 'active'})
        self.turn.steer(self.send)
        self.assertEqual(len(self.rpc), 5)
        self.assertEqual(self.turn.accepted, 3)
        self.assertFalse(self.job.stop.is_set())

    def test_late_input_is_deferred(self):
        self.start()
        self.job.pending_steers.append('late')
        self.turn.steer(self.send)
        self.receive(id=4, error={'message': 'turn already ended'})
        self.turn.steer(self.send)
        self.assertTrue(self.turn.deferred)
        self.assertEqual(len(self.rpc), 4)
        self.assertEqual(self.job.pending_steers, ['late'])
        self.assertFalse(self.turn.error)

    def test_no_steer_after_cancel(self):
        self.start()
        self.job.pending_steers.append('discard me')
        self.job.stop.set()
        self.turn.steer(self.send)
        self.assertEqual(len(self.rpc), 3)

    def test_thread_isolation_usage_and_final(self):
        def emit(method, sid='thread', tid='active', **kwargs):
            self.receive(method=method, params=dict(threadId=sid, turnId=tid, **kwargs))
        def tokens(n):
            return dict(inputTokens=n, outputTokens=3, cachedInputTokens=5)
        emit('thread/tokenUsage/updated', tid='previous', tokenUsage=dict(total=tokens(90)))
        self.start()
        emit('thread/tokenUsage/updated', tokenUsage=dict(total=tokens(144), last=tokens(50)))
        emit('item/completed', item=dict(type='agentMessage', text='progress', phase='commentary'))
        self.assertEqual(self.turn.answer, '')
        emit('item/completed', item=dict(type='agentMessage', text='corrected', phase='final_answer'))
        for sid, tid in [('other','active'), ('thread','previous')]:
            emit('item/completed', sid, tid, item=dict(type='agentMessage', text='wrong'))
        emit('turn/completed', turn=dict(id='active', status='completed'))
        self.assertEqual(self.turn.answer, 'corrected')
        self.assertTrue(self.turn.finished)
        event = json.loads(self.turn.events[-1])
        self.assertEqual(event['usage']['input_tokens'], 54)
        self.assertEqual(event['last_token_usage']['input_tokens'], 50)

    def test_preserve_config_isolation(self):
        with tempfile.TemporaryDirectory() as home:
            self.assertTrue(live_codex.available(dict(HOME=home, CODEX_HOME=home)))
            (Path(home) / 'config.toml').touch()
            self.assertFalse(live_codex.available(dict(HOME=home, CODEX_HOME=home)))
