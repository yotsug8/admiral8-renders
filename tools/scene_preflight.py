"""Check an authored Blender shot against its decoded camera preview, without rendering."""
import argparse
import ast
from collections import deque
from fractions import Fraction
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import zipfile
from tempfile import TemporaryDirectory

import numpy as np
from PIL import Image

if not __package__:
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from tools.paths import BLENDER
from tools.blender.export_render_job import digest, slice_origin, shot_origin

GEOMETRY=Path(__file__).parent/'blender/scene_surfaces.py'


def register(reference, other, tile):
    """Local block matching, avoiding a camera pan being scored as a flashing edge."""
    h,w=reference.shape
    pad=np.pad(other,3,mode='edge')
    best=np.full((h//tile,w//tile),np.inf)
    aligned=np.empty_like(other)
    for dy,dx in [(0,0),*((y,x) for y in (-3,-1,0,1,3) for x in (-3,-1,0,1,3) if (x,y)!=(0,0))]:
        shifted=pad[3+dy:3+dy+h,3+dx:3+dx+w]
        error=np.abs(shifted-reference).reshape(h//tile,tile,w//tile,tile).mean(axis=(1,3))
        take=error<best
        np.copyto(aligned,shifted,where=take.repeat(tile,0).repeat(tile,1))
        best=np.minimum(error,best)
    return aligned


def reversals(before,center,after,tile=16):
    left=register(center,before,tile)
    right=register(center,after,tile)
    a=center-left
    b=center-right
    # Both neighbours must return to a similar value after motion compensation.
    pulse=np.where((a*b.astype(np.int32)>0)&(abs(left-right)<10),
                   np.minimum(abs(a),abs(b)),0)
    h,w=center.shape
    tiles=pulse.reshape(h//tile,tile,w//tile,tile)
    counts=(tiles>=16).sum(axis=(1,3))
    strength=np.minimum(tiles,80).mean(axis=(1,3))
    return [(int(x),int(y),round(float(strength[y,x]),2))
            for y,x in np.argwhere((counts>=20)&(strength>=3.4))]


def check_picture(movie, geometry, offset):
    probe=json.loads(subprocess.check_output([os.getenv('FFPROBE','ffprobe'),'-v','error','-select_streams','v:0',
        '-show_entries','stream=width,height,avg_frame_rate:frame=best_effort_timestamp_time','-of','json',str(movie)]))
    meta=probe['streams'][0]
    fps=float(Fraction(meta['avg_frame_rate']))
    if abs(fps-geometry['fps'])>.001: raise ValueError('Camera preview and scene FPS differ')
    timestamps=[float(f['best_effort_timestamp_time']) for f in probe['frames']]
    if any(abs(b-a-1/fps)>.001 for a,b in zip(timestamps,timestamps[1:])):
        raise ValueError('Preview cadence differs from the working scene')
    if abs(meta['width']/meta['height']-geometry['aspect'])>2/meta['height']:
        raise ValueError('Preview aspect differs from the working camera')
    # Keep integer tile dimensions; checks refer to normalized top-left screen coordinates.
    tile=16
    w=max(16,round(320*min(1,meta['width']/meta['height'])/tile)*tile)
    h=max(16,round(320*min(1,meta['height']/meta['width'])/tile)*tile)
    start,stop=geometry['frames']
    if offset<0: raise ValueError('Negative preview offset')
    cmd=[os.getenv('FFMPEG','ffmpeg'),'-v','error','-xerror','-i',str(movie),'-map','0:v:0','-an',
         '-vf',f'trim=start_frame={offset}:end_frame={offset+stop-start},scale={w}:{h}:flags=area',
         '-fps_mode','passthrough','-pix_fmt','gray','-f','rawvideo','pipe:1']
    events={}
    cameras=dict(geometry['cameras'])
    recent=deque(maxlen=3)
    names=deque(maxlen=3)
    camera=None
    with subprocess.Popen(cmd,stdout=subprocess.PIPE) as proc:
        try:
            for frame in range(start,stop):
                pixels=proc.stdout.read(w*h)
                if len(pixels)!=w*h: raise ValueError(f'Missing decoded preview frame {frame}')
                recent.append(np.frombuffer(pixels,'u1').reshape(h,w).astype(np.int16))
                camera=cameras.get(frame,camera)
                names.append(camera)
                if len(recent)!=3 or len(set(names))!=1 or frame in geometry['cuts'] or frame-1 in geometry['cuts']: continue
                for x,y,score in reversals(*recent):
                    key=(camera,x,y)
                    row=events.setdefault(key,dict(kind='temporal_reversal',subjects=[camera,f'{x},{y}'],
                        region=[x*tile/w,y*tile/h,(x+1)*tile/w,(y+1)*tile/h],samples=[]))
                    row['samples'].append([frame-1,score])
                    if score>=row.get('peak',0): row.update(peak=score,frame=frame-1)
            if proc.stdout.read(1) or proc.wait()!=0: raise ValueError('Invalid preview decode')
        finally:
            proc.stdout.close()
            if proc.poll() is None: proc.kill()
    persistent=[]
    for row in events.values():
        # An isolated reversal is common at a hand edge, a landing or a glint.
        # Require repeated local returns within the same continuous camera take.
        runs=[]
        for sample in row['samples']:
            if not runs or sample[0]-runs[-1][-1][0]>2: runs.append([])
            runs[-1].append(sample)
        samples=[s for run in runs if len(run)>=5 for s in run]
        if samples:
            frame,peak=max(samples,key=lambda s:s[1])
            persistent.append(dict(row,samples=samples,peak=peak,frame=frame))
    return persistent,len(timestamps)


def compare_screen_layer(spec,frame,coords,measured,dependencies):
    """Prove the actual composite at the moving sample, including the underlying plate."""
    opacity=spec['opacity']
    if not 0<=opacity<=1: raise ValueError('Invalid screen layer opacity')
    raw=[]
    predicted=[]
    coefficients=np.array([.2126,.7152,.0722])
    mask=Path(spec['image'])
    if str(mask) not in dependencies: dependencies[str(mask)]=digest(mask)
    with Image.open(mask) as layer:
        for t,(u,v) in zip(range(frame-1,frame+2),coords):
            path=Path(spec['plates']%t)
            if str(path) not in dependencies: dependencies[str(path)]=digest(path)
            with Image.open(path) as plate:
                if layer.size!=plate.size: raise ValueError('Screen layer and source plate dimensions differ')
                w,h=plate.size
                x,y=np.clip(u*w-.5,1,w-3),np.clip(v*h-.5,1,h-3)
                i,j=int(x),int(y)
                rect=(i-1,j-1,i+3,j+3)
                base=np.asarray(plate.crop(rect).convert('RGB'),dtype=float)
                m=np.asarray(layer.crop(rect).convert('RGB'),dtype=float)*opacity/255
                for result,pixels in [(raw,base),(predicted,base+(255-base)*m)]:
                    patch=pixels@coefficients
                    result.append(sum(patch[dy:dy+3,dx:dx+3].mean()*(x-i if dx else 1-x+i)*
                                      (y-j if dy else 1-y+j) for dx in (0,1) for dy in (0,1)))
    # A real pulse remaining in the unbranded picture must still be reviewed.
    contribution = np.subtract(predicted, raw)
    if (max(raw)-min(raw)<9 and min(abs(contribution[1]-contribution[i]) for i in (0,2))>=8
            and max(abs(a-b) for a,b in zip(predicted,measured))<8):
        return dict(frame=frame,plate=[round(v,1) for v in raw],composite=[round(v,1) for v in predicted],
                    decoded=[round(v,1) for v in measured],screen=coords)


def receiver_pulses(tracks, movie, start, offset, overlay, dependencies):
    """Confirm a repeated local dark/light return on adjoining points of the same visible receiver."""
    if not tracks:
        return []
    by_frame = {}
    for track in tracks:
        for sample in track['samples']:
            by_frame.setdefault(sample[0], []).append(sample)
    w, h = map(int, subprocess.check_output([os.getenv('FFPROBE','ffprobe'), '-v','error',
        '-select_streams','v:0','-show_entries','stream=width,height','-of','csv=p=0:s=x',str(movie)]).split(b'x'))
    stop = offset + max(by_frame) - start + 1
    cmd = [os.getenv('FFMPEG','ffmpeg'), '-v','error','-xerror','-i',str(movie),'-map','0:v:0',
           '-an','-frames:v',str(stop),'-fps_mode','passthrough','-pix_fmt','gray','-f','rawvideo','pipe:1']
    radius = max(1, min(4, round(min(w,h)*.004)))
    with subprocess.Popen(cmd, stdout=subprocess.PIPE) as proc:
        try:
            for index in range(stop):
                raw = proc.stdout.read(w*h)
                if len(raw) != w*h:
                    raise ValueError('Incomplete receiver footage')
                im = np.frombuffer(raw, 'u1').reshape(h,w)
                for sample in by_frame.get(start+index-offset, []):
                    x,y = int(sample[1]*w), int(sample[2]*h)
                    patch = im[max(0,y-radius):y+radius+1, max(0,x-radius):x+radius+1]
                    sample.append(round(float(patch.mean()),2))
            if proc.wait():
                raise ValueError('Receiver footage could not be decoded')
        finally:
            proc.stdout.close()
            if proc.poll() is None: proc.kill()
    groups = {}
    for track in tracks:
        group = (track['surface'], track['light'], track['camera'])
        for a,b,c in zip(track['samples'],track['samples'][1:],track['samples'][2:]):
            if a[0]+1 != b[0] or b[0]+1 != c[0] or a[3] != b[3] or b[3] != c[3]:
                continue
            left, right = b[4]-a[4], b[4]-c[4]
            strength = min(abs(left),abs(right))
            if left*right <= 0 or strength < 8 or abs(a[4]-c[4]) > 8:
                continue
            coords = [s[1:3] for s in (a,b,c)]
            levels = [s[4] for s in (a,b,c)]
            if overlay and compare_screen_layer(overlay,b[0],coords,levels,dependencies):
                continue
            witness = dict(frame=b[0], screen=coords, luma=levels, blocker=b[3], pulse=strength)
            groups.setdefault(group, {}).setdefault((b[0], left>0), []).append(witness)
    findings = []
    for subjects, frames in groups.items():
        witnesses = []
        for (f, up), points in frames.items():
            for p in points:
                pos = p['screen'][1]
                near = lambda q: math.dist(q['screen'][1], pos) < .09
                if not any(other is not p and near(other) for other in points):
                    continue
                if any(near(q) for k in (f-2,f-1,f+1,f+2) for q in frames.get((k,not up), [])):
                    witnesses.append(p)
        if witnesses:
            best = max(witnesses, key=lambda w:w['pulse'])
            findings.append(dict(kind='receiver_pulse', subjects=list(subjects), frame=best['frame'],
                peak=best['pulse'], samples=[[w['frame'],w['pulse']] for w in witnesses], native_witness=witnesses))
    return findings


def check_tracked_pixels(scene,movie,events,geometry,offset,camera,temp,overlay=None):
    """Use native decoded pixels and animated surface reprojection to reject parallax."""
    if not events: return []
    queries=temp/'queries.json'
    queries.write_text(json.dumps(events),encoding='utf8')
    output=temp/'tracks.json'
    cmd=[BLENDER,'-b','--disable-autoexec',str(scene),'--python-exit-code','1','-P',str(GEOMETRY),
         '--',str(output),'--trace',str(queries)]
    if camera: cmd+=['--camera',camera]
    subprocess.run(cmd,check=True)
    tracks=json.loads(output.read_text(encoding='utf8'))
    by_frame={}
    levels=np.zeros((len(tracks),3),float)
    for i,(_,f,_,coords) in enumerate(tracks):
        for j,(u,v) in enumerate(coords):
            by_frame.setdefault(offset+f-geometry['frames'][0]+j-1,[]).append((i,j,u,v))
    if by_frame:
        w,h=map(int,subprocess.check_output([os.getenv('FFPROBE','ffprobe'),'-v','error','-select_streams','v:0',
                         '-show_entries','stream=width,height','-of','csv=p=0:s=x',str(movie)]).split(b'x'))
        cmd=[os.getenv('FFMPEG','ffmpeg'),'-v','error','-xerror','-i',str(movie),'-map','0:v:0','-an',
             '-frames:v',str(max(by_frame)+1),'-fps_mode','passthrough','-pix_fmt','gray','-f','rawvideo','pipe:1']
        with subprocess.Popen(cmd,stdout=subprocess.PIPE) as proc:
            try:
                for frame in range(max(by_frame)+1):
                    buf=proc.stdout.read(w*h)
                    if len(buf)!=w*h: raise ValueError('Native pixel check lost a frame')
                    im=np.frombuffer(buf,'u1').reshape(h,w)
                    for i,j,u,v in by_frame.get(frame,[]):
                        x,y=np.clip(u*w-.5,1,w-3),np.clip(v*h-.5,1,h-3)
                        a,b=int(x),int(y)
                        levels[i,j]=sum(im[b-1+dy:b+2+dy,a-1+dx:a+2+dx].mean()*
                            (x-a if dx else 1-x+a)*(y-b if dy else 1-y+b) for dx in (0,1) for dy in (0,1))
                if proc.wait(): raise ValueError('Native pixel decode failed')
            finally:
                proc.stdout.close()
                if proc.poll() is None: proc.kill()
    totals={}
    pulses={}
    explained={}
    for (idx,f,name,coords),(a,b,c) in zip(tracks,levels):
        key=idx,f
        totals[key]=totals.get(key,0)+1
        if (b-a)*(b-c)>0 and min(abs(b-a),abs(b-c))>=12 and abs(a-c)<14:
            pulses.setdefault(key,[]).append((min(abs(b-a),abs(b-c)),name,coords,[round(v,1) for v in (a,b,c)]))
    verified=[]
    for idx,event in enumerate(events):
        witness=[]
        for (i,f),n in totals.items():
            if i!=idx: continue
            values=pulses.get((i,f),[])
            if len(values)>=max(3,.09*n):
                # Test individual pulses, never mask a rectangle occupied by an overlay.
                if overlay:
                    residual=[]
                    for hit in values:
                        proof=compare_screen_layer(overlay,f,hit[2],hit[3],geometry['dependencies'])
                        if proof: explained.setdefault(idx,[]).append(proof)
                        else: residual.append(hit)
                    values=residual
                    if len(values)<max(3,.09*n): continue
                value,name,coords,luma=max(values,key=lambda hit:hit[0])
                witness.append(dict(frame=f,surface=name,pulse=round(value,2),points=len(values),tracked=n,
                                    screen=coords,luma=luma))
        event['tracked_samples']=sum(n for (i,_),n in totals.items() if i==idx)
        event['native_witness']=witness
        if idx in explained: event['explained_by_screen_layer']=explained[idx]
        if witness:
            row=dict(event,kind='surface_pulse',samples=[[w['frame'],w['pulse']] for w in witness])
            row['frame'],row['peak']=max(row['samples'],key=lambda x:x[1])
            verified.append(row)
        elif event['tracked_samples']<6:
            verified.append(dict(event,kind='untracked_screen_pulse'))
    return verified


def read_rules(path):
    data=json.loads(path.read_text(encoding='utf-8-sig')) if path else {}
    if not isinstance(data,dict) or set(data)-{'relations','intent','screen_layer','receivers'}: raise ValueError('Invalid checks file')
    if 'screen_layer' in data:
        layer=dict(data['screen_layer'])
        for field in ('image','plates'): layer[field]=str((path.parent/layer[field]).resolve())
        data['screen_layer']=layer
    for item in data.get('intent',[]):
        if (not isinstance(item,dict) or not isinstance(item.get('reason'),str) or not item['reason'].strip()
                or not isinstance(item.get('subjects'),list) or not item['subjects']
                or not all(isinstance(s,str) and s for s in item['subjects'])
                or not isinstance(item.get('kind'),str) or not math.isfinite(item['maximum']) or item['maximum']<0
                or len(item['frames'])!=2 or not all(type(x) is int for x in item['frames'])
                or item['frames'][1]<=item['frames'][0]): raise ValueError('Invalid bounded artistic intent')
    return data


def unresolved(findings, rules):
    outstanding=[]
    for f in findings:
        allowances=[i for i in rules.get('intent',[]) if i['kind']==f['kind'] and i['subjects']==f['subjects']]
        samples=[(t,v) for t,v in f['samples'] if not any(i['frames'][0]<=t<i['frames'][1] and v<=i['maximum'] for i in allowances)]
        if samples:
            t,v=max(samples,key=lambda s:s[1])
            outstanding.append(dict(kind=f['kind'],subjects=f['subjects'],frame=t,value=v))
    return outstanding


def signature(scene,movie,rules,frames,offset,camera):
    return dict(source=digest(scene),video=digest(movie),rules=digest(rules) if rules else None,
                frames=frames,offset=offset,camera=camera,tool=[digest(p) for p in
                    [Path(__file__),GEOMETRY,GEOMETRY.with_name('contact_metrics.py')]])


def measure(scene,movie,output,*,rules=None,frames=None,offset=0,camera=None):
    scene,movie,output=map(Path,(scene,movie,output))
    if output.suffix.lower()!='.json' or output.resolve() in {p.resolve() for p in (scene,movie,rules) if p}:
        raise ValueError('Use a separate JSON output')
    policy=read_rules(rules)
    identity=signature(scene,movie,rules,frames,offset,camera)
    output.parent.mkdir(parents=True,exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as temp:
        tmp=Path(temp)
        cmd=[BLENDER,'-b','--disable-autoexec',str(scene),'--python-exit-code','1','-P',str(GEOMETRY),'--',str(tmp/'geometry.json')]
        if rules: cmd.extend(['--rules',str(rules)])
        if frames: cmd.extend(['--start',str(frames[0]),'--stop',str(frames[1])])
        if camera: cmd.extend(['--camera',camera])
        subprocess.run(cmd,check=True)
        data=json.loads((tmp/'geometry.json').read_text(encoding='utf-8'))
        tracks = data.pop('receiver_tracks')
        data['receiver_samples'] = sum(len(t['samples']) for t in tracks)
        data['findings'].extend(receiver_pulses(tracks,movie,data['frames'][0],offset,
                                                policy.get('screen_layer'),data['dependencies']))
        image_findings,total=check_picture(movie,data,offset)
        data['findings'].extend(check_tracked_pixels(scene,movie,image_findings,data,offset,camera,tmp,policy.get('screen_layer')))
        data['screen_candidates']=image_findings
        data.update(inputs=identity,video_frames=total,unresolved=unresolved(data['findings'],policy))
        check_dependencies(data)
        if signature(scene,movie,rules,frames,offset,camera)!=identity: raise ValueError('Inputs changed during measurement')
        result=tmp/'measured.json'
        result.write_text(json.dumps(data,ensure_ascii=False,allow_nan=False),encoding='utf-8')
        os.replace(result,output)
    return data


def check_dependencies(data):
    for name,value in data['dependencies'].items():
        if digest(Path(name))!=value: raise ValueError(f'External asset changed. Rebuild the camera preview: {name}')


def fit(scene,rules,destination):
    if not rules: raise ValueError('Rigid fitting requires a checks file')
    with TemporaryDirectory(prefix='admiral8-fit-') as temp:
        subprocess.run([BLENDER,'-b','--disable-autoexec',str(scene),'--python-exit-code','1','-P',str(GEOMETRY),
            '--',str(Path(temp)/'verified.json'),'--rules',str(rules),'--repair-copy',str(destination)],check=True)


def require_action_contacts(beats, relations, frames, offset):
    """Bind the contact phase of each planned grasp or hand-off to an evaluated surface."""
    first, stop = frames
    for beat in beats:
        if not isinstance(beat, dict):
            continue  # The story validator reports malformed beats.
        interactions = beat.get('interaction', [])
        if isinstance(interactions, str):
            interactions = [interactions]
        if not {'grip_sequence', 'prop_transfer', 'transfer'}.intersection(
                [*interactions, *beat.get('checks', [])]):
            continue
        begin, end = beat['frames']
        begin, end = max(first, first + begin - offset), min(stop, first + end - offset)
        if begin >= end:
            continue
        if not any(r.get('beat') == beat['id'] and r['kind'] in ('plant', 'joint', 'support')
                   and max(begin, r['frames'][0]) < min(end, r['frames'][1]) for r in relations):
            raise ValueError(f"Bind the grasp or hand-off in beat {beat['id']} to its contacting surfaces")


def requires_blender(root, members=()):
    """Detect editable stages and Blender authoring inputs outside the default scene directory."""
    for folder, dirs, files in os.walk(root):
        if Path(folder) == root:
            dirs[:] = [n for n in dirs if n not in ('qa', 'frames', 'renders', '.git')]
        if any(n.lower().endswith('.blend') for n in files):
            return True
    for p in members:
        if p.suffix.lower() == '.py':
            tree = ast.parse(p.read_text(encoding='utf-8-sig'), filename=str(p))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import) and any(n.name.split('.')[0]=='bpy' for n in node.names):
                    return True
                if isinstance(node, ast.ImportFrom) and (node.module or '').split('.')[0]=='bpy':
                    return True
        if p.suffix.lower() == '.zip':
            if not zipfile.is_zipfile(p):
                raise ValueError(f'Invalid source archive {p.name}')
            with zipfile.ZipFile(p) as archive:
                if any(n.lower().endswith('.blend') for n in archive.namelist()):
                    return True
    return False


def project_checks(project,review,*,generate=False,job=None,refresh=False):
    """One check per used Blender shot; consecutive scopes cover the reviewed cut."""
    from tools.story_review import source_members
    root=Path(project).resolve().parent
    state=json.loads(Path(project).read_text(encoding='utf-8-sig'))
    artifacts={a['role']:a for a in review.get('artifacts',[]) if isinstance(a,dict) and isinstance(a.get('role'),str)}
    def local(name):
        p=(root/name).resolve(strict=True)
        if not p.is_relative_to(root): raise ValueError('Check input outside the production workspace')
        return p
    if 'source' not in artifacts or 'video' not in artifacts:
        if job or state.get('scene_checks') or requires_blender(root):
            raise ValueError('Blender production requires a reviewed source and camera preview')
        return
    members=source_members(root,artifacts)
    blends={p for p in members if p.suffix.lower()=='.blend'}
    if not blends:
        authored = members | ({local(artifacts['source_archive']['path'])} if 'source_archive' in artifacts else set())
        if job or state.get('scene_checks') or requires_blender(root, authored):
            raise ValueError('Working Blender stage is missing from the source manifest')
        return
    movie=local(artifacts['video']['path'])
    if digest(movie)!=artifacts['video']['sha256']: raise ValueError('Camera preview changed')
    movie_hash=artifacts['video']['sha256']
    receipt=root/'qa/masters'/(movie_hash+'.json')
    origin=json.loads(receipt.read_text(encoding='utf8')) if receipt.is_file() else {}
    timeline=origin.get('scene_shots')
    if origin.get('master_sha256')!=movie_hash or not timeline:
        raise ValueError('Missing camera timeline from the render that produced this video. Build the workspace preview with --probe.')
    specs=state.get('scene_checks')
    if specs is None:
        sources={digest(p):p for p in blends}
        specs=[]
        for shot in timeline:
            if shot['source'] not in sources: raise ValueError('Preview contains another revision of a Blender stage')
            specs.append(dict(scene=str(sources[shot['source']].relative_to(root)),
                              frames=shot['frames'],camera=shot['camera']))
    if not isinstance(specs,list) or not specs: raise ValueError('Empty Blender shot mapping')
    covered=0
    scopes=[]
    for index,spec in enumerate(specs):
        scene=local(spec['scene'])
        if scene not in blends: raise ValueError('Unbound Blender stage in scene_checks')
        rules=local(spec['rules']) if spec.get('rules') else None
        corresponding=timeline[index] if len(specs)==len(timeline) else {}
        frames=spec.get('frames',corresponding.get('frames'))
        camera=spec.get('camera',corresponding.get('camera'))
        if not isinstance(frames,list) or len(frames)!=2 or not all(type(f) is int for f in frames) or frames[0]>=frames[1]:
            raise ValueError('Invalid source interval in camera timeline')
        if slice_origin(timeline,covered,covered+frames[1]-frames[0])!=[shot_origin(digest(scene),frames,camera)]:
            raise ValueError('Measured source, frame range or camera differs from the produced preview')
        policy = read_rules(rules)
        require_action_contacts(state.get('story', {}).get('beats', []), policy.get('relations', []), frames, covered)
        sig=signature(scene,movie,rules,frames,covered,camera)
        key=hashlib.sha256(json.dumps(sig,sort_keys=True).encode()).hexdigest()
        path=root/'qa/preflight'/(key+'.json')
        if refresh or (generate and not path.exists()):
            measure(scene,movie,path,rules=rules,frames=frames,offset=covered,camera=camera)
        if not path.is_file(): raise ValueError(f'Missing current measured camera/geometry check for {scene.name}. Run scene_preflight.py --project.')
        data=json.loads(path.read_text(encoding='utf-8'))
        if data.get('inputs')!=sig or not data.get('cameras') or not data.get('camera_samples'):
            raise ValueError('Invalid or stale scene check')
        check_dependencies(data)
        a,b=data['frames']
        if data['motion_frames']!=b-a: raise ValueError('Missing deformed motion samples')
        if frames is not None and frames!=[a,b]: raise ValueError('Incorrect measured interval')
        if len(data['camera_samples'])!=len(data['cameras']) or data['cameras'][0][0]!=a or data['cameras'][-1][0]!=b-1:
            raise ValueError('Incomplete working-camera coverage')
        if any(right[0]-left[0]>6 for left,right in zip(data['cameras'],data['cameras'][1:])):
            raise ValueError('Missing camera samples')
        issues=unresolved(data['findings'],policy)
        if issues:
            fits={i for i,r in enumerate(policy.get('relations',[])) if 'fit_limit_m' in r}
            if generate and any(i['kind'] in ('rest','joint') and int(i['subjects'][-1]) in fits for i in issues):
                corrected=path.with_suffix('.blend')
                if not corrected.exists(): fit(scene,rules,corrected)
                raise ValueError(f'Rigid fit saved to {corrected}. Use it as the shot source and rebuild the preview.')
            first=issues[0]
            raise ValueError(f"{len(issues)} unresolved scene findings, {first['kind']} at {first['frame']}: {path}")
        scopes.append((scene,a,b,camera))
        covered+=b-a
    if covered!=state.get('story',{}).get('frames') or data['video_frames']!=covered:
        raise ValueError('Shot checks do not cover the entire cut')
    if job:
        config,source=job[:2]
        if not any(source.resolve()==p and a<=config['frames'][0]<config['frames'][1]<=b
                   and camera==config.get('camera') for p,a,b,camera in scopes):
            raise ValueError('Render camera or interval differs from the measured shot')
    return True


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('scene',type=Path,nargs='?')
    parser.add_argument('preview',type=Path,nargs='?')
    parser.add_argument('output',type=Path,nargs='?')
    parser.add_argument('--rules',type=Path)
    parser.add_argument('--frames',nargs=2,type=int)
    parser.add_argument('--offset',type=int,default=0)
    parser.add_argument('--camera')
    parser.add_argument('--project',type=Path)
    parser.add_argument('--final',action='store_true')
    parser.add_argument('--repair-copy',type=Path)
    args=parser.parse_args()
    try:
        if args.project:
            review=json.loads(args.project.read_text(encoding='utf-8-sig'))['review']
            project_checks(args.project,review if args.final else review.get('preview',{}),generate=True)
            return 0
        if args.repair_copy:
            if not args.scene: parser.error('A source scene is required for fitting')
            fit(args.scene,args.rules,args.repair_copy)
            return 0
        if not all((args.scene,args.preview,args.output)): parser.error('Supply scene, preview and output')
        data=measure(args.scene,args.preview,args.output,rules=args.rules,frames=args.frames,offset=args.offset,camera=args.camera)
        print(f"{len(data['unresolved'])} unresolved findings: {args.output}")
        return int(bool(data['unresolved']))
    except (OSError,KeyError,TypeError,ValueError,subprocess.CalledProcessError) as exc:
        print(f'Scene preflight: {exc}',file=sys.stderr)
        return 2


if __name__=='__main__':
    raise SystemExit(main())
