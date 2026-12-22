import _paths
import tempfile
import unittest
from pathlib import Path

import profile_sync
import store


class SecretReference(unittest.TestCase):
    def test_references_are_kept(self):
        for text in ('-H "Authorization: Bearer $JINA_API_KEY" "https://x"','-H "Authorization: token $GITHUB_TOKEN" \\',
                     'password: ${DB_PASSWORD}','GITHUB_TOKEN="${GITHUB_TOKEN:-}"','{"xi-api-key": api_key, "a": 1}',
                     'grep -q "^GITHUB_TOKEN=" "$env_file"',"TOKEN=$(grep '^X=' file | cut -d= -f2)",'export TOKEN="<token>"'):
            self.assertEqual(store.redact(text),text)

    def test_values_are_still_masked(self):
        for text in ('password: hunter2','token=abc123def','api_key="Zx81kdkd"','password: $ecret12','password=$Abc123',
                     'password="$ABC"tail','token: $GHTOKENx9!','비밀번호: 1234qwer','secret: mytoken99','TOKEN="${TOKEN:-abc123}"',
                     'Authorization: Bearer abcdefghijklmnopqrstuvwxyz','Authorization: token abc123def456','password: <hunter2'):
            self.assertIn('[REDACTED]',store.redact(text),text)

    def test_skill_may_name_hermes_files_but_memory_may_not(self):
        self.assertIn('.hermes/',profile_sync.validate('skill','a','see ~/.hermes/config.yaml'))
        with self.assertRaises(ValueError):profile_sync.validate('memory','a','see ~/.hermes/config.yaml')
        with tempfile.TemporaryDirectory() as d:
            for rel in ('skills/a/SKILL.md','memories/MEMORY.md'):
                p=Path(d)/rel;p.parent.mkdir(parents=True);p.write_text('~/.hermes/x')
            self.assertIn('.hermes/',store.asset(Path(d),'skills/a/SKILL.md'))
            with self.assertRaises(ValueError):store.asset(Path(d),'memories/MEMORY.md')


if __name__=='__main__':unittest.main()
