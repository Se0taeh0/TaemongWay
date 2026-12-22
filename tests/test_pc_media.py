import _paths
import base64
import hashlib
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import pc_media as media


class MediaTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.host = {'host': 'pc', 'user': 'fixture'}

    def test_desktop_jobs(self):
        for op in media.CAPTURE:
            data = b'\xff\xd8test\xff\xd9' if op.endswith('_photo') else b'0000ftypisom'
            response = hashlib.sha256(data).hexdigest().encode() + b':' + base64.b64encode(data)
            with patch('pc_media.subprocess.run',return_value=subprocess.CompletedProcess([],0,response)) as run:
                path = media.create(op,self.host,self.root,2)
                self.assertEqual(path.read_bytes(),data)
                argv = run.call_args.args[0]
                self.assertLess(argv.index('--'),argv.index('fixture@pc'))
                script = run.call_args.kwargs['input']
                for marker in (b'@OP@',b'@TIMEOUT@',b'@ID@',b'@SECONDS@'):
                    self.assertNotIn(marker,script)
                for marker in (b'Unregister-ScheduledTask',b'LogonType Interactive',op.encode()):
                    self.assertIn(marker,script)

    def test_corrupt(self):
        with patch('pc_media.subprocess.run',return_value=subprocess.CompletedProcess([],0,b'bad:YWJj')):
            with self.assertRaises(ValueError):
                media.create('screen_photo',self.host,self.root)
        self.assertFalse(list(self.root.iterdir()))

    def test_invalid(self):
        with patch('pc_media.subprocess.run') as run:
            for value in (0,61,True,'5'):
                with self.assertRaises(ValueError):
                    media.create('camera_video',self.host,self.root,value)
            for value in ([],['../x.png'],['.hidden.png'],['a.txt'],'a.png'):
                with self.assertRaises(ValueError):
                    media.create('make_video',None,self.root,images=value)
            (self.root/'bad.jpg').symlink_to(self.root/'nonexistent')
            with self.assertRaises(ValueError):
                media.create('make_video',None,self.root)
            run.assert_not_called()

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg required')
    def test_local_mp4(self):
        for name in ('blue','red'):
            subprocess.run(['ffmpeg','-loglevel','error','-f','lavfi','-i',f'color={name}:s=160x120',
                            '-frames:v','1','-threads','1',str(self.root/(name+'.png'))],check=True)
        (self.root/'extra.png').write_bytes(b'invalid')
        path = media.create('make_video',None,self.root,2,images=['red.png','blue.png'])
        probe = subprocess.check_output(['ffprobe','-v','error','-show_entries','stream=codec_name,duration',
                                         '-of','csv=p=0',str(path)]).decode()
        self.assertEqual(probe.strip(),'h264,2.000000')
        for second,channel in [('0.25',0),('1.25',2)]:
            pixel = subprocess.check_output(['ffmpeg','-v','error','-ss',second,'-i',str(path),'-frames:v','1',
                                             '-vf','scale=1:1','-pix_fmt','rgb24','-f','rawvideo','-'])
            self.assertGreater(pixel[channel],120)


if __name__ == "__main__":
    unittest.main()
