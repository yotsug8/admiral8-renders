"""Regression checks for recording selection, stereo, contact sync and recoverability."""
import hashlib
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
import wave

import numpy as np

from tools.sound_edit import RATE, compare_sound, render_sound


@unittest.skipUnless(shutil.which('ffmpeg'), 'FFmpeg required')
class SoundEditTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.project = self.root/'project.json'
        self.output = self.root/'mix.wav'

    def score(self, edit, fps=24, frames=24):
        score = self.root/'sound/edit.json'
        score.parent.mkdir(exist_ok=True)
        score.write_text(json.dumps(edit), encoding='utf8')
        self.project.write_text(json.dumps({'story': {'frames': frames, 'fps': fps},
                                            'sound_edit': 'sound/edit.json'}))

    def samples(self):
        with wave.open(str(self.output), 'rb') as wav:
            self.assertEqual(wav.getnchannels(), 2)
            return np.frombuffer(wav.readframes(wav.getnframes()), '<i2').reshape(-1, 2)

    def test_subframe_attack_spatial_field_and_rebuild_from_relative_edit(self):
        source = self.root/'sound/onset.wav'
        self.score({'mode': 'recorded', 'sources': {'cue': {'path': source.name, 'attack_s': .055}},
                    'cues': [{'source': 'cue', 'frame': 4.5, 'pan': -1}]})
        samples = np.zeros((9600, 2), dtype='<i2')
        samples[2640:2646, 1] = 19200
        with wave.open(str(source), 'wb') as wav:
            wav.setparams((2, 2, RATE, len(samples), 'NONE', 'not compressed'))
            wav.writeframes(samples.tobytes())
        report = render_sound(self.project, self.output)
        actual = self.samples()
        self.assertEqual(np.flatnonzero(actual[:, 0])[0], 7000)
        self.assertEqual(np.count_nonzero(actual[:, 1]), 0)
        self.assertEqual(report['cues'][0]['attack_sample'], 7000)
        self.assertEqual(report['sources']['cue']['sha256'], hashlib.sha256(source.read_bytes()).hexdigest())
        self.assertEqual(render_sound(self.project, self.output)['sha256'], report['sha256'])

    def test_bundled_recordings_choose_only_contact_surface_and_rotate(self):
        self.score({'mode': 'recorded', 'cues': [{'frame': f, 'surface': surface, 'gain_db': -9}
                                                   for f, surface in [(2, 'leaf litter'), (8, 'stone'),
                                                                      (14, 'leaf litter')]]})
        first, stone, second = render_sound(self.project, self.output)['cues']
        self.assertNotEqual(first['selected'], second['selected'])
        self.assertEqual(stone['selected'], 'stone01')
        self.assertGreater(np.abs(self.samples()).max(), 0)

    def test_silence_fractional_cadence_and_source_conflict_preserve_output(self):
        self.score({'mode':'silence'}, fps='24000/1001', frames=24)
        report = render_sound(self.project, self.output)
        self.assertEqual(report['samples'], 48048)
        self.assertFalse(self.samples().any())
        with self.assertRaisesRegex(ValueError, 'frame count'):
            render_sound(self.project, self.output, frame_count=23)
        before = self.output.read_bytes()
        self.score({'mode':'recorded', 'cues':[{'frame':1, 'source':'bad'}],
                    'sources': {'bad': {'path':'../mix.wav', 'sha256':'0'*64}}})
        with self.assertRaisesRegex(ValueError, 'different from input'):
            render_sound(self.project, self.output)
        with self.assertRaisesRegex(ValueError, 'hash changed'):
            render_sound(self.project, self.root/'another.wav')
        self.assertEqual(before, self.output.read_bytes())

    def test_missing_surface_is_actionable(self):
        self.score({'mode': 'recorded', 'cues': [{'frame': 2, 'surface': 'ice'}]})
        with self.assertRaisesRegex(ValueError, 'ice'):
            render_sound(self.project, self.output)
        self.assertFalse(self.output.exists())

    def test_dialogue_is_complete_without_foley_or_ambient_score(self):
        self.project.write_text(json.dumps({'story': {'frames': 24, 'fps': 24},
                                            'footsteps': [{'unrelated': 'legacy scene cue'}]}))
        voice = self.root/'dialogue.wav'
        with wave.open(str(voice), 'wb') as wav:
            wav.setparams((1, 2, RATE, 4800, 'NONE', 'not compressed'))
            wav.writeframes(np.full(4800, 1400, dtype='<i2').tobytes())
        report = render_sound(self.project, self.output, dialogue=[('line', voice, .25)])
        samples = self.samples()
        self.assertEqual(list(report['sources']), ['dialogue:line'])
        self.assertEqual(len(report['cues']), 1)
        self.assertFalse(samples[:12000].any())
        self.assertFalse(samples[16800:].any())
        self.assertTrue(samples[12100:16200].all())

    def test_muted_bus_and_quiet_contacts_are_not_renormalized(self):
        self.score({'mode': 'recorded', 'buses': {'atmosphere': {'mute': True},
                                                  'contacts': {'gain_db': -15, 'presence_db': -6}},
                    'cues': [{'frame': 1, 'source': 'no-bed-needed', 'bus': 'atmosphere'},
                             {'frame': 10, 'surface': 'wood', 'bus': 'contacts'}]})
        report = render_sound(self.project, self.output)
        self.assertTrue(report['cues'][0]['muted'])
        self.assertEqual(report['master_gain_db'], 0)
        self.assertLess(report['sample_peak'], .15)
        self.assertFalse(np.any(self.samples()[:12000]))

    def test_blind_static_gain_authored_levels_and_silence(self):
        # A sustained, repeatable recording fixture above the LUFS gate.
        x = np.sin(np.arange(RATE*2)*.055) * .1
        paths = []
        for name, gain in [('one', 1), ('two', .25), ('zero', 0)]:
            path = self.root/(name+'.wav')
            with wave.open(str(path), 'wb') as wav:
                wav.setparams((1, 2, RATE, len(x), 'NONE', 'not compressed'))
                wav.writeframes((32767*x*gain).astype('<i2').tobytes())
            paths.append(path)
        self.assertGreater(abs(20*np.log10(.25)), 12)
        target = self.root/'pairs'
        report = compare_sound(*paths[:2], target)
        a, b = report['sources']
        self.assertGreater(abs(a['integrated_lufs'] - b['integrated_lufs']), 11)
        self.assertLess(abs(a['presented_lufs'] - b['presented_lufs']), .2)
        self.assertEqual(sorted(p.name for p in (target/'view').iterdir()), ['A.wav','B.wav'])
        self.assertTrue((target/'key.json').exists())
        with self.assertRaises(FileExistsError):
            compare_sound(*paths[:2], target)
        original = compare_sound(*paths[:2], self.root/'authored', levels='authored')
        self.assertEqual([r['gain_db'] for r in original['sources']], [0., 0.])
        silent = compare_sound(paths[0], paths[2], self.root/'silent')
        self.assertIsNone(silent['sources'][1]['presented_lufs'])
        self.assertEqual(silent['sources'][0]['gain_db'], 0.)
