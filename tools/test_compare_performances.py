from fractions import Fraction
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest

from tools.compare_performances import compare, video_info


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg required')
class PerformanceComparisonTest(unittest.TestCase):
    def test_non_frame_aligned_offsets_keep_first_frame_and_duration(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            reference, review, output = [root/name for name in ('ref.mp4','review.mp4','comparison.mp4')]
            for path, size, fps in ((reference,'320x180',24),(review,'180x320',30)):
                subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i',f'testsrc2=size={size}:rate={fps}',
                                '-t','1','-c:v','libx264',str(path)],check=True)
            compare(reference,review,output,.1,.3,.6)
            self.assertEqual(video_info(output),(.6,Fraction(30),360,320))
            old = output.read_bytes()
            with self.assertRaises(FileExistsError):
                compare(reference,review,output)
            self.assertEqual(output.read_bytes(),old)
            with self.assertRaises(ValueError):
                compare(reference,review,root/'bad.mp4',.8,0,.6)
            self.assertFalse((root/'bad.mp4').exists())
