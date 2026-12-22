import _paths
import json
import unittest
from unittest.mock import patch

from test_control import msg
from test_phase2 import Telegram, r


class ToolReuse(unittest.TestCase):
    def setUp(self):
        self.tg = Telegram()
        self.topic = 9863
        self.room = f'-2:{self.topic}'
        r.handle(self.tg, msg('/mode 개발', self.topic))
        self.key = r.scope(self.room)
        self.check = {'relay_tool': 'check', 'name': 'demo.py'}
        self.write('x = 1')

    def write(self, text):
        with r.edits.directory(r, self.key) as d:
            stamp = r.edits.read(d, 'demo.py')[1]
            r.edits.replace(d, 'demo.py', stamp, text.encode())

    def ask(self, *steps):
        prompts = []
        def model(room, prompt, route, note):
            prompts.append(prompt)
            step = steps[len(prompts)-1] if len(prompts) <= len(steps) else None
            if callable(step):
                step = step()
            return json.dumps(step) if step else '최종 답변'
        with patch.object(r, 'run_claude', side_effect=model):
            r.handle(self.tg, msg('파일 검증 작업', self.topic))
        return prompts

    def test_successful_check_reused_only_for_unchanged_file_in_one_request(self):
        def change():
            self.write('x = 2')
            return self.check
        with patch.object(r.edits.ast, 'parse', wraps=r.edits.ast.parse) as parse:
            prompts = self.ask(self.check, self.check, change)
            self.assertEqual(len(prompts), 4)
            self.assertEqual(parse.call_count, 2)
            self.assertIn('재사용', prompts[2])
            self.ask(self.check)
            self.assertEqual(parse.call_count, 3)


    def test_duplicate_delegate_does_not_spend_second_slot(self):
        one = dict(relay_tool='delegate', name='auto', content='코드 조회')
        two = dict(one, content='다른 파일 조사')
        with patch.object(r, 'run_codex', return_value='분석 결과') as child:
            prompts = self.ask(one, one, two)
        self.assertEqual(len(prompts), 4)
        self.assertEqual(child.call_count, 2)
        self.assertIn('다른 파일 조사', child.call_args.args[1])
        self.assertIn('재사용', prompts[2])
        self.assertNotIn('상한', prompts[3])


    def test_repeated_inspect_gets_one_reminder_then_loop_stops(self):
        read = dict(self.check, relay_tool='inspect')
        prompts = self.ask(*([read] * 8))
        self.assertEqual(len(prompts), 3)
        self.assertIn('반복', prompts[-1])
        self.assertEqual(prompts[-1].count('x = 1'), 1)
        self.assertIn('반복', str(self.tg.events))
        self.assertNotIn('최종 답변', str(self.tg.events))

    def test_count_only_new_truncated_results(self):
        read = dict(self.check, relay_tool='inspect')
        r.kv_set('tool_cuts:'+self.key,'')
        with patch.object(r.meter, 'tool_truncations', 0, create=True):
            self.write('x' * 1800)
            self.ask(read)
            self.assertEqual(r.meter.tool_truncations, 0)
            self.write('x' * 1801)
            prompts = self.ask(read, read)
            self.assertIn('중략', prompts[1])
            self.assertIn('재사용', prompts[2])
            self.assertEqual(r.meter.tool_truncations, 1)
            self.assertIn('잘림 1회', r._room_usage(self.room))

    def test_history_only_marks_missing_result_content(self):
        meta = {}
        r._tool_history('old' * 50, 'call' * 50, 'ok', 40, meta)
        self.assertFalse(meta.get('output_truncated'))
        r._tool_history('', 'call', 'z' * 50, 40, meta)
        self.assertTrue(meta['output_truncated'])

    def test_codex_count_requires_unique_explicit_tool_metadata(self):
        item = dict(id='a', type='command_execution', aggregated_output='... truncated ...' * 5000)
        seen = set()
        with patch.object(r.meter, 'tool_truncations', 0, create=True):
            r._count_codex_truncation(dict(type='item.completed', item=item), seen)
            item['output_truncated'] = True
            r._count_codex_truncation(dict(type='item.updated', item=item), seen)
            self.assertEqual(r.meter.tool_truncations, 0)
            for _ in range(2):
                r._count_codex_truncation(dict(type='item.completed', item=item), seen)
            self.assertEqual(r.meter.tool_truncations, 1)

    def test_invalid_changed_file_is_never_reported_as_passing(self):
        def break_file():
            self.write('x = (')
            return self.check
        prompts = self.ask(self.check, break_file)
        self.assertIn('구문 오류', prompts[-1])
        self.assertNotIn('재사용', prompts[-1])


    def test_codex_parallel_work_on_fresh_and_resumed_calls(self):
        for resume in (False, True):
            flags = r.codex_flags(self.room, resume, {'engine': 'codex'})
            self.assertNotIn('agents.max_threads=1', flags)
            self.assertIn(('--enable', 'multi_agent'), list(zip(flags, flags[1:])))
            self.assertIn('agents.max_depth=1', flags)
            self.assertIn('tool_output_token_limit=4096', flags)
        note = r.system_note(-2, self.topic, dict(engine='codex', name='test'), 'auto')
        self.assertIn('병렬', note)
        self.assertIn('요청한 수', note)

    def test_no_parallel_agents_for_nested_or_restricted_calls(self):
        for flag in ('scheduled', '_fast_chat', 'ephemeral_guest', '_delegate_depth'):
            flags = r.codex_flags(self.room, route={flag: True})
            self.assertIn(('--disable', 'multi_agent'), list(zip(flags, flags[1:])))
        with patch.object(r.control, 'mode', return_value='chat'):
            flags = r.codex_flags(self.room)
            self.assertIn(('--disable', 'multi_agent'), list(zip(flags, flags[1:])))

    def test_coding_guidance_for_native_tools(self):
        for engine in ('codex', 'claude', 'agy'):
            route = dict(engine=engine, name='test')
            note = r.system_note(-2, self.topic, route, 'auto')
            self.assertIn('변경 범위', note)
            self.assertIn('중복 위임', note)
            self.assertNotIn('중복 위임', r.system_note(-2, self.topic, route, 'chat'))


    def test_changed_file_invalidates_prior_analysis(self):
        task = dict(relay_tool='delegate', name='auto', content='파일 분석')
        def change():
            self.write('x = 3')
            return self.check
        with patch.object(r, 'run_codex', return_value='파일 분석') as child:
            self.ask(self.check, task, change, task)
            self.assertEqual(child.call_count, 2)

    def test_cached_check_cannot_bypass_permissions(self):
        def restrict():
            _mp = patch.object(r.control, 'mode', return_value='research'); _mp.start(); self.addCleanup(_mp.stop)
            return self.check
        prompts = self.ask(self.check, restrict)
        self.assertIn('거부', prompts[-1])
        self.assertNotIn('재사용', prompts[-1])


if __name__ == '__main__':
    unittest.main()
