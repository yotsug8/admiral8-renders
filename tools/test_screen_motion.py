"""A continuous chase must visibly overtake its moving reference."""
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import unittest
from tempfile import TemporaryDirectory
from tools.screen_motion import chase_measurements, choose_blocking_view, choose_reaction_cut, verify_evidence, warning_exchange


class ScreenMotionTests(unittest.TestCase):
    def test_addressed_warning_needs_a_visible_recipient_response_and_then_a_hazard(self):
        rows=[]
        for frame in range(25):
            cue=4<=frame<12
            reply=13<=frame<20
            rows.append(dict(frame=frame,shot='shared',sender_eye=[0,1.,0],sender_forward=[1,0,0],
                receiver_eye=[2,1.,0],receiver_chest=[2,.6,0],receiver_hand=[2,.6 if reply else .1,0],
                sender_eye_px=[10,10],sender_aim_px=[30,10],receiver_eye_px=[50,10],
                sender_hand_px=[20,9 if cue else 18],receiver_chest_px=[50,20],
                receiver_hand_px=[50,21 if reply else 32],sender_visible=.9,receiver_visible=.85))
        def replay(track, danger=23):
            return warning_exchange(track,signal=(4,12),respond=(12,20),hazard_first=danger)
        good=replay(rows)
        self.assertFalse(good['issues'])
        self.assertEqual((good['cue_first'],good['response_first']),(4,13))
        bad=[dict(r,sender_forward=[0,0,-1]) for r in rows]
        self.assertIn('manual_cue_does_not_visibly_address_recipient',replay(bad)['issues'])
        bad=[dict(r,sender_aim_px=r['sender_eye_px']) for r in rows]
        self.assertIn('manual_cue_does_not_visibly_address_recipient',replay(bad)['issues'])
        bad=[dict(r,receiver_visible=0.) if r['frame']==9 else r for r in rows]
        self.assertIn('pair_not_continuously_visible_in_one_view',replay(bad)['issues'])
        bad=[dict(r,receiver_hand=[2,.6,0],receiver_hand_px=[50,21]) for r in rows]
        self.assertIn('recipient_does_not_move_hand_to_chest_in_response_window',replay(bad)['issues'])
        self.assertIn('hazard_arrives_before_response_can_read',replay(rows,danger=14)['issues'])

        def lowered(row,lower_world=True,lower_screen=True):
            moved=dict(row,receiver_foot=[2,0.,0],receiver_foot_px=[50,35])
            if row['frame']>=19:
                for key in ('receiver_eye','receiver_chest','receiver_hand'):
                    moved[key]=[row[key][0],row[key][1]-(.3 if lower_world else 0),row[key][2]]
                    moved[key+'_px']=[row[key+'_px'][0],row[key+'_px'][1]+(7 if lower_screen else 0)]
            return moved
        timing=dict(signal=(4,12),respond=(12,18),duck=(18,22),hazard_first=24)
        full=warning_exchange([lowered(r) for r in rows],**timing)
        self.assertEqual(full['issues'],[])
        self.assertEqual(full['duck_first'],19)
        for world,screen in ((True,False),(False,True),(False,False)):
            wrong=warning_exchange([lowered(r,world,screen) for r in rows],**timing)
            self.assertIn('recipient_not_visibly_lowered_before_hazard',wrong['issues'])
        stood_up=[lowered(r) if r['frame']<24 else lowered(r,False,False) for r in rows]
        self.assertIn('recipient_not_visibly_lowered_before_hazard',
                      warning_exchange(stood_up,**timing)['issues'])

    def test_reaction_keeps_cause_old_pose_and_settled_result_readable(self):
        visible={i:True for i in range(20,60)}
        options=dict(previous_last=22,change_first=36,settled_first=45,end=54,
                     visible=visible,fps=24,old_hold_s=.25,result_hold_s=.25)
        self.assertEqual(choose_reaction_cut(**options,preferred=26)['selected'],26)
        self.assertEqual(choose_reaction_cut(**options,preferred=38)['selected'],30)
        for diff in ({'previous_last':31},{'end':49},{'visible':visible | {41:False}}):
            self.assertIsNone(choose_reaction_cut(**(options|diff))['selected'])
        self.assertEqual(choose_reaction_cut(**(options|{'visible':visible|{24:False}}),
                                             preferred=23)['selected'],25)

    def test_camera_selection_uses_visible_approach_hold_and_restart(self):
        times = [i/24 for i in range(49)]
        distance = [min(t,.5) + max(0,t-1.5) for t in times]
        def camera(scale, sign=1):
            return [(t,'wide',.45 + sign*scale*d + .03*t,.75+.03*t,d)
                    for t,d in zip(times,distance)]
        clear = camera(.24)
        views = {'tracking_only': camera(.02), 'wide': clear, 'medium':camera(.28)}
        views['cut_at_restart'] = [(*r[:1], 'reaction' if r[0]>=1.48 else r[1], *r[2:]) for r in clear]
        views['hidden'] = [(*r[:2],None if r[0]==1.5 else r[2],*r[3:]) for r in clear]
        views['world_creep'] = [(*r[:4],r[4] + max(0,min(1,r[0]-.5))*.1) for r in clear]
        opts = dict(hold=(.5,1.5),subject_length=1.)
        result = choose_blocking_view(views,**opts)
        self.assertEqual(result['selected'],'medium')
        for key,issue in [('tracking_only','start_travel_too_small'),('cut_at_restart','cut_within_event'),
                          ('hidden','subject_or_landmark_hidden'),('world_creep','hold_is_moving')]:
            self.assertIn(issue,result['candidates'][key]['issues'])
        self.assertIsNone(choose_blocking_view({'weak':views['tracking_only']},**opts)['selected'])
        self.assertEqual(choose_blocking_view({'left':camera(.24,-1)},direction=-1,**opts)['selected'],'left')

    def test_screen_jump_and_short_pause_are_not_readable_departures(self):
        rows = [(i/24,0,.25 + .2*(i>=18),.6,float(i>=18)) for i in range(26)]
        def issues(hold):
            return choose_blocking_view({'fixed':rows},hold=hold,subject_length=1.,
                       require_approach=False)['candidates']['fixed']['issues']
        self.assertIn('start_travel_too_abrupt',issues((0,.5)))
        self.assertIn('no_sustained_rest',issues((0,.15)))

    def test_original_alpha_cutout_remains_visible_as_a_coloured_landmark(self):
        import numpy as np
        from examples.engine_proofs.crossing_framing import _label
        from tools.costume_preview_raster import render_frame
        mesh=dict(positions=np.array([[-1,-1,0],[1,-1,0],[1,1,0],[-1,1,0.]]),
                  triangles=np.array([[0,1,2],[0,2,3]]),
                  uv=np.array([[0,0],[1,0],[1,1],[0,1.]]),alpha_cutoff=.5)
        texture=np.zeros((2,4,4),np.uint8)
        texture[:,:2,3]=255
        mesh['texture']=texture
        image=np.asarray(render_frame([_label(mesh,(0,255,0))],(0,0,4),(0,0,0),40,
                                     size=(64,64),lighting='flat',background=(0,0,0)))
        visible=image[...,1]>140
        self.assertGreater(visible[:,:32].sum(),100)
        self.assertEqual(visible[:,36:].sum(),0)

    def test_separately_placed_entity_can_occlude_the_tracked_motion(self):
        import numpy as np
        from examples.engine_proofs.crossing_framing import _frame_labels
        from tools.costume_preview_raster import render_frame
        coords=np.array([[-1,-1,0],[1,-1,0],[1,1,0],[-1,1,0.]])
        cart=dict(positions=coords,triangles=np.array([[0,1,2],[0,2,3]]))
        flag=dict(cart,positions=coords+[0,0,.5])
        def red_pixels(groups):
            image=np.asarray(render_frame(_frame_labels(groups,{}),(0,0,4),(0,0,0),40,
                                         size=(64,64),lighting='flat',background=(0,0,0)))
            return (image[...,0]>180).sum()
        self.assertGreater(red_pixels({'siege':[cart]}),100)
        self.assertEqual(red_pixels({'siege':[cart],'flag':[flag]}),0)

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),'FFmpeg/FFprobe required')
    def test_stop_contract_replays_same_evidence_used_to_pick_the_camera(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp)
            subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','color=s=32x24:r=24',
                '-frames:v','49','-c:v','libx264',str(root/'clock.mp4')],check=True)
            (root/'scene.py').write_text('# Synthetic timing fixture.',encoding='utf8')
            def record(name):
                return {'path':name,'sha256':hashlib.sha256((root/name).read_bytes()).hexdigest()}
            video,source=record('clock.mp4'),record('scene.py')
            rows=[]
            for i in range(49):
                t=i/24
                x=min(t,.5)+max(0,t-1.5)
                rows.append([t,'main',.25+.3*x,.75,x])
            track=dict(beat_id='yield',fps=24,direction=1,subject_length_m=1.,hold_s=[.5,1.5],
                       staging_samples=rows,video_sha256=video['sha256'],source_sha256=source['sha256'])
            def replay():
                (root/'track.json').write_text(json.dumps(track),encoding='utf8')
                receipt=dict(kind='screen_motion',beat_id='yield',interval_s=[0,2],video=video,
                             source=source,track=record('track.json'))
                return verify_evidence(root,receipt,required_events=['stop','start'])
            self.assertEqual(replay(),[])
            # Keep plausible timing and authored world path but suppress the visible restart.
            for row in rows[36:]:
                row[2]=rows[36][2]
            self.assertIn('screen motion: start_travel_too_small',replay())
            rows.pop(24)
            self.assertIn('skips a displayed frame',str(replay()))
    def test_overtake_and_exit_with_dolly(self):
        rows=[(0,.10,.33,.62,0),(.25,.11,.35,.62,0),(.5,.16,.39,.60,.13),
              (.75,.54,.47,.56,1.4),(1,.93,.58,.51,3.),(1.25,None,.66,.48,4.7)]
        result=chase_measurements(rows,direction=1,launch_time=.25,body_width=.5)
        self.assertTrue(result['crossed_pace_in_view'])
        self.assertTrue(result['exited_after_motion'])
        self.assertEqual(result['preload_body_widths'],0)
        self.assertGreater(result['screen_widths_s_vs_landmark'],1)
        mirrored=[(t,None if a is None else 1-a,1-b,1-c,-d) for t,a,b,c,d in rows]
        left=chase_measurements(mirrored,direction=-1,launch_time=.25,body_width=.5)
        self.assertEqual(result['crossed_pace_in_view'],left['crossed_pace_in_view'])
        self.assertAlmostEqual(result['screen_widths_s_vs_landmark'],left['screen_widths_s_vs_landmark'])

    def test_world_speed_alone_does_not_make_an_overtake(self):
        rows=[(i/4,.5,.6+i*.02,None,i*2.) for i in range(6)]
        result=chase_measurements(rows,launch_time=.25,body_width=.5)
        self.assertGreater(result['peak_body_widths_s'],10)
        self.assertFalse(result['crossed_pace_in_view'])
        self.assertFalse(result['exited_after_motion'])
        self.assertIsNone(result['screen_widths_s_vs_landmark'])

    def test_hidden_crossing_is_not_a_visible_overtake(self):
        rows=[(0,.10,.30,.2,0),(.1,.14,.32,.2,0),(.2,None,.35,.2,.15),
              (.3,.62,.42,.2,.32),(.4,.90,.46,.2,.54),(.5,None,.48,.2,.90)]
        result=chase_measurements(rows,launch_time=.1,body_width=.5)
        self.assertFalse(result['crossed_pace_in_view'])

    def test_station_race_exits_before_finish_insert(self):
        from examples.engine_proofs import station_sprint as scene
        size=(256,144)
        before,after=scene.masks(3.5,'staged',size),scene.masks(4.25,'staged',size)
        self.assertLess(before[0],before[1])
        self.assertGreater(after[0],after[1])
        t=115/24
        camera=scene.camera(t)
        for shape in (scene.porter,scene.parcel):
            verts=shape(t,'staged')['positions']
            self.assertGreater(min(scene.project(v,camera,size)[0] for v in verts),size[0])
        # Both are parked in the arrival insert, ahead of the train's nose.
        self.assertGreater(scene.movement(5.6,'staged'),scene.engine_front(5.6))
        self.assertLess(scene.movement(5.6,'flat'),scene.engine_front(5.6))

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),'FFmpeg/FFprobe required')
    def test_replay_uses_contract_and_exact_frame_coverage(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp)
            subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','color=s=32x24:r=24',
                '-frames:v','6','-c:v','libx264',str(root/'fixture.mp4')],check=True)
            (root/'fixture.py').write_text('"""Synthetic diagnostic fixture."""','utf8')
            def record(name):
                return {'path':name,'sha256':hashlib.sha256((root/name).read_bytes()).hexdigest()}
            def write(doc):
                (root/'track.json').write_text(json.dumps(doc),'utf8')
                return dict(kind='screen_motion',beat_id='race',interval_s=[0,5/24],
                            video=record('fixture.mp4'),source=record('fixture.py'),track=record('track.json'))
            rows=[[i/24,hero,pace,.40,world] for i,(hero,pace,world) in enumerate(
                ((.11,.30,0),(.11,.30,0),(.23,.33,.15),(.61,.40,.75),(.91,.47,1.55),(None,.52,2.40)))]
            doc=dict(beat_id='race',samples=rows,fps=24,direction=1,launch_time=1/24,body_width_m=.5,
                     final_subject_extent_x=[1.02,1.4],source_sha256=record('fixture.py')['sha256'],
                     video_sha256=record('fixture.mp4')['sha256'])
            receipt=write(doc)
            events=['acceleration','overtake','exit']
            self.assertEqual(verify_evidence(root,receipt,required_events=events),[])
            doc['claimed_passed']=True
            doc['final_subject_extent_x']=[.45,.65]
            self.assertTrue(verify_evidence(root,write(doc),required_events=['exit']))
            doc['samples']=rows[:2]+rows[3:]
            self.assertTrue(verify_evidence(root,write(doc),required_events=['overtake']))
