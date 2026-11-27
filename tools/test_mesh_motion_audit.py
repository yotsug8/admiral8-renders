from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import numpy as np
from PIL import Image

from tools.costume_gltf import write_scene
from tools.mesh_motion_audit import morph_positions, surface_peaks


class MeshMotionTests(unittest.TestCase):
    def test_dense_and_sparse_bake_keep_fixed_vertices(self):
        base = np.zeros((9, 3), dtype=float)
        base[:, :2] = [(x,y) for y in range(3) for x in range(3)]
        part = dict(faces=[[0,1,3],[4,5,7]], texture=Image.new('RGB',(2,2)),
                    uv=np.zeros((len(base),2)))
        posed = np.repeat(base[None],3,axis=0)
        posed[1,0,2] = .75
        posed[2,:,2] = .5
        with TemporaryDirectory() as folder:
            path = Path(folder)/'motion.glb'
            write_scene(path, ({'meshes':{'sample':dict(part, positions=row)}} for row in posed),
                        [([0,1,3],[0,1,0],30)], fps=24)
            frames = np.arange(0,2.1,.5)
            surfaces, times = morph_positions(path, 'sample', frames/24)
        np.testing.assert_allclose(times,np.arange(3)/24)
        np.testing.assert_allclose(surfaces[::2],posed,atol=1e-7)
        np.testing.assert_allclose(surfaces[1],(posed[0]+posed[1])/2,atol=1e-7)
        peak = surface_peaks(frames,surfaces,[0,1],24)
        self.assertEqual(peak['vertex'],0)
        self.assertEqual(peak['accel_frame'],1)
        self.assertAlmostEqual(peak['speed_m_s'],18,places=5)
