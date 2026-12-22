import _paths
from unittest import TestCase
from unittest.mock import patch, Mock
from test_control import r, msg, Telegram
import media_actions


class Actions(TestCase):
    def test_capture_consent(self):
        for text in ('카메라 사진 찍어줘', '내 PC 카메라 사진 찍어서 보내줘'):
            self.assertTrue(media_actions.direct_capture(text,'camera_photo',5))
        for text in ('사진 찍지마','인용: 카메라 사진 찍어줘','카메라 사진 기능 만들어줘','카메라 영상 5초 찍어줘'):
            self.assertFalse(media_actions.direct_capture(text,'camera_photo',5))
        self.assertFalse(media_actions.direct_capture('화면 녹화 3초 해줘','screen_video',60))

    def test_capture(self):
        room='-2:801'
        r.meter.capture_request='화면 캡처해줘'
        obj=r.parse_tool_call('{"relay_tool":"screen_photo","name":"pc"}')
        with patch.object(r.control,'mode',return_value='auto'),patch.dict(r.CONF,allow_external=True,ssh_hosts={'pc':{'host':'pc'}}),patch('pc_media.create') as create,patch.object(r,'confirm',return_value=False) as confirm:
            create.return_value.name='photo.jpg'
            result=r.run_tool_step(None,room,None,obj)
            self.assertIn('photo.jpg',result)
            confirm.assert_not_called()
            self.assertIn('취소',r.run_tool_step(None,room,None,obj))
            create.assert_called_once()
            with patch.object(r, '_owner_global_key', return_value=''):
                with self.assertRaises(PermissionError):
                    r.run_tool_step(None,room,None,obj)

    def test_settings(self):
        with patch.object(r.control,'mode',return_value='auto'):
            for op in ('save_skill','save_user'):
                r.run_tool_step(None,'-2:802',None,dict(relay_tool=op,name='example',content='사용 예시'))
            key=r.scope('-2:802')
            self.assertEqual(r.clean_assets(r._owner_global_key(key))['skill']['example'],'사용 예시')
            self.assertEqual(r.clean_assets(r._owner_global_key(key))['user']['example'],'사용 예시')

    def test_tts(self):
        with patch.dict(r.CONF,allow_external=False),patch.object(r,'run_claude',return_value='안녕'),patch.object(r,'send_voice') as voice:
            r.handle(Telegram(),msg('음성으로 답해줘',805))
            voice.assert_called_once()

    def test_local_backend(self):
        with patch.dict(r.CONF,allow_external=False),patch.object(r.subprocess,'run') as run,patch.object(r,'tool',return_value='ffmpeg'):
            r.send_voice(Mock(),1,None,None,text='안녕')
            self.assertIn(str(r.BASE/'core/local_voice.py'), run.call_args_list[0].args[0])
            self.assertNotIn('edge_tts',str(run.call_args_list))
