import _paths
import json
import sys
import tempfile
import unittest
from pathlib import Path
from work_card import ProgressMessages, WorkCard, label


class WorkCardHints(unittest.TestCase):
    def test_private_terminal_arguments_and_stable_hint(self):
        for command, title in [('ssh', '원격 연결'), ('ffprobe', '미디어 처리'),
                               ('journalctl', '서비스 관리'), ('wget', '네트워크 요청')]:
            with self.subTest(command=command):
                card = WorkCard(None)
                item = dict(id='private-id', type='command_execution',
                            command=command + ' private-argument')
                card.event(dict(type='item.started', item=item))
                live = card.render()
                self.assertIn(title + ' (터미널)', live)
                self.assertIn('…', live)
                self.assertNotIn('private', live)
                self.assertEqual(live.split(' · ')[-1], card.render().split(' · ')[-1])
                card.event(dict(type='item.completed', item=item))
                final = card.close('전송 완료')
                self.assertIn('도구 1회', final)
                self.assertIn('…', final)
                self.assertNotIn('· 완료', final)
                self.assertNotIn('초\n', final + '\n')
                self.assertNotIn('private', final)

    def test_recent_rows_and_fixed_labels(self):
        self.assertEqual(label('mcp__unknown__skill_view'), '스킬 확인')
        self.assertEqual(label('mcp__unknown__private'), '도구 실행')
        self.assertEqual(label('bash', 'timeout 1500 codex exec --skip-git-repo-check -s workspace-write'), '하위 작업 위임 (터미널)')
        self.assertEqual(label('bash', 'echo --skip-git-repo-check'), '터미널 실행')
        self.assertEqual(label('bash', '/usr/bin/git status'), 'Git 변경 사항 확인 (터미널)')
        card = WorkCard(None)
        for i in range(32):
            card.record(i, '파일 읽기', '완료')
        card.record(32, '파일 수정')
        final = card.close('중단')
        self.assertIn('도구 33회', final)
        self.assertIn('이전 8건 생략', final)
        self.assertEqual(final.count('파일 읽기'), 24)
        self.assertIn('파일 수정', final)
        self.assertIn('결과 미확인', final)

    def test_local_phrase_refresh_and_bad_input(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td).resolve()/'phrases.json'
            def write(prefix):
                words = [prefix + c + ' 파일을 읽는 중…' for c in '가나다라마바사']
                path.write_text(json.dumps(dict(phrases=dict(read_file=words))))
            def start():
                card = WorkCard(None, phrase_file=path)
                card.record(1, '파일 읽기')
                return card
            write('처음')
            first = start()
            self.assertIn('처음', first.render())
            write('갱신')
            self.assertIn('갱신', start().render())
            self.assertIn('처음', first.render())
            unsafe = ['비공개 ' + c + '\n다른 줄…' for c in '가나다라마바사']
            path.write_text(json.dumps(dict(phrases=dict(read_file=unsafe))))
            self.assertNotIn('비공개', start().render())
            path.write_text('malformed')
            self.assertIn('파일 읽기', start().render())
            path.write_text('X' * 150000)
            self.assertIn('파일 읽기', start().render())
            other = Path(td).resolve()/'other'
            other.mkdir()
            write('갱신')
            (other/'phrases.json').symlink_to(path)
            card = WorkCard(None, phrase_file=other/'phrases.json')
            card.record(1, '파일 읽기')
            self.assertNotIn('갱신', card.render())


class PhraseFileWiring(unittest.TestCase):
    def test_weekly_room_selects_file(self):
        from test_phase1 import r
        from unittest.mock import patch
        with patch.dict(r.CONF, job_rooms={'weekly': '-2:5'}), patch.object(r, 'OWNER', '1'):
            self.assertEqual(r._phrase_file(), r.DATA/'cron'/'-2_5_1'/'phrases.json')
        for rooms in ({}, {'weekly': '../x:5'}):
            with patch.dict(r.CONF, job_rooms=rooms):
                self.assertIsNone(r._phrase_file())


class SeparateReplies(unittest.TestCase):
    def setUp(self):
        self.sent = []
        self.stream = ProgressMessages(self.send)

    def send(self, text):
        self.sent.append(text)
        return len(self.sent)

    def message(self, ident, text, phase=None):
        self.stream.feed(dict(type='item.completed', item=dict(
            id=ident, type='agent_message', text=text, phase=phase)))

    def test_codex(self):
        self.message('a','첫 안내')
        self.stream.feed(dict(type='item.started',item=dict(type='command_execution')))
        self.assertEqual(self.sent,['첫 안내'])
        self.message('b','다음 안내','commentary')
        self.message('b','다음 안내','commentary')
        self.message('c','최종 답변')
        self.stream.abort()
        self.assertEqual(self.sent,['첫 안내','다음 안내'])

    def test_successive(self):
        self.message('a','첫 안내')
        self.message('b','다음 안내')
        self.message('c','최종 답변')
        self.assertEqual(self.sent,['첫 안내','다음 안내'])

    def test_delta(self):
        for part in ['진행',' 사항']:
            self.stream.feed(dict(delta=dict(text=part)))
        self.assertFalse(self.sent)
        self.stream.feed(dict(type='content_block_start',content_block=dict(type='tool_use')))
        self.stream.feed(dict(step_update=dict(step_type='agent_response',text_delta='두 번째')))
        self.stream.feed(dict(step_update=dict(tool_name='read')))
        self.assertEqual(self.sent,['진행 사항','두 번째'])

    def test_internal_data(self):
        for i,text in enumerate(['{"relay_tool":1}','MEDIA:/tmp/demo','[REMEMBER:test]','[TEACH:test]']):
            self.message(i,text,'commentary')
        self.message(5,'마지막 답변')
        self.stream.abort()
        self.assertFalse(self.sent)


if __name__ == '__main__':
    unittest.main()
