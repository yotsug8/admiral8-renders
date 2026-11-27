import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
import subprocess

import numpy as np

from PIL import Image

from tools.blender.export_render_job import digest
from tools.finish_film import encode_picture, finish_film, picture_sources
from tools.skit.grade import video_timing


class MasterEditTests(unittest.TestCase):
    def test_screen_signature_preserves_decoded_gradient_outside_logo(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            x = np.linspace(0, 255, 192, dtype='uint8')
            ramp = np.broadcast_to(np.stack((x,x[::-1],x),axis=1), (108,192,3)).copy()
            Image.fromarray(ramp).save(root/'r1.png')
            state = {'story': {'fps': 24, 'frames': 1, 'target_size': [192,108]},
                     'finish': {'picture':[{'pattern':'r%d.png','first':1,'count':1}],
                                'signature':True}}
            project = root/'project.json'
            project.write_text(json.dumps(state))
            master = finish_film(project)
            raw = subprocess.check_output(['ffmpeg','-v','error','-i',str(master),'-frames:v','1',
                                           '-pix_fmt','rgb24','-f','rawvideo','pipe:1'])
            result = np.frombuffer(raw,dtype='uint8').reshape(ramp.shape)
            error = np.abs(result[:50].astype(float)-ramp[:50])
            self.assertLess(error.mean(),3)
            self.assertLess(np.percentile(error,99),7)

    def test_two_sequences_and_failure_preserves_current_master(self):
        with TemporaryDirectory(prefix="film #") as tmp:
            root = Path(tmp)
            for i, colour in enumerate(('navy', 'gold', 'white', 'black')):
                Image.new('RGB', (64, 48), colour).save(root/f'f{i:02}.png')
            project = root/'project.json'
            plan = {'picture': [{'pattern': 'f%02d.png', 'first': 2, 'count': 2},
                                {'pattern': 'f%02d.png', 'first': 0, 'count': 2}],
                    'sound': 'silent', 'signature': False}
            state = {'story': {'fps': 24, 'frames': 4, 'target_size': [64,48],
                               'audio': {'mode': 'silent'}}, 'finish': plan}
            project.write_text(json.dumps(state))
            master = finish_film(project)
            sha = digest(master)
            self.assertEqual(video_timing(master)['count'], 4)
            source = picture_sources(plan['picture'],root,24)
            encode_picture('ffmpeg',source,24,(64,48),4,'null',False,root,compare=master)
            with self.assertRaisesRegex(ValueError,'Decoded final picture differs'):
                encode_picture('ffmpeg',source[::-1],24,(64,48),4,'null',False,root,compare=master)
            self.assertTrue((root/'qa/masters'/f'{sha}.json').is_file())
            plan['picture'][1]['fps']=30
            project.write_text(json.dumps(state))
            with self.assertRaisesRegex(ValueError, 'cadence'):
                finish_film(project)
            self.assertEqual(digest(master), sha)
            del plan['picture'][1]['fps']
            state['story']['audio']['mode'] = 'required'
            project.write_text(json.dumps(state))
            with self.assertRaisesRegex(ValueError, 'soundtrack'):
                finish_film(project)
            self.assertEqual(digest(master), sha)


if __name__ == '__main__':
    unittest.main()
