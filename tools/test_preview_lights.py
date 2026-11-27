"""Adding local light may change surface colour but must preserve camera framing."""
import unittest
import numpy as np

from tools.costume_preview_raster import KEY, _key_visibility, render_frame


class PreviewLightsTests(unittest.TestCase):
    def test_wide_world_retains_local_contact_and_an_off_camera_cast_shadow(self):
        def plate(x, y, z, half):
            return dict(positions=np.array([[x-half,y,z-half], [x-half,y,z+half],
                                            [x+half,y,z+half], [x+half,y,z-half]]),
                        triangles=np.array([[0,1,2],[0,2,3]]))

        def above_receiver(x, height, half):
            # These plates cast at the named point from two different heights.
            return plate(x+height*KEY[0]/KEY[1], height, height*KEY[2]/KEY[1], half)

        casters = [above_receiver(0., .10, .13), above_receiver(-.75, 5., .15),
                   plate(100., 22., 200., 24.)]
        ground = np.array([[0.,0.,0.], [-.75,0.,0.], [.7,0.,0.]])
        normals = np.tile([0.,1.,0.], (3,1))
        coarse = _key_visibility(casters, ground, normals)
        focused = _key_visibility(casters, ground, normals, (np.zeros(3),3.))
        np.testing.assert_allclose(coarse[:,0], 1.)
        self.assertLess(focused[0,0], .5)
        self.assertLess(focused[1,0], .5)
        self.assertEqual(focused[2,0], 1.)

    def test_light_preserves_camera_and_falls_off_with_distance(self):
        vertices = np.array([[-.8,-.5,0],[.6,-.5,0],[-.45,.65,0]])
        mesh = (vertices, np.array([[0,1,2]]), (95,90,85))
        camera = ((.2,.1,2.8),(0,0,0),49)
        def shot(lamps):
            im = render_frame([mesh], *camera, size=(64,80), background=(0,0,0),
                              point_lights=lamps)
            return np.asarray(im)
        original = shot([])
        near = shot([((.12,.07,.7), (.55,.2,.04),.5)])
        far = shot([((.12,.07,20.), (.55,.2,.04),.5)])
        mask = original.any(axis=-1)
        self.assertTrue(mask.any())
        np.testing.assert_array_equal(near.any(axis=-1),mask)
        np.testing.assert_array_equal(far.any(axis=-1),mask)
        self.assertGreater(near[mask][:,0].mean(), far[mask][:,0].mean()+2)


if __name__ == '__main__':
    unittest.main()
