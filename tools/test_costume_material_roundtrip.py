"""Source 2 skin materials must survive the local preview → editable GLB path."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

import numpy as np
from PIL import Image

from examples.engine_proofs.world_assets import material_meshes
from tools.costume_contact_mesh import _GLB, material_surface
from tools.costume_gltf import write_scene
from tools.costume_preview_raster import render_frame


class MaterialTransferTests(unittest.TestCase):
    def test_external_packed_data_and_normals_survive_baked_export(self):
        packed = np.array([[[255,23,117],[255,203,41]]], dtype=np.uint8)
        normal = np.array([[[155,192,223],[113,86,241]]], dtype=np.uint8)
        binding = {'pbrMetallicRoughness': {'metallicRoughnessTexture': {'index': 0},
                                           'roughnessFactor': .8, 'metallicFactor': .45},
                   'normalTexture': {'index': 1, 'scale': .65}}
        with TemporaryDirectory() as folder:
            folder = Path(folder)
            Image.fromarray(packed).save(folder/'rough metal.png')
            Image.fromarray(normal).save(folder/'normal.png')
            source = SimpleNamespace(path=folder/'skin.glb', doc={
                'textures':[{'source':0},{'source':1}],
                'images':[{'uri':'rough%20metal.png'},{'uri':'normal.png'}]})
            surface = material_surface(source,binding)
            mesh = dict(positions=np.array([[0,0,0],[1,0,0],[0,1,0]],float),
                        faces=np.array([[0,1,2]]), uv=np.array([[0,0],[1,0],[0,1]]),
                        texture=np.full((2,2,3),160,np.uint8), **surface)
            baked = folder/'baked.glb'
            write_scene(baked, [{'meshes':{'skin':mesh}}]*2,
                        [([0,1,3],[0,1,0],30)], fps=24)
            glb = _GLB(baked)
            imported = material_surface(glb,glb.doc['materials'][0])
        np.testing.assert_array_equal(imported['metallic_roughness_texture'],packed)
        np.testing.assert_array_equal(imported['normal_map'],normal)
        for key,value in [('metallic',.45),('roughness',.8),('normal_scale',.65)]:
            self.assertEqual(imported[key],value)

    def test_stage_with_only_a_packed_texture_keeps_uvs_and_unit_factors(self):
        uv = np.array([[0, 0], [1, 0], [0, 1]])
        part = dict(positions=np.array([[0, 0, 0], [1, 0, 0], [0, 1, 0]]),
                    faces=np.array([[0, 1, 2]]), uv=uv)
        image = np.full((2, 2, 3), 160, np.uint8)
        actor = dict(part, texture=image)
        stage = dict(part, name='brushed steel', metallic_roughness_texture=image, color=[1, 1, 1])
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'stage.glb'
            write_scene(path, [{'meshes': {'skin': actor}}] * 2,
                        [([0, 1, 3], [0, 1, 0], 30)], stage=[stage])
            glb = _GLB(path)
            material = next(m for m in glb.doc['materials'] if m['name'] == stage['name'])
            primitive = next(m for m in glb.doc['meshes'] if m['name'] == stage['name'])['primitives'][0]
            surface = material['pbrMetallicRoughness']
            self.assertIn('TEXCOORD_0', primitive['attributes'])
            self.assertNotIn('baseColorTexture', surface)
            self.assertEqual((surface['metallicFactor'], surface['roughnessFactor']), (1., 1.))

    def test_unsupported_uv_cannot_silently_look_successful(self):
        source=SimpleNamespace(path=Path('skin.glb'),doc={})
        with self.assertRaisesRegex(ValueError,'texture coordinates'):
            material_surface(source,{'normalTexture':{'index':0,'texCoord':1}})

    def test_world_import_uses_authored_surface_in_rendered_pixels(self):
        texture = np.full((2, 2, 3), 168, np.uint8)
        normal = np.full((2, 2, 3), [228, 128, 206], np.uint8)
        packed = np.full((2, 2, 3), [55, 153, 210], np.uint8)
        part = dict(positions=np.array([[-1,-1,0],[1,-1,0],[1,1,0],[-1,1,0]]),
                    faces=np.array([[0,1,2],[0,2,3]]), normals=np.tile([0,0,1], (4,1)),
                    uv=np.array([[0,0],[1,0],[1,1],[0,1]]), texture=texture,
                    metallic=.4, roughness=.8, metallic_roughness_texture=packed,
                    normal_map=normal, normal_scale=.7)
        camera = ([0.,0.,4.], [0.,0.,0.], 42.)
        with TemporaryDirectory() as folder:
            scene = Path(folder) / 'cart.glb'
            write_scene(scene, [{'meshes': {'cart':part}}] * 2, [camera])
            mesh, = material_meshes(scene)
        np.testing.assert_array_equal(mesh['normal_map'], normal)
        np.testing.assert_array_equal(mesh['metallic_roughness_texture'], packed)
        self.assertEqual((mesh['normal_scale'], mesh['metallic'], mesh['roughness']), (.7, .4, .8))
        shaded = np.asarray(render_frame([mesh], *camera, size=(64,64)))
        flattened = np.asarray(render_frame([dict(mesh,normal_scale=0)], *camera, size=(64,64)))
        self.assertGreater(np.count_nonzero(np.any(shaded != flattened, axis=2)), 200)


if __name__ == '__main__':
    unittest.main()
