"""Compose the checkpoint scene against a real face of the Radiant shop's left canopy pole."""
from bisect import bisect_right
import json

import numpy as np

from tools.costume_preview_raster import render_frame
from tools.prop_transfer import check_silhouette, file_record
from tools.screen_motion import choose_blocking_view, verify_evidence


def _anchor(mesh, camera, screen=(.199,.17)):
    """Intersect the reference camera ray with the existing shop mesh."""
    eye,aim,fov = camera
    forward = (aim-eye)/np.linalg.norm(aim-eye)
    right = np.cross(forward,[0.,1,0])
    right /= np.linalg.norm(right)
    up = np.cross(right,forward)
    x,y = screen
    scale = np.tan(np.radians(fov)/2)
    ray = forward + right*(2*x-1)*scale*16/9 + up*(1-2*y)*scale
    tri = mesh['positions'][mesh['triangles']]
    a,b,c = tri[:,0],tri[:,1],tri[:,2]
    e = b-a
    cross = np.cross(ray,c-a)
    det = (e*cross).sum(1)
    inv = np.divide(1,det,out=np.zeros_like(det),where=np.abs(det)>1e-9)
    u = inv*((eye-a)*cross).sum(1)
    q = np.cross(eye-a,e)
    v = inv*(q@ray)
    d = inv*((c-a)*q).sum(1)
    visible = (u>=0)&(v>=0)&(u+v<=1)&(d>0)&(abs(det)>1e-9)
    if not visible.any():
        raise ValueError('No stock shop geometry at the reference pole')
    face = int(np.argmin(np.where(visible,d,np.inf)))
    point = eye+ray*d[face]
    center = tri.mean(axis=1)
    radial = np.linalg.norm((center-point)[:,[0,2]],axis=1)
    nearby = (radial<.24)&(abs(center[:,1]-point[1])<1.15)
    nearby[face] = True
    return face,point,nearby


def _label(mesh,colors):
    label = dict(positions=mesh['positions'],triangles=mesh['triangles'],color=colors)
    if mesh.get('alpha_cutoff'):
        texture = np.full_like(mesh['texture'],255)
        texture[...,3] = mesh['texture'][...,3]
        label.update(texture=texture,uv=mesh['uv'],alpha_cutoff=mesh['alpha_cutoff'])
    return label


def _frame_labels(groups,fixed):
    meshes = []
    order = dict.fromkeys(('environment','location','character','siege',*groups))
    for group in order:
        for mesh in groups.get(group,[]):
            if id(mesh) in fixed:
                meshes.append(fixed[id(mesh)])
            else:
                meshes.append(_label(mesh,(255,0,0) if group=='siege' else (5,5,5)))
    return meshes


def sample_views(scene, film, frames, names, *, hold_frame=33, cut_frames=None):
    """Track the visible siege silhouette and one unchanged shop pole through candidate shots.

    Both features are measured after rasterizing terrain, character and tree occlusion.
    Coarse ID renders estimate visual opportunities; the independent reading decides
    whether the performance actually communicates the encounter.
    """
    if 'production' in names and (not cut_frames or cut_frames[0]!=0 or
                                  any(b<=a for a,b in zip(cut_frames,cut_frames[1:]))):
        raise ValueError('A production replay needs actual ordered cuts from the edit')
    booth = scene.booth[0]
    # This ray identifies the same stock pole even when the production cameras change.
    stage_offset = getattr(film,'STAGING_OFFSET',0)
    reference = (film.place(-.8,2.10,7.40)-stage_offset,
                 film.place(-.93,1.33,-1.05)-stage_offset,33.)
    authored = getattr(scene,'raw_booth',scene.booth)[0]
    face,point,mark = _anchor(authored,reference)
    if not np.array_equal(authored['triangles'],booth['triangles']):
        raise ValueError('Rebind the landmark after a topology change')
    anchor = dict(mesh=booth['name'],face=face,source_position=point.tolist(),
                  scene_face_center=booth['positions'][booth['triangles'][face]].mean(axis=0).tolist(),
                  faces=np.flatnonzero(mark).tolist())
    colors = np.full((len(mark),3),5)
    colors[mark] = [0,255,0]
    # Reuse labels for fixed meshes, but take membership from the actual frame.
    # A separately placed merchant or a flag can obscure either tracked feature.
    fixed = {id(m):_label(m,(5,5,5)) for m in [*scene.terrain,*scene.trees,*scene.booth]}
    fixed[id(booth)] = _label(booth,colors)
    halted = scene.actors.cart_pose(hold_frame,scene.on_ground(film.travel(hold_frame),-2.3))[0]
    length = float(np.ptp(halted['positions']@film.RIGHT))
    samples = {name:[] for name in names}
    for f in frames:
        meshes = _frame_labels(scene.groups(f),fixed)
        for name in names:
            production = name=='production'
            camera = scene.camera(f) if production else scene.cameras[name]
            shot = bisect_right(cut_frames,f)-1 if production else name
            image = np.asarray(render_frame(meshes,*camera,size=(256,144),
                                            lighting='flat',background=(5,5,5)))
            coords = []
            for channel,min_pixels in ((0,100),(1,8)):
                y,x = np.where(image[...,channel]>140)
                coords.append(float(x.mean()/256) if len(x)>=min_pixels else None)
            samples[name].append([f/film.FPS,shot,*coords,float(film.travel(f))])
    return samples,anchor,length


def action_silhouettes(scene, frame, camera, *, size=(256,144)):
    """Is either performer lost behind the slope during the stop or restart?"""
    groups = scene.groups(frame)
    colors = {'siege':(255,0,0), 'character':(0,255,0)}
    labels = {key:[_label(mesh,colors.get(key,(0,0,0))) for mesh in members]
              for key,members in groups.items()}
    def draw(meshes):
        return np.asarray(render_frame(meshes,*camera,size=size,lighting='flat',background=(0,0,0)))
    full = draw([mesh for group in labels.values() for mesh in group])
    result = {}
    for channel, name in enumerate(colors):
        alone = draw(labels[name])
        result[name] = check_silhouette(full[...,channel] > 140, alone[...,channel] > 140,
                                        min_fraction=.55, min_pixels=max(1,round(size[0]*size[1]*.002)))
    return result


def choose_camera(scene, film, *, first=8, last=115, hold_frames=(33,80),
                  candidates=('street','diagonal','reaction')):
    """Make the production camera choice before rendering colour, preserving a replayable trace."""
    frames = list(range(first,last+1,3))
    samples,anchor,length = sample_views(scene,film,frames,candidates,hold_frame=hold_frames[0])
    # Both bodies must read at the stop gesture and just before restarting.
    # The crossing itself deliberately overlaps their silhouettes.
    critical = {min(range(len(frames)),key=lambda i:abs(frames[i]-beat)) for beat in hold_frames}
    visibility = {}
    for name in candidates:
        visibility[name] = {}
        for i in sorted(critical):
            areas = action_silhouettes(scene,frames[i],scene.cameras[name])
            visibility[name][str(frames[i])] = areas
            if not all(target['passed'] for target in areas.values()):
                samples[name][i][2] = None
    hold = [f/film.FPS for f in hold_frames]
    result = choose_blocking_view(samples,hold=hold,subject_length=length)
    return dict(**result,samples=samples,landmark=anchor,subject_length_m=length,hold_s=hold,
                action_silhouettes=visibility)


def write_beat_receipts(root, folder, beats, samples, landmark, length, hold, *, video, source, fps):
    """Replay separately each contracted stop/start over its own slice of the actual edit."""
    def write(path, doc):
        path.write_text(json.dumps(doc,ensure_ascii=False,indent=2)+'\n',encoding='utf8')
    results = {}
    for beat in beats:
        events = set(beat.get('motion_events', []))
        if not events or not events.issubset({'start','stop'}):
            continue
        a,b = beat['frames']
        rows = [r for r in samples if a <= round(r[0]*fps) < b]
        if len(rows)!=b-a:
            raise ValueError('Witness samples do not cover '+beat['id'])
        span = [rows[0][0],rows[-1][0]]
        pause = [max(span[0],hold[0]),min(span[1],hold[1])]
        name = beat['id']
        track = dict(beat_id=name,fps=fps,direction=1,subject_length_m=length,
                     hold_s=pause,staging_samples=rows,landmark=landmark,
                     video_sha256=video['sha256'],source_sha256=source['sha256'])
        path = folder/(name+'.screen-track.json')
        write(path,track)
        receipt = dict(kind='screen_motion',beat_id=name,interval_s=span,video=video,
                       source=source,track=file_record(path,root))
        path = folder/(name+'.screen-receipt.json')
        write(path,receipt)
        results[name] = dict(receipt=file_record(path,root),issues=verify_evidence(root,receipt,required_events=events))
    return results
