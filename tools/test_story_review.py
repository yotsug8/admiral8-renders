"""Real media regressions for production admission, including a spoofed positive."""
import copy
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw

from tools.blender.run_render_job import check_workspace_jobs, enclosing_workspace
from tools.project_workspace import create
from tools.review_gate import ROOT, mark_ready, sha256, validate
from tools.story_review import _check_video, story_digest
from tools.detail_capture import backdrop_run, capture_detail, capture_shot_views


class PortableSourcesTests(unittest.TestCase):
    def test_linked_gltf_buffer_and_svg_image_must_travel_with_the_source(self):
        from tools.story_review import source_members

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            def record(name):
                return {'path':name, 'sha256':sha256(root/name)}
            (root/'image.png').write_bytes(b'test-image')
            (root/'mesh.bin').write_bytes(b'mesh')
            (root/'drawing.svg').write_text('<svg><image href="image.png"/></svg>', encoding='utf8')
            (root/'model.gltf').write_text(json.dumps({'asset':{'version':'2.0'},
                                            'buffers':[{'uri':'mesh.bin'}]}), encoding='utf8')
            names = ['drawing.svg', 'model.gltf', 'image.png', 'mesh.bin']
            def members(paths):
                manifest = {'portable':True, 'files':[record(n) for n in paths]}
                (root/'inputs.json').write_text(json.dumps(manifest), encoding='utf8')
                return source_members(root, {'source':record('drawing.svg'), 'source_manifest':record('inputs.json')})
            self.assertEqual({p.name for p in members(names)},set(names))
            for absent in ('mesh.bin','image.png'):
                with self.subTest(absent=absent), self.assertRaisesRegex(ValueError, 'missing from source manifest'):
                    members([n for n in names if n!=absent])
            (root/'drawing.svg').write_text('<svg><image href="file:///user/background.png"/></svg>', encoding='utf8')
            with self.assertRaisesRegex(ValueError, 'absolute or external'):
                members(names)

    def test_missing_sibling_module_in_a_packaged_namespace(self):
        from tools.story_review import source_members
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            (root/'engine').mkdir()
            (root/'source.py').write_text('from engine.shader import light', encoding='utf8')
            (root/'engine/color.py').write_text('white = 1', encoding='utf8')
            def proof(name):
                return {'path':name,'sha256':sha256(root/name)}
            def check(files):
                (root/'manifest.json').write_text(json.dumps({'portable':True,'files':[proof(p) for p in files]}), encoding='utf8')
                return source_members(root,{'source':proof('source.py'),'source_manifest':proof('manifest.json')})
            with self.assertRaisesRegex(ValueError,'missing portable Python module'):
                check(['engine/color.py'])
            (root/'engine/shader.py').write_text('light = 1',encoding='utf8')
            self.assertIn(root/'engine/shader.py',check(['engine/color.py','engine/shader.py']))

    def test_embedded_and_internal_svg_references_are_self_contained(self):
        from tools.story_review import source_members

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            svg = root/'drawing.svg'
            svg.write_text('<svg><style>.a{fill:url(#ink)}</style><image href="data:image/png;base64,AQ=="/><use href="#face"/></svg>', encoding='utf8')
            record = {'path':svg.name,'sha256':sha256(svg)}
            manifest = root/'inputs.json'
            manifest.write_text(json.dumps({'portable':True,'files':[record]}), encoding='utf8')
            self.assertEqual(source_members(root,{'source':record,'source_manifest':{
                'path':manifest.name,'sha256':sha256(manifest)}}), {svg})


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'requires local ffmpeg/ffprobe')
class StoryReviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.work = create(Path(cls.tmp.name), 'bell', 'A pendulum passes a brass bell.')
        cls.state = cls.work/'project.json'
        doc = json.loads(cls.state.read_text(encoding='utf8'))
        scene = cls.work/'source/motion.txt'
        scene.write_text('Pendulum crosses a bell, twelve-frame fixture.', encoding='utf8')
        movie = cls.work/'renders/blocking.mp4'
        def scene_frame(frame,size):
            w,h=size
            image=Image.new('RGB',size,(37,49,67))
            brush=ImageDraw.Draw(image)
            brush.rectangle((w*.60,h*.25,w*.69,h*.72), fill=(230,187,74))
            px=w*(.2+.056*frame)
            brush.ellipse((px-w*.06,h*.41,px+w*.06,h*.58),fill=(63,198,166))
            return image
        cls.scene_frame=staticmethod(scene_frame)
        from tools.finish_film import finish_film
        frames = cls.work/'source/frames'
        frames.mkdir()
        for f in range(12):
            scene_frame(f,(160,120)).save(frames/f'p{f}.png')
        tone = cls.work/'audio/tone.wav'
        subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','sine=frequency=550:sample_rate=48000',
                        '-t','1',str(tone)],check=True)
        cls.state.write_text(json.dumps(dict(story=dict(fps=12,frames=12,target_size=[160,120]),
            finish=dict(picture=[dict(pattern='source/frames/p%d.png',first=0,count=12)],signature=False),
            review=dict(preview=dict(artifacts=[dict(role='source',path='source/motion.txt',sha256=sha256(scene))])))),
            encoding='utf8')
        finish_film(cls.state,output=movie,source_wav=tone)
        detail = cls.work/'qa/detail.png'
        cap = capture_detail(cls.work,scene_frame,6,(64,48),(160,120),scene,detail)
        def record(path):
            return {'path':path.relative_to(cls.work).as_posix(),'sha256':sha256(path)}
        doc['brief'] = {'format':'4:3'}
        for criterion in doc['requirements']:
            criterion['criterion'] = 'Inspect '+criterion['domain']
        doc['story'].update(world='Clock workshop',hero='Pendulum',items=['Bell'],
                            payoff='Arrival of the pendulum',freedom='Angle of the camera',
                            fps=12,frames=12,target_size=[160,120],
                            beats=[dict(id='pass',action='Pendulum passes bell',shot='wide',
                                        frames=[5,9],interaction='observation',checks=[])])
        doc['shots'] = [dict(id='wide',purpose='Show crossing',frames=[0,12])]
        video,src,still = record(movie),record(scene),record(detail)
        reading = cls.work/'qa/reading.json'
        reading.write_text(json.dumps(dict(mode='muted_unprompted', reviewer='fixture reader',
                    account='Fixture marker crosses the frame.',
                    observations=[{'frames':[5,9],'text':'Fixture marker crosses the frame.'}],
                    video_sha256=video['sha256'])),encoding='utf8')
        doc['review']['author']='fixture author'
        prompt_review=cls.work/'qa/prompt-review.json'
        prompt_review.write_text(json.dumps(dict(reviewer='fixture reader',reading_sha256=sha256(reading),
            contract_sha256=story_digest(doc),unmapped_requirements=[],decisions=[
                dict(quote='passes a brass bell',beat='pass',interaction='observation',verdict='observed')])),encoding='utf8')
        doc['review']['preview'] = dict(
            contract_sha256=story_digest(doc),artifacts=[dict(role=role,**rec) for role,rec in
                [('video',video),('source',src),('lookdev',still)]],
            lookdev={'frame':6,'note':'Synthetic frame for the native-size check.',
                     'capture':cap,
                     'revision':{'video':video['sha256'],'source':src['sha256'],'lookdev':still['sha256']}},
            reading=record(reading),beat_observations={'pass':0},machine_checks=[],
            prompt_review=record(prompt_review),
            observations={'audio':{'mode':'unheard'}})
        cls.template = doc

    def setUp(self):
        self.doc = copy.deepcopy(self.template)
        self.preview = self.doc['review']['preview']

    def errors(self, stage='screening'):
        self.state.write_text(json.dumps(self.doc),encoding='utf8')
        return validate(self.state,stage=stage)

    def test_screening_does_not_promote_unheard_audio_to_final(self):
        self.assertEqual(self.errors(),[])
        self.assertTrue(any(e.startswith('audio: actual') for e in self.errors('render')))

    def test_direction_from_cli_accepts_a_held_subject_and_requires_the_intended_impression(self):
        direction = {'form':'Typographic still', 'subject':'An isolated letterform',
                     'intent':'A sense of unbroken stillness', 'freedom':'Font and framing',
                     'audio':{'mode':'silent','reason':'The client requested silence'}}
        config = self.work/'type-direction.json'
        config.write_text(json.dumps(direction), encoding='utf8')
        subprocess.run([sys.executable, '-B', str(ROOT/'tools/project_workspace.py'), 'type-study',
                        '--parent', str(self.work), '--prompt', 'Hold a single letter in complete silence.',
                        '--direction', str(config)], check=True, capture_output=True)
        project = json.loads((self.work/'type-study/project.json').read_text(encoding='utf8'))
        project['story'].update(fps=12, frames=12, target_size=[160,120],
                beats=[dict(id='hold', action='Letter stays centered', shot='letter',
                            frames=[0,12], interaction='observation')])
        project['shots'] = [dict(id='letter',purpose='Contemplate the shape',frames=[0,12])]
        project['brief'] = {'format':'4:3'}
        for req in project['requirements']:
            if req['domain'] == 'acting':
                req.update(status='not_applicable', reason='Only one printed letter appears.')
            else:
                req['criterion'] = 'Inspect '+req['domain']
        self.doc = project
        self.assertEqual(self.errors('plan'),[])
        project['story']['intent'] = ''
        self.assertIn('story.intent', str(self.errors('plan')))
        project['story']['intent'] = direction['intent']
        project['requirements'][1]['reason'] = ''
        self.assertIn('not_applicable requires a reason', str(self.errors('plan')))

    def test_intent_review_cannot_be_invented_after_the_free_reading(self):
        self.doc['story'].update(form='A motion study',subject='The pendulum',
                                 intent='A crossing that feels unhurried',
                                 audio={'mode':'required','reason':'A bell was requested.'})
        self.preview['contract_sha256'] = story_digest(self.doc)
        directed = json.loads((self.work/self.preview['prompt_review']['path']).read_text('utf8'))
        directed['contract_sha256'] = story_digest(self.doc)
        path = self.work/'qa/motion-study-review.json'
        for words, verdict, rejected in [('This felt unhurried.', 'observed', True),
                                         ('Fixture marker crosses the frame.', 'unclear', True),
                                         ('Fixture marker crosses the frame.', 'observed', False)]:
            directed['intent'] = {'quote':words, 'assessment':'Fixture interpretation','verdict':verdict}
            path.write_text(json.dumps(directed),encoding='utf8')
            self.preview['prompt_review']={'path':'qa/'+path.name,'sha256':sha256(path)}
            self.assertEqual(any('intended impression' in e for e in self.errors()),rejected)

    def test_new_direction_binds_artistic_scope_separately_from_review_results(self):
        legacy = story_digest(self.doc)
        self.doc['brief']['palette'] = 'indigo'
        self.assertEqual(story_digest(self.doc), legacy)
        self.doc['story'].update(form='Poster', subject='One shape', intent='Stillness',
                                 audio={'mode':'silent','reason':'No sound by design'})
        first = story_digest(self.doc)
        req = self.doc['requirements'][0]
        req.update(status='verified', method='watched', evidence_files=['fixture'])
        self.doc['decisions'].append({'reference_candidates':'list of unreviewed candidates'})
        self.assertEqual(story_digest(self.doc), first)
        self.doc['brief']['palette'] = 'crimson'
        self.assertNotEqual(story_digest(self.doc), first)
        self.doc['brief']['palette'] = 'indigo'
        req.update(status='not_applicable', reason='Meaning intentionally unspecified')
        self.assertNotEqual(story_digest(self.doc), first)

    def test_sound_decision_checks_real_samples_and_accepts_silent_delivery(self):
        story = self.doc['story']
        original = self.work/'renders/blocking.mp4'
        removed = self.work/'renders/removed.mp4'
        encoded = self.work/'renders/empty.mp4'
        subprocess.run(['ffmpeg','-v','error','-i',str(original),'-map','0:v','-c:v','copy',
                        str(removed)],check=True)
        subprocess.run(['ffmpeg','-v','error','-i',str(removed),'-f','lavfi','-i',
                        'anullsrc=r=24000:cl=mono','-map','0:v','-map','1:a','-t','1',
                        '-c:v','copy','-c:a','aac',str(encoded)],check=True)
        story['audio'] = {'mode':'silent','reason':'A quiet study.'}
        _check_video(removed,story,'no_audio_stream')
        _check_video(encoded,story,'verified_silence')
        with self.assertRaisesRegex(ValueError,'contradicts'):
            _check_video(original,story,'unheard')
        story['audio']['mode'] = 'required'
        _check_video(original,story,'unheard')
        with self.assertRaisesRegex(ValueError,'absent'):
            _check_video(removed,story,'unheard')
        with self.assertRaisesRegex(ValueError,'only digital silence'):
            _check_video(encoded,story,'unheard')
        next(req for req in self.doc['requirements'] if req['domain']=='audio').update(
            status='not_applicable',reason='Incorrect waiver')
        self.assertIn('applicable review criterion', str(self.errors('plan')))

    def test_artist_can_locate_exposed_backing_in_an_empty_set_view(self):
        import numpy as np
        mask = np.zeros((32,64), dtype=bool)
        self.assertIsNone(backdrop_run(mask)['segment'])
        mask[:12,:38] = True
        self.assertEqual(backdrop_run(mask)['segment'],[0,11,38,12])
        mask[:,12:15] = False  # scenery actually blocks part of the edge
        self.assertEqual(backdrop_run(mask)['pixels'],23)

    def test_dense_edit_decodes_every_shot_view(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            movie = root / 'cut.mp4'
            shots = [dict(id=str(i), frames=[3*i, 3*i+3]) for i in range(37)]
            subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
                            'testsrc2=size=32x32:rate=30', '-frames:v', '111', str(movie)], check=True)
            capture = capture_shot_views(root, movie, shots, 'views')
            entries = json.loads((root / capture['path']).read_text(encoding='utf8'))['shots']
            self.assertEqual([(s['id'], s['frames']) for s in entries],
                             [(s['id'], list(range(*s['frames']))) for s in shots])

    def test_prompted_recognition_cannot_be_added_to_the_original_blind_account(self):
        path = self.work/'qa'/'unprompted-no-crossing.json'
        reading = json.loads((self.work/'qa/reading.json').read_text(encoding='utf8'))
        reading['account'] = 'The marker is moving.'
        path.write_text(json.dumps(reading), encoding='utf8')
        self.preview['reading'] = {'path':'qa/'+path.name,'sha256':sha256(path)}
        self.assertTrue(any('observer’s words' in error for error in self.errors()))

    def test_other_camera_cannot_borrow_the_portrait_or_skip_a_visible_defect(self):
        shots = [dict(id='entry', frames=[0,5], purpose='Show the door and floor'),
                 dict(id='wide', frames=[5,12], purpose='Show crossing')]
        self.doc['shots'] = shots
        self.assertTrue(any('missing decoded shot views' in e for e in self.errors()))
        capture = capture_shot_views(self.work, 'renders/blocking.mp4', shots, 'qa/views')
        receipt = json.loads((self.work/capture['path']).read_text(encoding='utf8'))
        expected = [[0,2,4], [5,8,11]]
        self.assertEqual([s['frames'] for s in receipt['shots']], expected)
        notes = {s['id']: dict(view_sha256=s['image']['sha256'], status='clear',
                               observation='The bell and floor are visible in this angle.')
                 for s in receipt['shots']}
        self.preview['shot_views'] = dict(capture=capture, observations=notes)
        def look_errors():
            return [e for e in self.errors() if e.startswith('lookdev:')]
        self.assertEqual(look_errors(), [])
        notes['entry']['status'] = 'open'
        self.assertIn('entry: unresolved', str(look_errors()))
        notes['entry']['status'] = 'clear'
        shots[0]['detail_risk'] = 'Fine lines on the floor flicker from this angle.'
        self.assertIn('native size',str(look_errors()))
        notes['entry'].update(status='checked_native',native=self.preview['lookdev'])
        self.assertIn('another camera',str(look_errors()))
        proof = capture_detail(self.work,self.scene_frame,2,(64,48),(160,120),
                               'source/motion.txt','qa/entry-native.png')
        notes['entry']['native'] = dict(frame=2,capture=proof)
        self.assertEqual(look_errors(), [])
        first, second = receipt['shots']
        first['image'] = second['image']
        path = self.work/'qa/views/mislabelled.json'
        path.write_text(json.dumps(receipt), encoding='utf8')
        self.preview['shot_views']['capture'] = dict(path='qa/views/mislabelled.json',sha256=sha256(path))
        self.assertIn('does not match the decoded edit',str(look_errors()))

    def test_mark_ready_preserves_approved_current_contract(self):
        report=self.doc['review']
        report.update(copy.deepcopy(self.preview))
        report.update(guide_sha256=sha256(ROOT/'PROJECT_GUIDE.md'),reviewed_at='2026-11-22T00:00:00Z',
                      coverage_note='Synthetic review records for the complete one-second clip.')
        revision={r['role']:r['sha256'] for r in report['artifacts'] if r['role'] in ('source','video')}
        for name,mode in [('motion','continuous_full_speed'),('audio','listened')]:
            report['observations'][name]={'mode':mode,'revision':revision,'note':'Test observation.',
                                          'evidence':report['reading']}
        for req in self.doc['requirements']:
            req.update(status='verified',method='Synthetic gate fixture.',revision=revision,
                       evidence_files=[report['reading']])
        self.preview.update({k:copy.deepcopy(report[k]) for k in
                             ('observations','guide_sha256','reviewed_at','coverage_note')})
        self.assertEqual(self.errors('final'),[])
        video = self.work/next(r['path'] for r in report['artifacts'] if r['role']=='video')
        self.assertEqual(mark_ready(self.state,movie=video),[])
        self.doc['status']='ready_for_user_review'
        self.assertEqual(json.loads(self.state.read_text('utf8')),self.doc)
        other = video.with_name('unreviewed.mp4')
        shutil.copyfile(video,other)
        self.assertIn('exact video',str(mark_ready(self.state,movie=other)))

    def test_omitted_unknown_out_of_shot_or_stale_action_blocks(self):
        self.preview['beat_observations'].clear()
        self.assertTrue(any('not identified' in s for s in self.errors()))
        self.doc['story']['beats'][0]['frames']=[10,13]
        self.assertTrue(any('frame interval' in s for s in self.errors('plan')))
        self.doc['story']['beats'][0]['frames']=[0,3]
        errors=self.errors()
        self.assertTrue(any('changed since' in s for s in errors))
        self.assertTrue(any('not identified' in s for s in errors))

    def test_self_review_and_raw_audio_claims_block(self):
        self.doc['review']['author']='fixture reader'
        self.preview['observations']['audio']['mode']='no_audio_stream'
        errors=self.errors()
        self.assertTrue(any('independent observer' in s for s in errors))
        self.assertTrue(any('file has audio' in s for s in errors))

    def test_all_unclear_and_unmapped_beats_appear_in_one_screening(self):
        first=self.doc['story']['beats'][0]
        self.doc['story']['beats']=[dict(first,id=k) for k in ('depart','pass','land')]
        self.preview['beat_observations']={k:{'index':0,'verdict':'unclear'} for k in ('depart','pass')}
        self.preview['contract_sha256']=story_digest(self.doc)
        error=next(e for e in self.errors() if e.startswith('blind reading:'))
        self.assertIn('beat depart was missed',error)
        self.assertIn('beat pass was missed',error)
        self.assertIn('beat land was not identified',error)

    def test_wrong_detail_resolution_and_shortened_edit_block(self):
        self.doc['story']['target_size']=[320,240]
        self.doc['story']['frames']=18
        self.doc['shots'][0]['frames']=[0,18]
        self.preview['contract_sha256']=story_digest(self.doc)
        errors=self.errors()
        self.assertTrue(any('native pixels' in s for s in errors))
        self.assertTrue(any('duration differs' in s for s in errors))

    def test_missing_numerical_track_or_asserted_pass_does_not_admit(self):
        self.doc['story']['beats'][0]['interaction']='prop_transfer'
        self.preview['contract_sha256']=story_digest(self.doc)
        self.assertTrue(any('missing replayable evidence' in s for s in self.errors()))
        fake=self.work/'qa/says-passed.json'
        fake.write_text('{"kind":"prop_transfer","passed":true}',encoding='utf8')
        self.preview['machine_checks']=[{'kind':'prop_transfer','path':'qa/says-passed.json','sha256':sha256(fake)}]
        self.assertTrue(any('machine checks:' in s for s in self.errors()))

    def test_overtake_and_second_grip_require_their_own_replay_even_with_empty_checks(self):
        beat = self.doc['story']['beats'][0]
        for interaction in ('grip_sequence','screen_motion'):
            with self.subTest(interaction=interaction):
                beat.update(interaction=interaction, checks=[])
                if interaction=='screen_motion':
                    beat['motion_events']=['acceleration','overtake']
                self.preview['contract_sha256']=story_digest(self.doc)
                self.assertTrue(any(interaction+': missing replayable evidence' in s
                                    for s in self.errors()))

    def test_independent_overtake_request_cannot_be_satisfied_by_speed_only(self):
        beat=self.doc['story']['beats'][0]
        beat.update(interaction='screen_motion',motion_events=['acceleration'])
        self.preview['contract_sha256']=story_digest(self.doc)
        proof=self.work/'qa/pace-intent.json'
        data=json.loads((self.work/self.preview['prompt_review']['path']).read_text('utf8'))
        data.update(contract_sha256=story_digest(self.doc))
        data['decisions'][0].update(interaction='screen_motion',motion_events=['overtake'])
        proof.write_text(json.dumps(data),encoding='utf8')
        self.preview['prompt_review']={'path':'qa/pace-intent.json','sha256':sha256(proof)}
        self.assertTrue(any('requested motion event was dropped' in s for s in self.errors()))

    def test_upscaled_or_unrelated_lookdev_cannot_pass_by_refreshing_all_hashes(self):
        native=self.work/'qa/alternative.png'
        source=self.work/'source/motion.txt'
        for reason,callback in [
                ('enlargement',lambda n,sz:self.scene_frame(n,(64,48)).resize(sz,Image.Resampling.LANCZOS)),
                ('different framing',lambda n,sz:self.scene_frame(n,sz) if sz==(64,48) else Image.new('RGB',sz,'red'))]:
            self.preview['lookdev']['capture']=capture_detail(self.work,callback,6,(64,48),(160,120),source,native)
            self.preview['artifacts'][2].update(path='qa/alternative.png',sha256=sha256(native))
            self.preview['lookdev']['revision']['lookdev']=sha256(native)
            self.assertTrue(any(reason in s for s in self.errors()))

    def test_independent_prompt_comparison_catches_misclassified_transfer(self):
        proof=self.work/'qa/independent-intent.json'
        old=self.preview['prompt_review']
        data=json.loads((self.work/old['path']).read_text('utf8'))
        data['decisions'][0]['interaction']='prop_transfer'
        proof.write_text(json.dumps(data),encoding='utf8')
        self.preview['prompt_review']={'path':'qa/independent-intent.json','sha256':sha256(proof)}
        self.assertTrue(any('independently identified interaction' in e for e in self.errors()))

    def test_replacing_video_by_arbitrary_bytes_fails_even_with_new_hash(self):
        path=self.work/'renders/fake.mp4'
        path.write_bytes(b'just a renamed file')
        self.preview['artifacts'][0].update(path='renders/fake.mp4',sha256=sha256(path))
        errors=self.errors()
        self.assertTrue(any('preview media:' in s for s in errors))
        self.assertTrue(any('another edit' in s for s in errors))

    def test_full_res_movie_cannot_use_detail_probe_exemption(self):
        self.errors()
        job=({'size':[160,120],'frames':[0,12]},None,None,None)
        self.assertEqual(enclosing_workspace(self.work/'scenes/sub/job.json'),self.state)
        with self.assertRaisesRegex(ValueError,'smaller motion probe'):
            check_workspace_jobs(self.state,[job],True)

    def test_legacy_production_state_opens_without_rewriting_before_migration(self):
        self.doc.pop('story')
        self.doc['schema_version']=1
        self.state.write_text(json.dumps(self.doc),encoding='utf8')
        before=self.state.read_bytes()
        self.assertTrue(any('story contract' in s for s in validate(self.state,stage='render')))
        self.assertEqual(self.state.read_bytes(),before)


if __name__=='__main__':
    unittest.main()
