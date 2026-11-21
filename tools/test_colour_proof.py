"""Small CPU integration regression for camera proofs with an unpacked texture."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from PIL import Image

from tools.paths import BLENDER


@unittest.skipUnless(shutil.which(BLENDER), 'Blender is required for the colour proof')
class ColourProofTest(unittest.TestCase):
    def test_reuse_selected_frames_and_reject_changed_texture(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            scene = root / 'studio.blend'
            texture = root / 'sky.png'
            frames = root / 'frames'
            tools = Path(__file__).resolve().parent / 'blender'
            blender = [BLENDER, '-b', '--factory-startup', '--disable-autoexec', '-t', '2', '--python-exit-code', '2']

            def run(*command, expected=0):
                result = subprocess.run(command, cwd=root, env=dict(os.environ, A8_CYCLES_DEVICE='CPU'),
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding='utf8',
                                        errors='replace', timeout=60)
                self.assertEqual(result.returncode, expected, result.stdout[-1500:])
                return result.stdout

            Image.new('RGB', (8, 4), (240, 10, 10)).save(texture)
            builder = root / 'scene.py'
            builder.write_text("""
import bpy
from pathlib import Path
s = bpy.context.scene
s.render.engine = 'CYCLES'
s.cycles.device = 'CPU'
s.cycles.samples = 16
s.cycles.use_denoising = False
s.render.fps = 24
s.frame_end = 5
bpy.data.objects['Cube'].hide_render = True
s.world.use_nodes = True
im = bpy.data.images.load(str(Path('sky.png').resolve()))
env = s.world.node_tree.nodes.new('ShaderNodeTexEnvironment')
env.image = im
s.world.node_tree.links.new(env.outputs['Color'],s.world.node_tree.nodes['Background'].inputs['Color'])
bpy.ops.wm.save_as_mainfile(filepath=str(Path('studio.blend').resolve()))
im.filepath = '//sky.png'
bpy.ops.wm.save_as_mainfile(filepath=bpy.data.filepath)
im.pack()
bpy.ops.wm.save_as_mainfile(filepath=str(Path('packed.blend').resolve()))
im.unpack(method='USE_ORIGINAL')
im.source = 'SEQUENCE'
bpy.ops.wm.save_as_mainfile(filepath=str(Path('sequence.blend').resolve()))
""", encoding='utf8')
            run(*blender, '-P', builder)
            source_before = hashlib.sha256(scene.read_bytes()).digest()

            def proof(blend, output, *selection, samples=2, expected=0):
                return run(*blender, blend, '-P', tools/'render_study_frames.py', '--', '--out', output,
                           '--size', '64', '40', '--fps', '24', '--samples', str(samples), '--resume',
                           *selection, expected=expected)

            proof(scene, frames, '--frame', '1', '--range', '3:5')
            job = json.loads((frames / 'render_job.json').read_text(encoding='utf8'))
            self.assertEqual(job['textures'], {'sky.png': hashlib.sha256(texture.read_bytes()).hexdigest()})
            self.assertEqual(job['samples'], 2)
            stamp = (frames/'f0003.png').stat().st_mtime_ns
            proof(scene, frames, '--range', '2:5')
            report = json.loads((frames/'render_report.json').read_text(encoding='utf8'))
            self.assertEqual((report['reused'], report['rendered']), ([3, 4], [2]))
            self.assertEqual((frames/'f0003.png').stat().st_mtime_ns, stamp)
            self.assertEqual(hashlib.sha256(scene.read_bytes()).digest(), source_before)
            proof(scene, frames, '--frame', '1', samples=1, expected=2)
            proof(root/'sequence.blend', root/'sequence', '--frame', '1', expected=2)
            self.assertFalse((root/'sequence').exists())
            old = (frames/'f0001.png').read_bytes()
            blue = root/'changed.png'
            Image.new('RGB', (8, 4), (10, 10, 240)).save(blue)
            # Change the external file after rendering starts. Every output from
            # this run must still use the original texture snapshot.
            mutation = ("import bpy, shutil; "
                        "bpy.app.handlers.render_post.append(lambda *_: shutil.copyfile('changed.png','sky.png'))")
            run(*blender, scene, '--python-expr', mutation, '-P', tools/'render_study_frames.py', '--',
                '--out', root/'race', '--range', '1:3', '--size', '64', '40', '--fps', '24',
                '--samples', '2', '--resume', expected=2)
            self.assertEqual(texture.read_bytes(), blue.read_bytes())
            self.assertFalse((root/'race/render_report.json').exists())
            for n in (1, 2):
                with Image.open(root/'race'/f'f{n:04d}.png') as image:
                    red, _, blue_component = image.convert('RGB').getpixel((32, 20))
                    self.assertGreater(red, blue_component+30)
            proof(scene, frames, '--frame', '1', expected=2)
            self.assertEqual((frames/'f0001.png').read_bytes(), old)
            run(sys.executable, tools/'export_render_job.py', scene, frames, '--range', '1:5', expected=1)
            self.assertFalse((frames/'preview.mp4').exists())
            proof(scene, root/'blue', '--frame', '1')
            for directory, dominant, other in [(frames, 0, 2), (root/'blue', 2, 0)]:
                with Image.open(directory/'f0001.png') as image:
                    colour = image.convert('RGB').getpixel((32, 20))
                self.assertGreater(colour[dominant], colour[other]+30)

            # A packed job created with the previous renderer remains exportable.
            # Its older renderer identity cannot silently adopt new frames.
            packed = root/'packed.blend'
            legacy = root/'legacy'
            previous_cli = [*blender, packed, '-P', tools/'render_study_frames.py', '--',
                            '--out', legacy, '--range', '1:3', '--size', '64', '40', '--fps', '24', '--resume']
            run(*previous_cli)
            manifest = legacy/'render_job.json'
            old_job = json.loads(manifest.read_text(encoding='utf8'))
            del old_job['textures'], old_job['samples'], old_job['sample_limit']
            old_job['renderer'] = '0'*64
            manifest.write_text(json.dumps(old_job), encoding='utf8')
            run(*previous_cli, expected=2)
            run(sys.executable, tools/'export_render_job.py', packed, legacy, '--range', '1:3')
            self.assertTrue((legacy/'preview.mp4').is_file())
