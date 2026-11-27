"""Real encoders: preserve sRGB patch colors and describe their YUV matrix."""
import hashlib
from io import BytesIO
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

import numpy as np
from PIL import Image

import video
from tools.blender.export_render_job import export
from tools.media_color import display_rgb_filter, picture_stream


class ColorEncodingTests(unittest.TestCase):
    colors = [(8, 8, 8), (245, 245, 245), (25, 180, 70), (210, 40, 30)]

    def picture(self):
        data = np.zeros((64, 128, 3), dtype=np.uint8)
        for i, color in enumerate(self.colors):
            data[:, i * 32:(i + 1) * 32] = color
        return Image.fromarray(data)

    def verify_movie(self, movie):
        info = json.loads(subprocess.check_output([
            'ffprobe', '-v', 'error', '-show_streams', '-of', 'json', str(movie)]))
        stream = info['streams'][0]
        self.assertEqual(stream['color_space'], 'bt709')
        self.assertEqual(stream['color_primaries'], 'bt709')
        self.assertEqual(stream['color_transfer'], 'iec61966-2-1')
        self.assertEqual(stream['color_range'], 'tv')
        self.assertEqual(stream['nb_frames'], '2')
        raw = subprocess.check_output([
            video.ffmpeg_exe(), '-v', 'error', '-i', str(movie), '-frames:v', '1',
            '-vf', 'scale=in_color_matrix=bt709:out_range=pc',
            '-pix_fmt', 'rgb24', '-f', 'rawvideo', '-'])
        decoded = np.frombuffer(raw, np.uint8).reshape(64, 128, 3)
        for i, color in enumerate(self.colors):
            delta = np.abs(decoded[32, i * 32 + 16].astype(int) - color)
            self.assertLessEqual(int(delta.max()), 4, (color, delta.tolist()))

    def test_blender_png_export(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            scene = folder / 'scene.blend'
            scene.write_bytes(b'color-test-source')
            (folder / 'render_job.json').write_text(json.dumps({
                'schema': 1, 'source': hashlib.sha256(scene.read_bytes()).hexdigest(),
                'size': [128, 64], 'fps': 30}))
            for number in (1, 2):
                frame = folder / f'f{number:04d}.png'
                self.picture().save(frame)
                frame.with_suffix('.sha256').write_text(hashlib.sha256(frame.read_bytes()).hexdigest())
            self.verify_movie(export(scene, folder, 1, 3))

    def test_browser_png_encoder(self):
        with tempfile.TemporaryDirectory() as temporary:
            movie = Path(temporary) / 'browser.mp4'
            image = BytesIO()
            self.picture().save(image, format='PNG')
            with video._png_encoder(movie, False) as pipe:
                pipe.write(image.getvalue() * 2)
            self.verify_movie(movie)

    def test_tagged_rec709_reference_compares_in_display_srgb(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            png, movie = root/'patch.png', root/'reference.mkv'
            self.picture().save(png)
            convert = ('format=gbrp16le,zscale=matrixin=gbr:transferin=iec61966-2-1:'
                       'primariesin=709:rangein=full:matrix=709:transfer=709:'
                       'primaries=709:range=limited,format=yuv444p10le')
            ff = video.ffmpeg_exe()
            subprocess.run([ff,'-v','error','-i',str(png),'-vf',convert,'-frames:v','1',
                            '-c:v','ffv1','-colorspace','bt709','-color_range','tv',
                            '-color_trc','bt709','-color_primaries','bt709',str(movie)],check=True)
            decode, description = display_rgb_filter(picture_stream(movie))
            self.assertEqual(description['assumed'], [])
            raw = subprocess.check_output([ff,'-v','error','-i',str(movie),'-vf',decode,
                                           '-f','rawvideo','-pix_fmt','rgb24','-'])
            values = np.frombuffer(raw,np.uint8).reshape(64,128,3)
            for i, color in enumerate(self.colors):
                self.assertLessEqual(int(np.max(abs(values[32,i*32+16].astype(int)-color))), 3)

    def test_rejects_hdr_as_sdr(self):
        with self.assertRaisesRegex(ValueError,'Unsupported transfer'):
            display_rgb_filter({'width':1920,'height':1080,'color_transfer':'smpte2084'})


if __name__ == '__main__':
    unittest.main()
