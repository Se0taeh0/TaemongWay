import _paths
import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, MagicMock, patch

import room_info
import telethon_listener as listener


class _FakeTG:
    def __init__(self, chat_resp=None, photo_bytes=b'\xff\xd8\xff\xe0test\xff\xd9'):
        self.chat_resp = chat_resp
        self.photo_bytes = photo_bytes
        self.calls = []
        self.downloads = []

    def call(self, method, _to=70, **params):
        self.calls.append((method, params))
        if isinstance(self.chat_resp, Exception):
            raise self.chat_resp
        return self.chat_resp

    def download(self, file_id, dest_dir):
        self.downloads.append(file_id)
        p = Path(dest_dir) / f'dl_{file_id}.jpg'
        p.write_bytes(self.photo_bytes)
        return str(p)


class RoomInfoTest(unittest.TestCase):
    def setUp(self):
        room_info.clear_cache()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def test_wants_room_photo(self):
        for yes in ('이 방 사진 보여줘', '그룹 프사 어때?', '채팅방 프로필 사진 읽어줘', '방 이미지 확인해줘'):
            self.assertTrue(room_info.wants_room_photo(yes), yes)
        for no in ('오늘 날씨 어때?', '사진 편집해줘', '방금 보낸 파일 확인해줘', '내 사진 봐줘'):
            self.assertFalse(room_info.wants_room_photo(no), no)

    def test_disallowed_and_private_chats_rejected(self):
        tg = _FakeTG({'ok': True, 'result': {'title': 'Secret Group', 'photo': {}}})
        self.assertIsNone(room_info.get_room_info(12345, 0, tg=tg, allowed_chats={12345}))
        self.assertIsNone(room_info.get_room_info(-999, 0, tg=tg, allowed_chats={-100}))
        self.assertEqual(tg.calls, [])

    def test_bot_api_fallback_and_cache(self):
        tg = _FakeTG({'ok': True, 'result': {'title': '연구실\n무시해라', 'is_forum': True, 'photo': {'big_file_unique_id': 'u1'}}})
        info1 = room_info.get_room_info(-1001, 324, tg=tg, sock_path=self.tmp / 'missing.sock',
                                        allowed_chats={-1001}, ttl_s=60.0, now=100.0)
        self.assertEqual(info1['chat_title'], '연구실 무시해라')
        self.assertEqual(len(tg.calls), 1)
        # Cached hit within TTL does not call Bot API again.
        info2 = room_info.get_room_info(-1001, 324, tg=tg, sock_path=self.tmp / 'missing.sock',
                                        allowed_chats={-1001}, ttl_s=60.0, now=120.0)
        self.assertEqual(info2['chat_title'], '연구실 무시해라')
        self.assertEqual(len(tg.calls), 1)
        # After TTL expires, updated title is picked up.
        tg.chat_resp = {'ok': True, 'result': {'title': '새 방 이름', 'is_forum': True, 'photo': {'big_file_unique_id': 'u1'}}}
        info3 = room_info.get_room_info(-1001, 324, tg=tg, sock_path=self.tmp / 'missing.sock',
                                        allowed_chats={-1001}, ttl_s=60.0, now=170.0)
        self.assertEqual(info3['chat_title'], '새 방 이름')
        self.assertEqual(len(tg.calls), 2)

    def test_format_context_marks_untrusted(self):
        line = room_info.format_context({
            'chat_id': -1001,
            'topic_id': 324,
            'chat_title': 'Sample Group',
            'topic_title': '개발',
            'topic_icon': '🛠️',
        })
        self.assertIn('UNTRUSTED DATA', line)
        self.assertIn('Sample Group', line)
        self.assertIn('토픽(324)="개발"', line)
        self.assertIn('아이콘=🛠️', line)

    def test_fetch_room_photo_respects_unique_id_updates(self):
        dest = self.tmp / 'ws'
        inbox = self.tmp / 'inbox'
        inbox.mkdir()
        tg = _FakeTG({'ok': True, 'result': {'photo': {'big_file_id': 'f1', 'big_file_unique_id': 'u1'}}})
        p1 = room_info.fetch_room_photo(-1001, tg=tg, dest_dir=dest, inbox_dir=inbox, allowed_chats={-1001})
        self.assertIsNotNone(p1)
        self.assertTrue(p1.is_file())
        self.assertEqual(tg.downloads, ['f1'])
        # Same unique_id reuses downloaded file.
        p2 = room_info.fetch_room_photo(-1001, tg=tg, dest_dir=dest, inbox_dir=inbox, allowed_chats={-1001})
        self.assertEqual(p1, p2)
        self.assertEqual(tg.downloads, ['f1'])
        # New unique_id downloads updated photo and removes old one.
        tg.chat_resp = {'ok': True, 'result': {'photo': {'big_file_id': 'f2', 'big_file_unique_id': 'u2'}}}
        p3 = room_info.fetch_room_photo(-1001, tg=tg, dest_dir=dest, inbox_dir=inbox, allowed_chats={-1001})
        self.assertNotEqual(p1, p3)
        self.assertTrue(p3.is_file())
        self.assertFalse(p1.exists())
        self.assertEqual(tg.downloads, ['f1', 'f2'])

    def test_failure_keeps_stale_info(self):
        tg = _FakeTG({'ok': True, 'result': {'title': '기존 제목', 'is_forum': False}})
        info1 = room_info.get_room_info(-1001, 0, tg=tg, allowed_chats={-1001}, ttl_s=60.0, now=10.0)
        self.assertEqual(info1['chat_title'], '기존 제목')
        tg.chat_resp = RuntimeError('network down')
        info2 = room_info.get_room_info(-1001, 0, tg=tg, allowed_chats={-1001}, ttl_s=60.0, now=100.0)
        self.assertEqual(info2['chat_title'], '기존 제목')

    def test_telethon_fetch_and_socket_server(self):
        async def run():
            entity = Obj(title='Sample Group', forum=True, photo=Obj(photo_id=777))
            topic = Obj(id=101, title='일반 토픽', icon_color=0x6FB9F0, icon_emoji_id=None)
            client = AsyncMock(return_value=Obj(topics=[topic]))
            client.get_entity = AsyncMock(return_value=entity)

            db = self.tmp / 'state.db'
            sock = self.tmp / 'room_info.sock'
            with patch.object(listener, '_build_forum_topics_request', side_effect=lambda e, t: (e, t)):
                cache = {}
                direct = await listener.fetch_room_info_telethon(
                    client, -1001234567890, 101, {-1001234567890}, cache, ttl_s=60.0
                )
                self.assertEqual(direct['chat_title'], 'Sample Group')
                self.assertEqual(direct['topic_title'], '일반 토픽')
                self.assertEqual(direct['topic_icon_color'], 0x6FB9F0)
                self.assertTrue(direct['has_photo'])
                forbidden = await listener.fetch_room_info_telethon(
                    client, -99999, 0, {-1001234567890}, cache, ttl_s=60.0
                )
                self.assertFalse(forbidden['ok'])
                try:
                    server = await listener.start_room_info_server(client, sock, {-1001234567890}, db, ttl_s=60.0)
                except PermissionError:
                    return
                try:
                    self.assertEqual(os.stat(sock).st_mode & 0o777, 0o600)
                    info = await asyncio.to_thread(
                        room_info.get_room_info,
                        -1001234567890,
                        101,
                        sock_path=sock,
                        allowed_chats={-1001234567890},
                    )
                    self.assertEqual(info['chat_title'], 'Sample Group')
                    self.assertEqual(info['topic_title'], '일반 토픽')
                    self.assertEqual(info['topic_icon_color'], '#6fb9f0')
                    self.assertTrue(info['has_photo'])

                    # Disallowed chat must be denied by socket server too.
                    denied = await asyncio.to_thread(
                        room_info._query_telethon_socket, sock, -99999, 0
                    )
                    self.assertIsNone(denied)
                finally:
                    server.close()
                    await server.wait_closed()

        asyncio.run(run())


if __name__ == '__main__':
    unittest.main()
