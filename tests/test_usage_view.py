import _paths
import sys
from pathlib import Path
import unittest

from quota_view import format_usage


class UsageViewTest(unittest.TestCase):
    def test_counts(self):
        rows = [('small', 10, 15), ('big', 12500, 2400)]
        summary = format_usage('A', rows, [], True)
        self.assertIn('총 14,925 토큰', summary)
        self.assertIn('입력 12,510 · 출력 2,415', summary)
        self.assertNotIn('big', summary)
        self.assertNotIn('small', summary)
        self.assertNotIn('입력 12,500', summary)
        self.assertIn('작업 종료 후', summary)

    def test_quota(self):
        summary = format_usage('B', [], [
            'claude 실제 구독 잔량 (최근 세션 기준) · 5시간 94% (초기화 2030-01-02 09:30 KST) · 주간 89% (초기화 경과)',
            'codex 구독 잔량/초기화 미확인',
            'agy 자체 추정 잔량 75% (실제 구독 잔량 아님) · 초기화 미확인',
        ], False)
        self.assertIn('총 0 토큰', summary)
        self.assertIn('🟠 Claude · 실제 구독 잔량 (최근 세션 기준)\n  5시간 94%', summary)
        self.assertIn('\n  주간 89%', summary)
        self.assertIn('초기화 01/02 09:30', summary)
        self.assertIn('⚪ Codex · 미확인', summary)
        self.assertIn('🔵 Gemini (AGY) · 자체 추정 잔량 75%', summary)
        self.assertNotIn('작업 종료 후', summary)


if __name__ == '__main__':
    unittest.main()
