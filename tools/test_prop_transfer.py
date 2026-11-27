import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import numpy as np

from tools.prop_transfer import (PropHandoff, _sweep, audit, check_adjustment, check_silhouette,
                                 contact_sequence, file_record, measure_adjustment, verify_evidence)


def simple_carry():
    time=np.arange(9)/8
    pos=np.column_stack((np.maximum(0,time-.25),np.ones(9),0*time))
    contacts=pos[:,None]+[[[-.04,0,0],[.04,0,0]]]
    settings=dict(id='parcel',terminal='hand',fps=8,max_speed_m_s=2,
                  grip_tolerance_m=.002,wall_tolerance_m=.001,min_visible_fraction=.25,
                  min_visible_pixels=5,beat_id='lift')
    return dict(time=time,ids=np.full((9,1),'parcel'),owner=np.where(time<.25,'source','hand'),
                centers=pos[:,None],radii=np.array([.04]),pads=contacts.copy(),grips=contacts,
                spec=json.dumps(settings),visible_pixels=np.full((9,2),40),
                projected_pixels=np.full((9,2),60),image_time=time)


class PropTransferTests(unittest.TestCase):
    def test_adjustment_requires_a_visible_change_in_contact_and_the_adjusted_pose_after_release(self):
        frames=np.arange(12)
        displacement=np.array([0,0,0,0,.02,.04,.04,.04,.04,.04,.04,.04])
        gap=np.where((frames>=3)&(frames<7),.001,.12)
        options=dict(before=(0,3),manipulation=(3,8),released=(9,12),touch_m=.01,
                     clear_m=.05,min_move_m=.02,min_move_px=3.,settle_m=.005)
        def check(distance,projected):
            local=np.zeros((12,1,3));local[:,0,0]=distance
            image=np.zeros((12,1,2));image[:,0,0]=projected
            return check_adjustment(frames,local,image,gap,**options)['issues']
        self.assertEqual(check(displacement,displacement*200),[])
        self.assertIn('contact_does_not_visibly_adjust_prop_relative_to_support',
                      check(displacement,displacement*0))
        for last in (0.,-.04):
            changed=displacement.copy();changed[8:]=last
            self.assertIn('adjusted_pose_not_retained_after_release',check(changed,changed*200))
        face=np.array([[0.,0,0],[.1,0,0],[0,.1,0],[0,0,.1]])
        triangle=np.array([[-.05,-.05,0],[.05,-.05,0],[0,.05,0]])
        def replay(move):
            def sample(frame):
                origin=np.array([frame*.1,0.,0])
                center=origin+[move[frame],0,0]
                # A moving unreferenced vertex in a shared GLB buffer cannot count.
                mesh={'positions':np.vstack((triangle+center,origin+[displacement[frame],1.,0])),
                      'triangles':[[0,1,2]]}
                return face+origin,[mesh],center+[0.,0.,gap[frame]]
            return measure_adjustment(frames,sample,lambda frame,xyz:200*xyz[:,:2]-frame,
                                      **options)['issues']
        self.assertEqual(replay(displacement),[])
        self.assertIn('contact_does_not_visibly_adjust_prop_relative_to_support',
                      replay(np.zeros_like(displacement)))

    def test_projected_body_loses_readability_behind_a_foreground_slope(self):
        from tools.costume_preview_raster import render_frame
        def surface(points, color):
            return dict(positions=np.array(points, float), triangles=np.array([[0,1,2],[0,2,3]]),
                        color=color, emission=1.)
        subject = surface([[-.45,-.55,0],[.45,-.55,0],[.45,.55,0],[-.45,.55,0]], (255,0,0))
        slope = surface([[-2,-2,1],[2,-2,1],[2,.22,1],[-2,.12,1]], (0,0,0))
        def mask(meshes):
            image=render_frame(meshes,(0,0,3),(0,0,0),50,size=(80,64),
                               background=(0,0,0),lighting='flat')
            return np.asarray(image)[...,0] > 140
        alone = mask([subject])
        covered = mask([slope,subject])
        self.assertGreater(covered.sum(),25)  # a centroid or pixel floor still passes
        self.assertFalse(check_silhouette(covered,alone,min_fraction=.55,min_pixels=25)['passed'])
        self.assertTrue(check_silhouette(alone,alone,min_fraction=.55,min_pixels=25)['passed'])
        with self.assertRaisesRegex(ValueError,'mismatched pose or camera'):
            check_silhouette(alone,covered,min_fraction=.55,min_pixels=25)

    def test_regrasp_requires_observed_separation_and_return_in_their_windows(self):
        t=np.arange(13)/12
        grips=np.zeros((len(t),2,3))
        pads=grips.copy()
        pads[4:8,:,2]=.15
        schedule=[dict(state='grip',interval_s=[0,.25],min_s=.16),
                  dict(state='clear',interval_s=[.29,.62],min_s=.16),
                  dict(state='grip',interval_s=[.67,1],min_s=.16)]
        def check(p,when=t):
            return contact_sequence(when,p,grips[:len(when)],schedule,
                                    touch_m=.005,clear_m=.09,max_gap_s=1/12)
        self.assertTrue(check(pads)['passed'])
        self.assertIn('phase_2_clear_absent_or_too_short',check(grips.copy())['issues'])
        no_return=pads.copy()
        no_return[8:,:,2]=.14
        self.assertIn('phase_3_grip_absent_or_too_short',check(no_return)['issues'])
        self.assertIn('phase_3_grip_unobserved',check(pads[:9],t[:9])['issues'])
        # The world-space path repeatedly crosses the grip between these open
        # poses. A threshold on isolated frame distances would miss it.
        cross=pads.copy()
        cross[5:8:2,:,2]*=-1
        self.assertIn('phase_2_clear_absent_or_too_short',check(cross)['issues'])

    def test_parent_swap_preserves_world_rotation_translation_and_release(self):
        def hand(t):
            m=np.eye(4)
            c,s=np.cos(t),np.sin(t)
            m[:2,:2]=[[c,-s],[s,c]]
            m[0,3]=t
            return m
        rest=hand(-.36)
        shot=PropHandoff(lambda t:rest,hand,1.,2.)
        np.testing.assert_allclose(shot.world(1),rest,atol=1e-12)
        np.testing.assert_allclose(np.linalg.solve(hand(1.8),shot.world(1.8)),
                                   np.linalg.solve(hand(1.1),shot.world(1.1)),atol=1e-12)
        np.testing.assert_allclose(shot.world(2.4),shot.world(2.),atol=1e-12)
        with self.assertRaisesRegex(ValueError,'identity'):
            PropHandoff(lambda t:rest,hand,1.,2.,lambda t:rest)

    def test_transfer_material_points_and_instance_identity(self):
        self.assertTrue(audit(simple_carry())['passed'])
        parked=simple_carry()
        parked['centers'][:]=parked['centers'][0]
        self.assertIn('held_object_did_not_travel',audit(parked)['issues'])
        f=simple_carry()
        f['pads'][4,1,2]+=.06
        f['ids'][5,0]=''
        f['ids']=np.repeat(f['ids'],2,axis=1)
        f['centers'][7]+=2
        issues=audit(f)['issues']
        self.assertIn('detached_grip',issues)
        self.assertIn('identity_or_count',issues)
        self.assertIn('discontinuous_motion',issues)

    def test_side_camera_cannot_rescue_occluded_working_frame(self):
        f=simple_carry()
        f['visible_pixels'][5,0]=0
        self.assertEqual(audit(f)['issues']['not_visible_in_working_view'],[.625])

    def test_correct_fingertips_do_not_excuse_a_colliding_palm(self):
        f=simple_carry()
        f['spec']=json.dumps(dict(json.loads(f['spec']),solid_surfaces=['hand']))
        triangle=np.array([[0,-.18,-.12],[0,.15,-.12],[0,0,.23]])
        f['hand_vertices']=f['centers']+triangle
        f['hand_faces']=np.array([[0,1,2]])
        self.assertIn('hand_wall_penetration',audit(f)['issues'])
        f['hand_vertices']+=np.array([.05,0,0])
        self.assertTrue(audit(f)['passed'])

    def test_false_parent_transition_and_unsampled_interval(self):
        f=simple_carry()
        f['owner'][7]='source'
        self.assertIn('ownership',audit(f)['issues'])
        with self.assertRaisesRegex(ValueError,'coverage'):
            audit(f,[0,2])
        with self.assertRaisesRegex(ValueError,'coverage'):
            audit(f,[.125,.25])
        f['time'][3]+=.05
        with self.assertRaisesRegex(ValueError,'coverage'):
            audit(f)

    def test_swept_triangle_wall_detects_passage_between_clear_endpoints(self):
        wall=np.array([[[0,-1,-1],[0,1,-1],[0,0,1]]],float)
        a,b=np.array([-.65,0,0]),np.array([.90,0,0])
        self.assertEqual(_sweep(a,b,wall,wall,.02,.001),'wall_penetration')
        self.assertIsNone(_sweep(a+[0,2,0],b+[0,2,0],wall,wall,.02,.001))
        self.assertEqual(_sweep(a,a,wall,wall-[1,0,0],.02,.001),'wall_penetration')

    def test_open_container_requires_entry_and_real_resting_support(self):
        f=simple_carry()
        cfg=json.loads(f['spec'])
        cfg.update(terminal='container',max_speed_m_s=14)
        f['spec']=json.dumps(cfg)
        p=np.zeros((9,3))
        p[:,0]=[-1,-1,-1,0,0,0,0,0,0]
        p[:,1]=[.75,.75,.75,.75,.66,.50,.35,.24,.24]
        f['centers']=p[:,None]
        f['owner']=np.array(['source']*2+['hand']*2+['free']*3+['container']*2)
        base=np.array([[-.35,.2,-.35],[.35,.2,-.35],[.35,.2,.35],[-.35,.2,.35]])
        f['walls']=np.repeat(np.vstack((base,base+[0,.36,0]))[None],9,axis=0)
        f['faces']=np.array([[0,1,2],[2,3,0]]+[
            v for a in range(4) for b in [(a+1)%4] for v in ([a,b,b+4],[a,b+4,a+4])])
        f['rim']=np.arange(4,8)
        f['grips']=p[:,None]+[[[-.04,0,0],[.04,0,0]]]
        f['pads']=f['grips'].copy()
        f['pads'][4:]+=[0,.45,0]
        self.assertTrue(audit(f)['passed'])
        f['centers'][-2:,0,1]=.34
        self.assertIn('unsupported_deposit',audit(f)['issues'])
        f['centers'][4:,0,0]=.85
        self.assertIn('missed_deposit',audit(f)['issues'])

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),'FFmpeg tools required')
    def test_replay_binds_inner_and_outer_source_video_and_beat(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            def save(name,data):
                dest=root/name
                dest.write_bytes(data)
                return file_record(dest,root)
            source=save('scene.json',b'example')
            subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','color=s=32x32:r=8:d=1.125',
                            '-c:v','libx264',str(root/'preview.mp4')],check=True)
            video=file_record(root/'preview.mp4',root)
            tr=simple_carry()
            tr['spec']=json.dumps(dict(json.loads(tr['spec']),source_sha256=source['sha256'],
                                       video_sha256=video['sha256']))
            np.savez(root/'track.npz',**tr)
            receipt=dict(kind='prop_transfer',beat_id='lift',interval_s=[0,1],source=source,
                         video=video,track=file_record(root/'track.npz',root))
            self.assertEqual(verify_evidence(root,receipt),[])
            sequence=json.loads(tr['spec'])
            sequence.update(touch_m=.003,clear_m=.05,
                            phases=[dict(state='grip',interval_s=[0,.25],min_s=.11),
                                    dict(state='clear',interval_s=[.375,.625],min_s=.11),
                                    dict(state='grip',interval_s=[.75,1],min_s=.11)])
            grip_data={key:tr[key].copy() for key in ('time','grips','pads','image_time')}
            grip_data['pads'][3:6,:,2]+=.15
            np.savez(root/'regrasp.npz',spec=json.dumps(sequence),**grip_data)
            rereceipt=dict(receipt,kind='grip_sequence',track=file_record(root/'regrasp.npz',root))
            self.assertEqual(verify_evidence(root,rereceipt),[])
            self.assertEqual(verify_evidence(root,rereceipt,expected_final_interval=(.70,1.05)),[])
            self.assertTrue(verify_evidence(root,rereceipt,expected_final_interval=(.1,.6)))
            grip_data['pads'][6:,:,2]+=.15
            np.savez(root/'regrasp.npz',spec=json.dumps(sequence),**grip_data)
            rereceipt['track']=file_record(root/'regrasp.npz',root)
            self.assertIn('phase_3_grip_absent_or_too_short',verify_evidence(root,rereceipt)[0])
            self.assertTrue(verify_evidence(root,dict(receipt,beat_id='other')))
            self.assertTrue(verify_evidence(root,dict(receipt,video=save('different.mp4',b'changed'))))
            (root/'scene.json').write_bytes(b'changed')
            self.assertTrue(verify_evidence(root,receipt))


if __name__=='__main__':
    unittest.main()
