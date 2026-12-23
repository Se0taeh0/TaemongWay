import _paths
import json
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from test_phase2 import Telegram,r


class SharedContext(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(r.CONF,share_rooms=[],share_all_topics=True,excluded_share_topics=['8001','8002']))
        with r._db_lock,r.DB:
            for t in ('shared_work','shared','shared_fts','versions','sessions'):r.DB.execute('delete from '+t)

    def put(self,topic,q,a,engine='claude'):
        r.record_shared_work(f'-2:{topic}',{'engine':engine,'model':'m'},q,a)

    def test_new_topic_shares_question_and_answer(self):
        self.put(7001,'질문하나','답하나','agy')
        out=r.shared_turns('-2:7002')
        self.assertIn('질문하나',out);self.assertIn('답하나',out)
        self.assertFalse(r.shared_turns('-2:7001'))

    def test_exclusions_and_idle_rooms(self):
        self.put(8001,'제외질문','제외답')
        self.assertFalse(r.sharing('-2:8002'));self.assertFalse(r.sharing('-2:0'))
        self.assertFalse(r.shared_turns('-2:7002'));self.assertFalse(r.shared_turns('-2:8001'))
        self.put(7001,'질문','답')
        self.assertFalse(r.handoff_store.recent_turns(r,'-2:7002',now=time.time()+3700))

    def test_limit_and_unseen_only(self):
        for i in range(5):self.put(7001,f'질문{i} '+'가'*900,'나'*900)
        out=r.shared_turns('-2:7002')
        self.assertLessEqual(len(out),3000);self.assertIn('질문4',out);self.assertNotIn('질문0',out)
        key=r.scope('-2:7002');sid='11111111-1111-1111-1111-111111111111'
        _,seen=r._dedup_session_ctx(key,sid,[('handoff',out)])
        r.kv_set(f'ctxhash:{key}:{sid}',json.dumps(seen))
        self.assertEqual(r._dedup_session_ctx(key,sid,[('handoff',r.shared_turns('-2:7002'))])[0],'')
        self.put(7001,'새질문','새답')
        fresh=r._dedup_session_ctx(key,sid,[('handoff',r.shared_turns('-2:7002'))])[0]
        self.assertIn('새질문',fresh);self.assertNotIn('질문4',fresh)

    def test_multi_room_diversity_and_keyword_related_turns(self):
        # Room 7001 talked about 공동저자 earlier, then Slack later;
        # Room 7004 sent 4 rapid messages afterwards.
        self.put(7001, '이 논문 몇 저자야?', '총 8명 중 4저자(공동저자)야.', 'agy')
        self.put(7001, '슬랙 읽음 표시가 안돼', '브라우저 사이트 데이터를 지워봐.', 'agy')
        for i in range(4):
            self.put(7004, f'터틀봇 배터리 질문 {i}', f'배터리 분리 답변 {i}', 'codex')
        # 1. recent_turns MUST include BOTH 7004 and 7001 (one chatty room cannot crowd out others)
        recent = r.shared_turns('-2:7002')
        self.assertIn('7004', recent)
        self.assertIn('7001', recent)
        # 2. related_turns MUST surface 7001's earlier '공동저자' turn when asked in 7002!
        rel = r.shared_related_turns('-2:7002', '따로 공동저자 안한거면 알고 한 거 아님?')
        self.assertIn('4저자(공동저자)', rel)
        self.assertFalse(r.shared_related_turns('-2:7001', '따로 공동저자 안한거면 알고 한 거 아님?'))

    def owner_files(self):
        root=r.DATA/'assets'/('global:owner-'+r.OWNER)
        for rel,text in (('memories/SOUL.md','soul'),('skills/guide/SKILL.md','---\nname: guide\n---\n긴 안내')):
            p=root/rel;p.parent.mkdir(parents=True,exist_ok=True);p.write_text(text);self.addCleanup(p.unlink)
        return root

    def test_memory_body_always_present(self):
        self.owner_files()
        r.save_asset(r.scope('-2:7001'),'memory','no_ai_name','커밋에 인공지능 이름 금지')
        for engine in ('codex','claude','agy'):
            note,_=r._owner_note('base',r.scope('-2:7002'),'점심 뭐 먹지','-2:7002',{'engine':engine})
            self.assertIn('커밋에 인공지능 이름 금지',note)

    def test_skill_saved_where_it_is_read(self):
        root=self.owner_files()
        r.save_asset(r.scope('-2:7001'),'skill','fresh-skill','새 절차')
        new=root/'skills/fresh-skill/SKILL.md';self.addCleanup(new.unlink)
        self.assertIn('새 절차',new.read_text());self.assertIn('name: fresh-skill',new.read_text())
        self.assertIn('fresh-skill',r.asset_note(r.scope('-2:7002'),'안녕'))
        r.save_asset(r.scope('-2:7001'),'skill','guide','짧은 추가')
        text=(root/'skills/guide/SKILL.md').read_text()
        self.assertIn('긴 안내',text);self.assertIn('짧은 추가',text)
        self.assertEqual(len(list((r.DATA/'skill-history/guide').iterdir())),1)
        with self.assertRaises(ValueError):r.save_asset(r.scope('-2:7001'),'skill','../x','y')

    def test_model_switch_keeps_conversation(self):
        t=Telegram();room='-2:7003';key=r.scope(room);got=[]
        for i in range(12):
            r.store.record(r.DATA,key,'user',f'옛질문{i} '+'가'*400);r.store.record(r.DATA,key,'assistant',f'옛답{i} '+'나'*400)
        def run(rm,prompt,route,note,*a):
            got.append((route['engine'],prompt));route['_result']='22222222-2222-2222-2222-222222222222';return '응답'
        m={'chat':{'id':-2,'type':'supergroup'},'from':{'id':int(r.OWNER)},'message_id':9,'message_thread_id':7003,'is_topic_message':True}
        with patch.dict(r.CONF,ephemeral_shared_rooms=False,history_chars=3200,switch_history_chars=24000,input_chars=12000,fast_chat_route=None), \
             patch.object(r,'run_claude',side_effect=run),patch.object(r,'run_codex',side_effect=run),patch.object(r,'run_agy',side_effect=run):
            for engine in ('claude','codex','agy'):
                r.kv_set('model:'+key,json.dumps({'engine':engine,'model':'m'}))
                r.handle(t,dict(m,text=f'{engine}에게 이어서 부탁할게'))
        self.assertEqual([e for e,_ in got],['claude','codex','agy'])
        for _,prompt in got:self.assertIn('옛질문0',prompt)
        self.assertIn('claude에게',got[1][1])


if __name__=='__main__':unittest.main()
