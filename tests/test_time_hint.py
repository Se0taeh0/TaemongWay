import _paths
import datetime
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from test_phase1 import r, root
from test_phase2 import Telegram
from test_control import msg
from model_env import codex_env


def _kst_ts(y, m, d, hh, mm):
    return datetime.datetime(y, m, d, hh, mm, tzinfo=r.KST).timestamp()


class ConditionalTimeHintTests(unittest.TestCase):
    def setUp(self):
        self.tg = Telegram()
        self.calls = []
        self.notes = []

    def _run_owner(self, topic, text, ts, *, sid='11111111-1111-1111-1111-111111111111', engine='codex', model='gpt-5', fail=None):
        room = f'-2:{topic}'
        r.CONF.setdefault('rooms', {})[room] = {'engine': engine, 'model': model, 'name': 't'}
        calls, notes = self.calls, self.notes

        def fake_engine(rm, prompt, route, note, on_chunk=None):
            calls.append((route.get('_resume'), prompt, route.get('_delta_prompt')))
            notes.append(note)
            if fail is not None:
                raise fail
            route['_result'] = sid
            return '답변 완료'

        fn_name = 'run_' + engine
        with patch.object(r.time, 'time', return_value=ts), \
             patch.object(r, fn_name, side_effect=fake_engine), \
             patch.dict(r.CONF, fast_chat_route=None, time_hint_interval_s=3600):
            r.process(self.tg, msg(text, topic), True)

    def test_fresh_skip_midnight_gap_and_keyword(self):
        topic = 7101
        sid = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
        t0 = _kst_ts(2026, 12, 30, 23, 50)
        # 1. Fresh session -> injects timestamp
        self._run_owner(topic, '안녕 테스트야', t0, sid=sid)
        self.assertIsNone(self.calls[-1][0])
        self.assertIn('[현재 시각: 2026-12-30(수) 23:50 KST]', self.calls[-1][1])

        # 2. Resumed 3 minutes later, same day, no time keywords -> skipped (0 extra tokens)
        t1 = _kst_ts(2026, 12, 30, 23, 53)
        self._run_owner(topic, '계속 해봐', t1, sid=sid)
        self.assertEqual(self.calls[-1][0], sid)
        self.assertNotIn('[현재 시각:', self.calls[-1][1])
        self.assertNotIn('[현재 시각:', self.calls[-1][2])
        # System note unchanged -> prompt cache preserved
        self.assertEqual(self.notes[-2], self.notes[-1])

        # 3. Midnight rollover (only 12 minutes after t1, 15 minutes after t0!) -> MUST inject
        t2 = _kst_ts(2026, 12, 31, 0, 5)
        self._run_owner(topic, '계속 해봐', t2, sid=sid)
        self.assertEqual(self.calls[-1][0], sid)
        self.assertIn('[현재 시각: 2026-12-31(목) 00:05 KST]', self.calls[-1][1])
        self.assertIn('[현재 시각: 2026-12-31(목) 00:05 KST]', self.calls[-1][2])
        # System note STILL unchanged across date rollover
        self.assertEqual(self.notes[-2], self.notes[-1])

        # 4. Continuous chatting every 25 min: 00:30 skipped, 00:55 skipped, 01:06 injected (1h+ since 00:05)
        self._run_owner(topic, '응 알겠어', _kst_ts(2026, 12, 31, 0, 30), sid=sid)
        self.assertNotIn('[현재 시각:', self.calls[-1][1])
        self._run_owner(topic, '다음 거 봐줘', _kst_ts(2026, 12, 31, 0, 55), sid=sid)
        self.assertNotIn('[현재 시각:', self.calls[-1][1])
        self._run_owner(topic, '그것도 봐줘', _kst_ts(2026, 12, 31, 1, 6), sid=sid)
        self.assertIn('[현재 시각: 2026-12-31(목) 01:06 KST]', self.calls[-1][1])

        # 5. Time keyword inside 1-hour window -> injects fresh timestamp immediately
        self._run_owner(topic, '지금 몇 시야?', _kst_ts(2026, 12, 31, 1, 12), sid=sid)
        self.assertIn('[현재 시각: 2026-12-31(목) 01:12 KST]', self.calls[-1][1])

        # 6. History must not be polluted with the injected tag
        hist = r.history(f'-2:{topic}')
        self.assertNotIn('[현재 시각:', hist)

    def test_legacy_resumed_session_without_time_ctx_gets_injected(self):
        topic = 7102
        sid = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
        room = f'-2:{topic}'
        key = r.scope(room)
        lane = json.dumps([r.active_account(room), 'codex', 'gpt-5'])
        with r._db_lock, r.DB:
            r.DB.execute('insert or replace into sessions values(?,?,?,?)', (key, lane, sid, _kst_ts(2026, 12, 31, 9, 55)))
        # Even 5 min after sessions.updated, time_ctx is absent -> must inject!
        self._run_owner(topic, '이어서 하자', _kst_ts(2026, 12, 31, 10, 0), sid=sid)
        self.assertEqual(self.calls[-1][0], sid)
        self.assertIn('[현재 시각: 2026-12-31(목) 10:00 KST]', self.calls[-1][1])

    def test_failed_turn_does_not_mark_time_ctx_delivered(self):
        topic = 7103
        sid = 'cccccccc-cccc-cccc-cccc-cccccccccccc'
        self._run_owner(topic, '첫 질문', _kst_ts(2026, 12, 30, 10, 0), sid=sid)
        # Next day turn fails -> time_ctx must stay on Dec 30
        self._run_owner(topic, '이어서', _kst_ts(2026, 12, 31, 10, 0), sid=sid, fail=RuntimeError('boom'))
        # Retry 1 min later -> MUST still inject Dec 31 timestamp!
        self._run_owner(topic, '다시 해줘', _kst_ts(2026, 12, 31, 10, 1), sid=sid)
        self.assertIn('[현재 시각: 2026-12-31(목) 10:01 KST]', self.calls[-1][1])

    def test_empty_retry_and_failover_inject_time_when_resume_dropped(self):
        topic = 7104
        sid = 'dddddddd-dddd-dddd-dddd-dddddddddddd'
        room = f'-2:{topic}'
        r.CONF.setdefault('rooms', {})[room] = {'engine': 'codex', 'model': 'gpt-5', 'name': 't'}
        self._run_owner(topic, '초기 대화', _kst_ts(2026, 12, 31, 14, 0), sid=sid)

        # EmptyResponseError on resumed turn (5 min later, initially no time tag) -> fresh retry MUST include time tag!
        seen = []
        def flaky_codex(rm, prompt, route, note, on_chunk=None):
            seen.append((route.get('_resume'), prompt))
            if len(seen) == 1:
                raise r.EmptyResponseError('empty')
            route['_result'] = 'eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee'
            return '복구됨'

        with patch.object(r.time, 'time', return_value=_kst_ts(2026, 12, 31, 14, 5)), \
             patch.object(r, 'run_codex', side_effect=flaky_codex), \
             patch.dict(r.CONF, fast_chat_route=None, time_hint_interval_s=3600):
            r.process(self.tg, msg('평범한 후속 질문', topic), True)
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0][0], sid)
        self.assertNotIn('[현재 시각:', seen[0][1])
        self.assertIsNone(seen[1][0])
        self.assertIn('[현재 시각: 2026-12-31(목) 14:05 KST]', seen[1][1])

        # Failover on RateLimitError from resumed turn -> failover engine MUST include time tag!
        fo_seen = []
        def limit_codex(rm, prompt, route, note, on_chunk=None):
            fo_seen.append(('codex', route.get('_resume'), prompt))
            raise r.RateLimitError('429 quota exceeded')
        def backup_claude(rm, prompt, route, note, on_chunk=None):
            fo_seen.append(('claude', route.get('_resume'), prompt))
            route['_result'] = 'ffffffff-ffff-ffff-ffff-ffffffffffff'
            return '전환 완료'

        with patch.object(r.time, 'time', return_value=_kst_ts(2026, 12, 31, 14, 8)), \
             patch.object(r, 'run_codex', side_effect=limit_codex), \
             patch.object(r, 'run_claude', side_effect=backup_claude), \
             patch.object(r, '_next_failover', return_value=('A', 'claude', 'sonnet')), \
             patch.dict(r.CONF, fast_chat_route=None, time_hint_interval_s=3600):
            r.process(self.tg, msg('또 평범한 질문', topic), True)
        self.assertEqual(fo_seen[0][0], 'codex')
        self.assertNotIn('[현재 시각:', fo_seen[0][2])
        self.assertEqual(fo_seen[1][0], 'claude')
        self.assertIn('[현재 시각: 2026-12-31(목) 14:08 KST]', fo_seen[1][2])

    def test_reset_and_erase_clear_time_ctx(self):
        topic = 7105
        sid = '12121212-1212-1212-1212-121212121212'
        room = f'-2:{topic}'
        key = r.scope(room)
        self._run_owner(topic, '안녕', _kst_ts(2026, 12, 31, 15, 0), sid=sid)
        self.assertTrue(r.kv_get(f'time_ctx:{key}'))
        r.db_clear_session(room)
        self.assertIsNone(r.kv_get(f'time_ctx:{key}'))

    def test_colloquial_time_cues_reply_quote_and_invalid_interval(self):
        topic = 7106
        sid = '34343434-3434-3434-3434-343434343434'
        self._run_owner(topic, '시작', _kst_ts(2026, 12, 31, 14, 0), sid=sid)
        for idx, phrase in enumerate(('3시에 회의인데 괜찮아?', '주말에 뭐 해?', '저번 주 자료 줘', '아직 안 늦었지?', '1/5까지 내야 해'), 1):
            self._run_owner(topic, phrase, _kst_ts(2026, 12, 31, 14, idx * 3), sid=sid)
            self.assertIn('[현재 시각: 2026-12-31(목)', self.calls[-1][1], phrase)
        # Invalid interval config must not crash
        with patch.dict(r.CONF, time_hint_interval_s='bad'):
            self.assertFalse(r._need_time_hint(r.scope(f'-2:{topic}'), sid, '평범한 말', _kst_ts(2026, 12, 31, 14, 20)))

    def test_engine_envs_include_kst_timezone(self):
        self.assertEqual(r._agy_env().get('TZ'), 'Asia/Seoul')
        self.assertEqual(codex_env(root, root, '/usr/bin', 'A', 'A').get('TZ'), 'Asia/Seoul')
        login_a = r.DATA / 'login' / 'A'
        login_a.mkdir(mode=0o700, parents=True, exist_ok=True)
        with patch.object(r, 'active_account', return_value='A'):
            self.assertEqual(r.claude_env().get('TZ'), 'Asia/Seoul')


if __name__ == '__main__':
    unittest.main()
