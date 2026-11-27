"""An animated world prop must load without the Kunkka costume paths or named bones."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import numpy as np

from tools.costume_contact_mesh import Rig
from tools.costume_gltf import _Writer


def wheel_fixture(path, defective=False, second_material=False):
    writer = _Writer()
    positions = np.array([[0, 0, 0], [1, 0, 0], [0, 1, 0]], '<f4')
    weights = np.tile([1, 0, 0, 0], (3, 1)).astype('<f4')
    if defective:
        weights[2] = 0
    attrs = dict(POSITION=writer.accessor(positions),
                 NORMAL=writer.accessor(np.tile([0., 0., 1.], (3, 1)).astype('<f4')),
                 TEXCOORD_0=writer.accessor(np.zeros((3, 2), '<f4')),
                 JOINTS_0=writer.accessor(np.zeros((3, 4), '<u2')),
                 WEIGHTS_0=writer.accessor(weights))
    wheel = writer.node('axis')
    inv = writer.add('accessors', dict(componentType=5126, count=1, type='MAT4',
                                      bufferView=writer.view(np.eye(4, dtype='<f4').tobytes())))
    skin = writer.add('skins', {'joints': [wheel], 'inverseBindMatrices': inv})
    material = writer.add('materials', {'pbrMetallicRoughness': {'metallicFactor': .4}})
    mesh = writer.add('meshes', {'primitives': [dict(attributes=attrs, material=material,
                     indices=writer.accessor(np.arange(3, dtype='<u2')))]})
    if second_material:
        first=writer.doc['meshes'][mesh]['primitives'][0]
        trim=writer.add('materials', {'pbrMetallicRoughness': {'metallicFactor': .87}})
        writer.doc['meshes'][mesh]['primitives'].append(dict(first,material=trim))
    writer.node('rim', mesh=mesh, skin=skin)
    writer.channel(wheel, 'translation', writer.accessor(np.array([0, 1], '<f4')),
                   np.array([[0, 0, 0], [2, 0, 0]], '<f4'))
    with path.open('wb') as target:
        writer.serialize(target)
    return positions


class AnimatedAssetRigTests(unittest.TestCase):
    def test_map_and_game_units_share_one_metric_at_the_authored_anchor(self):
        from examples.engine_proofs.world_assets import MapFrame
        anchor=np.array([4.4,.15,5.])
        frame=MapFrame(anchor,.4494,.84)
        scale=.4494/.84
        np.testing.assert_allclose(frame.points(anchor),anchor)
        origin=anchor+[0.,2.,0.]
        transform=np.column_stack((np.diag([1.,2.,3.]),origin))
        raw=np.array([[1.,1.,1.]])
        mesh={'positions':raw@transform[:,:3].T+origin,'_entity_matrix':transform[:,:3],
              '_entity_offset':origin,'normals':np.array([[0.,1.,0.]])}
        placed=frame.mesh(mesh)
        ref=frame.affine(transform)
        np.testing.assert_allclose(placed['positions'],raw@ref[:,:3].T+ref[:,3])
        np.testing.assert_allclose(placed['positions'],raw@placed['_entity_matrix'].T+placed['_entity_offset'])
        np.testing.assert_allclose(placed['normals'],mesh['normals'])
        np.testing.assert_allclose(np.diff(frame.points([anchor,origin]),axis=0),[[0,2*scale,0]])
        self.assertAlmostEqual(.4494/2/scale,.84/2)
        self.assertAlmostEqual((.4494*.80/.84)/scale,.80)
        with self.assertRaises(ValueError):
            MapFrame(anchor,.4494,0)

    def test_independent_skinned_prop_plays_native_animation(self):
        with TemporaryDirectory() as temp:
            path = Path(temp)/'wheel.glb'
            positions = wheel_fixture(path)
            rig = Rig.from_gltf(path)
            self.assertEqual(list(rig.parts), ['body'])
            result, normals = rig.skin('body', rig.world(rig.local('Performance', .5)))
            np.testing.assert_allclose(result, positions + [1, 0, 0])
            np.testing.assert_allclose(normals, np.tile([0, 0, 1], (3, 1)))
            self.assertEqual(rig.parts['body'].surface['metallic'], .4)
            wheel_fixture(path, second_material=True)
            multi=Rig.from_gltf(path)
            self.assertEqual([p.surface['metallic'] for p in multi.parts.values()], [.4,.87])
            trim,_=multi.skin('body.1',multi.world(multi.local('Performance',.5)))
            np.testing.assert_allclose(trim, positions+[1,0,0])
            wheel_fixture(path, defective=True)
            with self.assertRaisesRegex(ValueError, 'unbound vertices'):
                Rig.from_gltf(path)


if __name__ == '__main__':
    unittest.main()
