import _paths
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_phase1 import r, cli, root
from test_phase2 import Telegram
from test_control import msg
import relay_media


class GatewayOptimizations(unittest.TestCase):
    def setUp(self):
        self.t = Telegram()

    def test_native_tool_first_system_note(self):
        for eng in ('claude', 'codex', 'agy'):
            note = r.system_note(-2, 501, {'engine': eng, 'model': 'm', 'name': 't'}, room_mode='auto')
            self.assertNotIn(':list,', note)
            self.assertNotIn(',inspect,', note)
            self.assertIn('자체 도구로 직접 실행', note)
            self.assertIn('recall', note)

    def test_claude_allows_mcp_for_owner_and_blocks_for_scheduled(self):
        cmds = []
        def fake_run(cmd, **kw):
            cmds.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, json.dumps({'result': 'ok', 'session_id': '11111111-1111-1111-1111-111111111111'}), '')
        with patch.object(r, 'claude_env', return_value={}), patch.object(r.control, 'run', side_effect=fake_run):
            r.run_claude('-2:502', 'hi', {'engine': 'claude', 'model': 'sonnet'}, 'note')
            r.run_claude('-2:502', 'hi', {'engine': 'claude', 'model': 'sonnet', 'scheduled': True}, 'note')
        self.assertNotIn('--strict-mcp-config', cmds[0])
        self.assertIn('--strict-mcp-config', cmds[1])

    def test_guard_auto_allows_safe_dev_commands_and_blocks_risky(self):
        for safe_cmd in ('rg foo core/', 'git diff --stat', 'python3 -c "print(1)"', 'ls -la'):
            p = cli('core/guard.py', str(root / 'missing'), '-2:503',
                    stdin=json.dumps({'tool_name': 'Bash', 'tool_input': {'command': safe_cmd}}))
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertFalse(p.stdout, f'expected auto-allow for: {safe_cmd}')
        for risky_cmd in ('rm -rf /', 'sudo ls', 'cat data/relay.env', 'systemctl --user restart taemong-gateway.service', 'systemctl --user restart taemong-relay.service'):
            p = cli('core/guard.py', str(root / 'missing'), '-2:503',
                    stdin=json.dumps({'tool_name': 'Bash', 'tool_input': {'command': risky_cmd}}))
            self.assertEqual(json.loads(p.stdout)['hookSpecificOutput']['permissionDecision'], 'deny', risky_cmd)

    def test_relaxed_attachment_extra_roots_blocks_sensitive(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            ws = home / 'ws'
            ws.mkdir()
            proj = home / 'work'
            proj.mkdir()
            good_pdf = proj / 'report.pdf'
            good_pdf.write_bytes(b'%PDF-1.4 sample')
            bad_env = proj / 'relay.env'
            bad_env.write_text('TOKEN=123')
            ssh_dir = home / '.ssh'
            ssh_dir.mkdir()
            bad_key = ssh_dir / 'id_ed25519'
            bad_key.write_text('secret')

            clean, paths = relay_media.prepare(f'결과\nMEDIA:{good_pdf}', ws, r.SECRET, extra_roots=(home,))
            self.assertEqual(clean, '결과')
            self.assertEqual(paths, [str(good_pdf)])
            for bad in (bad_env, bad_key):
                with self.assertRaises(PermissionError):
                    relay_media.prepare(f'MEDIA:{bad}', ws, r.SECRET, extra_roots=(home,))

            # Owner mode allows ANY extension (even .pt/.ipynb/Makefile/custom binary) while blocking secrets
            weird = proj / 'weights.pt'
            weird.write_bytes(b'\x80\x02custom-binary-weights')
            nb = proj / 'train.ipynb'
            nb.write_text('{"cells": [], "metadata": {}}', encoding='utf-8')
            no_ext = proj / 'Makefile'
            no_ext.write_text('all:\n\techo ok\n', encoding='utf-8')
            vault_enc = home / 'data' / 'vault.enc'
            vault_enc.parent.mkdir(parents=True, exist_ok=True)
            vault_enc.write_bytes(b'encrypted')
            browser_ck = home / 'data' / 'browser-profile' / 'Cookies'
            browser_ck.parent.mkdir(parents=True, exist_ok=True)
            browser_ck.write_bytes(b'sqlite')

            clean_o, paths_o = relay_media.prepare_partial(
                f'완료\nMEDIA:{weird}\nMEDIA:{nb}\nMEDIA:{no_ext}', ws, r.SECRET, extra_roots=(home,), owner_mode=True
            )
            self.assertEqual(len(paths_o), 3)
            self.assertNotIn('첨부 처리 실패', clean_o)
            for bad_o in (bad_env, bad_key, vault_enc, browser_ck):
                c_bad, p_bad = relay_media.prepare_partial(f'MEDIA:{bad_o}', ws, r.SECRET, extra_roots=(home,), owner_mode=True)
                self.assertEqual(p_bad, [])
                self.assertIn('보안 경로 차단', c_bad)

    def test_draft_streamer_finalize_edits_inflight_send_without_delete_recreate(self):
        import time
        from work_card import DraftStreamer
        sent, edited, deleted = [], [], []
        def slow_send(txt):
            time.sleep(0.08)
            sent.append(txt)
            return 777
        def edit(mid, txt):
            edited.append((mid, txt))
            return True
        def delete(mid):
            deleted.append(mid)
        ds = DraftStreamer(slow_send, edit, delete, throttle_s=0.0, min_chars=5, async_flush=True)
        ds.feed({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': '최종 답변 내용입니다 충분히 긴 문장'}})
        time.sleep(0.01)
        ok = ds.finalize('최종 답변 내용입니다 충분히 긴 문장', can_edit_in_place=True)
        self.assertTrue(ok)
        self.assertEqual(len(sent), 1)
        self.assertEqual(edited, [(777, '최종 답변 내용입니다 충분히 긴 문장')])
        self.assertEqual(deleted, [])

    def test_draft_streamer_deletes_inflight_send_when_tool_starts(self):
        import time
        from work_card import DraftStreamer
        sent, deleted = [], []
        def slow_send(txt):
            time.sleep(0.08)
            sent.append(txt)
            return 888
        ds = DraftStreamer(slow_send, lambda m, t: True, deleted.append, throttle_s=0.0, min_chars=5, async_flush=True)
        ds.feed({'type': 'stream_event', 'event': {'delta': {'text': '첫 실행은 내가 명령을 잘못 넣어서'}}})
        time.sleep(0.01)
        # Tool starts while initial send_fn is still in flight
        ds.feed({'type': 'stream_event', 'event': {'type': 'content_block_start', 'content_block': {'type': 'tool_use'}}})
        time.sleep(0.12)
        self.assertEqual(len(sent), 1)
        self.assertEqual(deleted, [888])
        self.assertIsNone(ds.mid)
        ds.abort()

    def test_draft_streamer_flushes_full_text_on_block_stop_even_within_throttle(self):
        from work_card import DraftStreamer
        sent, edited = [], []
        ds = DraftStreamer(
            lambda t: (sent.append(t), 901)[1],
            lambda m, t: (edited.append((m, t)), True)[1],
            lambda m: None,
            throttle_s=10.0,
            min_chars=10,
            async_flush=False,
        )
        ds.feed({'type': 'stream_event', 'event': {'delta': {'text': '상상부기 기본 얼굴은 확인했어'}}})
        ds.feed({'type': 'stream_event', 'event': {'delta': {'text': '. 베이지색 얼굴이고 지금 6장 수정 중이야.'}}})
        # Throttled until block_stop arrives
        self.assertEqual(len(sent), 1)
        self.assertEqual(edited, [])
        ds.feed({'type': 'stream_event', 'event': {'type': 'content_block_stop'}})
        self.assertEqual(len(edited), 1)
        self.assertIn('지금 6장 수정 중이야.', edited[0][1])
        ds.abort()

    def test_draft_streamer_smooth_trailing_flush_without_extra_events(self):
        import time
        from work_card import DraftStreamer
        sent, edited = [], []
        ds = DraftStreamer(
            lambda t: (sent.append(t), 902)[1],
            lambda m, t: (edited.append((m, t)), True)[1],
            lambda m: None,
            throttle_s=0.18,
            min_chars=8,
            async_flush=True,
            adaptive=True,
        )
        ds.feed({'type': 'stream_event', 'event': {'delta': {'text': '안녕하세요 지금 바로'}}})
        time.sleep(0.04)
        ds.feed({'type': 'stream_event', 'event': {'delta': {'text': ' 부드럽게 이어서 써집니다.'}}})
        time.sleep(0.28)
        self.assertEqual(len(sent), 1)
        self.assertEqual(len(edited), 1)
        self.assertIn('부드럽게 이어서 써집니다.', edited[0][1])
        ds.abort()

    def test_draft_streamer_no_redundant_end_edit_and_supergroup_budget(self):
        import time
        from work_card import DraftStreamer
        sent, edited = [], []
        ds = DraftStreamer(
            lambda t: (sent.append(t), 903)[1],
            lambda m, t: (edited.append((m, t)), True)[1],
            lambda m: None,
            throttle_s=0.5,
            min_chars=8,
            async_flush=True,
        )
        ds.feed({'type': 'stream_event', 'event': {'delta': {'text': '안녕하세요 첫 문장입니다.'}}})
        time.sleep(0.05)
        # Simulates Claude assistant + content_block_stop + message_stop right before finalize()
        ds.feed({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': '안녕하세요 첫 문장입니다. 끝!'}]}})
        ds.feed({'type': 'stream_event', 'event': {'type': 'content_block_stop'}})
        ds.feed({'type': 'stream_event', 'event': {'type': 'message_stop'}})
        time.sleep(0.03)
        # Must NOT have fired a wasted '▍' edit before finalize()
        self.assertEqual(len(edited), 0)
        self.assertTrue(ds.finalize('안녕하세요 첫 문장입니다. 끝!'))
        self.assertEqual(len(edited), 1)
        self.assertEqual(edited[0][1], '안녕하세요 첫 문장입니다. 끝!')

        # Supergroup rate budget smoothly slows down and reserves last 4 slots out of 20/min
        chat = -100999888
        r._tg_mod._chat_writes.pop(chat, None)
        r._tg_mod._active_streams.pop(chat, None)
        self.assertAlmostEqual(r._draft_interval(chat, 0.55), 0.55)
        # Multi-room concurrent streaming in same supergroup scales interval proportionally
        r._stream_enter(chat)
        r._stream_enter(chat)
        self.assertAlmostEqual(r._draft_interval(chat, 0.55), 1.10)
        r._stream_leave(chat)
        r._stream_leave(chat)
        for _ in range(7):
            r._tg_mod._note_chat_write(chat)
        self.assertAlmostEqual(r._draft_interval(chat, 0.55), 0.85)
        for _ in range(9):
            r._tg_mod._note_chat_write(chat)
        self.assertIsNone(r._draft_interval(chat, 0.55))
        r._tg_mod._chat_writes.pop(chat, None)

        # Lightweight commands route to cb=2 fast lane even when chat workers are busy
        self.assertIn('/model', r.control.INSTANT_CMDS)
        self.assertIn('/usage', r.control.INSTANT_CMDS)
        self.assertIn('/help', r.control.INSTANT_CMDS)

        # Status check-ins during an active run report progress instead of steering
        for q in ('하고있니', '하고 있니?', '뭐해?', '뭐하는거니', '살아있어?', '얼마나 남았어?', '진행 중이야?'):
            self.assertTrue(r.control._is_status_check(q), q)
        for steer in ('첫번째 사진 빼고 다 고쳐줘', '영어 빼고 말해', '2번으로 바꿔서 진행해'):
            self.assertFalse(r.control._is_status_check(steer), steer)
        sc = r.scope('-2:509')
        j = r.control.Job((sc, 1))
        j.model = True
        r.control.active[(sc, 1)] = j
        try:
            r.enqueue([{'update_id': 999509, 'message': dict(msg('하고있니', 509), message_id=999509)}])
            t = Telegram()
            self.assertTrue(r.dispatch_one(t, cb=2))
            self.assertEqual(j.pending_steers, [])
            self.assertIn('계속 진행 중', t.events[-1][1]['text'])
        finally:
            r.control.active.pop((sc, 1), None)

    def test_share_toggle_and_update_command(self):
        t = Telegram()
        with patch.dict(r.CONF, share_all_topics=True, excluded_share_topics=[]):
            self.assertTrue(r.sharing('-2:510'))
            self.assertTrue(r.command(t, '-2:510', '/share off'))
            self.assertFalse(r.sharing('-2:510'))
            self.assertIn('독립방', t.events[-1][1]['text'])
            self.assertTrue(r.command(t, '-2:510', '/share on'))
            self.assertTrue(r.sharing('-2:510'))
            self.assertIn('공유를 켰어', t.events[-1][1]['text'])
        cp_url = subprocess.CompletedProcess([], 0, 'https://github.com/example/repo.git\n', '')
        cp_ok = subprocess.CompletedProcess([], 0, '', '')
        cp_zero = subprocess.CompletedProcess([], 0, '0\n', '')
        with patch.object(r.Path, 'exists', return_value=True), \
             patch.object(r.subprocess, 'run', side_effect=[cp_url, cp_ok, cp_zero]):
            self.assertTrue(r.command(t, '-2:510', '/update'))
        self.assertIn('최신 버전', t.events[-1][1]['text'])
        cp_one = subprocess.CompletedProcess([], 0, '2\n', '')
        with patch.object(r.Path, 'exists', return_value=True), \
             patch.object(r.subprocess, 'run', side_effect=[cp_url, cp_ok, cp_one, cp_ok]), \
             patch.object(r, '_schedule_safe_restart', return_value=('scheduled', 0)) as sched:
            self.assertTrue(r.command(t, '-2:510', '/update'))
        sched.assert_called_once()
        self.assertIn('업데이트했어', t.events[-1][1]['text'])

    def test_memory_list_and_delete(self):
        t = Telegram()
        self.assertTrue(r.command(t, '-2:511', '/memory stale_proj 예전 프로젝트 진행 중'))
        self.assertTrue(r.command(t, '-2:511', '/memory'))
        self.assertIn('stale_proj', t.events[-1][1]['text'])
        self.assertTrue(r.command(t, '-2:511', '/memory del stale_proj'))
        self.assertIn('삭제 완료', t.events[-1][1]['text'])
        self.assertTrue(r.command(t, '-2:511', '/memory'))
        self.assertNotIn('stale_proj', t.events[-1][1]['text'])

    def test_parse_trailing_bare_relay_tool_line(self):
        sample = (
            '브라우저 서비스를 다시 켰고, 지금은 정상으로 돌고 있어.\n\n'
            '{"relay_tool":"web_free","query":"https://studio.typecast.ai"}'
        )
        self.assertEqual(
            r.parse_tool_call(sample),
            {'relay_tool': 'web_free', 'query': 'https://studio.typecast.ai'},
        )
        self.assertIsNone(r.parse_tool_call('> 인용\n{"relay_tool":"web_free","query":"https://a.com"}'))
        self.assertIsNone(r.parse_tool_call(
            '{"relay_tool":"web_free","query":"https://a.com"}\n{"relay_tool":"web_free","query":"https://b.com"}'
        ))

    def test_card_tools_only_never_spawns_on_tick_with_zero_tools(self):
        from work_card import DeferredCard, WorkCard
        sent = []
        dcard = DeferredCard(lambda lbl: sent.append(lbl) or 1, lambda m, lbl: True, delay_s=1.5)
        wc = WorkCard(dcard.update, tick_s=0.5)
        dcard.skip_fn = lambda: not wc.rows
        # Simulate tick calling update() at 10s with 0 tools -> must NOT send card
        dcard.update(wc.render())
        self.assertEqual(sent, [])
        # Once a real tool is recorded -> ensure() creates the card
        wc.record('t1', '파일 읽기')
        dcard.update(wc.render())
        self.assertEqual(len(sent), 1)
        wc.close('전송 완료')

    def test_resilient_compaction_fallback_and_korean_bullets(self):
        room = '-2:504'
        with patch.dict(r.CONF, compact_route={'engine': 'agy', 'model': 'fast-fail'}), \
             patch.object(r, 'run_agy', side_effect=RuntimeError('agy down')), \
             patch.object(r, 'run_claude', return_value='- 프로젝트 구조를 최적화하기로 함\n- 남은 테스트를 실행해야 함'):
            out = r.compact_conversation(room, '대화 자료')
        self.assertIn('최적화', out)
        self.assertIn('핵심:', r.store.summary(r.DATA, r.scope(room)))

    def test_draft_streamer_in_place_edit_via_delivery(self):
        sent = []
        edited = []
        class FakeTG(r.TG):
            def __init__(self):
                pass
            def call(self, method, **kw):
                if method == 'sendMessage':
                    sent.append(kw['text'])
                    return {'ok': True, 'result': {'message_id': 555}}
                if method == 'editMessageText':
                    edited.append((kw['message_id'], kw['text'], kw.get('parse_mode')))
                    return {'ok': True}
                if method == 'deleteMessage':
                    return {'ok': True}
                return {'ok': True}

        ftg = FakeTG()
        def streaming_claude(room, prompt, route, note, on_chunk=None):
            import time
            cb = on_chunk or getattr(r.meter, 'on_chunk', None)
            if cb:
                cb(json.dumps({'delta': {'text': '안녕하세요! 이건 제자리 스트리밍 테스트 초안입니다.'}}) + '\n')
                time.sleep(0.08)
            return '최종 답변 **완료**'

        r.meter.update = 999505
        try:
            with patch.dict(r.CONF, stream_reply=True, stream_throttle_s=0.3, card_delay_s=9.0), \
                 patch.object(r.control, 'managed', True), \
                 patch.object(r, 'run_claude', side_effect=streaming_claude):
                r.process(ftg, msg('스트리밍 테스트', 505), True)
        finally:
            r.meter.update = None
        # Final answer edited in-place into the draft message (555) with HTML formatting
        self.assertTrue(any(mid == 555 and '<b>완료</b>' in txt for mid, txt, _ in edited), (sent, edited))

    def test_claude_partial_streaming_and_help_and_bot_commands(self):
        cmds = []
        def fake_run(cmd, **kw):
            cmds.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, json.dumps({'result': 'ok', 'session_id': '22222222-2222-2222-2222-222222222222'}), '')
        with patch.object(r, 'claude_env', return_value={}), patch.object(r.control, 'run', side_effect=fake_run):
            r.run_claude('-2:506', 'hi', {'engine': 'claude', 'model': 'sonnet'}, 'note', on_chunk=lambda c: None)
        self.assertIn('--include-partial-messages', cmds[0])

        # DraftStreamer parses Claude stream_event partial chunks and resets on tool_use
        from work_card import DraftStreamer
        sent = []
        ds = DraftStreamer(lambda t: (sent.append(t), 701)[1], lambda m, t: True, lambda m: None, throttle_s=0.3, min_chars=10)
        ds.feed({'type': 'stream_event', 'event': {'delta': {'text': '안녕하세요 실시간 스트리밍입니다.'}}})
        self.assertEqual(len(sent), 1)
        ds.feed({'type': 'stream_event', 'event': {'type': 'content_block_start', 'content_block': {'type': 'tool_use'}}})
        self.assertEqual(ds._buf_len, 0)

        # /help command & setMyCommands registration
        t = Telegram()
        self.assertTrue(r.command(t, '-2:506', '/help'))
        self.assertIn('Taemong-gateway', t.events[-1][1]['text'])
        self.assertIn('/grant', t.events[-1][1]['text'])
        r._register_bot_commands(t)
        self.assertTrue(any(m == 'setMyCommands' and any(c['command'] == 'grant' for c in kw['commands']) for m, kw in t.events))
