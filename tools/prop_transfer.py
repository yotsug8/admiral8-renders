"""Replay continuous prop handoff evidence from a scene's sampled geometry (metres/seconds).

The adapter records the actual prop instances, ownership, material anchors, hand pads,
render visibility and optional deforming open container. Linear motion is assumed
between samples. Collision uses bounding spheres and the container's triangle walls.
An unobserved interval or an unresolved near collision is reported explicitly.
"""
import hashlib
import itertools
import json
from pathlib import Path
import shutil
import subprocess
from zipfile import BadZipFile

import numpy as np


class PropHandoff:
    """Preserve an object's world pose when attaching it to a moving hand.

    Both pose functions return evaluated 4x4 column-vector transforms in the
    same world space. Release motion is an optional local offset relative to
    the frozen release pose. A captured offset can preserve a bad grip; the
    physical pad-to-material distance remains an independent check.
    """
    def __init__(self, support_world, hand_world, pickup, release=None, released_offset=None):
        self.support_world = support_world
        self.hand_world = hand_world
        self.pickup = float(pickup)
        self.release = None if release is None else float(release)
        self.released_offset = released_offset
        if (not np.isfinite(self.pickup) or self.release is not None and
                (not np.isfinite(self.release) or self.release <= self.pickup)):
            raise ValueError('release must follow pickup')
        initial = self._pose(support_world(self.pickup))
        self.in_hand = np.linalg.solve(self._pose(hand_world(self.pickup)), initial)
        if release is None and released_offset is not None:
            raise ValueError('release time is needed for subsequent motion')
        if self.release is not None:
            self.at_release = self._pose(hand_world(self.release)) @ self.in_hand
            if released_offset and not np.allclose(self._pose(released_offset(0.)), np.eye(4), atol=1e-8):
                raise ValueError('release offset must begin at identity')

    @staticmethod
    def _pose(matrix):
        value=np.asarray(matrix,float)
        if (value.shape!=(4,4) or not np.isfinite(value).all() or
                not np.allclose(value[3],[0,0,0,1])):
            raise ValueError('expected a finite affine world transform')
        return value

    def world(self,time):
        if time < self.pickup:
            return self._pose(self.support_world(time))
        if self.release is None or time < self.release:
            return self._pose(self.hand_world(time)) @ self.in_hand
        if self.released_offset is None:
            return self.at_release.copy()
        return self.at_release @ self._pose(self.released_offset(time-self.release))


def file_record(file, workspace):
    path = Path(file).resolve()
    with path.open('rb') as stream:
        digest = hashlib.file_digest(stream, 'sha256').hexdigest()
    return {'path': path.relative_to(Path(workspace).resolve()).as_posix(), 'sha256': digest}


def check_silhouette(visible, isolated, *, min_fraction, min_pixels):
    """Compare matching depth-tested/subject-only ID passes for an action pose.

    Both boolean masks use the same camera, pose, alpha test and pixel grid.
    The denominator is the on-screen silhouette. Crop and intended brief
    occlusions need their own framing rules and should not be included blindly.
    """
    visible = np.asarray(visible)
    isolated = np.asarray(isolated)
    if (visible.ndim != 2 or visible.shape != isolated.shape or not visible.size or
            visible.dtype != np.bool_ or isolated.dtype != np.bool_):
        raise ValueError('expected two matching two-dimensional boolean ID masks')
    if not 0 < min_fraction <= 1 or type(min_pixels) is not int or min_pixels < 1:
        raise ValueError('expected a positive visibility fraction and pixel floor')
    if np.any(visible & ~isolated):
        raise ValueError('visible ID pixels outside the isolated silhouette: mismatched pose or camera')
    count = int(visible.sum())
    area = int(isolated.sum())
    fraction = count / area if area else 0.
    return dict(visible_pixels=count, isolated_pixels=area, visible_fraction=fraction,
                passed=count >= min_pixels and fraction >= min_fraction)


def visible_prop_pixels(meshes, prop_names, camera, size):
    """Visible and unoccluded onscreen silhouette area in the specified camera.

    This opaque-mesh depth pass uses the preview rasterizer's projection and
    sample convention. Alpha-cut textures require the producer's actual ID pass.
    """
    if __package__:
        from .costume_preview_raster import _project, _cover, _unit
    else:
        from costume_preview_raster import _project, _cover, _unit
    eye,target,angle=camera
    eye=np.asarray(eye)
    forward=_unit(np.asarray(target)-eye)
    right=_unit(np.cross(forward,(0,1,0)))
    basis=np.stack((right,np.cross(right,forward),forward),axis=1)
    focal=size[1]*.5/np.tan(np.deg2rad(angle)*.5)
    nearest=np.zeros(size[0]*size[1])
    prop=nearest.copy()
    for mesh in meshes:
        if mesh.get('alpha_cutoff'):
            raise ValueError('alpha-cut material requires an alpha-aware object ID pass')
        _,tri,_,screen,lo,wh=_project(mesh,eye,basis,focal,size)
        for ids,x,y,weights in _cover(screen,lo,wh):
            inverse=(weights/tri[ids,:,2]).sum(axis=1)
            pix=y*size[0]+x
            np.maximum.at(nearest,pix,inverse)
            if mesh.get('name') in prop_names:
                np.maximum.at(prop,pix,inverse)
    return int(np.count_nonzero((prop>0)&(prop>=nearest-1e-8))),int(np.count_nonzero(prop))


def _bound_file(workspace, record):
    root = Path(workspace).resolve()
    if not isinstance(record, dict) or not isinstance(record.get('path'), str):
        raise ValueError('missing local evidence path')
    reference = Path(record['path'])
    if reference.is_absolute() or '..' in reference.parts or reference.drive:
        raise ValueError('evidence path must be project relative')
    path = (root / reference).resolve(strict=True)
    if not path.is_relative_to(root) or file_record(path, root)['sha256'] != record.get('sha256'):
        raise ValueError(f'stale or external evidence: {reference}')
    return path


def _distance(point, tris):
    """Nearest distance from a point to any triangle, including edge/vertex regions."""
    a, b, c = tris[:, 0], tris[:, 1], tris[:, 2]
    ab, ac, ap = b-a, c-a, point-a
    n = np.cross(ab, ac)
    n2 = np.einsum('ij,ij->i', n, n)
    distances = []
    for start, end in ((a,b), (b,c), (c,a)):
        edge = end-start
        q = np.clip(np.einsum('ij,ij->i',point-start,edge) /
                    np.maximum(np.einsum('ij,ij->i',edge,edge),1e-30), 0., 1.)
        distances.append(np.linalg.norm(point-start-q[:,None]*edge,axis=1))
    inside = np.ones(len(tris), dtype=bool)
    for start, end in ((a,b),(b,c),(c,a)):
        inside &= np.einsum('ij,ij->i',np.cross(end-start,point-start),n) >= -1e-13
    plane = np.abs(np.einsum('ij,ij->i',ap,n))/np.sqrt(np.maximum(n2,1e-30))
    distances.append(np.where(inside & (n2>1e-16), plane, np.inf))
    return float(np.min(distances))


def _sweep(a,b,tri0,tri1,radius,tolerance,depth=0):
    """Conservative Lipschitz subdivision of a sphere vs linearly deforming triangles."""
    safe_radius = radius-tolerance
    lo = np.minimum(tri0.min(axis=1), tri1.min(axis=1))
    hi = np.maximum(tri0.max(axis=1), tri1.max(axis=1))
    possible = ((lo <= np.maximum(a,b)+safe_radius) &
                (hi >= np.minimum(a,b)-safe_radius)).all(axis=1)
    if not possible.any():
        return None
    tri0,tri1 = tri0[possible],tri1[possible]
    center,triangles = (a+b)*.5,(tri0+tri1)*.5
    distance = _distance(center,triangles)
    if distance < safe_radius:
        return 'wall_penetration'
    movement = .5*np.linalg.norm((tri1-tri0)-(b-a),axis=-1).max()
    if distance-movement >= safe_radius:
        return None
    if depth>=10:
        return 'unresolved_clearance'
    return (_sweep(a,center,tri0,triangles,radius,tolerance,depth+1) or
            _sweep(center,b,triangles,tri1,radius,tolerance,depth+1))


def _inside(point, polygon):
    """Odd/even inclusion in the measured horizontal rim polygon."""
    x,z=point
    a=polygon
    b=np.roll(a,-1,axis=0)
    crosses=(a[:,1]>z)!=(b[:,1]>z)
    return bool(np.count_nonzero(x < (b[crosses,0]-a[crosses,0])*
             (z-a[crosses,1])/(b[crosses,1]-a[crosses,1])+a[crosses,0])%2)


def audit(track, interval=None):
    """Replay one named item's transfer. Coordinates of grips/pads must be material landmarks."""
    spec=json.loads(str(track['spec']))
    t=np.asarray(track['time'],float)
    ids=np.asarray(track['ids'])
    owner=np.asarray(track['owner'])
    centers=np.asarray(track['centers'],float)
    radii=np.asarray(track['radii'],float)
    pads=np.asarray(track['pads'],float)
    grips=np.asarray(track['grips'],float)
    vn=np.asarray(track['visible_pixels'])
    vp=np.asarray(track['projected_pixels'])
    vt=np.asarray(track['image_time'],float)
    n=len(t)
    lower,upper=map(float,interval if interval is not None else [t[0],t[-1]])
    terminal=spec['terminal']
    fps=float(spec['fps'])
    limits=np.array([fps,spec['max_speed_m_s'],spec['grip_tolerance_m'],
                     spec['wall_tolerance_m'],spec['min_visible_fraction']],float)
    if (not np.isfinite(limits).all() or np.any(limits<=0) or limits[-1]>1 or
            int(spec.get('min_visible_pixels',4))<1 or
            terminal not in ('hand','container') or not isinstance(spec['id'],str) or not spec['id']):
        raise ValueError('invalid transfer settings')
    if (t.ndim!=1 or n<3 or not np.isfinite(t).all() or np.any(np.diff(t)<=0) or
            not np.isfinite([lower,upper]).all() or not lower<upper or
            t[0]>lower+1e-7 or t[-1]<upper-1e-7 or t[0]<lower-1/fps-1e-7 or
            t[-1]>upper+1/fps+1e-7 or np.diff(t).max()>1/fps+1e-7):
        raise ValueError('insufficient timeline coverage')
    if (ids.ndim!=2 or ids.shape[0]!=n or owner.shape!=(n,) or centers.shape!=(n,len(radii),3)
            or radii.ndim!=1 or not len(radii) or np.any(radii<=0) or
            pads.ndim!=3 or pads.shape[0]!=n or pads.shape[-1]!=3 or
            pads.shape[1]<1 or pads.shape!=grips.shape or
            not all(np.isfinite(v).all() for v in (centers,radii,pads,grips))):
        raise ValueError('invalid sampled material geometry')
    if (vt.ndim!=1 or len(vt)<2 or np.any(np.diff(vt)<=0) or not np.isfinite(vt).all() or
            vt[0]>lower+1/fps or vt[-1]<upper-1/fps-1e-7 or np.diff(vt).max()>1/fps+1e-7 or
            vn.ndim!=2 or vn.shape!=vp.shape or vn.shape[0]!=len(vt) or vn.shape[1]<1 or
            not all(np.isfinite(v).all() for v in (vn,vp)) or np.any(vn<0) or np.any(vp<vn)):
        raise ValueError('invalid visibility measurements or camera time coverage')
    issues={}
    def flag(kind,at):
        issues.setdefault(kind,[]).append(round(float(at),5))

    for i in np.flatnonzero(np.sum(ids==spec['id'],axis=1)!=1):
        flag('identity_or_count',t[i])
    sequence=[str(value) for value,_ in itertools.groupby(owner)]
    expected=['source','hand'] if terminal=='hand' else ['source','hand','free','container']
    if sequence!=expected:
        flag('ownership',t[0])
    speeds=np.linalg.norm(np.diff(centers,axis=0),axis=-1)/np.diff(t)[:,None]
    for i in np.flatnonzero(np.any(speeds>spec['max_speed_m_s'],axis=1)):
        flag('discontinuous_motion',t[i+1])
    errors=np.linalg.norm(pads-grips,axis=-1).max(axis=1)
    held=owner=='hand'
    carry_distance=0.
    if held.any():
        held_centers=centers[held,0]
        carry_distance=float(np.linalg.norm(held_centers-held_centers[0],axis=1).max())
        required=float(spec.get('min_carry_m',radii[0]))
        if not np.isfinite(required) or required<=0:
            raise ValueError('expected a positive carry distance in scene units')
        if carry_distance<required:
            flag('held_object_did_not_travel',t[held][0])
    for i in np.flatnonzero(held & (errors>spec['grip_tolerance_m'])):
        flag('detached_grip',t[i])
    # The numerical visibility is measured from the scene depth pass. At each
    # displayed frame the audit requires the working camera (column zero);
    # alternate views are recorded separately and never compensate for it.
    image_index=np.maximum(0,np.searchsorted(t,vt+1e-9,side='right')-1)
    visible=(vn >= int(spec.get('min_visible_pixels',4))) & (
             vn >= spec['min_visible_fraction']*vp)
    must_see=np.isin(owner,('source','hand'))
    # Optional evaluated surfaces in addition to the selected pad landmarks.
    # For each prop sphere these surfaces are solid boundaries; intended
    # tangential contact remains allowed within the shot's metric tolerance.
    for label in spec.get('solid_surfaces',[]):
        if not isinstance(label,str) or not label.isidentifier():
            raise ValueError('invalid solid surface name')
        vertices=np.asarray(track[label+'_vertices'],float)
        indices=np.asarray(track[label+'_faces'])
        if (vertices.ndim!=3 or vertices.shape[0]!=n or vertices.shape[2]!=3 or
                not np.isfinite(vertices).all() or indices.ndim!=2 or indices.shape[1]!=3 or
                indices.dtype.kind not in 'iu' or not indices.size or indices.min()<0 or
                indices.max()>=vertices.shape[1] or spec['wall_tolerance_m']>=radii.min()):
            raise ValueError('invalid geometry for '+label)
        for i in range(n-1):
            tri0,tri1=vertices[i,indices],vertices[i+1,indices]
            for j,radius in enumerate(radii):
                issue=_sweep(centers[i,j],centers[i+1,j],tri0,tri1,radius,spec['wall_tolerance_m'])
                if issue:
                    flag(label+'_'+issue,t[i])
    if terminal=='container':
        walls=np.asarray(track['walls'],float)
        faces=np.asarray(track['faces'])
        rim_indices=np.asarray(track['rim'])
        if (walls.ndim!=3 or walls.shape[0]!=n or walls.shape[2]!=3 or not np.isfinite(walls).all()
                or faces.ndim!=2 or faces.shape[1]!=3 or faces.size==0 or
                rim_indices.ndim!=1 or len(np.unique(rim_indices))<3 or
                any(v.dtype.kind not in 'iu' or v.min()<0 or v.max()>=walls.shape[1]
                    for v in (faces,rim_indices)) or spec['wall_tolerance_m']>=radii.min()):
            raise ValueError('invalid container geometry or tolerance')
        tri=walls[:,faces]
        must_see |= (owner=='free') & (centers[:,0,1]-radii[0]>walls[:,rim_indices,1].max(axis=1))
        resting=owner=='container'
        if resting.any() and np.min(np.linalg.norm(pads[-1]-grips[-1],axis=-1))<=spec['grip_tolerance_m']:
            flag('hand_did_not_release',t[-1])
        if spec.get('reveal_deposit') and not np.any(visible[resting[image_index]]):
            flag('deposit_not_visible_in_any_view',t[-1])
        for j,radius in enumerate(radii):
            for i in range(n-1):
                issue=_sweep(centers[i,j],centers[i+1,j],tri[i],tri[i+1],radius,
                             spec['wall_tolerance_m'])
                if issue:
                    flag(issue,t[i])
        entered=False
        for i in range(n):
            rim=walls[i,rim_indices]
            inside=[_inside(p[[0,2]],rim[:,[0,2]]) for p in centers[i]]
            below=centers[i,:,1]+radii <= rim[:,1].min()+spec['wall_tolerance_m']
            above_floor=centers[i,:,1]-radii >= walls[i,:,1].min()-spec['wall_tolerance_m']
            if i and owner[i] in ('free','container') and all(inside):
                last_height=centers[i-1,0,1]-walls[i-1,rim_indices,1].mean()
                height=centers[i,0,1]-rim[:,1].mean()
                if last_height>=0>height:
                    entered=True
            if owner[i]=='container' and not (entered and all(inside) and below.all() and above_floor.all()):
                flag('missed_deposit',t[i])
        # At the end of a completed placement the payload must have an actual
        # support (base, sloped canvas, or another included internal surface).
        normal=np.cross(tri[-1,:,1]-tri[-1,:,0],tri[-1,:,2]-tri[-1,:,0])
        slope=np.abs(normal[:,1])/np.maximum(np.linalg.norm(normal,axis=1),1e-12)
        supported=False
        for center,radius in zip(centers[-1],radii):
            under=(slope>.10) & (tri[-1,:,:,1].mean(axis=1)<center[1])
            if under.any() and _distance(center,tri[-1,under])<=radius+spec['wall_tolerance_m']*3:
                supported=True
                break
        if not supported:
            flag('unsupported_deposit',t[-1])
    for i in np.flatnonzero(must_see[image_index] & ~visible[:,0]):
        flag('not_visible_in_working_view',vt[i])
    return {'kind':'prop_transfer','passed':not issues,'issues':issues,
            'samples':n,'interval_s':[float(t[0]),float(t[-1])],'states':sequence,
            'event_times_s':{state:float(t[np.flatnonzero(owner==state)[0]]) for state in sequence},
            'max_held_grip_error_m':float(errors[held].max()) if held.any() else None,
            'peak_speed_m_s':float(speeds.max()),'held_excursion_m':carry_distance,'camera_count':vn.shape[1],
            'limit':'Fixed material anchors, calibrated sphere proxies, piecewise-linear motion, '
                    'mesh walls and sampled image visibility. Artistic readability is reviewed separately.'}


def measure_adjustment(frames, sample, project_points, **criteria):
    """Build an adjustment track from posed triangle meshes and a rigid support.

    sample(frame) returns corresponding fixed support vertices, the prop meshes
    and the touching fingertip in world coordinates. project_points uses the
    production camera. Incoming vertices must retain correspondence.
    """
    frames = list(frames)
    if not frames:
        raise ValueError('expected occupied frames for adjustment')
    local, offsets, gap = [], [], []
    reference = None
    for frame in frames:
        support, prop, pad = sample(frame)
        support = np.asarray(support,float)
        if (support.ndim!=2 or support.shape[1]!=3 or len(support)<3
                or not np.isfinite(support).all() or not len(prop)):
            raise ValueError('invalid rigid support or missing prop meshes')
        center = support.mean(0)
        centered = support-center
        if reference is None:
            reference = centered.copy()
            if np.linalg.matrix_rank(reference)<2:
                raise ValueError('rigid support marks must not lie on one line')
        if centered.shape!=reference.shape:
            raise ValueError('support landmarks changed between poses')
        left,_,right = np.linalg.svd(reference.T@centered)
        left[:,-1] *= np.sign(np.linalg.det(left@right))
        rotation = left@right
        if np.max(np.linalg.norm(reference@rotation-centered,axis=1))>1e-4:
            raise ValueError('support landmarks must stay rigid to distinguish prop motion')
        faces = [np.asarray(m['triangles']) for m in prop]
        if any(f.ndim!=2 or f.shape[1]!=3 or f.size==0 or f.dtype.kind not in 'iu'
               or f.min()<0 or f.max()>=len(m['positions']) for m,f in zip(prop,faces)):
            raise ValueError('expected indexed prop triangles')
        if not local:
            reference_faces = [f.copy() for f in faces]
        if len(faces)!=len(reference_faces) or any(not np.array_equal(f,ref) for f,ref in zip(faces,reference_faces)):
            raise ValueError('prop triangle correspondence changed between poses')
        surfaces = [np.asarray(m['positions'])[f] for m,f in zip(prop,faces)]
        # Imported primitives can share a larger buffer; unreferenced vertices are invisible.
        points = np.concatenate([np.asarray(m['positions'])[np.unique(f)] for m,f in zip(prop,faces)])
        local.append((points-center)@rotation.T)
        if local[-1].shape!=local[0].shape:
            raise ValueError('prop geometry changed vertex correspondence')
        expected = local[0]@rotation+center
        offsets.append(np.asarray(project_points(frame,points))-np.asarray(project_points(frame,expected)))
        gap.append(_distance(np.asarray(pad),np.concatenate(surfaces)))
    result = check_adjustment(frames,local,offsets,gap,**criteria)
    result.update(frames=frames, finger_to_surface_m=gap)
    return result


def check_adjustment(frames, local_points, screen_offsets, finger_gap, *,
                     before, manipulation, released, touch_m, clear_m,
                     min_move_m, min_move_px, settle_m):
    """Check a supported prop moves during contact and stays adjusted after release.

    Track the same material landmarks in the support body's local coordinates.
    Screen offsets compare each actual mark with the original mark projected onto
    the current support, using the same camera. This cancels head and camera motion.
    All windows are half-open frame intervals in one uninterrupted shot.
    """
    frames = np.asarray(frames)
    points = np.asarray(local_points, float)
    pixels = np.asarray(screen_offsets, float)
    gap = np.asarray(finger_gap, float)
    if (frames.ndim!=1 or len(frames)<3 or frames.dtype.kind not in 'iu'
            or np.any(np.diff(frames)!=1) or points.ndim!=3 or points.shape[0]!=len(frames)
            or points.shape[1]==0 or points.shape[2]!=3 or pixels.shape!=(*points.shape[:2],2)
            or gap.shape!=(len(frames),) or np.any(gap<0)
            or not all(np.isfinite(a).all() for a in (points,pixels,gap))):
        raise ValueError('expected a complete frame sequence with matched prop marks and contact distances')
    limits = [touch_m,clear_m,min_move_m,min_move_px,settle_m]
    if not np.isfinite(limits).all() or min(limits)<=0 or clear_m<=touch_m or settle_m>=min_move_m:
        raise ValueError('invalid thresholds for adjustment and release')
    windows = [before,manipulation,released]
    if (any(not frames[0]<=a<b<=frames[-1]+1 or b-a<2 for a,b in windows)
            or before[1]>manipulation[0] or manipulation[1]>released[0]):
        raise ValueError('expected separated, observed rest, manipulation, and release windows')
    initial,working,final = [(frames>=a)&(frames<b) for a,b in windows]
    touched = np.flatnonzero(working & (gap<=touch_m))
    issues = []
    if np.min(gap[initial])<clear_m or np.min(gap[final])<clear_m:
        issues.append('hand_has_not_clearly_approached_and_released_prop')
    rest = np.median(points[initial],axis=0)
    still = np.max(np.linalg.norm(points[initial]-rest,axis=2))
    if still>settle_m:
        issues.append('prop_already_moving_during_initial_pose')
    # Both thresholds must apply to one material mark while contact is uninterrupted.
    best = 0.
    contact_start = None
    if len(touched):
        for run in np.split(touched, np.flatnonzero(np.diff(touched)>1)+1):
            move = np.linalg.norm(points[run]-points[run[0]],axis=2)
            screen = np.linalg.norm(pixels[run]-pixels[run[0]],axis=2)
            score = float(np.max(np.minimum(move/min_move_m,screen/min_move_px)))
            if score>best:
                best,contact_start = score,int(frames[run[0]])
    if best<1:
        issues.append('contact_does_not_visibly_adjust_prop_relative_to_support')
    displacement = np.linalg.norm(points[final]-rest,axis=2)
    screen_displacement = np.linalg.norm(pixels[final],axis=2)
    retained = float(np.max(np.min(np.minimum(displacement/min_move_m,screen_displacement/min_move_px),axis=0)))
    drift = float(np.max(np.linalg.norm(points[final]-points[final][0],axis=2)))
    released_change = (None if not len(touched) else
                       float(np.max(np.linalg.norm(points[final]-points[touched[-1]],axis=2))))
    if retained<1 or drift>settle_m or released_change is None or released_change>settle_m:
        issues.append('adjusted_pose_not_retained_after_release')
    return dict(issues=issues,contact_start=contact_start,contact_frames=frames[touched].tolist(),
                manipulation_threshold_ratio=best,released_threshold_ratio=retained,
                release_drift_m=drift,change_since_contact_m=released_change,
                move_after_release_m=float(np.max(displacement)),
                screen_move_after_release_px=float(np.max(screen_displacement)))


def contact_sequence(time,pads,grips,phases,*,touch_m,clear_m,max_gap_s):
    """Measure repeated grasp/clear/regrasp episodes from fixed world-space landmarks.

    Each required window specifies state, interval_s and min_s (dwell time).
    Distances are evaluated along linearly interpolated relative trajectories.
    Two separated endpoints do not count as a clear interval if their path
    passes back through contact. Screen readability is a separate observation.
    """
    t=np.asarray(time,float)
    pads=np.asarray(pads,float)
    grips=np.asarray(grips,float)
    if (t.ndim!=1 or len(t)<2 or not np.isfinite(t).all() or np.any(np.diff(t)<=0)
            or pads.ndim!=3 or pads.shape!=grips.shape or pads.shape[0]!=len(t)
            or pads.shape[-1]!=3 or pads.shape[1]<1 or not np.isfinite(pads).all()
            or not np.isfinite(grips).all() or not np.isfinite([touch_m,clear_m,max_gap_s]).all()
            or not 0<touch_m<clear_m or max_gap_s<=0):
        raise ValueError('invalid grip sequence geometry, distances or sample times')
    if not isinstance(phases,list) or len(phases)<3 or len(phases)%2!=1:
        raise ValueError('expected grip, clear and a subsequent grip')
    relative=pads-grips
    recorded=[]
    issues={}
    previous_end=-np.inf
    for index,phase in enumerate(phases):
        state='grip' if index%2==0 else 'clear'
        start,end=map(float,phase['interval_s'])
        dwell=float(phase['min_s'])
        if (phase['state']!=state or not np.isfinite([start,end,dwell]).all()
                or start<previous_end-1e-8 or not 0<dwell<=end-start+1e-8):
            raise ValueError('required grip/clear windows must alternate, be ordered and have positive dwell')
        previous_end=end
        span=best=start
        longest=0.
        covered=t[0]<=start+1e-8 and t[-1]>=end-1e-8
        for i in np.flatnonzero((t[:-1]<end)&(t[1:]>start)):
            lo=max(start,t[i])
            hi=min(end,t[i+1])
            dt=t[i+1]-t[i]
            delta=relative[i+1]-relative[i]
            a=relative[i]+delta*(lo-t[i])/dt
            b=relative[i]+delta*(hi-t[i])/dt
            if dt>max_gap_s+1e-8:
                covered=False
                span=hi
                continue
            if state=='grip':
                valid=max(np.linalg.norm(a,axis=1).max(),np.linalg.norm(b,axis=1).max())<=touch_m
            else:
                direction=b-a
                along=np.clip(-np.einsum('ij,ij->i',a,direction)/
                              np.maximum(np.einsum('ij,ij->i',direction,direction),1e-30),0.,1.)
                valid=np.linalg.norm(a+along[:,None]*direction,axis=1).min()>=clear_m
            if not valid:
                span=hi
            elif hi-span>longest:
                best,longest=span,hi-span
        if not covered or longest+1e-8<dwell:
            issue=f'phase_{index+1}_{state}_' + ('unobserved' if not covered else 'absent_or_too_short')
            issues[issue]=[start]
        recorded.append({'state':state,'window_s':[start,end],'required_s':dwell,
                         'longest_verified_s':round(longest,6),
                         'observed_s':[round(float(best),6),round(float(best+longest),6)] if longest else None})
    return {'kind':'grip_sequence','passed':not issues,'issues':issues,'phases':recorded}


def verify_evidence(workspace,evidence,*,expected_final_interval=None):
    """Review-gate adapter. Hash-bind source, video and captured numerical track before replay."""
    try:
        kind=evidence.get('kind')
        if kind not in ('prop_transfer','grip_sequence') or not evidence.get('beat_id'):
            raise ValueError('expected a named transfer or grip sequence beat')
        _bound_file(workspace,evidence['source'])
        video=_bound_file(workspace,evidence['video'])
        path=_bound_file(workspace,evidence['track'])
        if path.suffix.lower()!='.npz' or not isinstance(evidence['interval_s'],list) or len(evidence['interval_s'])!=2:
            raise ValueError('expected a numeric track and a two-time interval')
        with np.load(path,allow_pickle=False) as track:
            spec=json.loads(str(track['spec']))
            if (spec.get('source_sha256')!=evidence['source']['sha256'] or
                    spec.get('video_sha256')!=evidence['video']['sha256'] or spec.get('beat_id')!=evidence['beat_id']):
                raise ValueError('track belongs to another source, video or beat')
            fps=float(spec['fps'])
            if not np.isfinite(fps) or fps<=0:
                raise ValueError('invalid sample cadence')
            if kind=='prop_transfer':
                result=audit(track,evidence['interval_s'])
            else:
                time=np.asarray(track['time'],float)
                lo,hi=map(float,evidence['interval_s'])
                if (len(time)<2 or not np.isfinite([lo,hi]).all() or not lo<hi or
                        not lo-1/fps-1e-7<=time[0]<=lo+1e-7 or not hi-1e-7<=time[-1]<=hi+1/fps+1e-7
                        or any(w['interval_s'][0]<lo-1e-7 or w['interval_s'][1]>hi+1e-7 for w in spec['phases'])):
                    raise ValueError('release/regrasp windows or samples do not match beat coverage')
                result=contact_sequence(time,track['pads'],track['grips'],spec['phases'],
                                        touch_m=spec['touch_m'],clear_m=spec['clear_m'],max_gap_s=1/fps)
                if expected_final_interval is not None and result['passed']:
                    begin,end=expected_final_interval
                    if not np.isfinite([begin,end]).all() or not begin<end:
                        raise ValueError('invalid final grip beat interval')
                    clear_end=result['phases'][-2]['observed_s'][1]
                    hold=result['phases'][-1]['observed_s']
                    distance=np.linalg.norm(track['pads']-track['grips'],axis=-1).max(axis=1)
                    touch=distance<=spec['touch_m']
                    entries=time[1:][~touch[:-1] & touch[1:]]
                    entries=entries[(entries>=clear_end-1e-7) & (entries<=hold[1]+1e-7)]
                    if (not len(entries) or not begin-1/fps-1e-7<=entries[-1]<end or
                            hold[1]<begin or hold[0]>=end):
                        raise ValueError('measured return to grip falls outside the requested action')
            _verify_image_times(video,track['image_time'],evidence['interval_s'],fps)
        return [f"transfer {kind} at {times[0]}s ({len(times)} samples)" for kind,times in result['issues'].items()]
    except (AttributeError, OSError, ValueError, KeyError, IndexError, TypeError, BadZipFile,
            subprocess.SubprocessError) as exc:
        return [f'invalid prop-transfer evidence: {exc}']


def _verify_image_times(video, samples, interval, fps):
    """The declared cadence cannot conceal missing displayed frames in this beat."""
    probe=shutil.which('ffprobe')
    samples=np.asarray(samples,float)
    if (samples.ndim!=1 or len(samples)<2 or not np.isfinite(samples).all() or
            np.any(np.diff(samples)<=0)):
        raise ValueError('invalid or absent projected-frame times')
    if probe is None:
        raise ValueError('ffprobe needed to bind image samples to actual video timestamps')
    raw=subprocess.check_output([probe,'-v','error','-select_streams','v:0','-show_frames',
                                 '-show_entries','frame=best_effort_timestamp_time','-of','json',
                                 str(video)],timeout=45,stderr=subprocess.PIPE)
    pts=np.asarray([float(f['best_effort_timestamp_time']) for f in json.loads(raw)['frames']])
    if len(pts)<2 or not np.isfinite(pts).all() or np.any(np.diff(pts)<=0):
        raise ValueError('missing/inconsistent presentation timestamps in verification clip')
    pts-=pts[0]
    a,b=interval
    if a<0 or b>pts[-1]+np.median(np.diff(pts))+1e-5:
        raise ValueError('transfer lies outside the bound video')
    expected=pts[(pts>=a-1e-5)&(pts<b-1e-5)]
    cadence=1/fps
    if not len(expected) or len(expected)>1 and np.max(np.abs(np.diff(expected)-cadence))>cadence*.04:
        raise ValueError('declared cadence disagrees with decoded frame timestamps')
    ix=np.searchsorted(samples,expected)
    dist=np.minimum(np.abs(expected-samples[np.clip(ix,0,len(samples)-1)]),
                    np.abs(expected-samples[np.clip(ix-1,0,len(samples)-1)]))
    if np.any(dist>cadence*.05):
        raise ValueError('visibility evidence skips a displayed frame')
