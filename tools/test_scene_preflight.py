"""Regressions for previously invisible defects. No frames are rendered in Blender."""
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image

from tools.paths import BLENDER
from tools.scene_preflight import GEOMETRY, compare_screen_layer, fit, measure, project_checks, require_action_contacts, reversals, unresolved
from tools.blender.export_render_job import digest,record_origin,shot_origin


class PixelTests(unittest.TestCase):
    def test_custom_script_and_nested_stage_cannot_be_treated_as_flat_video(self):
        with TemporaryDirectory() as directory:
            root=Path(directory)
            project=root/'project.json'
            project.write_text('{}')
            script=root/'shot.py'
            script.write_text('from bpy import context')
            review=dict(artifacts=[dict(role='source',path=script.name,sha256=digest(script)),
                                   dict(role='video',path='movie.mp4')])
            with self.assertRaisesRegex(ValueError,'missing from the source manifest'):
                project_checks(project, review)
            script.write_text('print("build")')
            review['artifacts'][0]['sha256']=digest(script)
            nested=root/'work'/'stages'/'latest'
            nested.mkdir(parents=True)
            (nested/'shot.blend').touch()
            with self.assertRaisesRegex(ValueError,'missing from the source manifest'):
                project_checks(project, review)
            from tools.finish_film import finish_film
            project.write_text(json.dumps(dict(finish={}, story={}, review=dict(preview=review))))
            with self.assertRaisesRegex(ValueError,'missing from the source manifest'):
                finish_film(project)
            from tools.blender.run_render_job import run_revision
            base=root/'base.mp4'
            base.write_bytes(b'private edit')
            (root/'insert.mp4').write_bytes(b'insert')
            revision=root/'revision.json'
            revision.write_text(json.dumps(dict(schema_version=1,request='edit',base=base.name,
                base_sha256=digest(base),insert='insert.mp4',replace_at=0,out='revised.mp4')))
            with patch('tools.blender.assemble_shots.replace_frames') as assemble:
                with self.assertRaisesRegex(ValueError,'missing from the source manifest'):
                    run_revision(revision)
                assemble.assert_not_called()
            self.assertFalse((root/'revised.mp4').exists())

    def test_planned_hand_contact_requires_its_own_in_shot_geometry(self):
        beats = [dict(id='catch', interaction='prop_transfer', frames=[20, 28])]
        contact = dict(kind='plant', beat='catch', frames=[106, 107])
        require_action_contacts(beats, [contact], [100, 112], 15)
        for relations in ([], [dict(contact, beat='other')], [dict(contact, frames=[100, 105])]):
            with self.assertRaisesRegex(ValueError, 'catch'):
                require_action_contacts(beats, relations, [100, 112], 15)
        require_action_contacts(beats, [], [100, 105], 15)

    def test_overlay_only_explains_pulse_when_original_plate_is_stable(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            mask = Image.new('RGB', (30, 30), 'black')
            mask.paste('white', (12, 0, 19, 30))
            mask.save(root / 'layer.png')
            for frame in (1, 2, 3):
                Image.new('RGB', mask.size, (40, 40, 40)).save(root / f'{frame}.png')
            spec = dict(image=root / 'layer.png', plates=str(root / '%d.png'), opacity=.38)
            track = [[.2, .5], [.5, .5], [.8, .5]]
            decoded = [40, 122, 40]
            self.assertIsNotNone(compare_screen_layer(spec, 2, track, decoded, {}))
            Image.new('RGB', mask.size, (70, 70, 70)).save(root / '2.png')
            self.assertIsNone(compare_screen_layer(spec, 2, track, decoded, {}))

    def test_local_reversal_and_translated_pattern(self):
        rng=np.random.default_rng(22)
        image=rng.integers(64,155,size=(64,64),dtype=np.int16)
        flash=image.copy()
        flash[16:32,16:32]+=48
        self.assertTrue(any(x==1 and y==1 for x,y,_ in reversals(image,flash,image)))
        self.assertFalse(any(0<x<3 and 0<y<3 for x,y,_ in
                             reversals(np.roll(image,-1,axis=1),image,np.roll(image,1,axis=1))))

    def test_intent_applies_only_to_pair_interval_and_amplitude(self):
        finding=dict(kind='penetration',subjects=['glove','handle'],samples=[[2,.003],[3,.012],[4,.003]])
        rules={'intent':[dict(kind='penetration',subjects=['glove','handle'],frames=[2,4],maximum=.005,reason='soft grip')]}
        self.assertEqual(unresolved([finding],rules)[0]['frame'],3)
        finding['samples']=[[4,.003]]
        self.assertEqual(len(unresolved([finding],rules)),1)
        finding['samples']=[[2,.003]]
        self.assertFalse(unresolved([finding],rules))


@unittest.skipUnless(shutil.which(BLENDER) and shutil.which('ffmpeg'),'Requires Blender and FFmpeg')
class StageTests(unittest.TestCase):
    def test_deformation_backdrop_fitting_and_delivery(self):
        with TemporaryDirectory() as directory:
            r=Path(directory)
            (r/'scenes').mkdir()
            scene=r/'scenes/stage.blend'
            rules=r/'relations.json'
            builder=r/'build.py'
            builder.write_text("""
import bpy,sys
from pathlib import Path
from mathutils import Vector
from actor_performance import hinge
from math import isclose
args=sys.argv[sys.argv.index('--')+1:]
s=bpy.context.scene
bpy.ops.object.select_all(action='SELECT')
bpy.ops.object.delete()
for length in (.002,1.0):
    start=Vector((0,0,0)); joint=Vector((0,0,length)); end=joint*2
    for goal in (start, end*.65, end*3):
        m,e=hinge(start,joint,end,goal,end)
        assert isclose((m-start).length,length,rel_tol=1e-4)
        assert isclose((e-m).length,length,rel_tol=1e-4)
def box(name,pos,size):
    bpy.ops.mesh.primitive_cube_add(size=1,location=pos)
    o=bpy.context.object;o.name=name;o.scale=size;return o
floor=box('Support',(0,0,-.05),(8,8,.1))
loose=box('Load',(0,0,.32),(.4,.4,.4))
box('Socket',(1.5,0,.5),(.2,.2,.2))
box('Tip',(1.52,0,.5),(.2,.2,.2))
from scene_surfaces import plane_step, Surface
dg=bpy.context.evaluated_depsgraph_get()
box_a=bpy.data.objects['Socket'];box_b=bpy.data.objects['Tip']
top=next(p.index for p in box_a.data.polygons if p.normal.z>.9)
def seam():
    bpy.context.view_layer.update()
    return plane_step(Surface(box_a,dg),Surface(box_b,dg),top,top)[0]
assert seam()<.00001
box_b.location.z+=.012
assert abs(seam()-.012)<.00001
box_b.location.z-=.012
w=box('Moving skin',(-2,0,.32),(.2,.2,.2))
w.shape_key_add(name='Basis')
k=w.shape_key_add(name='Reach')
for p in k.data:p.co.x+=10
for f,v in [(1,0),(3,1),(5,0)]: k.value=v;k.keyframe_insert(data_path='value',frame=f)
cam=bpy.data.objects.new('Camera',bpy.data.cameras.new('Camera'))
s.collection.objects.link(cam);s.camera=cam
cam.location=(0,-6,2);cam.rotation_euler=(Vector((0,0,.4))-cam.location).to_track_quat('-Z','Y').to_euler()
s.frame_start=1;s.frame_end=6;s.render.fps=24
s.render.resolution_x=64;s.render.resolution_y=64;s.render.resolution_percentage=100
s.frame_set(1);bpy.ops.wm.save_as_mainfile(filepath=args[0])
""".replace('from actor_performance import hinge',
              f'import sys;sys.path.insert(0,{str(GEOMETRY.parent)!r})\nfrom actor_performance import hinge'),encoding='utf8')
            subprocess.run([BLENDER,'-b','--factory-startup','--python-exit-code','1','-P',str(builder),'--',str(scene)],
                           check=True,stdout=subprocess.DEVNULL)
            original=digest(scene)
            fixed=r/'scenes/fixed.blend'
            rules.write_text(json.dumps({'relations':[
                dict(kind='rest',a='Load',b='Support',frames=[1,7],tolerance_m=.001,fit_limit_m=.15),
                dict(kind='joint',a='Tip',vertex=0,b='Socket',target_vertex=0,frames=[1,7],tolerance_m=.001,fit_limit_m=.03)]}))
            fit(scene,rules,fixed)
            self.assertEqual(original,digest(scene))
            self.assertTrue(fixed.is_file())
            movie=r/'preview.mp4'
            subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','color=blue:s=64x64:r=24',
                            '-frames:v','6','-pix_fmt','yuv420p',str(movie)],check=True)
            plan=json.loads(rules.read_text())
            plan['relations']+=[
                dict(kind='clearance',a='Moving skin',b='Load',frames=[1,7],tolerance_m=.005),
                dict(kind='backdrop',frames=[1,7],region=[0,0,1,1],depth_m=[15,30],min_fill=.25)]
            rules.write_text(json.dumps(plan))
            data=measure(scene,movie,r/'measured.json',rules=rules)
            kinds={f['kind']:f for f in data['findings']}
            self.assertAlmostEqual(kinds['rest']['peak'],.12,places=4)
            self.assertAlmostEqual(kinds['joint']['peak'],.02,places=4)
            self.assertEqual(kinds['backdrop']['hits'],0)
            self.assertIn(3,[t for t,_ in kinds['clearance']['samples']])
            self.assertNotIn(1,[t for t,_ in kinds['clearance']['samples']])
            audit=measure(fixed,movie,r/'fixed.json',rules=rules)
            self.assertFalse({'rest','joint'} & {f['kind'] for f in audit['findings']})
            pulse=r/'pulse.mp4'
            # A known optical pulse over a static visible floor patch. The camera
            # tracks its surface back into the neighbouring full-resolution frames.
            frames=np.full((10,64,64),74,'u1')
            frames[1::2,32:64,16:48]=158
            subprocess.run(['ffmpeg','-v','error','-f','rawvideo','-pixel_format','gray','-video_size','64x64',
                            '-framerate','24','-i','pipe:0','-pix_fmt','yuv420p',str(pulse)],
                           input=frames.tobytes(),check=True)
            from tools.scene_preflight import check_picture,check_tracked_pixels
            g=dict(data,frames=[1,7],cuts=[],cameras=[[1,'Camera']],fps=24,aspect=1)
            events,_=check_picture(pulse,dict(g,frames=[1,11]),0)
            self.assertTrue(events)
            # Keep centres within the six authored frames for the reprojection.
            for e in events: e['samples']=[s for s in e['samples'] if 1<s[0]<6]
            confirmed=check_tracked_pixels(fixed,pulse,events,g,0,None,r)
            self.assertTrue(any(f['kind']=='surface_pulse' for f in confirmed))
            from tools.scene_preflight import receiver_pulses
            def sample_tracks(blocker):
                return [dict(surface='Plane',camera='Camera',light='Sun',samples=[
                    [f,x,.7,blocker(f)] for f in range(1,11)]) for x in (.45,.49)]
            self.assertTrue(receiver_pulses(sample_tracks(lambda f:None),pulse,1,0,None,{}))
            self.assertFalse(receiver_pulses(sample_tracks(lambda f:'Moving shade' if f%2 else None),
                                            pulse,1,0,None,{}))
            project=r/'project.json'
            project.write_text(json.dumps({'story':{'frames':6},'scene_checks':[{'scene':'scenes/stage.blend','rules':rules.name}]}))
            review={'artifacts':[dict(role='source',path='scenes/stage.blend',sha256=original),
                                 dict(role='video',path=movie.name,sha256=digest(movie))]}
            with self.assertRaisesRegex(ValueError,'Missing camera timeline'):
                project_checks(project,review)
            record_origin(project,movie,[shot_origin(original,[1,7])])
            with self.assertRaisesRegex(ValueError,'Missing current measured'):
                project_checks(project,review)
            with self.assertRaisesRegex(ValueError,'Rigid fit saved'):
                project_checks(project,review,generate=True)
            self.assertEqual(original,digest(scene))
            state=json.loads(project.read_text())
            state['review']={'preview':review}
            project.write_text(json.dumps(state))
            job=r/'job.json'
            job.write_text(json.dumps(dict(schema_version=1,scene='scenes/stage.blend',out='output',
                                           frames=[1,7],fps=24,size=[64,64])))
            # Recover the real findings even if a prior report was accidentally emptied.
            cached=next((r/'qa/preflight').glob('*.json'))
            previous=json.loads(cached.read_text(encoding='utf8'))
            cached.write_text(json.dumps(dict(previous,findings=[],unresolved=[])),encoding='utf8')
            from tools.blender.run_render_job import run_job
            with patch('tools.blender.run_render_job.render_job') as expensive:
                with self.assertRaisesRegex(ValueError,'Rigid fit saved'):
                    run_job(job)
                expensive.assert_not_called()
            self.assertTrue(json.loads(cached.read_text(encoding='utf8'))['findings'])
            # A genuinely clear physical stage can progress with the intentionally bare background.
            clear=r/'scenes/clear.blend'
            code="import bpy; bpy.data.objects.remove(bpy.data.objects['Moving skin'],do_unlink=True); "
            code+=f"bpy.ops.wm.save_as_mainfile(filepath={str(clear)!r})"
            subprocess.run([BLENDER,'-b',str(fixed),'--python-exit-code','1','--python-expr',code],
                           check=True,stdout=subprocess.DEVNULL)
            state['scene_checks'][0]['scene']='scenes/clear.blend'
            review['artifacts'][0].update(path='scenes/clear.blend',sha256=digest(clear))
            rules.write_text(json.dumps({'relations':plan['relations'][:2],'intent':[
                dict(kind='empty_depth',subjects=['Camera'],frames=[1,7],maximum=1,
                     reason='Isolated product framing against an empty studio background')]}))
            project.write_text(json.dumps(state))
            with self.assertRaisesRegex(ValueError,'differs from the produced preview'):
                project_checks(project,review,generate=True)
            record_origin(project,movie,[shot_origin(digest(clear),[1,7])])
            self.assertTrue(project_checks(project,review,generate=True))
            with self.assertRaisesRegex(ValueError,'camera or interval'):
                project_checks(project,review,job=({'frames':[1,7],'camera':'Another camera'},clear))
