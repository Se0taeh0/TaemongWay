import _paths
import unittest
from unittest.mock import patch
from test_control import r, Telegram
import room_access as acl


class Grants(unittest.TestCase):
    def setUp(self):
        self.t = Telegram()
        self.room = '-2:934'
        self.values = {}
        self.enterContext(patch.object(r, 'kv_get', side_effect=self.values.get))
        self.enterContext(patch.object(r, 'kv_set', side_effect=lambda k, v: self.values.__setitem__(k, str(v))))
        self.guest = 434
        self.bot_uid = 888

    def test_group_work_default(self):
        self.values['group-work:-2'] = '1'
        for room in ('-2:0', '-2:934', '-2:123'):
            for bot in (False, True):
                self.assertEqual(acl.get_level(r, room, self.guest, is_bot=bot), acl.WORK)
            self.assertEqual(acl.get_level(r, room, r.OWNER), acl.FULL)
        self.assertNotEqual(acl.get_level(r, '-20:934', self.guest), acl.WORK)
        self.assertIn('모든 참여자와 봇', acl.list_grants(r, self.room))
        acl.set_level(r, self.room, self.guest, acl.NONE)
        self.assertEqual(acl.get_level(r, self.room, self.guest), acl.NONE)
        self.assertEqual(acl.get_level(r, '-2:123', self.guest), acl.WORK)
        self.assertEqual(r._native_access(self.room, {'_grant_level': acl.WORK}), 'work')
        self.assertIn('sandbox_mode="workspace-write"', r.codex_flags(self.room, route={'_grant_level': acl.WORK}))
        self.assertIn('features.shell_tool=true', r.codex_flags(self.room, route={'_grant_level': acl.WORK}))
        self.assertIn('Bash', r.claude_tools(self.room, {'_grant_level': acl.WORK}))
        self.assertIn('features.shell_tool=false', r.codex_flags(self.room, route={'_grant_level': acl.CHAT}))

    def test_global_shared_room_default_work_applies_to_all_groups(self):
        with patch.dict(r.CONF, shared_room_default_work=True):
            for room in ('-2:0', '-2:934', '-20:0', '-99999:12'):
                for bot in (False, True):
                    self.assertEqual(acl.get_level(r, room, self.guest, is_bot=bot), acl.WORK)
                self.assertEqual(acl.get_level(r, room, r.OWNER), acl.FULL)
            # Explicit owner revoke still works per room
            acl.set_level(r, '-20:0', self.guest, acl.NONE)
            self.assertEqual(acl.get_level(r, '-20:0', self.guest), acl.NONE)
            self.assertEqual(acl.get_level(r, '-2:934', self.guest), acl.WORK)

    def msg(self, text, owner=True, target_id=None, target_bot=False, chat_id=-2, topic=934):
        m = {
            'chat': {'id': chat_id, 'type': 'supergroup'},
            'message_id': 44,
            'is_topic_message': True,
            'message_thread_id': topic,
            'from': {'id': int(r.OWNER) if owner else self.guest, 'first_name': 'Owner' if owner else 'Guest'},
            'text': text,
        }
        if owner and target_id is not None:
            m['reply_to_message'] = {
                'from': {'id': target_id, 'is_bot': target_bot, 'username': 'peer_bot' if target_bot else 'friend'},
                'chat': {'id': chat_id},
                'message_thread_id': topic,
            }
        return m

    def apply(self, text, owner=True, target_id=None, target_bot=False):
        tid = self.guest if (owner and target_id is None) else target_id
        return acl.handle(r, self.msg(text, owner=owner, target_id=tid, target_bot=target_bot), self.room)

    def test_owner_grant_revoke_and_dispatch(self):
        # Ungranted human is ignored by default
        with patch.object(r, 'BOT', 'taemong_bot'), patch.object(r, 'guest_answer', return_value='hi') as ga:
            r.original_handle(self.t, self.msg('@taemong_bot 안녕', owner=False))
            ga.assert_not_called()

        # Owner grants CHAT permission via Korean reply
        r.original_handle(self.t, self.msg('이 사람한테 대화 권한 줘', owner=True, target_id=self.guest))
        self.assertIn('대화·검색', self.t.events[-1][1]['text'])
        self.assertEqual(acl.get_level(r, self.room, self.guest), acl.CHAT)

        # Now granted guest gets isolated web/chat answer
        with patch.object(r, 'BOT', 'taemong_bot'), patch.object(r, 'guest_answer', return_value='반가워') as ga:
            r.original_handle(self.t, self.msg('@taemong_bot 안녕', owner=False))
            ga.assert_called_once()
        self.assertIn('반가워', self.t.events[-1][1]['text'])

        # Owner upgrades to WORK, lists via /grants, then revokes via /grant 회수
        r.original_handle(self.t, self.msg('/grant 작업', owner=True, target_id=self.guest))
        self.assertEqual(acl.get_level(r, self.room, self.guest), acl.WORK)
        r.original_handle(self.t, self.msg('/grants', owner=True))
        self.assertIn('@friend', self.t.events[-1][1]['text'])
        self.assertIn('방 폴더 작업', self.t.events[-1][1]['text'])

        r.original_handle(self.t, self.msg(f'/grant {self.guest} 회수', owner=True))
        self.assertEqual(acl.get_level(r, self.room, self.guest), acl.NONE)

    def test_peer_bot_grant_and_revoke(self):
        # Owner can grant and revoke peer bots directly via reply or /grant
        self.assertEqual(acl.get_level(r, self.room, self.bot_uid, is_bot=True), acl.NONE)
        res = self.apply('작업 권한 줘', owner=True, target_id=self.bot_uid, target_bot=True)
        self.assertIn('방 폴더 작업', res)
        self.assertEqual(acl.get_level(r, self.room, self.bot_uid, is_bot=True), acl.WORK)
        # Configured peer_rooms bot defaults to CHAT, and owner can explicitly revoke it to NONE
        with patch.dict(r.CONF, peer_rooms={self.room: {'999': 'other_bot'}}):
            self.assertEqual(acl.get_level(r, self.room, 999, is_bot=True), acl.CHAT)
            acl.set_level(r, self.room, 999, acl.NONE, label='@other_bot', is_bot=True)
            self.assertEqual(acl.get_level(r, self.room, 999, is_bot=True), acl.NONE)

    def test_room_and_user_isolation(self):
        self.apply('작업 권한 줘')
        self.assertEqual(acl.get_level(r, '-2:935', self.guest), acl.NONE)
        self.assertEqual(acl.get_level(r, self.room, 99), acl.NONE)
        self.assertIn('소유자', self.apply('전체 권한 줘', owner=False))
        self.assertIn('방 폴더 작업', self.apply('권한 확인', owner=False))

    def test_invalid_sources_rejected(self):
        for patch_data in (
            {'_edited': True}, {'via_bot': {}}, {'sender_chat': {}}, {'forward_origin': {}},
            {'reply_to_message': {}},
            {'reply_to_message': {'from': {'id': 434}, 'chat': {'id': -2}, 'message_thread_id': 935}},
            {'text': '태몽 작업 권한 줘?'}, {'text': '권한 부여 예시\n작업 권한 줘'},
        ):
            acl.handle(r, {**self.msg('작업 권한 줘', target_id=self.guest), **patch_data}, self.room)
            self.assertEqual(self.values, {})

    def test_mention_only_enqueue_never_deadlocks_and_default_human_chat(self):
        room = '-2:999'
        with patch.dict(r.CONF, mention_only_chats=[-2], default_human_chat=True):
            u_uncalled = {
                'update_id': 990001,
                'message': {
                    'message_id': 1, 'chat': {'id': -2, 'type': 'supergroup'},
                    'is_topic_message': True, 'message_thread_id': 999,
                    'from': {'id': int(r.OWNER), 'is_bot': False, 'first_name': 'Owner'},
                    'text': '감이 없네',
                },
            }
            self.assertEqual(r.enqueue([u_uncalled]), 990002)
            self.assertFalse(r.allowed(u_uncalled['message']))
            u_called = {
                'update_id': 990002,
                'message': {
                    'message_id': 2, 'chat': {'id': -2, 'type': 'supergroup'},
                    'is_topic_message': True, 'message_thread_id': 999,
                    'from': {'id': int(r.OWNER), 'is_bot': False, 'first_name': 'Owner'},
                    'text': '태몽아~',
                },
            }
            self.assertEqual(r.enqueue([u_called]), 990003)
            self.assertTrue(r.allowed(u_called['message']))
            other_msg = {
                'message_id': 3, 'chat': {'id': -2, 'type': 'supergroup'},
                'is_topic_message': True, 'message_thread_id': 999,
                'from': {'id': 777777, 'is_bot': False, 'first_name': 'Friend'},
                'text': '태몽아 안녕',
            }
            self.assertTrue(r.allowed(other_msg))
            acl.set_level(r, room, 777777, acl.NONE)
            self.assertFalse(r.allowed(other_msg))

    def test_guest_persona_rules_include_banter_and_exclude_private_memories(self):
        room = '-2:999'
        r.save_asset('global:owner-' + r.OWNER, 'memory', 'bot_banter', '여운혁에게는 짓궂게 대한다.')
        r.save_asset('global:owner-' + r.OWNER, 'memory', 'my_servers', '비밀 서버 목록')
        rules = r._guest_persona_rules(room)
        self.assertIn('짓궂게', rules)
        self.assertNotIn('비밀 서버', rules)

    def test_work_collaborator_reply_document_and_room_media_delivery(self):
        room = self.room
        self.values['group-work:-2'] = '1'
        ws = r.workspace(room)
        out_pdf = ws / 'converted.pdf'
        out_pdf.write_bytes(b'%PDF-1.4\nconverted\n')
        outside_pdf = ws.parent / 'outside.pdf'
        outside_pdf.write_bytes(b'%PDF-1.4\noutside\n')

        class FakeDocTG(Telegram):
            def __init__(self):
                super().__init__()
                self.uploaded = []
            def download(self, file_id, dest_dir):
                p = dest_dir / f'{file_id}.hwpx'
                p.write_bytes(b'PK\x03\x04dummy-hwpx')
                return str(p)
            def upload(self, method, field, path, **kw):
                self.uploaded.append(path.name)
                return {'ok': True, 'result': {'message_id': 777}}

        ftg = FakeDocTG()
        seen_prompts = []
        def fake_claude(rm, prompt, route, note):
            seen_prompts.append(prompt)
            return f'변환 완료!\nMEDIA:{out_pdf}\nMEDIA:{outside_pdf}'

        m = self.msg('@taemong_bot 이거 PDF로 변환해줘', owner=False)
        m['reply_to_message'] = {
            'chat': {'id': -2},
            'message_thread_id': 934,
            'from': {'id': 555, 'first_name': 'Sender'},
            'document': {'file_id': 'doc123', 'file_name': '샘플_문서.hwpx', 'mime_type': 'application/octet-stream', 'file_size': 1024},
        }
        with patch.object(r, 'BOT', 'taemong_bot'), patch.object(r, 'run_claude', side_effect=fake_claude):
            r.process(ftg, m, True)
        self.assertEqual(len(seen_prompts), 1)
        self.assertIn('답장 대상 첨부: 샘플_문서.hwpx', seen_prompts[0])
        self.assertIn(str(ws), seen_prompts[0])
        self.assertEqual(ftg.uploaded, ['converted.pdf'])
        self.assertTrue(any('허용되지 않은 경로' in str(e) for e in ftg.events))
