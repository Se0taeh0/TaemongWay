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

    def test_owner_guard_unifies_dev_access_while_blocking_secrets_and_destructive(self):
        # Owner mode allows normal shell commands (redirects, pipes, git commit, libreoffice) and repo edits/dotfiles
        for ok_cmd in ('git commit -m "ok"', 'echo hi > /tmp/x && cat /tmp/x', 'libreoffice --headless --convert-to pdf a.docx'):
            p = cli('core/guard.py', '--owner', str(root / 'missing'), '-2:503',
                    stdin=json.dumps({'tool_name': 'Bash', 'tool_input': {'command': ok_cmd}}))
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertFalse(p.stdout, f'expected owner auto-allow for: {ok_cmd}')
        for ok_file_req in (
            {'tool_name': 'Write', 'tool_input': {'file_path': 'relay.py'}},
            {'tool_name': 'Read', 'tool_input': {'file_path': '.gitignore'}},
            {'tool_name': 'Read', 'tool_input': {'file_path': '/tmp/any_export.pdf'}},
        ):
            p = cli('core/guard.py', '--owner', str(root / 'missing'), '-2:503', str(root),
                    stdin=json.dumps(ok_file_req))
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertFalse(p.stdout, f'expected owner file auto-allow for: {ok_file_req}')
        # Owner mode STILL blocks secrets and destructive commands
        for bad_cmd in ('rm -rf /', 'cat data/relay.env', 'echo $NOTION_TOKEN', 'systemctl --user restart taemong-gateway.service'):
            p = cli('core/guard.py', '--owner', str(root / 'missing'), '-2:503',
                    stdin=json.dumps({'tool_name': 'Bash', 'tool_input': {'command': bad_cmd}}))
            self.assertEqual(json.loads(p.stdout)['hookSpecificOutput']['permissionDecision'], 'deny', bad_cmd)
        for bad_file in ('data/relay.env', 'data/state.db', '.ssh/id_ed25519', '.codex/auth.json', 'data/vault.enc'):
            p = cli('core/guard.py', '--owner', str(root / 'missing'), '-2:503', str(root),
                    stdin=json.dumps({'tool_name': 'Read', 'tool_input': {'file_path': bad_file}}))
            self.assertEqual(json.loads(p.stdout)['hookSpecificOutput']['permissionDecision'], 'deny', bad_file)

    def test_claude_passes_owner_guard_only_for_owner_turns(self):
        cmds = []
        def fake_run(cmd, **kw):
            cmds.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, json.dumps({'result': 'ok', 'session_id': '33333333-3333-3333-3333-333333333333'}), '')
        with patch.object(r, 'claude_env', return_value={}), patch.object(r.control, 'run', side_effect=fake_run), \
             patch.dict(r.CONF, shared_readonly_roots=['/tmp/ro_proj']):
            r.run_claude('-2:502', 'hi', {'engine': 'claude', 'model': 'sonnet'}, 'note')
            r.run_claude('-2:502', 'hi', {'engine': 'claude', 'model': 'sonnet', '_grant_level': r.room_access.WORK}, 'note')
            r.run_claude('-2:502', 'hi', {'engine': 'claude', 'model': 'sonnet', 'scheduled': True}, 'note')
        self.assertIn('--owner', str(cmds[0]))
        self.assertNotIn('--readonly-roots', str(cmds[0]))
        self.assertNotIn('--owner', str(cmds[1]))
        self.assertIn('--readonly-roots', str(cmds[1]))
        self.assertNotIn('--owner', str(cmds[2]))

    def test_collaborator_four_zone_file_policy(self):
        import guard
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            cur_ws = tdp / 'work' / '-2:555:owner-1'
            other_ws = tdp / 'work' / '-2:556:owner-1'
            ro_proj = tdp / 'projects'
            home_priv = tdp / 'home_private'
            for d in (cur_ws, other_ws, ro_proj, home_priv):
                d.mkdir(parents=True)
            (cur_ws / 'room.txt').write_text('ok')
            (other_ws / 'other.txt').write_text('other')
            (ro_proj / 'app.py').write_text('print(1)')
            (ro_proj / 'secret.env').write_text('K=V')
            (home_priv / 'diary.md').write_text('private')

            # Zone 1: current room workspace -> Read & Write allowed
            for tool in ('Read', 'Write'):
                self.assertTrue(guard._check_file_tool(
                    {'tool_name': tool, 'tool_input': {'file_path': str(cur_ws / 'room.txt')}},
                    'missing', '-2:555', str(cur_ws), readonly_roots=[str(ro_proj)],
                ))
            # Zone 2: configured project folder -> Read allowed, Write denied, secret denied
            self.assertTrue(guard._check_file_tool(
                {'tool_name': 'Read', 'tool_input': {'file_path': str(ro_proj / 'app.py')}},
                'missing', '-2:555', str(cur_ws), readonly_roots=[str(ro_proj)],
            ))
            self.assertFalse(guard._check_file_tool(
                {'tool_name': 'Write', 'tool_input': {'file_path': str(ro_proj / 'app.py')}},
                'missing', '-2:555', str(cur_ws), readonly_roots=[str(ro_proj)],
            ))
            self.assertFalse(guard._check_file_tool(
                {'tool_name': 'Read', 'tool_input': {'file_path': str(ro_proj / 'secret.env')}},
                'missing', '-2:555', str(cur_ws), readonly_roots=[str(ro_proj)],
            ))
            # Zone 3: another room's workspace -> prompts owner approval (with room-pair always-allow)
            prompted = []
            with patch.object(guard, '_prompt', side_effect=lambda s, rm, pay, **kw: (prompted.append((rm, pay, kw)), True)[1]):
                self.assertTrue(guard._check_file_tool(
                    {'tool_name': 'Read', 'tool_input': {'file_path': str(other_ws / 'other.txt')}},
                    'sock', '-2:555', str(cur_ws), readonly_roots=[str(ro_proj)],
                ))
            self.assertEqual(len(prompted), 1)
            self.assertEqual(prompted[0][0], '-2:555')
            self.assertIn('다른방 -2:556:owner-1 Read', prompted[0][1])
            self.assertIs(prompted[0][2].get('allow_always'), True)
            # Scoped always-allow key permits ONLY that room pair, not a third room
            r.kv_set('always_allow', json.dumps(['다른방:-2:555->-2:556:owner-1']))
            self.addCleanup(lambda: r.kv_set('always_allow', '[]'))
            self.assertTrue(r.confirm(self.t, '-2:555', '다른방 -2:556:owner-1 Read /x'))
            old_wait = r.WAIT
            r.WAIT = 0.05
            try:
                self.assertFalse(r.confirm(self.t, '-2:555', '다른방 -2:557:owner-1 Read /x'))
            finally:
                r.WAIT = old_wait
            # Zone 4: owner HOME / personal folder -> denied without prompt
            with patch.object(guard, '_prompt') as pr:
                self.assertFalse(guard._check_file_tool(
                    {'tool_name': 'Read', 'tool_input': {'file_path': str(home_priv / 'diary.md')}},
                    'sock', '-2:555', str(cur_ws), readonly_roots=[str(ro_proj)],
                ))
                pr.assert_not_called()

    def test_codex_rate_limit_detected_even_when_stderr_has_warning(self):
        stdout_json = (
            json.dumps({'type': 'error', 'message': "You've hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), visit https://chatgpt.com/settings/usage to learn more."})
            + '\n'
            + json.dumps({'type': 'turn.failed', 'error': {'message': "You've hit your usage limit."}})
            + '\n'
        )
        cp = subprocess.CompletedProcess(['codex'], 1, stdout_json, 'WARNING: minor startup notice\n')
        with patch.object(r.control, 'run', return_value=cp):
            with self.assertRaises(r.RateLimitError) as cm:
                r.run_codex('-2:508', 'hi', {'engine': 'codex', 'model': 'gpt-6.3-astra'}, 'note')
        self.assertIn('usage limit', str(cm.exception))

    def test_owner_group_turn_receives_recent_peer_and_uncalled_owner_chatter(self):
        topic = 558
        room = f'-2:{topic}'
        with patch.dict(r.CONF, mention_only_chats=[-2]):
            # 1. Owner sends an uncalled message talking to Rolex -> must be saved to turns
            uncalled_owner = {
                'message_id': 1, 'chat': {'id': -2, 'type': 'supergroup'},
                'is_topic_message': True, 'message_thread_id': topic,
                'from': {'id': int(r.OWNER), 'is_bot': False, 'first_name': '소유자'},
                'text': '@peer_bot 첫 화면 카드 3개로 줄여줘',
            }
            r.handle(self.t, uncalled_owner)
            # 2. Peer bot status noise is ignored; real reply is kept
            r.remember(room, '동료봇(@peer_bot)', '⏳ 도구 호출 후 응답 대기 중')
            r.remember(room, '동료봇(@peer_bot)', '✅ 끝 · 1분 12초 · 도구 15회')
            r.remember(room, '동료봇(@peer_bot)', '↪ 새 메시지를 반영해 이어갑니다.')
            r.remember(room, '동료봇(@peer_bot)', '시안 2안으로 큰 칸 3개만 남겼습니다.')
            r.remember(room, '참여자A', '맡기 누르기 전에 사진 볼 수 있게 하자')

            seen_prompts = []
            def fake_claude(rm, prompt, route, note):
                seen_prompts.append((prompt, route.get('_delta_prompt', '')))
                route['_result'] = '44444444-4444-4444-4444-444444444444'
                return '확인했어!'

            with patch.object(r, 'run_claude', side_effect=fake_claude):
                # Fresh owner turn sees all non-noise group chatter
                r.handle(self.t, msg('태몽아 동료봇이랑 얘기한 거 읽어봐', topic))
                self.assertEqual(len(seen_prompts), 1)
                self.assertIn('첫 화면 카드 3개로 줄여줘', seen_prompts[0][0])
                self.assertIn('시안 2안으로 큰 칸 3개만 남겼습니다.', seen_prompts[0][0])
                self.assertIn('맡기 누르기 전에 사진', seen_prompts[0][0])
                self.assertNotIn('도구 호출 후 응답 대기 중', seen_prompts[0][0])
                # New group message arrives before resumed owner turn -> injected via _delta_prompt too!
                r.remember(room, '동료봇(@peer_bot)', '추가 합의: 입금 확인 알림 추가')
                r.handle(self.t, msg('태몽아 방금 추가된 것도 확인해봐', topic))
                self.assertEqual(len(seen_prompts), 2)
                self.assertIn('입금 확인 알림 추가', seen_prompts[1][1])

    def test_agy_work_mode_uses_sandboxed_exec_not_plan(self):
        cmds = []
        ok_out = json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'done'}}) + '\n'
        def fake_run(cmd, **kw):
            cmds.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, ok_out, '')
        with patch.dict(r.CONF, agy_skip_permissions=True), patch.object(r.control, 'run', side_effect=fake_run):
            r.run_agy('-2:559', 'work', {'engine': 'agy', 'model': 'gemini-4-hydrogen-low', '_grant_level': r.room_access.WORK}, 'note')
            r.run_agy('-2:559', 'chat', {'engine': 'agy', 'model': 'gemini-4-hydrogen-low', '_grant_level': r.room_access.CHAT}, 'note')
            r.run_agy('-2:559', 'owner', {'engine': 'agy', 'model': 'gemini-4-hydrogen-low'}, 'note')
        self.assertIn('--dangerously-skip-permissions', cmds[0])
        self.assertIn('--sandbox', cmds[0])
        self.assertNotIn('plan', cmds[0])
        self.assertIn('plan', cmds[1])
        self.assertIn('--sandbox', cmds[1])
        self.assertIn('--dangerously-skip-permissions', cmds[2])
        self.assertNotIn('--sandbox', cmds[2])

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

    def test_draft_streamer_seals_inflight_send_when_tool_starts_and_deletes_unsafe(self):
        import time
        from work_card import DraftStreamer
        sent, edited, deleted = [], [], []
        def slow_send(txt):
            time.sleep(0.08)
            sent.append(txt)
            return 888
        def edit(mid, txt):
            edited.append((mid, txt))
            return True
        ds = DraftStreamer(slow_send, edit, deleted.append, throttle_s=0.0, min_chars=5, async_flush=True)
        ds.feed({'type': 'stream_event', 'event': {'delta': {'text': '지금 서버 상태 확인해볼게.'}}})
        time.sleep(0.01)
        # Tool starts while initial send_fn is still in flight -> seal cleanly, do NOT delete
        ds.feed({'type': 'stream_event', 'event': {'type': 'content_block_start', 'content_block': {'type': 'tool_use'}}})
        time.sleep(0.14)
        self.assertEqual(len(sent), 1)
        self.assertEqual(edited, [(888, '지금 서버 상태 확인해볼게.')])
        self.assertEqual(deleted, [])
        self.assertIsNone(ds.mid)
        ds.abort()

        # Unsafe text (secret / relay_tool) MUST still be deleted when tool starts
        u_sent, u_del = [], []
        ds_u = DraftStreamer(
            lambda t: (u_sent.append(t), 889)[1],
            lambda m, t: True,
            u_del.append,
            is_unsafe_fn=lambda s: 'SECRET_VAL' in s,
            throttle_s=0.0,
            min_chars=5,
            async_flush=False,
        )
        ds_u.feed({'type': 'stream_event', 'event': {'delta': {'text': '일단 시작할게'}}})
        self.assertEqual(ds_u.mid, 889)
        ds_u.feed({'type': 'stream_event', 'event': {'delta': {'text': ' SECRET_VAL'}}})
        ds_u.feed({'type': 'stream_event', 'event': {'type': 'content_block_start', 'content_block': {'type': 'tool_use'}}})
        self.assertEqual(u_del, [889])
        self.assertIsNone(ds_u.mid)

    def test_draft_streamer_preserves_intermediate_and_abort_keep_partial(self):
        from work_card import DraftStreamer, ProgressMessages
        sent, edited, deleted = [], [], []
        next_mid = [100]
        def send_fn(txt):
            next_mid[0] += 1
            sent.append((next_mid[0], txt))
            return next_mid[0]
        def edit_fn(mid, txt):
            edited.append((mid, txt))
            return True
        ds = DraftStreamer(send_fn, edit_fn, deleted.append, throttle_s=10.0, min_chars=5, async_flush=False)
        # Round 1: text before tool -> sealed in place (no ' ▍'), mid detached
        ds.feed({'type': 'stream_event', 'event': {'delta': {'text': '1번 컷 확인 끝났어.'}}})
        self.assertEqual(sent[0], (101, '1번 컷 확인 끝났어. ▍'))
        ds.feed({'type': 'stream_event', 'event': {'type': 'content_block_start', 'content_block': {'type': 'tool_use'}}})
        self.assertEqual(edited, [(101, '1번 컷 확인 끝났어.')])
        self.assertEqual(deleted, [])
        self.assertIsNone(ds.mid)
        # Round 2: streamed text then aborted with keep_partial=True -> sealed, NOT deleted
        ds.feed({'type': 'stream_event', 'event': {'delta': {'text': '서버 접속은 지금 되는 상태야.'}}})
        self.assertEqual(ds.mid, 102)
        ds.abort(keep_partial=True)
        self.assertEqual(edited[-1], (102, '서버 접속은 지금 되는 상태야.'))
        self.assertEqual(deleted, [])

        # ProgressMessages must handle assistant+tool_use without TypeError
        pm_sent = []
        pm = ProgressMessages(lambda txt: (pm_sent.append(txt), 1)[1])
        pm.feed({'type': 'assistant', 'message': {'content': [
            {'type': 'text', 'text': '상태 확인 중이야.'},
            {'type': 'tool_use', 'id': 't1', 'name': 'Bash', 'input': {'command': 'ls'}},
        ]}})
        self.assertEqual(pm_sent, ['상태 확인 중이야.'])

    def test_guard_blocks_run_in_background_and_child_drains_detached_grandchild(self):
        p = cli('core/guard.py', str(root / 'missing'), '-2:520',
                stdin=json.dumps({'tool_name': 'Bash', 'tool_input': {'command': 'echo hi', 'run_in_background': True}}))
        self.assertEqual(p.returncode, 0, p.stderr)
        out = json.loads(p.stdout)['hookSpecificOutput']
        self.assertEqual(out['permissionDecision'], 'deny')
        self.assertIn('run_in_background', out['permissionDecisionReason'])

        # control.child must return promptly even if a detached grandchild keeps stdout open
        import time
        j = r.control.Job(('pipe-drain', 1))
        chunks_seen = []
        t0 = time.monotonic()
        cp = r.control.child(
            j,
            ['/usr/bin/python3', '-I', '-B', '-c',
             'import subprocess, sys; subprocess.Popen(["/usr/bin/python3", "-I", "-B", "-c", "import time; time.sleep(5)"]); print("done-parent", flush=True)'],
            input='',
            capture_output=True,
            text=True,
            timeout=4,
            on_chunk=chunks_seen.append,
        )
        elapsed = time.monotonic() - t0
        self.assertEqual(cp.returncode, 0)
        self.assertIn('done-parent', cp.stdout)
        self.assertLess(elapsed, 2.5)

    def test_forwarded_messages_never_stop_or_spam_steer_and_coalesce(self):
        import threading
        sc = r.scope('-2:521')
        started = threading.Event()
        release = threading.Event()
        prompts = []
        def fake_claude(room, prompt, route, note):
            prompts.append(prompt)
            if len(prompts) == 1:
                started.set()
                release.wait(3)
                return '첫 작업 완료'
            return '전달 묶음 답변'
        base_uid = int(r.kv_get('offset', 9000)) + 10
        r.enqueue([{'update_id': base_uid, 'message': dict(msg('이거 좀 봐', 521), message_id=1001)}])
        t = Telegram()
        th = threading.Thread(target=lambda: r.dispatch_one(t, cb=0))
        with patch.object(r, 'run_claude', side_effect=fake_claude), patch.object(r, 'run_codex', side_effect=fake_claude):
            th.start()
            self.assertTrue(started.wait(2.0))
            # Forward 3 messages including /stop@test_bot while task #1 is running
            fwd_origin = {'type': 'user', 'sender_user': {'first_name': '사용자'}, 'date': 1700000000}
            fwd_updates = [
                {'update_id': base_uid + 1, 'message': dict(msg('지금 서버 접속되나요?', 521), message_id=1002, forward_origin=fwd_origin)},
                {'update_id': base_uid + 2, 'message': dict(msg('/stop@test_bot', 521), message_id=1003, forward_origin=fwd_origin)},
                {'update_id': base_uid + 3, 'message': dict(msg('왜 말을 삭제해?', 521), message_id=1004, forward_origin=fwd_origin)},
            ]
            r.enqueue(fwd_updates)
            # None of the forwarded messages may route to cb=2 fast lane
            self.assertFalse(r.dispatch_one(t, cb=2))
            self.assertFalse(r.control.active[(sc, 1)].stop.is_set())
            release.set()
            th.join(3.0)
            self.assertFalse(th.is_alive())
            # All 3 forwarded messages coalesce into ONE single turn!
            self.assertTrue(r.dispatch_one(t, cb=0))
            self.assertFalse(r.dispatch_one(t, cb=0))
        self.assertEqual(len(prompts), 2)
        self.assertIn('전달된 메시지 3건', prompts[1])
        self.assertIn('원발신: 사용자', prompts[1])
        self.assertIn('/stop@test_bot', prompts[1])
        self.assertNotIn(r.control.STEER_ACK, str(t.events))
        self.assertNotIn('지금 하던 작업을 멈추고 있어요', str(t.events))

    def test_subagent_only_quota_switches_to_gemini(self):
        import time
        room = '-2:536'
        conf = {'choices': [{'engine': 'codex'}, {'engine': 'agy'}]}
        for result, fallback in [(r.RateLimitError('limit'), True),
                                 ('[GPT_IMAGE_QUOTA]\n01 완료, 02 남음', True),
                                 (r.AuthError('auth'), False), (RuntimeError('other'), False)]:
            with self.subTest(result=result), patch.dict(r.CONF, conf), \
                 patch.dict(r.subagents._engine_cooldown, {}, clear=True), \
                 patch.object(r, 'run_codex', side_effect=[result]) as gpt, \
                 patch.object(r, 'run_agy', return_value='완료') as gemini:
                r.subagents.spawn(Telegram(), room, {}, name='그림', content='생성')
                deadline = time.monotonic() + 3
                while r.subagents.active_count(r.scope(room)) and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertFalse(r.subagents.active_count(r.scope(room)))
                gpt.assert_called_once()
                self.assertEqual(gemini.call_count, int(fallback))
                if isinstance(result, str):
                    self.assertIn('01 완료, 02 남음', gemini.call_args.args[1])
                    self.assertFalse(r.subagents._is_cooled('codex'))

    def test_background_subagents_gpt_first_and_nonblocking_chat(self):
        import threading
        dual_conf = {'choices': [{'engine': 'agy', 'model': 'gemini-helium-medium'}, {'engine': 'codex', 'model': 'gpt-6.2-sol'}]}
        with patch.dict(r.CONF, dual_conf):
            with patch.dict(r.subagents._engine_cooldown, {}, clear=True):
                for n in range(1, 7):
                    self.assertEqual(r.subagents.allocate(n, {'codex': 5, 'agy': 0}),
                                     [('codex', 'gpt-6.2-sol')] * n)
                r.subagents._mark_cooldown('codex')
                self.assertEqual(r.subagents.allocate(2), [('agy', 'gemini-helium-medium')] * 2)
                r.subagents._engine_cooldown['codex'] = 0
                self.assertEqual(r.subagents.allocate(1)[0][0], 'codex')

        # 2. Tool parser accepts tasks array and single content
        parsed_batch = r.parse_tool_call(json.dumps({
            'relay_tool': 'bg_spawn',
            'name': '병렬 조사',
            'tasks': [
                {'name': '항목1', 'content': '조사 1'},
                {'name': '항목2', 'content': '조사 2'},
                {'name': '항목3', 'content': '조사 3'},
            ],
        }))
        self.assertIsNotNone(parsed_batch)
        self.assertEqual(len(parsed_batch['tasks']), 3)
        self.assertIsNone(r.parse_tool_call(json.dumps({'relay_tool': 'bg_spawn'})))

        # 3. Security: nested delegate / guest / scheduled blocked
        for bad_route in ({'_delegate_depth': 1}, {'ephemeral_guest': True}, {'scheduled': True}):
            res = r.subagents.spawn(self.t, '-2:530', bad_route, name='x', content='y')
            self.assertIn('[거부]', res)

        # 4. Non-blocking chat while 3 background subagents (2 Gemini Helium, 1 GPT) run in parallel
        t = Telegram()
        started_ev = [threading.Event() for _ in range(3)]
        release = threading.Event()
        worker_calls = []
        call_lock = threading.Lock()

        def fake_worker(eng_name):
            def _fn(room, prompt, route, note):
                with call_lock:
                    idx = len(worker_calls)
                    worker_calls.append((eng_name, route['model'], route.get('_bg_subagent')))
                if idx < len(started_ev):
                    started_ev[idx].set()
                release.wait(4.0)
                return f'{eng_name} 완료 결과 {idx + 1}'
            return _fn

        main_turns = []
        def fake_main_claude(room, prompt, route, note):
            main_turns.append(prompt)
            if len(main_turns) == 1:
                return json.dumps({
                    'relay_tool': 'bg_spawn',
                    'name': '동시 조사',
                    'tasks': [
                        {'name': '첫번째', 'content': '1번 분석'},
                        {'name': '두번째', 'content': '2번 분석'},
                        {'name': '세번째', 'content': '3번 분석'},
                    ],
                })
            if len(main_turns) == 2:
                return '서브에이전트 3개 시작했어! 편하게 얘기해.'
            return '응 지금 바로 대화 잘 돼!'

        try:
            with patch.dict(r.CONF, dual_conf), \
                 patch.object(r, 'run_claude', side_effect=fake_main_claude), \
                 patch.object(r, 'run_agy', side_effect=fake_worker('agy')), \
                 patch.object(r, 'run_codex', side_effect=fake_worker('codex')):
                # Turn 1 spawns 3 background workers and returns immediately
                r.handle(t, msg('이거 3개 서브에이전트로 돌려줘', 531))
                for ev in started_ev:
                    self.assertTrue(ev.wait(2.0), 'background worker did not start')
                self.assertEqual(r.subagents.active_count(r.scope('-2:531')), 3)
                # /bg reports 3 active subagents
                bg_txt = r.control.fast('-2:531', '/bg', '', None)
                self.assertIn('3개', bg_txt)
                # Turn 2: user chats freely in the SAME room while all 3 subagents are still running!
                r.handle(t, msg('야 지금 대화 되냐?', 531))
                self.assertIn('응 지금 바로 대화 잘 돼!', str(t.events))
                release.set()
                # Wait for background workers to finish and report
                for _ in range(80):
                    if r.subagents.active_count(r.scope('-2:531')) == 0:
                        break
                    import time as _t
                    _t.sleep(0.05)
                self.assertEqual(r.subagents.active_count(r.scope('-2:531')), 0)
        finally:
            release.set()
            r.subagents.stop_all()

        self.assertEqual(len(worker_calls), 3)
        self.assertEqual(sum(1 for e, _, _ in worker_calls if e == 'agy'), 0)
        self.assertEqual(sum(1 for e, _, _ in worker_calls if e == 'codex'), 3)
        self.assertTrue(all(bg for _, _, bg in worker_calls))
        self.assertIn('완료! (', str(t.events))

        # 5. Pretty-printed multi-line bg_spawn JSON after preamble parses cleanly
        multiline_call = (
            '알겠어, 2개로 나눠서 바로 돌릴게!\n'
            '{\n'
            '  "relay_tool": "bg_spawn",\n'
            '  "name": "멀티라인 테스트",\n'
            '  "tasks": [\n'
            '    {"name": "A", "content": "작업 A"},\n'
            '    {"name": "B", "content": "작업 B"}\n'
            '  ]\n'
            '}'
        )
        parsed_ml = r.parse_tool_call(multiline_call)
        self.assertIsNotNone(parsed_ml)
        self.assertEqual(parsed_ml['relay_tool'], 'bg_spawn')
        self.assertEqual(len(parsed_ml['tasks']), 2)

        # Leading bare bg_spawn JSON followed by Korean explanation (real 13:16 regression)
        leading_call = (
            '{"relay_tool":"bg_spawn","name":"3·10번 그림 재생성","content":"지시 내용"}\n\n'
            '3·10번 그림 다시 만드는 거 백그라운드로 넘겼어. 끝나면 바로 보고할게.'
        )
        parsed_lead = r.parse_tool_call(leading_call)
        self.assertIsNotNone(parsed_lead)
        self.assertEqual(parsed_lead['relay_tool'], 'bg_spawn')
        self.assertEqual(parsed_lead['name'], '3·10번 그림 재생성')

        # Bare bg_spawn JSON surrounded by prose on both sides
        middle_call = '확인했어.\n{"relay_tool":"bg_spawn","name":"작업","content":"할일"}\n끝나면 알려줄게.'
        parsed_mid = r.parse_tool_call(middle_call)
        self.assertIsNotNone(parsed_mid)
        self.assertEqual(parsed_mid['relay_tool'], 'bg_spawn')

        # 6. Resumed main turn receives completed background subagent digest automatically
        bg_digest = r.subagents.drain_updates(r.scope('-2:531'))
        self.assertIn('방금 완료된 백그라운드 서브에이전트 결과', bg_digest)
        self.assertIn('완료 결과', bg_digest)
        self.assertEqual(r.subagents.drain_updates(r.scope('-2:531')), '')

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
            self.assertIn('진행 중이에요', t.events[-1][1]['text'])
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
        # /update already up-to-date
        cp_url = subprocess.CompletedProcess([], 0, 'https://github.com/example/repo.git\n', '')
        cp_ok = subprocess.CompletedProcess([], 0, '', '')
        cp_zero = subprocess.CompletedProcess([], 0, '0\n', '')
        with patch.object(r.Path, 'exists', return_value=True), \
             patch.object(r.subprocess, 'run', side_effect=[cp_url, cp_ok, cp_zero]):
            self.assertTrue(r.command(t, '-2:510', '/update'))
        self.assertIn('최신 버전', t.events[-1][1]['text'])
        # /update pulls and schedules safe restart when behind > 0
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
            '{"relay_tool":"web_free","query":"https://example.org"}'
        )
        self.assertEqual(
            r.parse_tool_call(sample),
            {'relay_tool': 'web_free', 'query': 'https://example.org'},
        )
        # Quoted or duplicated tool JSON must still be rejected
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

    def test_subagent_media_auto_extraction_siblings_and_reliable_upload(self):
        import time
        room = '-2:540'
        ws = r.workspace(room)
        clips = ws / 'final' / 'v2' / 'clips_r2'
        clips.mkdir(parents=True, exist_ok=True)
        png_bytes = b'\x89PNG\r\n\x1a\n' + b'\x00' * 32 + b'IEND\xaeB`\x82'
        for name in ('sheet_k08.png', 'sheet_k14.png', 'sheet_k15.png'):
            (clips / name).write_bytes(png_bytes)
        (clips / 'k15.mp4').write_bytes(b'\x00\x00\x00\x18ftypmp42' + b'\x00' * 32)
        spaced = ws / 'my folder'
        spaced.mkdir(exist_ok=True)
        (spaced / 'cut 01.png').write_bytes(png_bytes)

        # 1. Exact #B2 repro: backticked abs path + comma-separated sibling filenames,
        #    while bare filename in prose ('기존에 있던 k15.mp4') must NOT be falsely attached.
        report_b2 = (
            '부분 완료 기준으로 검수 끝냈어.\n'
            '- 15번: 기존에 있던 k15.mp4는 건드리지 않았어.\n'
            f'확인 시트 경로: `{clips / "sheet_k08.png"}`, `sheet_k14.png`, `sheet_k15.png`\n'
            f'추가 확인: `{spaced / "cut 01.png"}`'
        )
        uploaded = []
        calls = {'n': 0}

        def fake_upload(tg, p, chat_id, thread_id, data=None):
            calls['n'] += 1
            # Simulate transient 429 on first attempt -> must retry and succeed!
            if calls['n'] == 1:
                return {'ok': False, 'error_code': 429, 'parameters': {'retry_after': 0.01}}
            uploaded.append(p.name)
            return {'ok': True, 'result': {'message_id': 900 + len(uploaded)}}

        t = Telegram()
        dual_conf = {'choices': [{'engine': 'agy', 'model': 'gemini-helium-medium'}, {'engine': 'codex', 'model': 'gpt-6.2-sol'}]}
        with patch.dict(r.CONF, dual_conf), \
             patch.object(r, 'run_codex', return_value=report_b2), \
             patch.object(r, '_upload_artifact', side_effect=fake_upload):
            r.subagents.spawn(t, room, {'engine': 'claude', 'model': 'sonnet'}, name='클립 검수', content='검수해줘')
            deadline = time.monotonic() + 5.0
            while r.subagents.active_count(r.scope(room)) > 0 and time.monotonic() < deadline:
                time.sleep(0.05)

        self.assertEqual(uploaded, ['sheet_k08.png', 'sheet_k14.png', 'sheet_k15.png', 'cut 01.png'])
        self.assertNotIn('k15.mp4', uploaded)

        # 1b. When running against real TG, media goes into durable media_out queue for album/retry delivery
        class DummyRealTG(r.TG):
            def __init__(self):
                self.reports = []
                self.documents = []
            def call(self, method, **kw):
                if method == 'sendMessage':
                    self.reports.append(kw['text'])
                return {'ok': True, 'result': {'message_id': 999}}
            def album(self, chat, topic, files):
                return {'ok': True, 'result': [{'message_id': i + 1} for i, _ in enumerate(files)]}
            def upload(self, method, field, path, **kw):
                self.documents.append((path.name, kw['_data']))
                if path.name == 'rejected.pdf':
                    return {'ok': False, 'error_code': 400}
                return {'ok': True, 'result': {'message_id': 999}}

        def pump_until_done(tg):
            deadline = time.monotonic() + 5.0
            while r.subagents.active_count(r.scope(room)) > 0 and time.monotonic() < deadline:
                r.delivery.pump(r, tg)
                time.sleep(0.05)
            self.assertEqual(r.subagents.active_count(r.scope(room)), 0)

        rtg = DummyRealTG()
        with patch.dict(r.CONF, dual_conf), \
             patch.object(r, 'run_agy', return_value=report_b2), \
             patch.object(r, 'run_codex', return_value=report_b2):
            r.subagents.spawn(rtg, room, {'engine': 'claude', 'model': 'sonnet'}, name='클립 큐 검수', content='검수해줘')
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                with r._db_lock:
                    queued = r.DB.execute("SELECT name FROM media_out WHERE state='ready' ORDER BY seq").fetchall()
                if queued:
                    break
                time.sleep(0.05)
            self.assertEqual([row[0] for row in queued], ['sheet_k08.png', 'sheet_k14.png', 'sheet_k15.png', 'cut 01.png'])
            self.assertFalse(any('클립 큐 검수 완료' in report for report in rtg.reports))
            pump_until_done(rtg)
        self.assertTrue(any('클립 큐 검수 완료' in report for report in rtg.reports))

        pdf = b'%PDF-1.4\nfixture\n'
        with tempfile.TemporaryDirectory(dir='/tmp') as tmp:
            tmp_path = Path(tmp) / 'temp report.pdf'
            tmp_path.write_bytes(pdf)
            room_path = ws / 'rejected.pdf'
            room_path.write_bytes(pdf)
            secret_path = Path(tmp) / 'relay.env'
            secret_path.write_text('TOKEN=123')
            report = f'[임시 문서]({tmp_path})\nMEDIA: {room_path}\nMEDIA:{secret_path}'
            with patch.dict(r.CONF, dual_conf), \
                 patch.object(r, 'run_agy', return_value=report), \
                 patch.object(r, 'run_codex', return_value=report):
                r.subagents.spawn(rtg, room, {'engine': 'claude', 'model': 'sonnet'}, name='문서 검수', content='검수해줘')
                pump_until_done(rtg)
        self.assertEqual(rtg.documents, [('temp report.pdf', pdf), ('rejected.pdf', pdf)])
        self.assertTrue(any('문서 검수 첨부 실패' in report and '보안 경로 차단' in report
                            and '첨부 전송 실패: rejected.pdf' in report for report in rtg.reports))
        self.assertEqual(r.subagents._recent[r.scope(room)][-1]['state'], '첨부 실패')

        # 2. Directory fallback when subagent writes only a folder name and zero file paths
        out_dir = ws / 'fix07_jump'
        out_dir.mkdir(exist_ok=True)
        (out_dir / 'frame_001.png').write_bytes(png_bytes)  # temp frame -> skipped
        (out_dir / 'best_jump.png').write_bytes(png_bytes)  # real output -> attached
        uploaded2 = []
        with patch.dict(r.CONF, dual_conf), \
             patch.object(r, 'run_agy', return_value='완성본을 `fix07_jump/`에 저장했어.'), \
             patch.object(r, 'run_codex', return_value='완성본을 `fix07_jump/`에 저장했어.'), \
             patch.object(r, '_upload_artifact', side_effect=lambda tg, p, c, th, d=None: (uploaded2.append(p.name), {'ok': True, 'result': {'message_id': 950}})[1]):
            r.subagents.spawn(t, room, {'engine': 'claude', 'model': 'sonnet'}, name='점프 수정', content='수정해줘')
            deadline = time.monotonic() + 5.0
            while r.subagents.active_count(r.scope(room)) > 0 and time.monotonic() < deadline:
                time.sleep(0.05)
        self.assertEqual(uploaded2, ['best_jump.png'])

        # 3. Link normalization + clean stripping of dangling empty attachment labels
        norm = r.subagents._normalize_media_links(
            f'- 첨부: [시트](sandbox:file://{clips / "sheet_k08.png"})\n- 새 그림: [컷]({clips / "sheet_k14.png"})\n본문 유지',
        )
        clean_txt, clean_paths = r.relay_media.prepare_partial(norm, ws, r.SECRET, extra_roots=(r.HOME, r.Path('/tmp')), owner_mode=True)
        self.assertEqual(len(clean_paths), 2)
        self.assertEqual(clean_txt, '본문 유지')

    def test_in_session_continuity_notes_and_fast_chat_guard(self):
        # 1. Task confirmation replies must NOT be hijacked by fast_chat
        for confirm in ('응', '네', '좋아', '오케이', 'ok', '확인', '알겠어'):
            self.assertIsNone(r._FAST_CHAT_PAT.fullmatch(confirm), confirm)
        for greeting in ('안녕', '고마워', 'ㅋㅋㅋ', '잘자'):
            self.assertIsNotNone(r._FAST_CHAT_PAT.fullmatch(greeting), greeting)

        # 2. Out-of-band cron/subagent notes survive in SQLite, are NOT drained by fast_chat,
        #    and are injected into the next resumed main session turn.
        room = '-2:541'
        key = r.scope(room)
        r.push_session_note(key, '[예약 보고 · report (12/23 08:00)]\n오늘 12/23 마감 — AI 레드팀 챌린지')
        t = Telegram()
        seen_prompts = []

        def fake_claude(rm, pr, rt, nt, on_chunk=None):
            seen_prompts.append((bool(rt.get('_fast_chat')), rt.get('_delta_prompt') or pr))
            return '확인했어'

        with patch.dict(r.CONF, fast_chat_enabled=True, fast_chat_route={'engine': 'agy', 'model': 'gemini-4-hydrogen-low'}), \
             patch.object(r, 'run_agy', side_effect=fake_claude), \
             patch.object(r, 'run_claude', side_effect=fake_claude):
            # Fast greeting must NOT consume the pending cron report note!
            r.process(t, msg('안녕', 541), True)
            # Next real turn MUST receive both the cron report AND the fast-chat note!
            r.process(t, msg('기간 지난 건 왜 찾는거야?', 541), True)
        self.assertEqual(len(seen_prompts), 2)
        self.assertTrue(seen_prompts[0][0])
        self.assertNotIn('AI 레드팀 챌린지', seen_prompts[0][1])
        self.assertFalse(seen_prompts[1][0])
        self.assertIn('AI 레드팀 챌린지', seen_prompts[1][1])
        self.assertIn('빠른 응답 대화', seen_prompts[1][1])
        # Drained once delivered
        self.assertEqual(r.drain_session_notes(key), '')

    def test_subagent_allocation_respects_configured_engines(self):
        # Claude-only vanilla user must allocate strictly to claude (never missing agy/codex)
        with patch.dict(r.CONF, {'default': {'engine': 'claude', 'model': 'sonnet'},
                                 'choices': [{'engine': 'claude', 'model': 'sonnet'}],
                                 'subagent_models': {}}):
            self.assertEqual(r.subagents.allocate(3), [('claude', 'sonnet')] * 3)
        # Codex-only user allocates strictly to codex using their configured model
        with patch.dict(r.CONF, {'default': {'engine': 'codex', 'model': 'gpt-5'},
                                 'choices': [{'engine': 'codex', 'model': 'gpt-5'}],
                                 'subagent_models': {}}):
            self.assertEqual(r.subagents.allocate(2), [('codex', 'gpt-5')] * 2)
        # Dual agy+codex user prefers GPT
        with patch.dict(r.CONF, {'default': {'engine': 'codex', 'model': 'gpt-6.3-astra'},
                                 'choices': [{'engine': 'codex', 'model': 'gpt-6.3-astra'},
                                             {'engine': 'agy', 'model': 'gemini-4-neon-medium'}],
                                 'subagent_models': {'agy': 'gemini-helium-medium', 'codex': 'gpt-6.2-sol'}}):
            self.assertEqual([e for e, _ in r.subagents.allocate(3)], ['codex'] * 3)

    def test_korean_2bulsik_slash_command_aliases(self):
        cases = [
            ('/ㅜㄷㅈ', '/new'),
            ('/ㅕㄴㅁㅎㄷ', '/usage'),
            ('/ㅡㅐㅇ디', '/model'),
            ('/ㅡㅐㅇ디@mybot', '/model@mybot'),
            ('/ㄴ새ㅔ', '/stop'),
            ('/ㄴㅅㅐㅔ', '/stop'),
            ('/ㅠㅎ stop all', '/bg stop all'),
            ('/ㄴㅅㅁ션', '/status'),
            ('/ㅓㅐㅠㄴ', '/jobs'),
            ('/ㄱㄷㄴㄷㅅ', '/reset'),
            ('/ㅊㅐㅡㅔㅁㅊㅅ', '/compact'),
            ('/ㅗ디ㅔ', '/help'),
            ('/ㅊㅣ며ㅇㄷ', '/claude'),
            ('/ㅎㅔㅅ', '/gpt'),
            ('/ㅎㄷㅡㅑㅜㅑ', '/gemini'),
            ('/안녕', '/안녕'),  # unknown command must stay untouched
        ]
        for raw, exp in cases:
            batch = [{'update_id': 1, 'message': {'text': raw}}]
            r._ko_cmd_alias(batch)
            self.assertEqual(batch[0]['message']['text'], exp, raw)

    def test_same_room_precompaction_keyword_recall_and_min_recent_turns(self):
        import time
        room = '-2:545'
        key = r.scope(room)
        now = time.time()
        # Insert 12 older messages from 2 hours ago (well outside 20-min window)
        db = r.store.connect(r.DATA)
        with db:
            r.store.insert(db, key, 'user', '그때 파란색 텀블러는 3층 사물함에 넣어뒀어', now - 7200, 'old-1')
            r.store.insert(db, key, 'assistant', '파란색 텀블러 3층 사물함 위치 기억했어.', now - 7190, 'old-2')
            for i in range(10):
                r.store.insert(db, key, 'user' if i % 2 == 0 else 'assistant', f'최근 대화 {i}', now - 3600 + i * 10, f'rec-{i}')
        # Compact with a 20-min window: even though all messages are >=1h old, min 6 recent msgs MUST survive!
        with patch.dict(r.CONF, compact_keep_recent_s=1200, compact_keep_recent_msgs=6, compact_route={'engine': 'claude', 'model': 'sonnet'}), \
             patch.object(r, 'run_claude', return_value='핵심: 최근 대화 요약'):
            r.compact_conversation(room)
        hist_after = r.history(room)
        self.assertIn('최근 대화 9', hist_after)
        self.assertIn('최근 대화 4', hist_after)
        self.assertNotIn('파란색 텀블러', hist_after)
        # Asking an unrelated question triggers ZERO pre-compaction recall (0 extra tokens!)
        self.assertEqual(r.room_related_history(room, '오늘 점심 뭐 먹을까'), '')
        # Mentioning '텀블러' automatically recalls the pre-compaction snippet from the SAME room!
        recalled = r.room_related_history(room, '아까 내 텀블러 어디 뒀더라?')
        self.assertIn('3층 사물함', recalled)
