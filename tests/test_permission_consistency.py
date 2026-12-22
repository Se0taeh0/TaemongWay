import _paths
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from test_phase1 import r


class RoutePermissions(unittest.TestCase):
    room = '-2:71'

    def check_restricted(self, mode, route, tools='', web=False):
        with patch.object(r.control, 'explicit_mode', return_value=mode), patch.dict(r.CONF, agy_skip_permissions=True):
            self.assertEqual(r.claude_tools(self.room, route), tools)
            self.assertFalse(r._agy_unrestricted(self.room, route))
            for resume in (False, True):
                flags = r.codex_flags(self.room, resume, route)
                self.assertIn('sandbox_mode="read-only"', flags)
                self.assertIn('features.shell_tool=false', flags)
                self.assertIn('web_search="live"' if web else 'web_search="disabled"', flags)

    def test_restricted_routes(self):
        for route in ({'_fast_chat': True}, {'scheduled': True}):
            self.check_restricted('develop', route)
        self.check_restricted('develop', {'ephemeral_guest': True}, 'WebSearch,WebFetch', True)

    @unittest.skip('모드 기능 삭제(2026-12-19, 소유자 지시): 하위 작업도 부모와 같은 전체 권한')
    def test_delegate_never_elevates_mode(self):
        for route in ({}, {'_delegate_depth': 1}):
            self.check_restricted('chat', route)
            self.check_restricted('verify', route, 'Read,Glob,Grep')
            self.check_restricted('design', route, 'WebSearch,WebFetch', True)
            self.check_restricted('research', route, 'Read,Glob,Grep,WebSearch,WebFetch', True)

    def test_relay_path_cannot_bypass(self):
        with patch.object(r, 'delegate_task') as delegate:
            for key in ('scheduled', '_fast_chat', 'ephemeral_guest'):
                _, meta = r._exec_tool_step(None, self.room, None, {'relay_tool':'delegate'}, {key:True})
                self.assertEqual(meta['status'], 'denied')
            delegate.assert_not_called()

    def test_explicit_development(self):
        with patch.object(r.control, 'explicit_mode', return_value='develop'):
            self.assertIn('Bash', r.claude_tools(self.room, {}))
            self.assertIn('features.shell_tool=true', r.codex_flags(self.room))


if __name__ == "__main__":
    unittest.main()
