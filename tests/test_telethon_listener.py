import _paths
import asyncio
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, patch
import telethon_listener as listener


def event(text, mid=1, sender=3, target=None, topic=5):
    return Obj(chat_id=-2,
               message=Obj(id=mid, raw_text=text, date=None, is_reply=bool(target),
                           reply_to=Obj(forum_topic=True, reply_to_top_id=topic)),
               get_sender=AsyncMock(return_value=Obj(bot=True, id=sender, username='peer_bot')),
               get_reply_message=AsyncMock(return_value=Obj(
                   id=11, raw_text='do not persist',
                   get_sender=AsyncMock(return_value=Obj(id=8, bot=True, username=target)))))


class PeerListenerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / 'queue.db'
        with closing(sqlite3.connect(self.db)) as db:
            db.executescript('CREATE TABLE retired(kind,name,number);'
                             'CREATE TABLE inbound(id INTEGER PRIMARY KEY,payload,cb,state);')
        self.handle = listener.make_handler(self.db, 'test_bot', {-2}, {3,4}, 0, {5}, any_bot=False)

    def messages(self):
        with closing(sqlite3.connect(self.db)) as db:
            return [json.loads(row[0])['message'] for row in db.execute("SELECT payload FROM inbound WHERE state='queued'")]

    def test_direct_reply(self):
        self.assertTrue(asyncio.run(self.handle(event('finished', target='TEST_bot'))))
        msg, = self.messages()
        self.assertEqual(msg['message_thread_id'], 5)
        self.assertEqual(msg['reply_to_message']['from']['id'], 8)
        self.assertNotIn('text', msg['reply_to_message'])

    def test_filter(self):
        for msg in (event('ignored',target='other_bot'),event('@test_bot 생각 중'),
                    event('@test_bot ok',sender=9),event('@test_bot ok',topic=6),
                    event('@test_bot [relay:end]'),event('/run @test_bot')):
            self.assertFalse(asyncio.run(self.handle(msg)))
        self.assertFalse(self.messages())

    def test_any_bot_mode(self):
        handler = listener.make_handler(self.db, 'test_bot', {-2}, {3}, 0, {5}, any_bot=True)
        self.assertTrue(asyncio.run(handler(event('@test_bot ok', sender=9))))
        self.assertFalse(asyncio.run(handler(event('no mention', mid=2, sender=9))))

    def test_queue_and_dedup(self):
        msg = event('@test_bot 작업 중\n결과 password=fixture')
        self.assertTrue(asyncio.run(self.handle(msg)))
        self.assertFalse(asyncio.run(self.handle(msg)))
        queued, = self.messages()
        self.assertNotIn('fixture', queued['text'])

    def test_independent_peers(self):
        handler = listener.make_handler(self.db, 'test_bot', {-2}, {3,4}, 60)
        self.assertTrue(asyncio.run(handler(event('@test_bot hi'))))
        self.assertTrue(asyncio.run(handler(event('@test_bot hi', mid=2, sender=4))))
        self.assertFalse(asyncio.run(handler(event('@test_bot hi', mid=3))))

    def test_distinct_messages_are_paced(self):
        handler = listener.make_handler(self.db, 'test_bot', {-2}, {3}, 10, {5})
        with patch.object(listener.asyncio, 'sleep', new_callable=AsyncMock) as sleep:
            self.assertTrue(asyncio.run(handler(event('@test_bot one'))))
            self.assertTrue(asyncio.run(handler(event('@test_bot two', mid=2))))
            sleep.assert_awaited_once()
        self.assertEqual(len(self.messages()), 2)

    def test_out_of_scope_topic_requires_no_lookups(self):
        obj = event('hello', target='test_bot', topic=99)
        self.assertFalse(asyncio.run(self.handle(obj)))
        obj.get_sender.assert_not_awaited()
        obj.get_reply_message.assert_not_awaited()

    def test_same_response_to_different_requests(self):
        handler = listener.make_handler(self.db, 'test_bot', {-2}, {3}, 10, {5})
        first = event('done', target='test_bot')
        duplicate = event('done', mid=2, target='test_bot')
        second = event('done', mid=3, target='test_bot')
        second.get_reply_message.return_value.id = 12
        with patch.object(listener.asyncio, 'sleep', new_callable=AsyncMock) as sleep:
            self.assertTrue(asyncio.run(handler(first)))
            self.assertFalse(asyncio.run(handler(duplicate)))
            self.assertTrue(asyncio.run(handler(second)))
            sleep.assert_awaited_once()
        self.assertCountEqual([m['reply_to_message']['message_id'] for m in self.messages()], [11, 12])

    def photo_event(self, text='', target='test_bot', data=b'\xff\xd8\xfffixture\xff\xd9'):
        obj = event(text, target=target)
        obj.message.photo = Obj(id=44)
        obj.message.download_media = AsyncMock(side_effect=lambda file: file.write(data))
        return obj

    def test_photo_reply_and_dedup(self):
        obj = self.photo_event()
        self.assertTrue(asyncio.run(self.handle(obj)))
        self.assertFalse(asyncio.run(self.handle(obj)))
        obj.message.download_media.assert_awaited_once()
        msg, = self.messages()
        self.assertIn('사진 첨부', msg['text'])
        inbox = self.db.parent / 'inbox'
        with listener.peer_photo(self.db, msg, inbox) as paths:
            self.assertEqual(list(inbox.iterdir()), paths)
            self.assertEqual(paths[0].stat().st_mode & 0o777, 0o600)
            self.assertTrue(paths[0].read_bytes().startswith(b'\xff\xd8'))
        self.assertFalse(list(inbox.iterdir()))

    def test_retired_photo_skips_download(self):
        obj = self.photo_event()
        uid = listener.make_update_id(obj.chat_id, obj.message.id)
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("INSERT INTO retired VALUES ('inbound','',?)", (uid,))
            db.commit()
        self.assertFalse(asyncio.run(self.handle(obj)))
        obj.message.download_media.assert_not_awaited()
        self.assertFalse(self.messages())
        self.assertFalse((self.db.parent / 'inbox').exists())

    def test_photo_mention_and_scope(self):
        for obj in (self.photo_event(target=None), self.photo_event(target='other_bot'),
                    self.photo_event('@test_bot [relay:end]')):
            self.assertFalse(asyncio.run(self.handle(obj)))
            obj.message.download_media.assert_not_called()
        self.assertTrue(asyncio.run(self.handle(self.photo_event('@test_bot', target=None))))
        msg, = self.messages()
        self.assertIn('@test_bot', msg['text'])
        self.assertIn('_peer_photo', msg)
        with self.assertRaises(ValueError):
            with listener.peer_photo(self.db, dict(msg, _peer_photo='../queue.db'), self.db.parent):
                self.fail()

    def test_invalid_photo_falls_back_to_text(self):
        with patch.object(listener, 'PHOTO_LIMIT', 5):
            self.assertTrue(asyncio.run(self.handle(self.photo_event('@test_bot 내용'))))
        msg, = self.messages()
        self.assertNotIn('_peer_photo', msg)
        self.assertIn('내용', msg['text'])
        self.assertIn('수신 실패', msg['text'])

    def test_missing_queue(self):
        path = self.db.with_name('missing.db')
        with self.assertRaises(sqlite3.OperationalError):
            listener.enqueue_inbound(path, {'update_id': 9})
        self.assertFalse(path.exists())
