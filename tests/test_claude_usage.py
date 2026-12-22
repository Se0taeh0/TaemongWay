import _paths
import datetime, json, sqlite3, subprocess, sys, tempfile, unittest
from pathlib import Path
import quota_sync as q, quota_view as v

TEXT='''You are currently using your subscription to power your Claude Code usage

Current session: 7% used · 27m of 5h · resets Dec 17, 8:50pm (Asia/Seoul)
Current week (all models): 1% used · day 1 of 7 · resets Dec 24, 2pm (Asia/Seoul)
'''
NOW=datetime.datetime(2026,12,17,16,20,tzinfo=q.KST).timestamp()


class ClaudeUsage(unittest.TestCase):
    def test_parse(self):
        w=q.parse_claude_usage(TEXT,NOW)
        self.assertEqual((w['five_hour']['remaining_pct'],w['weekly']['remaining_pct']),(93,99))
        self.assertEqual(w['five_hour']['reset_at'],datetime.datetime(2026,12,17,20,50,tzinfo=q.KST).timestamp())
        self.assertEqual(w['weekly']['reset_at'],datetime.datetime(2026,12,24,14,tzinfo=q.KST).timestamp())
        self.assertEqual(q.parse_claude_usage('Not logged in',NOW),{})

    def test_year_rollover(self):
        now=datetime.datetime(2026,12,30,12,tzinfo=q.KST).timestamp()
        w=q.parse_claude_usage('Current week (all models): 5% used · resets Jan 3, 2pm (Asia/Seoul)',now)
        self.assertEqual(w['weekly']['reset_at'],datetime.datetime(2027,1,3,14,tzinfo=q.KST).timestamp())

    def test_sync_and_display(self):
        with tempfile.TemporaryDirectory() as d:
            d=Path(d);login=d/'login'/'A';login.mkdir(parents=True)
            with sqlite3.connect(d/'state.db') as db:
                db.execute('create table usage(day,model,room,ts,inputs,outputs,account)')
            conf={'quota_providers':['claude']};calls=[]
            def run(cmd,**kw):
                calls.append(kw['env']['CLAUDE_CONFIG_DIR'])
                return subprocess.CompletedProcess(cmd,0,'Current session: 7% used\n','')
            self.assertEqual(q.sync(d,conf,'A',run),{})
            self.assertEqual(calls,[])
            (login/'.credentials.json').write_text('{}')
            self.assertEqual(q.sync(d,conf,'A',run)['claude']['source'],'claude_cli')
            self.assertEqual(calls,[str(login)])
            self.assertIn('5시간 93%',v.format_quota(d,conf,'claude','A',q.KST))

    def test_models_hidden(self):
        out=v.format_usage('A',[('claude:opus',10,5),('codex:x',1,1)],[],False)
        self.assertIn('총 17 토큰',out)
        self.assertNotIn('claude:opus',out);self.assertNotIn('모델별',out)


if __name__=='__main__':unittest.main()
