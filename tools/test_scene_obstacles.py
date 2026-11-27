"""Anti-tunnelling and evidence regressions for the portable obstacle gate."""
import copy
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import numpy as np

from tools.scene_obstacles import audit_route, box, route_from_posed_meshes, verify_receipt, write_receipt


def crossing():
    return {'duration':1.,'tracks':{'case':{'hull':box([0,0,0],[.2,.2,.2]),
                'keys':[[0.,[-3,0,0]],[1.,[1,0,0]]]}},
            'obstacles':{'wall':box([0,0,0],[.08,2,2])}}


class RouteTests(unittest.TestCase):
    def test_synchronized_duck_and_between_sample_passage(self):
        def make_route(duck, moving_barrier):
            samples = []
            for when, x, height in [(0,-2,2), (.3,-1,1), (.7,1,1), (1,2,2)]:
                h = height if duck else 2
                samples.append((when, {
                    'load': [{'positions': box([x,1.75,0],[.4,.4,.6])['vertices']}],
                    'worker': [{'positions': box([0,h/2,0],[.4,h,.4])['vertices']}]}))
            return route_from_posed_meshes(samples, 1, mover='load', obstacle='worker',
                                          deforming_obstacle=moving_barrier)
        self.assertTrue(audit_route(make_route(True, True))['passed'])
        # An all-time envelope wrongly accuses the ducked worker of a collision.
        self.assertFalse(audit_route(make_route(True, False))['passed'])
        route = make_route(False, True)
        hit, = audit_route(route)['hits']
        self.assertAlmostEqual(hit['start'], .42)
        self.assertAlmostEqual(hit['end'], .58)
        route['obstacles']['worker']['bounds'].pop(1)
        self.assertAlmostEqual(audit_route(route)['hits'][0]['start'], .42)

    def test_invalid_synchronized_obstacle_cannot_be_silently_skipped(self):
        route = crossing()
        route['obstacles']['wall'] = {'bounds': [[0,[0,0,0],[1,1,1]]]}
        with self.assertRaises(ValueError):
            audit_route(route)

    def test_clear_actor_origins_cannot_hide_protruding_posed_geometry(self):
        def mesh(center, size):
            return {'positions': box(center, size)['vertices']}
        def route(cargo_length):
            frames = []
            for t,x in [(0,-2),(.5,0),(1,2)]:
                frames.append((t,{'cart':[mesh([x,1,1],[.3,.8,.3]),
                                          mesh([x,1,.8],[.2,.1,cargo_length])],
                                   'guard':[mesh([0,1,0],[.6,2,.6])]}))
            return route_from_posed_meshes(frames,1,mover='cart',obstacle='guard')
        self.assertTrue(audit_route(route(.2))['passed'])
        self.assertFalse(audit_route(route(1.4))['passed'])

    def test_between_sample_collision_and_grazing(self):
        doc=crossing()
        hit,=audit_route(doc)['hits']
        self.assertAlmostEqual(hit['start'],.715,places=5)
        self.assertAlmostEqual(hit['end'],.785,places=5)
        doc['tracks']['case']['keys']=[[0,[-3,1.1,0]],[1,[1,1.1,0]]]
        self.assertTrue(audit_route(doc)['passed'])

    def test_fully_enclosed_solid_is_blocked(self):
        doc=crossing()
        doc['tracks']['case']['keys']=[[0,[0,0,0]],[1,[0,0,0]]]
        doc['obstacles']['wall']=box([0,0,0],[1,1,1])
        self.assertEqual(audit_route(doc)['hits'][0]['end'],1.)

    def test_overlapping_aabbs_of_separate_diagonal_planks_are_clear(self):
        doc=crossing()
        hull=box([0,0,0],[2,.2,.18])
        s=np.sqrt(.5)
        rotation=np.array([[s,0,s],[0,1,0],[-s,0,s]])
        hull['vertices']=(np.asarray(hull['vertices'])@rotation.T).tolist()
        doc['obstacles']['wall']=hull
        doc['tracks']['case']={'hull':hull,'keys':[[0,[.21,0,.21]],[1,[.21,0,.21]]]}
        self.assertTrue(audit_route(doc)['passed'])

    def test_open_concave_solid_and_untested_intervals_are_rejected(self):
        doc=crossing()
        doc['tracks']['case']['keys'][0][0]=.25
        with self.assertRaises(ValueError): audit_route(doc)
        doc=crossing()
        doc['tracks']['case']['hull']['faces'].pop()
        with self.assertRaises(ValueError): audit_route(doc)
        doc=crossing()
        doc['obstacles']['wall']['vertices'][7]=[0.,0.,0.]
        with self.assertRaises(ValueError): audit_route(doc)

    @unittest.skipUnless(shutil.which('ffprobe') and shutil.which('ffmpeg'),'requires media tools')
    def test_receipt_recomputes_all_revisions_geometry_and_video_length(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td)
            route,source,video,out=[root/f for f in ('route.json','source.py','video.mp4','report.json')]
            source.write_text('# an authored scene',encoding='utf8')
            subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','color=blue:s=32x32:r=24',
                            '-t','1','-pix_fmt','yuv420p',str(video)],check=True)
            doc=crossing()
            route.write_text(json.dumps(doc),encoding='utf8')
            receipt=write_receipt(route,video,source,out,root)
            def verify():
                return verify_receipt(out,root,receipt['video']['sha256'],receipt['source']['sha256'])
            self.assertTrue(verify())
            forged=copy.deepcopy(receipt)
            forged['result'].update(passed=True,hits=[])
            out.write_text(json.dumps(forged),encoding='utf8')
            self.assertIn('recomputed',verify()[0])
            self.assertTrue(verify_receipt(out,root,'0'*64,receipt['source']['sha256']))
            doc['tracks']['case']['keys']=[[0,[-3,2,0]],[1,[1,2,0]]]
            route.write_text(json.dumps(doc),encoding='utf8')
            receipt=write_receipt(route,video,source,out,root)
            self.assertEqual(verify(),[])
            source.write_text('# new pose',encoding='utf8')
            self.assertIn('digest',verify()[0])
            doc['duration']=.5
            doc['tracks']['case']['keys'][-1][0]=.5
            route.write_text(json.dumps(doc),encoding='utf8')
            with self.assertRaisesRegex(ValueError,'complete video'): write_receipt(route,video,source,out,root)


if __name__=='__main__':unittest.main()
