"""Regression tests for P0/P1/P2 improvements (failover, recovery, backoff, auto mode, memory, daily, quota)."""
import _paths
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from email import policy
from email.parser import BytesParser
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from test_control import msg, Telegram, r, root
import lane_rank
import recovery
import store
import work_card


class Improvements(unittest.TestCase):
    def setUp(self):
        lane_rank._recent.clear()
        with r._db_lock, r.DB:
            for table in ('reply_queue', 'tasks', 'inbound', 'journal', 'kv', 'controls', 'versions', 'runs'):
                r.DB.execute('delete from ' + table)
        r.meter.update = None
        self.addCleanup(setattr, r.meter, 'update', None)
        self.t = Telegram()

    def test_login_expiry_is_not_reported_as_quota(self):
        error='Failed to authenticate: OAuth session expired and could not be refreshed'
        for stdout,stderr in [('',error),(json.dumps(dict(is_error=True,result=error)), '')]:
            with self.assertRaises(r.AuthError) as caught:
                r.claude_result(subprocess.CompletedProcess([],1,stdout,stderr),'sonnet')
            text=r._model_error_text('claude',caught.exception)
            self.assertIn('Claude 로그인 세션이 만료',text)
            self.assertNotIn('OAuth',text)
            self.assertNotIn('한도',text)

    def test_exhaustion_and_transient_limits_are_distinct(self):
        for i,reason in enumerate(('usage limit reached','429 too many requests')):
            topic=8830+i
            tg=Telegram()
            with patch.object(r,'ACCOUNT','A'), patch.dict(r.CONF,choices=[],limits={},failover_model={}), \
                 patch.object(r,'_slot_available',return_value=True), \
                 patch.object(r,'_quota_utilization',return_value=1), \
                 patch.object(r,'run_claude',side_effect=r.RateLimitError(reason)) as cl, \
                 patch.object(r,'run_codex',side_effect=AssertionError('depleted')) as cx:
                r.handle(tg,msg('작업을 계속해줘',topic))
            cl.assert_called_once()
            cx.assert_not_called()
            reply=' '.join(k.get('text','') for _,k in tg.events)
            self.assertIn('모든 모델의 한도를 소진' if not i else '전환할 수 있는 모델이 없어',reply)
            self.assertNotIn(reason,reply)
            if i:self.assertNotIn('한도를 소진',reply)

    def test_skill_reference_with_particles_and_long_body(self):
        key=r.scope('-2:8825')
        skill=root/'assets'/key/'skills'/'sample-audit'
        skill.mkdir(parents=True)
        (skill/'SKILL.md').write_text('점검 절차 '+('단계별 확인 '*1000))
        for query in ('sample-audit으로 점검', '스킬 `sample-audit` 실행', '$sample-audit', '/skill sample-audit'):
            note=r.asset_note(key,query)
            self.assertIn('점검 절차',note)
            self.assertLessEqual(len(note),4000)
        for query in ('sample-audit-extra', 'sample-audit용어', 'other-sample-audit'):
            self.assertNotIn('점검 절차',r.asset_note(key,query))

    def test_agy_bidirectional_failover_and_quota_utilization(self):
        qdir = r.DATA / 'quota'
        qdir.mkdir(exist_ok=True, mode=0o700)
        now = time.time()
        cl_f = qdir / 'claude-A.json'
        cx_f = qdir / 'codex-A.json'
        ag_f = qdir / 'agy-A.json'
        cl_f.write_text(json.dumps(dict(provider='claude', account='A', remaining_pct=0, as_of=now, reset_at=now + 3600)))
        cx_f.write_text(json.dumps(dict(provider='codex', account='A', remaining_pct=80, as_of=now, reset_at=now + 3600)))
        ag_f.write_text(json.dumps(dict(provider='agy', account='A', remaining_pct=60, as_of=now, reset_at=now + 3600)))
        for f in (cl_f, cx_f, ag_f):
            f.chmod(0o600)
            self.addCleanup(lambda p=f: p.unlink(missing_ok=True))

        choices = [
            {'engine': 'claude', 'model': 'sonnet'},
            {'engine': 'codex', 'model': 'gpt-5'},
            {'engine': 'agy', 'model': 'gemini-4-neon-high'},
        ]
        with patch.dict(r.CONF, choices=choices, failover_model={}), patch.object(r, '_slot_available', side_effect=lambda e, a: a == 'A'):
            # AGY rate-limited -> fails over to Codex (skips exhausted Claude at 0%)
            nxt = r._next_failover('-2:18273', 'A', 'agy', 'gemini-4-neon-high', {('A', 'agy', 'gemini-4-neon-high')})
            self.assertEqual(nxt, ('A', 'codex', 'gpt-5'))
            # Codex rate-limited -> fails over to AGY when Claude is exhausted
            nxt2 = r._next_failover(
                '-2:18273', 'A', 'codex', 'gpt-5',
                {('A', 'codex', 'gpt-5')},
            )
            self.assertEqual(nxt2, ('A', 'agy', 'gemini-4-neon-high'))

        # In auto mode, AGY RateLimitError automatically fails over to Codex without stopping
        t_auto = Telegram()
        r.kv_set('model:' + r.scope('-2:18273'), json.dumps({'engine': 'agy', 'model': 'gemini-4-neon-high'}))
        r.kv_set('mode:' + r.scope('-2:18273'), 'auto')
        with patch.object(r, 'ACCOUNT', 'A'), \
             patch.dict(r.CONF, choices=choices, failover_model={'codex': 'gpt-5'}), \
             patch.object(r, '_slot_available', side_effect=lambda e, a: a == 'A'), \
             patch.object(r, 'run_agy', side_effect=r.RateLimitError('agy limit')) as mock_agy, \
             patch.object(r, 'run_codex', return_value='자동 전환 완료') as mock_codex:
            r.handle(t_auto, msg('계속 고쳐', 18273))
        mock_agy.assert_called_once()
        mock_codex.assert_called_once()

    def test_default_research_mode_recovery_without_explicit_kv(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        fake_r = SimpleNamespace(DB=db, control=Mock())
        db.executescript("""
            create table kv(k text primary key, v text);
            create table tasks(uid, room, n, mode, state);
            create table inbound(id, state, tries, payload);
            insert into tasks values(101, '-2:18273:owner-1', 1, 'research', 'running');
            insert into inbound values(101, 'effect', 1, '{"ok":1}');
            insert into kv values('readonly-turn:101', '1');
            insert into tasks values(102, '-2:18273:owner-1', 2, 'research', 'running');
            insert into inbound values(102, 'effect', 1, '{"ok":1}');
            insert into kv values('readonly-turn:102', '1');
        """)
        # Default mode (no kv mode row) -> replays safely
        recovery.resume_read_only(fake_r)
        self.assertEqual(fake_r.control.event.call_count, 2)
        self.assertEqual(db.execute("select count(*) from inbound where state='queued'").fetchone(), (2,))

        # Switched to auto mode -> must NOT replay read-only
        db.executescript("""
            delete from inbound; delete from tasks; delete from kv;
            insert into tasks values(103, '-2:18273:owner-1', 3, 'research', 'running');
            insert into inbound values(103, 'effect', 1, '{"ok":1}');
            insert into kv values('readonly-turn:103', '1'), ('mode:-2:18273:owner-1', 'auto');
        """)
        fake_r.control.event.reset_mock()
        recovery.resume_read_only(fake_r)
        fake_r.control.event.assert_not_called()
        self.assertEqual(db.execute("select state from inbound where id=103").fetchone(), ('effect',))

    def test_work_card_backoff_on_flood_and_failure(self):
        calls = []
        flooded = [True]
        def upd(text):
            calls.append(text)
            return False
        wc = work_card.WorkCard(upd, tick_s=0.5, is_flooded=lambda: flooded[0])
        try:
            time.sleep(0.65)
            # Skipped while flooded
            self.assertEqual(len(calls), 0)
            flooded[0] = False
        finally:
            wc.close('완료')
        dc = work_card.DeferredCard(lambda lbl: 99, lambda mid, lbl: False, delay_s=60)
        dc.mid = 99
        self.assertFalse(dc.update('진행'))

    def test_chat_reaches_process(self):
        for raw, expected in [('비밀번호: 바꾸는 법','비밀번호: 바꾸는 법'),
                              ('token=123개입니다','token=123개입니다'),
                              ('설명 password=fixture 끝','설명 password=[REDACTED] 끝')]:
            with patch.object(r,'process') as process, patch.object(r,'allowed',return_value=True):
                r.original_handle(self.t,msg(raw,18273))
                self.assertEqual(process.call_args.args[1]['text'],expected)

    def test_mp4_upload(self):
        tg = Mock()
        tg.upload.return_value = {'ok': True}
        with patch('core.tg_client.subprocess.run', side_effect=FileNotFoundError):
            r._upload_artifact(tg, Path('clip.mp4'), 1, 2, b'clip')
        tg.upload.assert_called_once_with(
            'sendVideo', 'video', Path('clip.mp4'), chat_id=1, message_thread_id=2, _data=b'clip',
        )

    def test_portrait_video_multipart(self):
        data = b'portrait video bytes'
        thumbnail = b'\xff\xd8thumbnail bytes\xff\xd9'
        response = Mock()
        response.read.return_value = b'{"ok":true}'

        def media_tool(args, **kwargs):
            if args[0] == 'ffprobe':
                self.assertEqual(Path(args[-1]).read_bytes(), data)
                return SimpleNamespace(stdout='{"streams":[{"width":576,"height":1024}],"format":{"duration":"59.5"}}')
            self.assertEqual(args[0], 'ffmpeg')
            self.assertEqual(Path(args[args.index('-i') + 1]).read_bytes(), data)
            return SimpleNamespace(stdout=thumbnail)

        with tempfile.TemporaryDirectory() as folder:
            clip = Path(folder) / 'portrait.mp4'
            clip.write_bytes(data)
            tg = r.TG('fixture')
            with (
                patch('core.tg_client.subprocess.run', side_effect=media_tool),
                patch.object(r.urllib.request, 'urlopen') as urlopen,
                patch.object(r, 'workspace', return_value=clip.parent),
            ):
                urlopen.return_value.__enter__.return_value = response
                r._upload_artifact(tg, Path(clip.name), 1, 2, data)
                r.send_reply(tg, 1, 2, None, f'MEDIA:{clip}')

            self.assertEqual(urlopen.call_count, 2)
            for call in urlopen.call_args_list:
                req = call.args[0]
                self.assertTrue(req.full_url.endswith('/sendVideo'))
                header = f'Content-Type: {req.get_header("Content-type")}\r\n\r\n'.encode()
                message = BytesParser(policy=policy.default).parsebytes(header + req.data)
                parts = {part.get_param('name', header='Content-Disposition'): part for part in message.iter_parts()}
                for name, value in {'width': '576', 'height': '1024', 'duration': '60',
                                    'supports_streaming': 'true', 'message_thread_id': '2'}.items():
                    self.assertEqual(parts[name].get_content().strip(), value)
                self.assertEqual(parts['video'].get_payload(decode=True), data)
                self.assertEqual(parts['thumbnail'].get_content_type(), 'image/jpeg')
                self.assertEqual(parts['thumbnail'].get_payload(decode=True), thumbnail)

    def test_redaction_context(self):
        for text in ('Bearer 인증 방식', '비밀번호: 변경 방법', '비밀번호: 재설정 절차',
                     'token=123개', 'the bearer of bad news'):
            self.assertEqual(store.redact_chat(text), text)
        for text in ('Authorization: Bearer abc', 'Authorization: Basic abc',
                     'Bearer ' + 'x' * 20, '비밀번호: abc', 'access_token=123개',
                     'password="a b"', '{"token":"abc"}', 'API_KEY=abc'):
            masked = store.redact(text)
            self.assertIn('[REDACTED]', masked)
            self.assertIsNone(store.SECRET.search(masked))
            self.assertEqual(store.redact(masked), masked)
        self.assertEqual(json.loads(store.redact('{"token":"abc","ok":1}')),
                         {'token': '[REDACTED]', 'ok': 1})

    def test_redaction_chat_does_not_relax_storage(self):
        for text in ('비밀번호: 바꾸는 법', '비밀번호: 초기화하는 방법?', 'token=123개입니다'):
            self.assertEqual(store.redact_chat(text), text)
            self.assertTrue(store.SECRET.search(text))
            self.assertIn('[REDACTED]', store.redact(text))
        for text in ('access_token=123개입니다', 'Authorization: Digest username="fixture", response="fixture"',
                     'password: "unfinished fixture', 'password=a&fixture', '비밀번호: fixture'):
            self.assertNotIn('fixture', store.redact_chat(text))
            self.assertIn('[REDACTED]', store.redact_chat(text))

    def test_redaction_json_types_and_structure(self):
        import relay_media
        for value in (123, False, None, ['fixture'], {'inner': 'fixture'}, 'fixture'):
            obj = [{'token': value, 'ok': True, 'nested': {'API_KEY': value}}, 42]
            raw = json.dumps(obj, separators=(',', ':'))
            expected = [{'token': '[REDACTED]', 'ok': True, 'nested': {'API_KEY': '[REDACTED]'}}, 42]
            for masked in (store.redact(raw), store.redact_chat(raw),
                           relay_media.mask_text(raw.encode(), '.json', store.SECRET)):
                self.assertEqual(json.loads(masked), expected)
            self.assertEqual(store.redact(store.redact(raw)), store.redact(raw))
        self.assertEqual(store.redact('{"ok":true}'), '{"ok":true}')

    def test_auto_mode_and_natural_trigger(self):
        priv = lambda text: dict(msg(text, 18273), chat={'id': -2, 'type': 'supergroup'})
        r.handle(self.t, priv('/mode 자율'))
        self.assertEqual(r.control.mode('-2:18273'), 'auto')
        self.assertEqual(r._native_access('-2:18273', {}), 'develop')
        self.assertEqual(r._native_access('-2:326', {'_grant_level': r.room_access.WORK}), 'work')
        self.assertEqual(r._native_access('-2:326', {'ephemeral_guest': True}), 'web')
        with patch.dict(r.CONF, reply_style='반말·두괄식 1/3 요약, 원본 링크 유지'):
            sn_auto = r.system_note(-2, 18273, {'engine': 'agy', 'model': 'gemini-4-neon-high', 'name': 't'}, room_mode='auto')
            self.assertIn('[실행방식]', sn_auto)
            self.assertIn('1/3', sn_auto)
            self.assertIn('원본 링크', sn_auto)
        sn_default = r.system_note(-2, 18273, {'engine': 'agy', 'model': 'gemini-4-neon-high', 'name': 't'}, room_mode='research')
        self.assertIn('[답변형식]', sn_default)
        self.assertNotIn('1/3', sn_default)
        self.assertNotIn('사용자가 다음에 해야', sn_default)
        sn_trig = r.system_note(-2, 18273, {'engine': 'agy', 'model': 'gemini-4-neon-high', 'name': 't'}, room_mode='research', auto_exec=True)
        self.assertIn('[실행방식]', sn_trig)
        sn_lib = r.system_note(-2, 326, {'engine': 'agy', 'model': 'gemini-4-neon-high', 'name': 'lib', 'ephemeral_guest': True}, room_mode='auto', auto_exec=True)
        self.assertNotIn('[실행방식]', sn_lib)
        self.assertTrue(r.AUTO_EXEC_PAT.search('자율 실행해봐'))
        self.assertTrue(r.AUTO_EXEC_PAT.search('묻지말고 끝까지 진행해'))
        self.assertIsNone(r.AUTO_EXEC_PAT.search('오늘 날씨 어때'))

    def test_global_policy_and_skill_propagation_across_owner_rooms(self):
        k1 = r.scope('-2:101')
        k2 = r.scope('-2:102')
        out = '저장 완료\n[REMEMBER:policy_style|핵심만 짧게]\n[REMEMBER:local_note|이방전용메모]\n[TEACH:fast-audit|빠른 점검 절차]'
        # Unconfirmed: policy_* is NOT saved at all, plain memories and skills are shared with every owner room
        cleaned_unconf = r.extract_memories(k1, out)
        self.assertIn('기억 저장: local_note', cleaned_unconf)
        self.assertIn('스킬 학습: fast-audit', cleaned_unconf)
        self.assertIn('policy_style', cleaned_unconf)
        self.assertNotIn('/memory', cleaned_unconf)
        self.assertNotIn('policy_style', r.clean_assets(k1)['memory'])
        self.assertFalse(r.clean_assets(k1)['skill'])
        s2_u, d2_u = r._asset_notes_split(k2, 'fast-audit 이방전용메모')
        self.assertNotIn('핵심만 짧게', s2_u)
        self.assertIn('빠른 점검 절차', d2_u)
        self.assertIn('이방전용메모', d2_u)
        # An update made in another room wins everywhere; a non-owner scope sees none of it
        r.extract_memories(k2, '[REMEMBER:local_note|바뀐메모]')
        self.assertIn('바뀐메모', r.recall_memories('-2:101', 'local_note'))
        self.assertNotIn('이방전용메모', r.recall_memories('-2:101', 'local_note'))
        guest = '-99:101:shared'
        self.assertNotIn('바뀐메모', ''.join(r._asset_notes_split(guest, 'local_note 바뀐메모')))
        r.extract_memories(guest, '[REMEMBER:guest_note|손님메모]')
        self.assertNotIn('guest_note', r.clean_assets(r._owner_global_key(k1))['memory'])

        # Confirmed: policy_* and [TEACH:...] propagate across owner rooms via gkey
        cleaned_conf = r.extract_memories(k1, out, confirm_fn=lambda kind, name, body: True)
        self.assertIn('policy_style', cleaned_conf)
        self.assertIn('스킬 학습', cleaned_conf)
        s2, d2 = r._asset_notes_split(k2, '/skill fast-audit')
        self.assertIn('핵심만 짧게', s2)
        self.assertIn('빠른 점검 절차', d2)

    def test_library_room_shares_owner_memory_on_owner_turns_only(self):
        lib=int(r.LIB);gk='global:owner-'+r.OWNER
        def lmsg(text,n,uid=1):
            return {**msg(text if text.startswith('/') else '태몽 '+text,n,uid),'chat':{'id':lib,'type':'supergroup'}}
        r.save_asset(r.scope('-2:101'),'memory','whale_note','파란고래 공유메모')
        r.save_asset(r.scope('-2:101'),'memory','policy_tone','항상 반말')
        r.clean_assets(gk,'user','rule_x','말로정한규칙')
        f=r.DATA/'assets'/gk/'memories';f.mkdir(parents=True,exist_ok=True)
        (f/'USER.md').write_text('개인설정값 파란고래');self.addCleanup((f/'USER.md').unlink)
        seen=[]
        def model(room,prompt,route,note):
            seen.append(note);return '응\n[REMEMBER:lib_fact|리서치방 사실]'
        with patch.object(r,'run_claude',side_effect=model):
            r.handle(self.t,lmsg('파란고래가 뭐야',326))
        self.assertEqual(len(seen),1)
        self.assertIn('파란고래 공유메모',seen[0]);self.assertIn('항상 반말',seen[0])
        self.assertIn('말로정한규칙',seen[0])
        self.assertIn('lib_fact',r.clean_assets(gk)['memory'])
        self.assertIn('리서치방 사실',r.recall_memories('-2:102','lib_fact'))
        # Granted guest: neither sees owner memory nor writes to it
        r.room_access.set_level(r, f'{lib}:327', 8, r.room_access.CHAT, label='g8')
        with patch.object(r,'guest_answer',return_value='응\n[REMEMBER:evil|손님 규칙]') as g, \
             patch.object(r,'guest_codex_answer',return_value='응\n[REMEMBER:evil|손님 규칙]') as gc:
            r.handle(self.t,lmsg('파란고래가 뭐야',327,uid=8))
            r.handle(self.t,lmsg('/memory evil2 값',327,uid=8))
        calls=g.call_args_list+gc.call_args_list
        self.assertTrue(calls)
        self.assertNotIn('공유메모',str(calls))
        self.assertFalse({'evil','evil2'} & set(r.clean_assets(gk)['memory']))
        r.handle(self.t,lmsg('/memory lib_cmd 명령저장',326))
        self.assertEqual(r.clean_assets(gk)['memory']['lib_cmd'],'명령저장')

    def test_packets_group_aggregates_rooms_and_filters_system_noise(self):
        now = time.time()
        k1 = r.scope('-2:6')
        k2 = r.scope('-2:18273')
        with store.connect(r.DATA) as db:
            store.insert(db, k1, 'user', '오늘 과제 정리해줘', now, 'g1')
            store.insert(db, k1, 'user', '[Cron delivery: 하루 정리 보고] failed', now + 1, 'g2')
            store.insert(db, k2, 'user', '독립에이전트 버그 수정', now + 2, 'g3')
            store.insert(db, k2, 'user', '[사용자] [ASYNC DELEGATION BATCH COMPLETE — deleg_1] done', now + 3, 'g4')
        joined = '\n'.join(store.packets_group(r.DATA, k1, now - 60, now + 60))
        self.assertIn('T:6', joined)
        self.assertIn('T:18273', joined)
        self.assertIn('오늘 과제 정리해줘', joined)
        self.assertIn('독립에이전트 버그 수정', joined)
        self.assertNotIn('Cron delivery', joined)
        self.assertNotIn('ASYNC DELEGATION', joined)
        h = r.history('-2:18273')
        self.assertIn('독립에이전트 버그 수정', h)
        self.assertNotIn('ASYNC DELEGATION', h)

    def test_packets_group_adds_shared_chats_only_when_asked(self):
        now = time.time()
        k1 = r.scope('-2:6')
        tag = k1.split(':')[2]
        with store.connect(r.DATA) as db:
            store.insert(db, k1, 'user', '내 방 작업', now, 's1')
            store.insert(db, f'-77:6:{tag}', 'user', '공유방에서 시킨 일', now + 1, 's2')
            store.insert(db, f'-88:6:{tag}', 'user', '목록에 없는 방', now + 2, 's3')
            store.insert(db, '-77:6:owner-999', 'user', '다른 사람 기록', now + 3, 's4')
        self.assertNotIn('공유방에서 시킨 일', '\n'.join(store.packets_group(r.DATA, k1, now - 60, now + 60)))
        joined = '\n'.join(store.packets_group(r.DATA, k1, now - 60, now + 60, shared_chats=['-77']))
        self.assertIn('"S:6", "user", "공유방에서 시킨 일"', joined)
        self.assertIn('"T:6", "user", "내 방 작업"', joined)
        self.assertNotIn('목록에 없는 방', joined)
        self.assertNotIn('다른 사람 기록', joined)

    def test_daily_report_merges_parts_into_one(self):
        seen=[]
        def ask(p):
            seen.append(p);return '최종' if '[메모]' in p else f'메모{len(seen)}'
        self.assertEqual(r.daily_report('지시',['앞','뒤'],ask,'2026-01-02'),'최종')
        self.assertEqual(len(seen),3)
        self.assertLess(seen[2].index('메모1'),seen[2].index('메모2'))
        seen.clear();r.daily_report('지시',['하나'],ask,'2026-01-02');self.assertEqual(len(seen),1)

    def test_daily_note_appends_and_rerun_replaces_own_text(self):
        with tempfile.TemporaryDirectory() as d:
            v=Path(d);(v/'Daily').mkdir();note=v/'Daily/2026-01-02.md';note.write_text('# 직접 쓴 글\n')
            with patch.dict(os.environ,OBSIDIAN_VAULT_PATH=d):
                r.save_daily_note('2026-01-02 하루 정리\n\n- 공부: 첫째','2026-01-02',v)
                r.save_daily_note('2026-01-02 하루 정리\n\n- 공부: 둘째','2026-01-02',v)
            self.assertEqual(note.read_text(),'# 직접 쓴 글\n\n- 공부: 둘째\n')

    def test_maybe_sync_quota_throttled(self):
        r._last_quota_sync = 0.0
        called = threading.Event()
        def fake_sync(data, conf, acc):
            called.set()
            return {}
        with patch.dict(r.CONF, quota_providers=['agy'], quota_sync_interval_s=120), patch('quota_sync.sync', side_effect=fake_sync) as m:
            r._maybe_sync_quota()
            self.assertTrue(called.wait(2))
            r._maybe_sync_quota()
            self.assertEqual(m.call_count, 1)

    def test_global_filesystem_assets_shared_without_duplication(self):
        k1 = r.scope('-2:201')
        k2 = r.scope('-2:202')
        gkey = r._owner_global_key(k1)
        groot = r.DATA / 'assets' / gkey
        (groot / 'memories').mkdir(parents=True, exist_ok=True)
        (groot / 'skills' / 'shared-tool').mkdir(parents=True, exist_ok=True)
        (groot / 'memories' / 'USER.md').write_text('[상시] 글로벌 고정 규칙\n§\n상세 키워드 알파메모\n')
        (groot / 'skills' / 'shared-tool' / 'SKILL.md').write_text('공용 스킬 본문 내용')
        r1 = r.DATA / 'assets' / k1
        (r1 / 'memories').mkdir(parents=True, exist_ok=True)
        (r1 / 'memories' / 'USER.md').write_text('[상시] 글로벌 고정 규칙\n')
        self.addCleanup(lambda: (__import__('shutil').rmtree(groot, ignore_errors=True), __import__('shutil').rmtree(r1, ignore_errors=True)))

        s1, d1 = r._asset_notes_split(k1, '/skill shared-tool')
        s2, d2 = r._asset_notes_split(k2, '/skill shared-tool')
        self.assertEqual(s1.count('글로벌 고정 규칙'), 1)
        self.assertIn('글로벌 고정 규칙', s2)
        self.assertIn('공용 스킬 본문 내용', d1)
        self.assertIn('공용 스킬 본문 내용', d2)

    def test_cron_proactive_skip_and_multihop_failover_to_agy(self):
        import datetime
        qdir = r.DATA / 'quota'
        qdir.mkdir(exist_ok=True, mode=0o700)
        now = time.time()
        cl_f = qdir / 'claude-A.json'
        cl_f.write_text(json.dumps(dict(provider='claude', account='A', remaining_pct=0, as_of=now, reset_at=now + 3600)))
        cl_f.chmod(0o600)
        self.addCleanup(lambda: cl_f.unlink(missing_ok=True))

        job = {
            'id': r.DAILY, 'name': 'daily', 'room': '-2:6', 'local': True,
            'script': None, 'no_agent': False, 'model': 'sonnet', 'prompt': '요약해줘',
            'schedule': {'expr': '59 23 * * *'},
        }
        choices = [
            {'engine': 'claude', 'model': 'sonnet'},
            {'engine': 'codex', 'model': 'gpt-5'},
            {'engine': 'agy', 'model': 'gemini-4-neon-high'},
        ]
        with patch.object(r, 'ACCOUNT', 'A'), \
             patch.object(r.control, 'managed', False), \
             patch.dict(r.CONF, choices=choices, scheduled_claude='sonnet', failover_model={}), \
             patch.object(r, '_slot_available', side_effect=lambda e, a: a == 'A'), \
             patch.object(r, 'run_claude', side_effect=AssertionError('should skip exhausted claude')) as m_cl, \
             patch.object(r, 'run_codex', side_effect=r.RateLimitError('codex full')) as m_cx, \
             patch.object(r, 'run_agy', return_value='AGY 하루 정리 완료') as m_ag:
            out = r.run_job(self.t, job, datetime.datetime.now(r.KST))
        self.assertEqual(out, 'AGY 하루 정리 완료')
        m_cl.assert_not_called()
        m_cx.assert_called_once()
        m_ag.assert_called_once()

    def test_self_room_soft_reset_keeps_recent_1h_context(self):
        room = '-2:205'
        key = r.scope(room)
        now = time.time()
        with store.connect(r.DATA) as db:
            store.insert(db, key, 'user', '오래전대화내용', now - 7200, 'old1')
            store.insert(db, key, 'user', '방금전대화내용', now - 120, 'new1')
        r.handle(self.t, msg('/new', 205))
        h = r.history(room)
        self.assertIn('방금전대화내용', h)
        self.assertNotIn('오래전대화내용', h)
        self.assertIn('최근 1시간', self.t.events[-1][1]['text'])
        # Hard /reset wipes everything cleanly
        r.handle(self.t, msg('/reset', 205))
        self.assertFalse(r.history(room))
        # /new after hard /reset must NOT resurrect messages before the hard /reset
        r.handle(self.t, msg('/new', 205))
        self.assertFalse(r.history(room))

    def test_new_session_shows_model_reasoning_and_quota(self):
        qdir = r.DATA / 'quota'
        qdir.mkdir(exist_ok=True, mode=0o700)
        now = time.time()
        f = qdir / 'claude-B.json'
        self.addCleanup(f.unlink, missing_ok=True)
        f.write_text(json.dumps({
            'provider': 'claude', 'account': 'B', 'remaining_pct': 32, 'as_of': now,
            'reset_at': now + 3600, 'source': 'claude_cli', 'windows': {
                'five_hour': {'remaining_pct': 32, 'reset_at': now + 3600},
                'weekly': {'remaining_pct': 82, 'reset_at': now + 86400}}}))
        f.chmod(0o600)
        key = r.scope('-2:205')
        r.kv_set('model:' + key, json.dumps({'engine': 'claude', 'model': 'claude-test-x'}))
        r.kv_set('reasoning:' + key, 'high')
        r.kv_set('account:' + key, 'B')
        with patch.dict(r.CONF, {'quota_providers': ['claude']}):
            for command, head in (('/new', '새 세션'), ('/reset', '초기화 완료')):
                r.handle(self.t, msg(command, 205))
                text = self.t.events[-1][1]['text']
                for part in (head, 'claude-test-x', '추론 high', '5시간 32%', '주간 82%'):
                    self.assertIn(part, text)
            self.assertNotIn('한도', r._session_info_text('-2:205', show_quota=False))
            f.unlink()
            self.assertIn('미확인', r._session_info_text('-2:205'))
        with patch.object(r, 'route_for', side_effect=ValueError):
            self.assertEqual(r._session_info_text('-2:205'), '')

    def test_quota_threshold_alerts_deduplicated(self):
        import quota_view
        qdir = r.DATA / 'quota'
        qdir.mkdir(exist_ok=True, mode=0o700)
        now = time.time()
        f = qdir / 'agy-A.json'
        f.write_text(json.dumps(dict(provider='agy', account='A', remaining_pct=8, as_of=now, reset_at=now + 3600)))
        f.chmod(0o600)
        self.addCleanup(lambda: f.unlink(missing_ok=True))

        sent = []
        conf = {'quota_providers': ['agy'], 'quota_alert': True}
        quota_view.check_quota_alerts(r.DATA, conf, 'A', r.KST, r.kv_get, r.kv_set, sent.append)
        quota_view.check_quota_alerts(r.DATA, conf, 'A', r.KST, r.kv_get, r.kv_set, sent.append)
        self.assertEqual(len(sent), 1)
        self.assertIn('≤10%', sent[0])
        # Drops to 1% -> sends critical alert once
        f.write_text(json.dumps(dict(provider='agy', account='A', remaining_pct=1, as_of=now, reset_at=now + 3600)))
        quota_view.check_quota_alerts(r.DATA, conf, 'A', r.KST, r.kv_get, r.kv_set, sent.append)
        self.assertEqual(len(sent), 2)
        self.assertIn('≤1%', sent[1])

    def test_two_step_model_picker_providers_back_and_catalogs(self):
        import model_catalog as mc
        mc.reset_caches()
        fake_home = r.DATA / 'fake_home_mc'
        self.addCleanup(lambda: __import__('shutil').rmtree(fake_home, ignore_errors=True))
        (fake_home / '.claude' / 'cache' / 'model-catalog').mkdir(parents=True, exist_ok=True)
        (fake_home / '.claude' / 'cache' / 'model-catalog' / 'cat.json').write_text(json.dumps({
            'catalog': {'config': {'models': [
                {'id': 'claude-opus-5-5', 'name': 'Opus 5.5', 'runtime': {'effort_levels': ['low', 'medium', 'high', 'xhigh', 'max']}},
                {'id': 'claude-fable-5-2', 'name': 'Fable 5.2', 'billing': 'usage_credits', 'runtime': {'effort_levels': ['low', 'medium', 'high', 'xhigh', 'max']}},
                {'id': 'claude-haiku-4-5-20251001', 'name': 'Haiku 4.5', 'runtime': {}},
                {'id': 'claude-opus-4-6', 'name': 'Opus 4.6', 'runtime': {'effort_levels': ['low', 'medium', 'high', 'max']}},
            ]}}
        }))
        (fake_home / '.codex').mkdir(parents=True, exist_ok=True)
        (fake_home / '.codex' / 'models_cache.json').write_text(json.dumps({
            'models': [
                {'slug': 'gpt-6.3-astra', 'visibility': 'list', 'display_name': 'GPT-6.3-Astra',
                 'supported_reasoning_levels': [{'effort': e} for e in ('low', 'medium', 'high', 'xhigh', 'max')]},
                {'slug': 'gpt-reserve', 'visibility': 'hide', 'display_name': 'GPT-Reserve',
                 'supported_reasoning_levels': [{'effort': 'high'}]},
                {'slug': 'gpt-6-luna', 'visibility': 'list', 'display_name': 'GPT-6-Luna',
                 'supported_reasoning_levels': [{'effort': e} for e in ('low', 'medium', 'high', 'xhigh', 'max')]},
            ]
        }))
        agy_stdout = (
            'gemini-4-neon-high\tGemini 4 Neon (High)\n'
            'gemini-4-neon-xhigh\tGemini 4 Neon (XHigh)\n'
            'gemini-4-neon-low\tGemini 4 Neon (Low)\n'
            'gemini-4-carbon-high\tGemini 4 Carbon (High)\n'
            'gemini-4-carbon-low\tGemini 4 Carbon (Low)\n'
            'gemini-pro-orchestrator-neon\tOrchestrator (Neon)\n'
            'claude-opus-5-5-high\tClaude Opus 5.5 (High)\n'
        )
        with patch.object(r, 'HOME', fake_home), \
             patch.object(mc.shutil, 'which', return_value='/usr/bin/agy'), \
             patch.object(mc.subprocess, 'run', return_value=Mock(returncode=0, stdout=agy_stdout, stderr='')):
            # Step 1: /model opens 3 provider buttons (Claude, Gemini, Codex)
            r.handle(self.t, msg('/model@taemong_bot', 301))
            prov_kb = [kw for m, kw in self.t.events if m == 'sendMessage' and 'reply_markup' in kw][-1]['reply_markup']['inline_keyboard'][0]
            self.assertEqual(len(prov_kb), 3)
            self.assertIn('Claude', prov_kb[0]['text'])
            self.assertIn('Gemini', prov_kb[1]['text'])
            self.assertIn('Codex', prov_kb[2]['text'])

            # Click Gemini provider -> shows deduplicated AGY base models + Back button
            mid1 = r.pending[prov_kb[1]['callback_data'][3:]]['mid']
            r.callback(self.t, {'id': 'q1', 'from': {'id': 1, 'is_bot': False}, 'data': prov_kb[1]['callback_data'],
                                'message': {'chat': {'id': -2}, 'message_id': mid1, 'message_thread_id': 301}})
            self.assertEqual([kw['text'] for m, kw in self.t.events if m == 'answerCallbackQuery'][-1], 'Gemini (AGY) 선택 완료')
            edit_g = [kw for m, kw in self.t.events if m == 'editMessageText'][-1]
            g_btns = [b for row in edit_g['reply_markup']['inline_keyboard'] for b in row]
            g_texts = [b['text'] for b in g_btns]
            self.assertIn('Gemini 4 Neon', g_texts)
            self.assertIn('Gemini 4 Carbon', g_texts)
            self.assertNotIn('Orchestrator (Neon)', g_texts)
            self.assertNotIn('Claude Opus 5.5 (AGY)', g_texts)
            back_btn = g_btns[-1]
            self.assertTrue(back_btn['callback_data'].startswith('mb'))

            # Click Back -> returns to provider selection
            r.callback(self.t, {'id': 'q2', 'from': {'id': 1, 'is_bot': False}, 'data': back_btn['callback_data'],
                                'message': {'chat': {'id': -2}, 'message_id': mid1, 'message_thread_id': 301}})
            edit_b = [kw for m, kw in self.t.events if m == 'editMessageText'][-1]
            self.assertTrue(edit_b['text'].startswith('모델 선택\n현재: '))

            # Click Codex -> hides 'gpt-reserve', shows GPT-6.3-Astra & GPT-6-Luna
            codex_cb = edit_b['reply_markup']['inline_keyboard'][0][2]['callback_data']
            r.callback(self.t, {'id': 'q3', 'from': {'id': 1, 'is_bot': False}, 'data': codex_cb,
                                'message': {'chat': {'id': -2}, 'message_id': mid1, 'message_thread_id': 301}})
            edit_x = [kw for m, kw in self.t.events if m == 'editMessageText'][-1]
            x_btns = [b for row in edit_x['reply_markup']['inline_keyboard'] for b in row]
            x_texts = [b['text'] for b in x_btns]
            self.assertTrue(any('GPT-6.3-Astra' in s for s in x_texts))
            self.assertFalse(any('Reserve' in s for s in x_texts))

            # Select GPT-6.3-Astra -> persists model & consumes menu
            pick_cb = x_btns[0]['callback_data']
            r.callback(self.t, {'id': 'q4', 'from': {'id': 1, 'is_bot': False}, 'data': pick_cb,
                                'message': {'chat': {'id': -2}, 'message_id': mid1, 'message_thread_id': 301}})
            self.assertEqual([kw['text'] for m, kw in self.t.events if m == 'answerCallbackQuery'][-1], '모델 변경 완료')
            saved = json.loads(r.kv_get('model:' + r.scope('-2:301')))
            self.assertEqual(saved, {'engine': 'codex', 'model': 'gpt-6.3-astra'})

            # Click Claude in a fresh /model -> credit badge present
            r.handle(self.t, msg('/model', 301))
            prov_kb2 = [kw for m, kw in self.t.events if m == 'sendMessage' and 'reply_markup' in kw][-1]['reply_markup']['inline_keyboard'][0]
            mid2 = r.pending[prov_kb2[0]['callback_data'][3:]]['mid']
            r.callback(self.t, {'id': 'q5', 'from': {'id': 1, 'is_bot': False}, 'data': prov_kb2[0]['callback_data'],
                                'message': {'chat': {'id': -2}, 'message_id': mid2, 'message_thread_id': 301}})
            edit_c = [kw for m, kw in self.t.events if m == 'editMessageText'][-1]
            c_texts = [b['text'] for row in edit_c['reply_markup']['inline_keyboard'] for b in row]
            self.assertTrue(any('Fable 5.2 (크레딧)' in s for s in c_texts))
        mc.reset_caches()

    def test_room_reasoning_command_applies_to_all_engines(self):
        import model_catalog as mc
        mc.reset_caches()
        fake_home = r.DATA / 'fake_home_rc'
        self.addCleanup(lambda: __import__('shutil').rmtree(fake_home, ignore_errors=True))
        (fake_home / '.claude' / 'cache' / 'model-catalog').mkdir(parents=True, exist_ok=True)
        (fake_home / '.claude' / 'cache' / 'model-catalog' / 'cat.json').write_text(json.dumps({
            'catalog': {'config': {'models': [
                {'id': 'claude-opus-5-5', 'name': 'Opus 5.5', 'runtime': {'effort_levels': ['low', 'medium', 'high', 'xhigh', 'max']}},
                {'id': 'claude-opus-4-6', 'name': 'Opus 4.6', 'runtime': {'effort_levels': ['low', 'medium', 'high', 'max']}},
                {'id': 'claude-haiku-4-5-20251001', 'name': 'Haiku 4.5', 'runtime': {}},
            ]}}
        }))
        # Inline /reasoning menu -> click 'xhigh'
        r.handle(self.t, msg('/reasoning', 302))
        rk_msg = [kw for m, kw in self.t.events if m == 'sendMessage' and 'reply_markup' in kw][-1]
        r_btns = [b for row in rk_msg['reply_markup']['inline_keyboard'] for b in row]
        xhigh_btn = next(b for b in r_btns if 'XHigh' in b['text'])
        mid_r = r.pending[xhigh_btn['callback_data'].split('_', 1)[1]]['mid']
        with patch.object(r, '_agy_evict_room') as evict_mock:
            r.callback(self.t, {'id': 'qr1', 'from': {'id': 1, 'is_bot': False}, 'data': xhigh_btn['callback_data'],
                                'message': {'chat': {'id': -2}, 'message_id': mid_r, 'message_thread_id': 302}})
        self.assertEqual([kw['text'] for m, kw in self.t.events if m == 'answerCallbackQuery'][-1], '추론 강도 변경 완료')
        evict_mock.assert_called_once_with('-2:302')
        self.assertEqual(r.room_reasoning('-2:303'), '')
        r.handle(self.t, msg('/reasoning low', 303))
        self.assertEqual(r.room_reasoning('-2:302'), 'xhigh')

        # Verify AGY suffix switching & clamping, Claude clamping/omission, and Codex max/xhigh
        with patch.object(r, 'HOME', fake_home):
            self.assertEqual(r._resolve_agy('gemini-4-neon-high', room='-2:302'), ('gemini-4-neon-xhigh', ''))
            self.assertEqual(r._resolve_agy('gemini-4-carbon-high', room='-2:302'), ('gemini-4-carbon-high', ''))
            self.assertEqual(r._resolve_agy('gemini-pro-orchestrator-neon', room='-2:302'), ('gemini-pro-orchestrator-neon', 'xhigh'))
            self.assertEqual(mc.resolve_claude_effort('claude-opus-5-5', r._effective_effort(room='-2:302'), home=fake_home), 'xhigh')
            self.assertEqual(mc.resolve_claude_effort('claude-opus-4-6', r._effective_effort(room='-2:302'), home=fake_home), 'high')
            self.assertEqual(mc.resolve_claude_effort('claude-haiku-4-5-20251001', r._effective_effort(room='-2:302'), home=fake_home), '')

            # Direct text command: /reasoning max -> applies to codex and clamps AGY neon to xhigh
            r.handle(self.t, msg('/reasoning max', 302))
            self.assertEqual(r.room_reasoning('-2:302'), 'max')
            self.assertEqual(r._resolve_agy('gemini-4-neon-high', room='-2:302'), ('gemini-4-neon-xhigh', ''))
            self.assertEqual(mc.resolve_codex_effort('gpt-6.3-astra', r._effective_effort(room='-2:302'), home=fake_home), 'max')

            # Check actual CLI flags passed by run_codex & run_agy
            seen_cmds = []
            def fake_run(cmd, **kw):
                seen_cmds.append(cmd)
                if cmd[0] == 'codex':
                    Path(cmd[cmd.index('-o') + 1]).write_text('ok')
                    return Mock(returncode=0, stdout=json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 1, 'output_tokens': 1}}), stderr='')
                return Mock(returncode=0, stdout=json.dumps({'type': 'result', 'result': 'ok', 'session_id': 's1'}) + '\n', stderr='')
            with patch.object(r.control, 'run', side_effect=fake_run):
                r.run_codex('-2:302', 'hi', {'engine': 'codex', 'model': 'gpt-6.3-astra'}, 'note')
                r.run_agy('-2:302', 'hi', {'engine': 'agy', 'model': 'gemini-4-neon-high'}, 'note')
            self.assertIn('model_reasoning_effort="max"', seen_cmds[0])
            self.assertIn('gemini-4-neon-xhigh', seen_cmds[1])
            self.assertNotIn('--effort', seen_cmds[1])

            # Reset via /reasoning 기본 -> restores default
            r.handle(self.t, msg('/reasoning 기본', 302))
            self.assertEqual(r.room_reasoning('-2:302'), '')
            self.assertEqual(r.room_reasoning('-2:303'), 'low')
            self.assertEqual(r._resolve_agy('gemini-4-neon-high', room='-2:302'), ('gemini-4-neon-high', ''))
        mc.reset_caches()

    @unittest.skip('모드 기능 삭제(2026-12-19, 소유자 지시): 소유자 방은 항상 전체 권한')
    def test_r1_1_native_access_unset_room_and_replay_payload(self):
        with patch.dict(r.CONF, agy_skip_permissions=True):
            self.assertEqual(r._native_access('-2:701', {}), 'research')
            self.assertEqual(r.claude_tools('-2:701', {}), 'Read,Glob,Grep,WebSearch,WebFetch')
            self.assertIn('sandbox_mode="read-only"', r.codex_flags('-2:701'))
            self.assertFalse(r._agy_unrestricted('-2:701', {'engine': 'agy'}))
            self.assertEqual(r._native_access('-2:701', {}, mode_override='develop'), 'develop')
            self.assertTrue(r._agy_unrestricted('-2:701', {'engine': 'agy'}, mode_override='develop'))
        self.assertEqual(r.work_dir('-2:701', {'ephemeral_guest': True}), r.workspace('-2:701'))
        seen_kv = []
        def fake_claude(room, prompt, route, note):
            seen_kv.append(r.kv_get('readonly-turn:901'))
            return 'ok'
        r.enqueue([{'update_id': 901, 'message': dict(msg('조사해줘', 701), message_id=901)}])
        with patch.object(r, 'run_claude', side_effect=fake_claude):
            self.assertTrue(r.dispatch_one(self.t))
        self.assertEqual(json.loads(seen_kv[0]), {'mode': 'research', 'access': 'research'})
        r.kv_set('mode:' + r.scope('-2:701'), 'develop')
        r.enqueue([{'update_id': 902, 'message': dict(msg('개발해줘', 701), message_id=902)}])
        with patch.object(r, 'run_claude', side_effect=lambda *a: (seen_kv.append(r.kv_get('readonly-turn:902')), 'ok')[1]):
            self.assertTrue(r.dispatch_one(self.t))
        self.assertIsNone(seen_kv[1])

    def test_unlimited_test_room(self):
        with patch.dict(r.CONF, max_task_tokens=1500000, unlimited_rooms=['-1009998887776:18273']):
            room = '-1009998887776:18273'
            self.assertEqual(r._task_token_limit(room, {}), 0)
            self.assertEqual(r._task_token_limit(room, {'max_task_tokens': 50}), 0)
            self.assertEqual(r._task_token_limit('-2:18273', {}), 1500000)
            self.assertEqual(r._task_token_limit('-1009998887776:617', {'max_task_tokens': 50}), 50)

    def test_r1_2_token_limit_reply_delivery_and_agy_delta_usage(self):
        # 1. _stream_cb uses delta from meter.turn_base_usage without double counting cache_read_tokens
        j = r.control.Job((r.scope('-2:702'), 1))
        r.meter.task_tokens = 0
        r.meter.turn_base_usage = {'input_tokens': 100, 'cache_read_input_tokens': 50, 'output_tokens': 20}
        try:
            cb = r._stream_cb(self.t, '-2:702', None, job=j, max_tok=50)
            cb(json.dumps({'step_update': {'usage': {'input_tokens': 110, 'cache_read_tokens': 60, 'output_tokens': 25}}}) + '\n')
            self.assertFalse(j.token_exceeded)
            self.assertFalse(j.stop.is_set())
            cb(json.dumps({'step_update': {'usage': {'input_tokens': 150, 'cache_read_tokens': 70, 'output_tokens': 30}}}) + '\n')
            self.assertTrue(j.token_exceeded)
            self.assertTrue(j.stop.is_set())
        finally:
            r.meter.turn_base_usage = None

        # 2. Exceeding token limit via _stream_cb clears job.stop and delivers warning reply
        def fake_claude_tok(room, prompt, route, note):
            r.meter.on_chunk(json.dumps({'type': 'assistant', 'message': {'usage': {'input_tokens': 80, 'output_tokens': 40}}}) + '\n')
            raise r.control.Halt()
        with patch.object(r.control, 'managed', True), \
             patch.dict(r.CONF, max_task_tokens=50), \
             patch.object(r, 'run_claude', side_effect=fake_claude_tok):
            r.enqueue([{'update_id': 910, 'message': dict(msg('토큰 테스트', 702), message_id=910)}])
            self.assertTrue(r.dispatch_one(self.t))
        sent = [kw['text'] for m, kw in self.t.events if m == 'sendMessage']
        self.assertTrue(any('작업당 토큰 한도에 도달' in s for s in sent))
        self.assertEqual(r.DB.execute('select state from tasks where uid=910').fetchone(), ('failed',))
        self.assertEqual(r.DB.execute('select state from inbound where id=910').fetchone(), ('done',))

        # 3. TokenLimitError from measure() also clears job.stop and delivers warning reply
        def fake_claude_tle(room, prompt, route, note):
            j_cur = r.control.current()
            j_cur.stop.set()
            raise r.TokenLimitError('over')
        t2 = Telegram()
        with patch.object(r.control, 'managed', True), \
             patch.object(r, 'run_claude', side_effect=fake_claude_tle):
            r.enqueue([{'update_id': 911, 'message': dict(msg('토큰 예외 테스트', 702), message_id=911)}])
            self.assertTrue(r.dispatch_one(t2))
        self.assertTrue(any('작업당 토큰 한도에 도달' in kw.get('text', '') for m, kw in t2.events if m == 'sendMessage'))
        self.assertEqual(r.DB.execute('select state from tasks where uid=911').fetchone(), ('failed',))

    def test_r1_3_atomic_restart_pending_and_notify(self):
        with patch.object(r.subprocess, 'Popen') as pop:
            st1, _ = r._schedule_safe_restart('-2:703', delay=1)
            st2, _ = r._schedule_safe_restart('-2:704', delay=1)
        self.assertEqual(st1, 'scheduled')
        self.assertEqual(st2, 'coalesced')
        pop.assert_called_once()
        rp = json.loads(r.kv_get('restart_pending'))
        rn = json.loads(r.kv_get('restart_notify'))
        self.assertEqual(rp['rooms'], ['-2:703'])
        self.assertEqual(rn['rooms'], ['-2:703', '-2:704'])

    def test_r2_5_security_hardening_suite(self):
        import io, os, socket, struct
        # 1. SO_PEERCRED rejects mismatched uid and errors
        class FakeConn:
            def __init__(self, uid=None, err=False):
                self.uid = uid; self.err = err; self.sent = b''
            def settimeout(self, t): pass
            def getsockopt(self, lvl, opt, ln):
                if self.err: raise OSError('no peercred')
                return struct.pack('3i', 123, self.uid, 0)
            def sendall(self, data): self.sent += data
        with patch.object(r, 'confirm') as cf:
            h1 = object.__new__(r.Request)
            h1.connection = FakeConn(uid=os.getuid() + 1)
            h1.rfile = io.BytesIO(b'["-2:705","ls"]\n')
            h1.server = SimpleNamespace(tg=self.t)
            h1.handle()
            self.assertEqual(h1.connection.sent, b'0')
            h2 = object.__new__(r.Request)
            h2.connection = FakeConn(err=True)
            h2.rfile = io.BytesIO(b'["-2:705","ls"]\n')
            h2.server = SimpleNamespace(tg=self.t)
            h2.handle()
            self.assertEqual(h2.connection.sent, b'0')
            cf.assert_not_called()

        # 2. Tightened parse_tool_call
        self.assertEqual(r.parse_tool_call('확인할게요.\n```relay-tool\n{"relay_tool":"list"}\n```'), {'relay_tool': 'list'})
        self.assertIsNone(r.parse_tool_call('첫 문단\n\n둘째 문단\n```json\n{"relay_tool":"list"}\n```'))
        self.assertIsNone(r.parse_tool_call('> 인용\n```json\n{"relay_tool":"list"}\n```'))
        self.assertIsNone(r.parse_tool_call('확인:\n```json\n{"relay_tool":"list"}\n```\n뒤에 설명'))
        self.assertIsNone(r.parse_tool_call(('가' * 130) + '\n```json\n{"relay_tool":"list"}\n```'))

        # 3. Mode enforcement on remember/delegate and confirm on policy_*
        _mp = patch.object(r.control, 'mode', return_value='design'); _mp.start(); self.addCleanup(_mp.stop)
        _, m_del = r._exec_tool_step(self.t, '-2:705', None, {'relay_tool': 'delegate', 'name': 'auto', 'content': 'q'})
        self.assertEqual(m_del['status'], 'denied')
        _, m_rem = r._exec_tool_step(self.t, '-2:705', None, {'relay_tool': 'remember', 'name': 'k', 'content': 'v'})
        self.assertEqual(m_rem['status'], 'denied')
        _mp.stop(); _mp = patch.object(r.control, 'mode', return_value='chat'); _mp.start(); self.addCleanup(_mp.stop)
        _, m_del_chat = r._exec_tool_step(self.t, '-2:705', None, {'relay_tool': 'delegate', 'name': 'auto', 'content': 'q'})
        self.assertEqual(m_del_chat['status'], 'denied')
        with patch.object(r, 'confirm', return_value=False) as cf_pol:
            _, m_pol = r._exec_tool_step(self.t, '-2:705', r.control.Job((r.scope('-2:705'), 1)),
                                         {'relay_tool': 'remember', 'name': 'policy_x', 'content': 'rule'})
        self.assertEqual(m_pol['status'], 'denied')
        cf_pol.assert_called_once()

        # 4. Approval payload >2900 fails closed without truncating
        r.kv_set('mode:' + r.scope('-2:705'), 'develop')
        with patch.dict(r.CONF, allow_external=True, ssh_hosts={'pc': {'host': '10.0.0.1', 'user': 'u'}}), \
             patch.object(r, 'confirm') as cf_big:
            with self.assertRaises(PermissionError):
                r._exec_tool_step(self.t, '-2:705', None, {'relay_tool': 'pc', 'name': 'pc', 'content': 'x' * 3000})
            cf_big.assert_not_called()

        # 5. _fit_prompt_with_note preserves note
        fitted = r._fit_prompt_with_note('[SAFETY_NOTE]\n\n', 'x' * 5000, 400)
        self.assertTrue(fitted.startswith('[SAFETY_NOTE]\n\n'))
        self.assertLessEqual(len(fitted.encode('utf-8')), 400)

        # 6. Guest isolation (cwd/HOME in DATA, guest_agy_answer uses stdin)
        seen_sub = []
        def fake_sub(cmd, **kw):
            seen_sub.append((cmd, kw))
            if cmd[0] == 'codex':
                Path(cmd[cmd.index('-o') + 1]).write_text('codex guest ok')
                return subprocess.CompletedProcess(cmd, 0, json.dumps({'type': 'turn.completed'}), '')
            if 'agy' in cmd[0]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'agy guest ok'}}), '')
            return subprocess.CompletedProcess(cmd, 0, json.dumps({'result': 'claude guest ok'}), '')
        with patch.object(r, 'claude_env', return_value={}), \
             patch.object(r, '_codex_env', return_value={'HOME': str(root), 'PATH': '/usr/bin:/bin'}), \
             patch.object(r.subprocess, 'run', side_effect=fake_sub):
            self.assertEqual(r.guest_answer('hi', []), 'claude guest ok')
            self.assertEqual(r.guest_codex_answer('hi', []), 'codex guest ok')
            self.assertEqual(r.guest_agy_answer('hi', []), 'agy guest ok')
        for cmd, kw in seen_sub:
            self.assertTrue(Path(kw['cwd']).is_relative_to(r.DATA))
            self.assertEqual(kw['env']['HOME'], kw['cwd'])
        self.assertIn('.codex_guest_home', seen_sub[1][1]['env']['CODEX_HOME'])
        self.assertFalse(any(a.startswith('--print=') for a in seen_sub[2][0]))
        self.assertIn('--input-format', seen_sub[2][0])
        self.assertIn('hi', seen_sub[2][1]['input'])

        # 7. Granted guest uncalled attachment skips download & transcribe
        r.room_access.set_level(r, f'{r.LIB}:0', 8, r.room_access.CHAT, label='g8')
        with patch.object(self.t, 'download', create=True) as dl, patch.object(r, 'transcribe') as tr:
            r.process(self.t, {'message_id': 777, 'chat': {'id': int(r.LIB), 'type': 'supergroup'},
                               'from': {'id': 8, 'first_name': 'Guest'}, 'voice': {'file_id': 'vf1'}}, called=False)
        dl.assert_not_called()
        tr.assert_not_called()
        rec_txt, _ = r.recent(f'{r.LIB}:0')
        self.assertIn('[첨부: voice]', rec_txt)

        # 8. _validate_artifact_safe masks secrets in .svg without altering the user's source file
        ws = r.workspace('-2:705')
        bad_svg = ws / 'leak.svg'
        bad_svg.write_text('<svg>AIzaSyDummySecretToken1234567890</svg>')
        masked = r._validate_artifact_safe(bad_svg)
        self.assertEqual(masked, b'<svg>[REDACTED]</svg>')
        self.assertNotIn(b'AIzaSyDummySecretToken1234567890', masked)
        self.assertEqual(bad_svg.read_text(), '<svg>AIzaSyDummySecretToken1234567890</svg>')

    def test_r2_6_recall_cron_agy_pool_and_auto_compact_cooldown(self):
        import datetime, io
        # 1. recall_memories includes global:owner + USER.md and keeps #1 long memory
        k = r.scope('-2:706')
        gk = r._owner_global_key(k)
        r.clean_assets(gk, 'memory', 'g_rule', '글로벌키워드 ' + ('가' * 1650))
        groot = r.DATA / 'assets' / gk
        (groot / 'memories').mkdir(parents=True, exist_ok=True)
        (groot / 'memories' / 'USER.md').write_text('유저메모 특별표식\n')
        self.addCleanup(lambda: __import__('shutil').rmtree(groot, ignore_errors=True))
        res_g = r.recall_memories('-2:706', '글로벌키워드')
        self.assertIn('[memory:g_rule]', res_g)
        self.assertIn('유저메모 특별표식', r.recall_memories('-2:706', '특별표식'))

        # 2. RATE_PAT additions
        for sample in ('RESOURCE_EXHAUSTED', 'Server overloaded', "You've hit your 5-hour limit"):
            self.assertTrue(r.RATE_PAT.search(sample), sample)

        # 3. run_job failover on RuntimeError, AuthError re-raise + owner notify
        job, = r.due_jobs(datetime.datetime(2026, 1, 1, 23, 59, tzinfo=r.KST))
        self.assertTrue(r.start_job(job))
        with patch.dict(r.CONF, choices=[{'engine': 'claude', 'model': 'sonnet'}, {'engine': 'codex', 'model': 'gpt-5'}], scheduled_claude='sonnet'), \
             patch.object(r, 'run_claude', side_effect=RuntimeError('boom')), \
             patch.object(r, 'run_codex', return_value='복구 요약'):
            self.assertEqual(r.run_job(self.t, job, datetime.datetime(2026, 1, 1, 23, 59, tzinfo=r.KST)), '복구 요약')
        self.assertIsNone(getattr(r.meter, 'room', None))

        job2, = r.due_jobs(datetime.datetime(2026, 1, 2, 23, 59, tzinfo=r.KST))
        t_notify = Telegram()
        with patch.object(r.control, 'managed', True), \
             patch.dict(r.CONF, choices=[{'engine': 'claude', 'model': 'sonnet'}, {'engine': 'codex', 'model': 'gpt-5'}], scheduled_claude='sonnet'), \
             patch.object(r, 'run_claude', side_effect=r.AuthError('auth bad')), \
             patch.object(r, 'run_codex', side_effect=RuntimeError('codex down')):
            r.execute_job(t_notify, job2)
        self.assertEqual(r.DB.execute('select state from runs where slot=?', (int(job2.slot.timestamp()),)).fetchone(), ('failed',))
        self.assertTrue(any('예약 작업 실패' in kw.get('text', '') for m, kw in t_notify.events if m == 'sendMessage'))

        # 4. AGY drain guard & writer_t join before stdin close
        r._draining.set()
        try:
            self.assertIsNone(r._agy_spawn_stream(('m', str(root), False, (), ''), 'agy'))
        finally:
            r._draining.clear()

        class DummyStdin:
            def __init__(self): self.closed = False; self.order = []
            def write(self, data): time.sleep(0.05)
            def flush(self): pass
            def close(self): self.closed = True
        class DummyPipe:
            def fileno(self): return -1
            def close(self): pass
        fake_proc = SimpleNamespace(pid=999999, stdin=DummyStdin(), stdout=io.BytesIO(b''), stderr=io.BytesIO(b''),
                                    poll=lambda: 0, wait=lambda timeout=None: 0, kill=lambda: None)
        with patch.object(r.selectors, 'DefaultSelector') as sel_cls, \
             patch.object(r.os, 'killpg'):
            sel_inst = sel_cls.return_value
            sel_inst.get_map.return_value = {}
            cp, ok = r._agy_send_turn(fake_proc, ['agy'], '', 'x' * 40000, 1.0, keep_alive=False)
        self.assertFalse(ok)
        self.assertTrue(fake_proc.stdin.closed)

        # 5. DeferredCard late_close_fn receives failure label
        created = []
        edited = []
        gate = threading.Event()
        def slow_card_call(method, **kw):
            if method == 'sendMessage' and '⏳' in kw.get('text', ''):
                gate.wait(2)
                created.append(kw['text'])
                return {'ok': True, 'result': {'message_id': 555}}
            if method == 'editMessageText':
                edited.append(kw.get('text', ''))
            return {'ok': True, 'result': {'message_id': 556}}
        tg_late = r.TG('dummy')
        tg_late.call = slow_card_call
        with patch.dict(r.CONF, card_delay_s=0.0, stream_reply=False), \
             patch.object(r, 'run_claude', side_effect=lambda *a: (time.sleep(0.05), gate.set(), (_ for _ in ()).throw(RuntimeError('boom')))[2]):
            r.process(tg_late, msg('느린카드실패', 707), called=True)
        time.sleep(0.1)
        self.assertTrue(any('처리 실패' in e for e in edited))

        # 6. auto_compact cooldown skips retry for compact_retry_cooldown_s and clears on /reset
        r.kv_set('model:' + r.scope('-2:708'), json.dumps({'engine': 'claude', 'model': 'sonnet'}))
        with patch.dict(r.CONF, auto_compact=True, input_chars=16000, compact_retry_cooldown_s=600), \
             patch.object(r, 'history', return_value='가' * 17000), \
             patch.object(r, 'compact_conversation', side_effect=RuntimeError('compact fail')) as cmp_m, \
             patch.object(r, 'run_claude', return_value='응답'):
            r.handle(self.t, msg('첫요청', 708))
            r.handle(self.t, msg('둘째요청', 708))
        self.assertEqual(cmp_m.call_count, 1)
        self.assertTrue(r.kv_get('compact_fail:' + r.scope('-2:708')))
        r.handle(self.t, msg('/reset', 708))
        self.assertFalse(r.kv_get('compact_fail:' + r.scope('-2:708')))


if __name__ == '__main__':
    unittest.main()
