import _paths
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_control import r


class ProfileSync(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.data = Path(folder.name)
        change = patch.object(r,'DATA',self.data)
        change.start()
        self.addCleanup(change.stop)
        self.room = '-2:9183'
        self.key = r.scope(self.room)
        self.global_key = r._owner_global_key(self.key)
        self.root = self.data/'profiles'/self.key
        with r._db_lock,r.DB:
            for k in [self.key,self.global_key]:
                r.DB.execute('delete from versions where room=?',(k,))
                if r.DB.execute("select 1 from sqlite_master where name='profile_files'").fetchone():
                    r.DB.execute('delete from profile_files where room=?',(k,))

    def test_round_trip(self):
        r.clean_assets(self.key,'memory','plan','푸른 산')
        r.clean_assets(self.key,'skill','hike','처음\n두번째')
        r.clean_assets(self.global_key,'user','style','짧게')
        paths = [self.root/'MEMORY.md',self.root/'skills/hike/SKILL.md',
                 self.root.parent/self.global_key/'USER.md']
        for p,old,new in zip(paths,['푸른 산','두번째','짧게'],['높은 산','마지막','간결하게']):
            self.assertEqual(p.stat().st_mode & 0o777,0o600)
            p.write_text(p.read_text().replace(old,new))
        static,dynamic = r._asset_notes_split(self.key,'/skill hike')
        self.assertIn('마지막',dynamic)
        self.assertIn('간결하게',static)
        self.assertIn('높은 산',r.recall_memories(self.room,''))
        self.assertIn('간결하게',r.recall_memories(self.room,''))
        self.assertNotIn('높은 산',r.recall_memories('-2:9184',''))
        r.clean_assets(self.key,'memory','plan','바다')
        self.assertIn('바다',paths[0].read_text())
        self.assertNotIn('높은 산',paths[0].read_text())

    def test_import_only_existing_skill(self):
        p = self.root/'skills/hello/SKILL.md'
        p.parent.mkdir(parents=True)
        p.write_text('기존 원문')
        self.assertEqual(r.clean_assets(self.key)['skill']['hello'],'기존 원문')
        r.clean_assets(self.key,'skill','hello','신규 버전')
        self.assertEqual(p.read_text(),'기존 원문')
        self.assertEqual(r.clean_assets(self.key)['skill']['hello'],'신규 버전')

    def test_symlink_hardlink_and_policy(self):
        self.root.mkdir(parents=True)
        target = self.data/'fixture'
        target.write_text('should stay outside')
        link = self.root/'MEMORY.md'
        link.symlink_to(target)
        self.assertFalse(r.clean_assets(self.key)['memory'])
        link.unlink()
        os.link(target,link)
        with self.assertRaises(ValueError):
            r.clean_assets(self.key,'memory','note','안녕')
        self.assertEqual(target.read_text(),'should stay outside')
        link.unlink()
        link.write_text('<!-- relay:policy_x -->\n임의 설정')
        self.assertNotIn('policy_x',r.clean_assets(self.key)['memory'])
        with self.assertRaises(ValueError):
            r.clean_assets('-2:1:shared','user','name','선호')

    def test_private(self):
        for text in ['foo@example.org','학번: 1234','<!-- relay:policy_x -->']:
            with self.assertRaises(ValueError):
                r.clean_assets(self.key,'memory','a',text)
        r.clean_assets(self.key,'memory','a','password=fixture')
        self.assertNotIn('fixture',(self.root/'MEMORY.md').read_text())
