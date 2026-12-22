"""Metering fixtures only. No account, provider or session data needed."""
import _paths
import json
import os
import subprocess
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from test_phase1 import r, root


SID='44444444-1111-2222-3333-444444444444'


class UsageNormalization(unittest.TestCase):
    def test_resumed_exec_charges_one_turn_including_tools(self):
        home=root/'counter-codex'
        folder=home/'sessions/2026/12/01'
        folder.mkdir(parents=True,exist_ok=True)
        path=folder/f'rollout-fixture-{SID}.jsonl'
        def event(kind,**kw):
            return json.dumps(dict(type='event_msg',payload=dict(type=kind,**kw)))+'\n'
        def counter(n):
            return dict(input_tokens=50*n,output_tokens=4*n,cached_input_tokens=10*n)
        path.write_text(event('token_count',info=dict(total_token_usage=counter(1))))
        job=r.control.Job(('fixture',1))
        cb=r._stream_cb(None,'-2:1000',None,job=job,max_tok=110)
        def run(cmd,**kw):
            self.assertIn('resume',cmd)
            Path(cmd[cmd.index('-o')+1]).write_text('done')
            with path.open('a') as f:
                f.write(event('task_started'))
                for n in (2,3):
                    f.write(event('token_count',info=dict(total_token_usage=counter(n),last_token_usage=counter(1))))
            os.utime(path,(r.time.time()+2,)*2)
            terminal=json.dumps(dict(type='turn.completed',usage=counter(3)))+'\n'
            stream=json.dumps(dict(type='thread.started',thread_id=SID))+'\n'+terminal*2
            kw['on_chunk'](stream)
            return subprocess.CompletedProcess(cmd,0,stream,'')
        with patch.object(r,'_codex_env',return_value={'CODEX_HOME':str(home)}), \
             patch.object(r.control,'run',side_effect=run), patch.object(r,'measure') as measure, \
             patch.dict(r.CONF,auto_compact=True):
            route=dict(model='fixture',_lane=('a','b'),_resume=SID)
            self.assertEqual(r.run_codex('-2:1000','q',route,'',on_chunk=cb),'done')
            measure.assert_called_once_with('codex','fixture',counter(2),context_size=54)
            self.assertFalse(job.stop.is_set())
            self.assertIsNone(r.meter.turn_base_usage)

    def test_no_subtraction_without_matching_metadata(self):
        reported=dict(input_tokens=100,output_tokens=8)
        before=dict(total_token_usage=dict(input_tokens=50,output_tokens=4))
        after=dict(total_token_usage=reported)
        for old,new in (({},after),(before,{}),(before,before),
                        (before,dict(after,last_token_usage=reported)),
                        (dict(total_token_usage=dict(input_tokens=120,output_tokens=3)),after)):
            self.assertEqual(r._codex_turn_usage(reported,old,new),reported)

    def test_agy_cache_classification_and_counter_reset(self):
        raw=dict(input_tokens=70,output_tokens=5,cache_read_tokens=20)
        for total,count in ((75,70),(95,90),(None,90)):
            sample=dict(raw,total_tokens=total)
            self.assertEqual(r._usage_counts(r._delta_usage(sample,None)),(count,5))
        self.assertEqual(r._usage_counts(r._delta_usage(raw,dict(input_tokens=100,output_tokens=3))),(90,5))

    def test_agy_exited_process_still_has_prior_totals(self):
        prior=dict(input_tokens=70,output_tokens=5,cache_read_tokens=20)
        sess=dict(usage=prior,proc=Mock(),sid=SID)
        sess['proc'].poll.return_value=0
        result=dict(conversation_id=SID,status='SUCCESS',response='ok',
                    usage=dict(input_tokens=150,output_tokens=10,cache_read_tokens=40))
        output=subprocess.CompletedProcess([],0,json.dumps(dict(event='result',result=result)),'')
        with patch.object(r.control,'managed',True),patch.dict(r.CONF,agy_warm_pool=True), \
             patch.object(r,'_agy_take_session',return_value=sess),patch.object(r,'_kill_proc_bg'), \
             patch.object(r,'_agy_send_turn',return_value=(output,True)),patch.object(r,'measure') as measure, \
             patch.dict(r._agy_counter_totals,clear=True):
            rt=dict(engine='agy',model='gemini-4-neon-high',_lane=('a','b'),_resume=SID)
            self.assertEqual(r.run_agy('-2:1001','q',rt,'note'),'ok')
            self.assertEqual(r._usage_counts(measure.call_args.args[2]),(100,5))

    def test_agy_resumed_counter_requires_matching_steps(self):
        old=dict(input_tokens=70,output_tokens=5)
        cur=dict(input_tokens=210,output_tokens=15)
        with patch.dict(r._agy_counter_totals,clear=True):
            for steps,expected in (([old,old],(140,10)),([cur],(210,15)),([],(210,15))):
                r._agy_turn_usage('fixture','gemini',None,SID,old,None,[])
                delta=r._agy_turn_usage('fixture','gemini',SID,SID,cur,None,steps)
                self.assertEqual(r._usage_counts(delta),expected)

    def test_gemini_api_cache_is_subset_of_prompt(self):
        data=dict(candidates=[dict(content=dict(parts=[dict(text='ok')]))],
                  usageMetadata=dict(promptTokenCount=100,candidatesTokenCount=10,cachedContentTokenCount=60))
        with patch.dict(os.environ,GEMINI_API_KEY='fixture'),patch.object(r.urllib.request,'urlopen') as urlopen, \
             patch.object(r,'measure') as measure:
            urlopen.return_value.__enter__.return_value.read.return_value=json.dumps(data).encode()
            self.assertEqual(r.run_gemini('-2:1000','q',dict(model='gemini-test'),'note'),'ok')
            measure.assert_called_once_with('gemini','gemini-test',dict(input_tokens=100,output_tokens=10,cached_input_tokens=60))
