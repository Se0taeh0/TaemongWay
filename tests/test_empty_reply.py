import _paths
import unittest
from unittest.mock import Mock, patch
from test_phase1 import r


class EmptyReply(unittest.TestCase):
    def setUp(self):
        self.stream = Mock()
        self.job = Mock(effect=False)
        self.job.stop.is_set.return_value = False

    def reply(self, fn, mode='none', steps=0, engine='codex'):
        with patch.object(r, '_native_access', return_value=mode):
            return r._model_reply(fn, 'room', 'prompt', {'engine': engine}, 'note',
                                  self.job, steps, self.stream)

    def test_retry_once(self):
        fn = Mock(side_effect=['  ', 'ok'])
        self.assertEqual('ok', self.reply(fn))
        self.stream.reset_round.assert_called_once()
        self.assertEqual(2, fn.call_count)

    def test_exhausted(self):
        fn = Mock(side_effect=r.EmptyResponseError('gemini empty response'))
        with self.assertRaises(r.EmptyResponseError) as err:
            self.reply(fn, engine='gemini')
        self.assertIn('빈 응답', r._format_error_reason(err.exception))
        self.assertEqual(2, fn.call_count)

    def test_no_tool_replay(self):
        for opts in ({'mode':'develop'}, {'steps':1}):
            fn = Mock(return_value='')
            with self.assertRaises(r.EmptyResponseError):
                self.reply(fn, **opts)
            fn.assert_called_once()

    def test_stop_or_effect(self):
        for attr in ('stop', 'effect'):
            def run(*args):
                if attr == 'stop':
                    self.job.stop.is_set.return_value = True
                else:
                    self.job.effect = True
                return ''
            self.job.stop.is_set.return_value = False
            fn = Mock(side_effect=run)
            with self.assertRaises(r.EmptyResponseError):
                self.reply(fn)
            fn.assert_called_once()

    def test_other_failures_are_not_retried(self):
        fn = Mock(side_effect=PermissionError())
        with self.assertRaises(PermissionError):
            self.reply(fn)
        fn.assert_called_once()
