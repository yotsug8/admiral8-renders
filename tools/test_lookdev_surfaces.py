import unittest

import numpy as np

from tools.costume_preview_raster import render_frame
from tools.lookdev_surfaces import coplanar_overlaps


def patch(vertices, name='panel'):
    return dict(name=name,positions=np.array(vertices,dtype=float),
                triangles=np.array([[0,1,2]]))


class MaterialInputTests(unittest.TestCase):
    def test_edited_exported_material_changes_the_rendered_preview(self):
        import copy
        import json
        import struct
        import tempfile
        from pathlib import Path
        from examples.engine_proofs.porcelain_leaf import GLAZE, export_mesh, render
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'surface.glb'
            edited = copy.deepcopy(GLAZE)
            edited['pbrMetallicRoughness']['metallicFactor'] = .95
            export_mesh(path, material=edited)
            with path.open('rb') as stream:
                stream.seek(12)
                length, chunk = struct.unpack('<II', stream.read(8))
                self.assertEqual(chunk, 0x4e4f534a)
                material = json.loads(stream.read(length))['materials'][0]
            self.assertEqual(material['pbrMetallicRoughness'], edited['pbrMetallicRoughness'])
            original = np.asarray(render(62, (160, 90))).astype(float)
            revised = np.asarray(render(62, (160, 90), material=material)).astype(float)
            self.assertGreater(np.abs(revised-original).mean(), 6.)
            np.testing.assert_array_equal(original, np.asarray(render(62,(160,90),material=GLAZE)))


class OverlapTests(unittest.TestCase):
    a=patch([(0,0,0),(1,0,0),(0,1,0)])

    def test_partial_area_identified_with_reversed_winding(self):
        b=patch([(.05,.05,0),(.05,.55,0),(.55,.05,0)],'inset')
        issue,=coplanar_overlaps([self.a,b])
        self.assertAlmostEqual(issue['overlap_area'],.125)
        self.assertEqual(issue['second']['mesh'],'inset')

    def test_adjacent_edges_nearby_nonoverlap_and_raised_decal(self):
        b=patch([(1,0,0),(1,1,0),(0,1,0)])
        c=patch([(0,0,.002),(1,0,.002),(0,1,.002)])
        d=patch([(.50,.70,0),(.62,.63,0),(.67,.75,0)])
        self.assertFalse(coplanar_overlaps([self.a,b,c]))
        self.assertFalse(coplanar_overlaps([self.a,d]))
        self.assertTrue(coplanar_overlaps([self.a,c],plane_tolerance=.00201))

    def test_one_mesh_rotated_and_translated(self):
        transform=np.array([[1,0,0],[0,.6,-.8],[0,.8,.6]])
        points=self.a['positions']@transform.T+[12,9,-7]
        mesh=dict(positions=points,triangles=np.array([[0,1,2],[2,1,0],[0,0,0]]))
        issue,=coplanar_overlaps([mesh])
        self.assertAlmostEqual(issue['overlap_area'],.5)


class MaterialTests(unittest.TestCase):
    def image(self, **attrs):
        mesh=patch([(-1,-.75,0),(1,-.75,0),(-.6,.80,0)])
        mesh.update(uv=np.array([[0.,0.],[1.,0.],[.2,1.]]),color=(113,99,85))
        mesh.update(attrs)
        return np.asarray(render_frame([mesh],(.02,.10,2.2),(0,0,0),47,
            size=(84,80),background=(1,2,3),point_lights=[((.22,.33,1.15),(.8,.65,.5),.52)]))

    def test_roughness_and_packed_linear_channels_without_albedo_texture(self):
        rough=self.image(metallic=1.,roughness=1.)
        polished=self.image(metallic=1.,roughness=.12)
        self.assertGreater(np.max(np.abs(rough.astype(float)-polished)),10)
        packed=np.array([[[45,95,172]]],np.uint8)
        reference=self.image(metallic=.8*172/255,roughness=.7*95/255)
        mapped=self.image(metallic=.8,roughness=.7,metallic_roughness_texture=packed)
        np.testing.assert_array_equal(reference,mapped)
        packed[:,:,0]=229
        np.testing.assert_array_equal(self.image(metallic=172/255,roughness=95/255),
                                      self.image(metallic_roughness_texture=packed))

    def test_unspecified_material_matches_prior_preview(self):
        # Samples from the earlier CPU renderer at this exact camera/light.
        image = self.image()
        np.testing.assert_allclose(image[[20,40,57],[32,40,26]],[
            [1,2,3], [142,124,105], [133,116,99]], atol=1)

    def test_tangent_normal_matches_geometric_normal_including_mirror(self):
        tex=np.array([[[224,128,224]]],np.uint8)
        expected=np.array([224,128,224],dtype=float)/127.5-1.
        for sign in (1.,-1.):
            uv=np.array([[0.,0.],[sign,0.],[.2*sign,1.]])
            geometric=self.image(normals=np.tile(expected*[sign,1,1],(3,1)),uv=uv)
            mapped=self.image(normal_map=tex,uv=uv)
            np.testing.assert_allclose(geometric,mapped,atol=1)
        np.testing.assert_array_equal(self.image(),self.image(normal_map=tex,normal_scale=0.))
        np.testing.assert_array_equal(self.image(),self.image(normal_map=tex,uv=np.zeros((3,2))))

    def test_invalid_data_rejected(self):
        with self.assertRaisesRegex(ValueError,'roughness'):
            self.image(roughness=1.3)
        with self.assertRaisesRegex(ValueError,'RGB8'):
            self.image(normal_map=np.zeros((2,2)))


if __name__=='__main__':
    unittest.main()
