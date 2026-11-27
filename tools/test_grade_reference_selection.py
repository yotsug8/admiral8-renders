from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from tools.skit import grade
from tools.shot_colour import compile_recipe, colour_filter


class ReferenceSelectionTests(unittest.TestCase):
    def test_selected_dark_monochrome_survives_through_render_and_replay(self):
        import json
        import numpy as np
        with TemporaryDirectory() as folder:
            root = Path(folder)
            target_clip = root/'dark.mp4'
            target_clip.write_bytes(b'fixture')
            line = np.linspace(8, 58, 24, dtype=np.uint8)
            mono = np.broadcast_to(line[None,:,None], (24,24,3)).copy()
            source = np.stack((line*3, line*2, line), axis=-1)
            source = np.broadcast_to(source[None], mono.shape).copy()
            with patch.object(grade, 'sample', return_value=mono):
                dest = root/'shot'/'grade.json'
                measured = grade.target([target_clip], dest)
            self.assertLess(measured['L'][5], 35)
            self.assertLess(measured['C'][1], 1)
            opt = grade.Grade(source, strength=1, target_data=json.loads(dest.read_text()))
            colored = opt(source)
            self.assertLess(int(np.ptp(colored.astype(int), axis=-1).max()), 3)
            self.assertLess(np.mean(colored), np.mean(source))
            np.testing.assert_array_equal(grade.Grade.from_snapshot(opt.snapshot())(source), colored)
            legacy = opt.snapshot()['state']
            del legacy['chroma_ceiling']
            restored = grade.Grade.from_snapshot({'state':legacy,'sha256':grade.data_hash(legacy)})
            self.assertEqual(restored.chroma_ceiling, 62)

    def test_requires_selection(self):
        with self.assertRaisesRegex(ValueError, 'Select reference'):
            grade.target([])

    def test_shot_look_is_portable_and_preserves_next_shot(self):
        import json
        import subprocess
        import numpy as np
        from PIL import Image
        with TemporaryDirectory() as directory:
            root = Path(directory)/"edit's [A],; room"
            root.mkdir()
            source = np.full((24, 32, 3), 110, np.uint8)
            target = np.full(source.shape, 45, np.uint8)
            Image.fromarray(source).save(root/'source.png')
            Image.fromarray(target).save(root/'ref.png')
            plan = {'frame_count':2, 'shots':[
                {'start':0, 'stop':1, 'intent':'Darken the insert', 'source':[{'path':'source.png'}],
                 'reference':[{'path':'ref.png'}], 'parameters':{'strength':1., 'contrast':0.}},
                {'start':1, 'stop':2, 'intent':'Keep daylight intact', 'preserve':True}]}
            recipe = root/'colour.json'
            compiled = compile_recipe(plan, root)
            recipe.write_text(json.dumps(compiled))
            (root/'ref.png').unlink()
            (root/'source.png').unlink()
            with colour_filter(recipe,2,root) as filters:
                rgb = subprocess.run([grade.FF, '-v','error','-f','rawvideo','-pix_fmt','rgb24',
                    '-s','32x24','-r','24','-i','-','-vf',filters,'-f','rawvideo','-pix_fmt','rgb24','-'],
                    input=source.tobytes()*2, capture_output=True, check=True).stdout
            pair = np.frombuffer(rgb,np.uint8).reshape(2,24,32,3).astype(float)
            self.assertLess(np.abs(pair[0]-target).max(), 3)
            self.assertLess(np.abs(pair[1]-source).max(), 2)
            with self.assertRaisesRegex(ValueError,'different frame count'), colour_filter(recipe,3,root):
                pass
            compiled['shots'][0]['start'] = 8
            recipe.write_text(json.dumps(compiled))
            with self.assertRaisesRegex(ValueError,'corrupt'), colour_filter(recipe,2,root):
                pass

    def test_gap_and_wrong_source_order_rejected(self):
        with self.assertRaisesRegex(ValueError, 'from frame 0'):
            compile_recipe({'frame_count':12, 'shots':[{'start':1,'stop':12,'intent':'Hold'}]},Path('.'))

    def test_does_not_sample_unselected_library_members(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'chosen.mp4').write_bytes(b'fixture')
            (root / 'unrelated.mp4').write_bytes(b'fixture')
            measure = {'L': [50] * len(grade.PCT), 'C': [20, 30, 20], 'b_mid': 2}
            with patch.object(grade, 'REFERENCES', root), patch.object(grade, 'TARGET', str(root / 'target.json')), \
                    patch.object(grade, 'sample', return_value=None) as sample, \
                    patch.object(grade, 'measure', return_value=measure):
                result = grade.target(['chosen.mp4'])
            sample.assert_called_once()
            self.assertEqual(Path(sample.call_args.args[0]), root / 'chosen.mp4')
            self.assertEqual(result['n'], 1)
            self.assertTrue((root / 'target.json').is_file())
