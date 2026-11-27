"""Protect ending coverage and reject invalid requested observations."""
import unittest
import hashlib
import json
import random
from pathlib import Path
import subprocess
import tempfile

from tools.reference_review import blind_packet, sample_times, technical_review, track_template


class ReferenceSamplingTests(unittest.TestCase):
    def test_incremental_catalog_and_scoped_selection(self):
        from unittest.mock import patch
        from tools import project_workspace
        from tools.reference_review import select_references
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            library = root/'resources'/'references'
            library.mkdir(parents=True)
            catalog = library/'catalog.json'
            def media(name, tags, **fields):
                path = library/name
                path.write_bytes(name.encode())
                return dict(id=path.stem, path=name, sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                            tags=tags, **fields)
            gallery = [media('G7.mp4', ['gameplay', 'холодный свет']),
                       media('F2.png', ['physics', 'оптика', 'холодный свет'])]
            def write():
                catalog.write_text(json.dumps({'entries': gallery}, ensure_ascii=False), encoding='utf8')
            write()
            with patch.object(project_workspace, 'RESOURCES', root/'resources'):
                workspace = project_workspace.create(root/'project', 'study', 'physics without gameplay')
            report = json.loads((workspace/'qa/reference-selection.json').read_text('utf8'))
            self.assertEqual([m['id'] for m in report['matches']], ['F2'])
            self.assertEqual(select_references(catalog, 'silent still life')['matches'], [])
            gallery.append(media('OPT3.webm', ['refraction', 'оптика']))
            write()
            rows = select_references(catalog, 'оптика без F2', exclude=['gameplay'])['matches']
            self.assertEqual([(m['id'], m['format']) for m in rows], [('OPT3', 'webm')])
            (library/'OPT3.webm').write_bytes(b'changed since review')
            gallery[0]['available'] = False
            gallery[0]['review_proxy'] = media('proxy.mp4', [])
            write()
            result = select_references(catalog, '', include=['OPT3','G7'])
            self.assertEqual(result['unresolved_ids'], ['OPT3'])
            self.assertEqual(result['matches'][0]['source'], 'review_proxy')
            self.assertEqual(result['matches'][0]['sha256'], gallery[0]['review_proxy']['sha256'])
            (library/'review-notes.md').write_text('| F2: 1–3 | Переход через грань. | Example |',
                                                   encoding='utf8')
            rows = select_references(catalog, 'graded interface', aspects=['переход через грань'])['matches']
            self.assertEqual([m['id'] for m in rows], ['F2'])
            self.assertIn('Переход через грань.', rows[0]['basis'])

    def test_pixel_tracking_keeps_true_gaps_and_detects_a_visible_restart(self):
        with tempfile.TemporaryDirectory() as temp:
            movie = Path(temp) / 'detail.mkv'
            patch = random.Random(71).randbytes(16*16)
            frames = []
            for x in (8, 8, None, 32):
                frame = bytearray(64*48)
                if x is not None:
                    for y in range(16):
                        left = (12+y)*64+x
                        frame[left:left+16] = patch[y*16:y*16+16]
                frames.append(frame)
            subprocess.run(['ffmpeg','-v','error','-f','rawvideo','-pix_fmt','gray','-s','64x48',
                            '-r','12','-i','pipe:0','-c:v','ffv1',str(movie)],
                           input=b''.join(frames),check=True)
            seen = track_template(movie, 0, (8,12,16,16), 1, 3)
            self.assertEqual([s['xy'] for s in seen['samples']], [[8,12], None, [32,12]])
            self.assertEqual([s['frame'] for s in seen['samples']], [1,2,3])
            self.assertAlmostEqual(seen['samples'][-1]['seconds'], .25)
            self.assertEqual(seen['video_sha256'], hashlib.sha256(movie.read_bytes()).hexdigest())
            with self.assertRaisesRegex(ValueError, 'beyond'):
                track_template(movie, 0, (8,12,16,16), 1, 4)

    def test_blind_cut_keeps_full_original_but_exposes_no_plot_metadata_or_sound(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            project = root/'project.json'
            project.write_text(json.dumps({'prompt': 'secret plot'}), encoding='utf8')
            source = root/'the-ending.mp4'
            subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','testsrc2=size=64x48:rate=24',
                            '-f','lavfi','-i','sine=f=440','-t','0.8','-metadata','title=secret plot',
                            '-metadata:s:v:0','handler_name=plot clue','-c:v','libx264','-c:a','aac',
                            str(source)], check=True)
            output = root/'381'
            report = blind_packet(source, '381', output, project)
            self.assertEqual((output/'original.mp4').read_bytes(), source.read_bytes())
            self.assertEqual(report['frames'], 19)
            self.assertEqual({p.name for p in (output/'view').iterdir()}, {'clip.mp4','0001.jpg','0002.jpg'})
            info = json.loads(subprocess.check_output(['ffprobe','-v','error','-show_streams','-show_format',
                                                       '-of','json',str(output/'view/clip.mp4')]))
            self.assertEqual([s['codec_type'] for s in info['streams']], ['video'])
            self.assertNotIn('plot', json.dumps(info))
            with self.assertRaises(FileExistsError):
                blind_packet(source, '381', output, project)

    def test_opening_and_closing_beat_included(self):
        times = sample_times(24, 8)
        self.assertEqual(len(times), 8)
        self.assertEqual(times[0], 0)
        self.assertAlmostEqual(times[-1], 23.9)

    def test_short_video_stays_inside_duration(self):
        self.assertTrue(all(0 <= t < .02 for t in sample_times(.02, 2)))

    def test_invalid_and_explicit_times(self):
        for times in ([-1], [float('nan')], [float('inf')], [6], []):
            with self.assertRaises(ValueError):
                sample_times(6, 12, times)
        self.assertEqual(sample_times(6, 12, [4, 0, 4, 2]), [0, 2, 4])


class TechnicalReviewTests(unittest.TestCase):
    def test_truncated_mkv_at_cluster_boundary_is_not_complete_even_with_exit_zero(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / 'complete.mkv'
            subprocess.run([
                'ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i',
                'testsrc2=size=64x64:rate=30:duration=4', '-c:v', 'libx264',
                '-preset', 'ultrafast', '-g', '10', '-cluster_time_limit', '333', str(source)], check=True)
            raw = source.read_bytes()
            marker, offsets, cursor = bytes.fromhex('1f43b675'), [], 0
            while (cursor := raw.find(marker, cursor)) != -1:
                offsets.append(cursor)
                cursor += len(marker)
            self.assertGreater(len(offsets), 3)
            broken = root / 'truncated.mkv'
            broken.write_bytes(raw[:offsets[len(offsets) // 2]])
            report = technical_review(broken, 'truncated', root / 'review')
            self.assertEqual(report['exit_code'], 0)  # FFmpeg's misleading success is the regression.
            self.assertEqual(report['decode'], 'failed')
            self.assertLess(report['decoded_video_frames'], 120)
            self.assertTrue(report['integrity_messages'])
            self.assertTrue(report['duration_observation']['review_candidate'])
            self.assertIn('File ended prematurely', (root / 'review/decode.log').read_text())

    def test_real_decode_reports_known_black_freeze_and_audio_without_approval(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / 'fixture.mkv'
            subprocess.run([
                'ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=red:s=64x64:r=30:d=0.5',
                '-f', 'lavfi', '-i', 'color=black:s=64x64:r=30:d=0.5',
                '-f', 'lavfi', '-i', 'testsrc2=s=64x64:r=30:d=0.5',
                '-f', 'lavfi', '-i', 'sine=frequency=440:duration=1.5:sample_rate=48000',
                '-filter_complex', '[0:v][1:v][2:v]concat=n=3:v=1:a=0[v]',
                '-map', '[v]', '-map', '3:a', '-c:v', 'ffv1', '-c:a', 'pcm_s16le',
                str(source)], check=True)
            digest = hashlib.sha256(source.read_bytes()).hexdigest()
            report = technical_review(source, 'fixture', root / 'review')
            self.assertEqual(report['decode'], 'completed')
            self.assertEqual(report['decoded_video_frames'], 45)
            self.assertEqual(report['source_sha256'], digest)
            self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), digest)
            self.assertEqual(len(report['black_intervals']), 1)
            self.assertAlmostEqual(report['black_intervals'][0]['start_s'], .5, places=2)
            self.assertAlmostEqual(report['black_intervals'][0]['end_s'], 1, places=2)
            self.assertGreaterEqual(len(report['freeze_intervals']), 1)
            self.assertLess(float(report['audio_metrics']['true_peak_dbtp']), -10)
            self.assertEqual(report['audio_review'], 'not performed')
            self.assertEqual(report['artistic_review'], 'pending')
            self.assertTrue((root / 'review/decode.log').is_file())

    def test_silent_video_reports_absent_audio_and_open_freeze(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / 'silent.mkv'
            subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
                            'color=blue:s=32x32:r=30:d=0.5', '-c:v', 'ffv1', str(source)], check=True)
            report = technical_review(source, 'silent', root / 'review')
            self.assertEqual(report['decode'], 'completed')
            self.assertEqual(report['decoded_video_frames'], 15)
            self.assertEqual(report['audio_metrics']['status'], 'absent')
            self.assertEqual(report['freeze_intervals'][0]['end_s'], None)


if __name__ == '__main__':
    unittest.main()
