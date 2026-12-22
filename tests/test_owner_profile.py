import _paths
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from test_control import r

class OwnerProfile(unittest.TestCase):
    def setUp(self):
        d=tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.data=Path(d.name)
        self.enterContext(patch.object(r,'DATA',self.data))
        self.enterContext(patch.object(r,'clean_assets',side_effect=lambda k:dict(memory={},user={},skill={})))
        self.enterContext(patch.object(r,'common_note',return_value=''))
        self.key=r.scope('-2:9183')
        self.root=self.data/'assets'/r._owner_global_key(self.key)
        self.mem=self.root/'memories'
        self.mem.mkdir(parents=True)
        for name in ['SOUL','USER','MEMORY']:
            (self.mem/(name+'.md')).write_text(name+'-fixture')
        for name in ['obsidian','other-skill']:
            folder=self.root/'skills'/name
            folder.mkdir(parents=True)
            (folder/'SKILL.md').write_text(name+'-body')

    def test_all_engines_and_refresh(self):
        hashes=set()
        for engine in ['codex','claude','gemini','agy']:
            route={'engine':engine}
            note,dyn=r._owner_note('base',self.key,'옵시디언 정리','-2:9183',route)
            for name in ['SOUL','USER','MEMORY']:
                self.assertEqual(note.count(name+'-fixture'),1)
            self.assertIn('obsidian-body',dyn)
            self.assertIn('other-skill',note)
            self.assertNotIn('other-skill-body',note)
            hashes.add(route['_base_note_hash'])
        self.assertEqual(len(hashes),1)
        (self.mem/'USER.md').write_text('changed style')
        note,dyn=r._owner_note('base',self.key,'hi','-2:9183',route)
        self.assertNotIn(route['_base_note_hash'],hashes)
        self.assertIn('changed style',note)
        self.assertNotIn('obsidian-body',dyn)

    def test_no_owner_profile_in_shared_scope(self):
        self.assertNotIn('fixture',r.asset_note('-3:1:shared','옵시디언'))
        self.assertEqual(r._owner_profile(self.data/'assets'/'global:owner-stranger'),'')
