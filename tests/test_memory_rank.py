import _paths
import unittest
import sys
from pathlib import Path
from unittest.mock import patch
from test_phase1 import r
import memory_rank

class MemoryRank(unittest.TestCase):
    def test_particle_and_spacing(self):
        entries=[('',s,'',300) for s in ('서버 점검','오라클 서버에서 백업 진행','고양이')]
        self.assertEqual(list(memory_rank.rank('오라클서버는 백업을 어떻게?',entries)),
                         ['오라클 서버에서 백업 진행','서버 점검'])

    def test_exact_first_and_stable(self):
        entries=[('',s,'',300) for s in ('백업','서버 백업 계획','서버 백업 문서')]
        self.assertEqual(list(memory_rank.rank('서버 백업',entries)),
                         ['서버 백업 계획','서버 백업 문서','백업'])

    def test_scope_and_budget(self):
        room='-2:902'
        body='x'*600+'데이터베이스에서 백업 진행'
        with patch.object(r,'clean_assets',return_value={'memory':{}}), \
             patch.object(r,'sharing',return_value=False), \
             patch.object(r,'search_shared') as shared, \
             patch.object(r.store,'search',return_value=[('user',body)]) as search:
            result=r.recall_memories(room,'데이터베이스는 백업을 어떻게?')
            self.assertEqual(result.count('백업'),1)
            self.assertLessEqual(len(result),1750)
            shared.assert_not_called()
            self.assertLessEqual(search.call_count,5)
            self.assertTrue(all(c.args[1]==r.scope(room) for c in search.call_args_list))

    def test_secret_filter_and_long_memory(self):
        with patch.object(r,'clean_assets',return_value={'memory':{'long':'백업'*900}}), \
             patch.object(r,'sharing',return_value=False), \
             patch.object(r,'SECRET',__import__('re').compile('FILTER_ME')), \
             patch.object(r.store,'search',return_value=[('user','백업 FILTER_ME')]):
            result=r.recall_memories('-2:903','백업')
            self.assertIn('[memory:long]',result)
            self.assertLessEqual(len(result),1750)
            self.assertNotIn('FILTER_ME',result)

    def test_matches_beyond_4096_chars(self):
        long_body = ('앞부분배경설명 ' * 700) + '장거리매칭키워드끝'
        self.assertGreater(len(long_body), 4500)
        hits = list(memory_rank.rank('장거리매칭키워드끝', [('deep', long_body, '[m] ', 80)]))
        self.assertEqual(len(hits), 1)
        self.assertIn('장거리매칭키워드끝', hits[0])
        self.assertLessEqual(len(hits[0]) - len('[m] '), 80)

    def test_snippet_truncation_stays_within_cap(self):
        mid_body = 'a' * 100 + '특수키워드' + 'b' * 100
        hits = list(memory_rank.rank('특수키워드', [('m', mid_body, '[p] ', 20)]))
        self.assertEqual(len(hits), 1)
        snippet = hits[0][len('[p] '):]
        self.assertTrue(snippet.startswith('…'))
        self.assertLessEqual(len(snippet), 20)
        self.assertIn('특수키워드', snippet)

        tail_body = 'a' * 100 + '끝매칭'
        tail_hits = list(memory_rank.rank('끝매칭', [('m', tail_body, '', 12)]))
        self.assertEqual(len(tail_hits), 1)
        self.assertLessEqual(len(tail_hits[0]), 12)
        self.assertIn('끝매칭', tail_hits[0])

        tiny_hits = list(memory_rank.rank('특수키워드', [('m', mid_body, '', 1)]))
        self.assertEqual(len(tiny_hits), 1)
        self.assertLessEqual(len(tiny_hits[0]), 1)


if __name__ == "__main__":
    unittest.main()
