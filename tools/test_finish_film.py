import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
import subprocess

import numpy as np

from PIL import Image

from tools.blender.export_render_job import digest
from tools.creator_brand import signature
from tools.finish_film import encode_picture, finish_film, picture_sources
from tools.skit.grade import video_timing


class MasterEditTests(unittest.TestCase):
    def test_subtle_signature_is_visible_on_light_and_dark_at_three_aspect_ratios(self):
        for size in [(1080, 1920), (1920, 1080), (720, 720)]:
            frames = [Image.new('RGB', size, shade) for shade in ('white', 'black')]
            mark = signature(*size, samples=frames)
            x, y, right, bottom = mark.getchannel('A').getbbox()
            self.assertAlmostEqual((right-x)/size[0], .35, delta=.015)
            self.assertAlmostEqual((right+x)/(2*size[0]), .5, delta=.01)
            self.assertAlmostEqual((bottom+y)/(2*size[1]), .6, delta=.01)
            self.assertLessEqual(mark.getchannel('A').getextrema()[1], 31)
            for frame in frames:
                crop = (x, y, right, bottom)
                result = Image.alpha_composite(frame.convert('RGBA'), mark).convert('L')
                delta = np.abs(np.asarray(result.crop(crop), dtype=int) -
                               np.asarray(frame.convert('L').crop(crop), dtype=int))
                self.assertGreater(np.mean(delta > 5), .25)
        mark = signature(720, 720, {'center':[.42, .65], 'width':.39, 'opacity':.06})
        box = mark.getchannel('A').getbbox()
        self.assertAlmostEqual((box[1]+box[3])/1440, .65, delta=.01)
        self.assertEqual(mark.getchannel('A').getextrema()[1], round(255*.06))

    def test_signature_preserves_decoded_gradient_outside_logo(self):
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
