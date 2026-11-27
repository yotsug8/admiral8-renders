"""Replay continuous clearance of translating convex solids in a static stage.

Each hull uses world units and closed triangles. Track keys contain seconds and
translation vectors. Paths are piecewise linear. For rotations or skinning,
export occupied bounds that contain the motion, or use a surface-level check.
"""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess

import numpy as np


def box(center, size):
    """Closed cuboid, also usable as the actual visible geometry of a prop."""
    center, size = np.asarray(center, float), np.asarray(size, float)
    if center.shape != (3,) or size.shape != (3,) or (size <= 0).any():
        raise ValueError('A box needs a center and three positive extents')
    corners = np.array([[-1,-1,-1],[1,-1,-1],[1,1,-1],[-1,1,-1],
                        [-1,-1,1],[1,-1,1],[1,1,1],[-1,1,1]])
    faces = [[0,2,1],[0,3,2],[4,5,6],[4,6,7],[0,1,5],[0,5,4],
             [3,7,6],[3,6,2],[0,4,7],[0,7,3],[1,2,6],[1,6,5]]
    return {'vertices': (center + corners * size/2).tolist(), 'faces': faces}


def route_from_posed_meshes(samples, duration, *, mover, obstacle, deforming_obstacle=False):
    """Build conservative occupied boxes from the actual posed world vertices.

    For a moving body passing an actor who stays at one mark (possibly turning,
    gesturing or deforming). A collision of the boxes needs closer inspection.
    With deforming_obstacle, compare simultaneous poses of both bodies.
    A clear route covers positions linearly interpolated between supplied poses.
    """
    if mover == obstacle:
        raise ValueError('mover and obstacle must be different groups')
    keys, moving_extents, obstacle_bounds = [], [], []
    pose_bounds = {mover: [], obstacle: []}
    for time, groups in samples:
        for name in (mover, obstacle):
            parts = list(groups[name])
            if not parts:
                raise ValueError(f'No posed meshes for {name}')
            bounds = []
            for part in parts:
                xyz = np.asarray(part['positions'])
                if xyz.ndim != 2 or xyz.shape[1] != 3 or not len(xyz) or not np.isfinite(xyz).all():
                    raise ValueError(f'Invalid world vertices for {name}')
                bounds.append((xyz.min(axis=0), xyz.max(axis=0)))
            low, high = np.min([b[0] for b in bounds], axis=0), np.max([b[1] for b in bounds], axis=0)
            if deforming_obstacle:
                pose_bounds[name].append([float(time), low.tolist(), high.tolist()])
            if name == mover:
                keys.append([float(time), ((low+high)*.5).tolist()])
                moving_extents.append(high-low)
            else:
                obstacle_bounds.extend((low, high))
    if (not keys or keys[0][0] != 0 or keys[-1][0] != duration or
            any(b[0] <= a[0] for a,b in zip(keys,keys[1:]))):
        raise ValueError('Posed geometry must span the full interval in order')
    if deforming_obstacle:
        return {'duration': duration, 'tracks': {mover: {'bounds': pose_bounds[mover]}},
                'obstacles': {obstacle: {'bounds': pose_bounds[obstacle]}}}
    low, high = np.min(obstacle_bounds,axis=0), np.max(obstacle_bounds,axis=0)
    hull = box([0,0,0], np.max(moving_extents,axis=0))
    return {'duration':duration, 'tracks':{mover:{'hull':hull,'keys':keys}},
            'obstacles':{obstacle:box((low+high)*.5, high-low)}}


def _directions(v):
    """Keep unoriented, nonzero axes; same-plane triangle diagonals are harmless."""
    lengths = np.linalg.norm(v, axis=1)
    unit = v[lengths > 1e-10] / lengths[lengths > 1e-10,None]
    if not len(unit):
        return unit
    sign = np.sign(unit[np.arange(len(unit)), np.argmax(abs(unit), axis=1)])
    unit *= sign[:,None]
    return unit[np.unique(np.round(unit, 10), axis=0, return_index=True)[1]]


class Hull:
    def __init__(self, data):
        self.xyz = np.asarray(data['vertices'], dtype=float)
        faces = np.asarray(data['faces'])
        if (self.xyz.ndim != 2 or self.xyz.shape[1] != 3 or len(self.xyz)<4
                or not np.isfinite(self.xyz).all() or faces.ndim!=2 or faces.shape[1]!=3
                or faces.dtype.kind not in 'iu' or len(faces)<4 or faces.min()<0
                or faces.max()>=len(self.xyz)):
            raise ValueError('Invalid convex solid mesh')
        if len(np.unique(self.xyz,axis=0))!=len(self.xyz) or len(np.unique(faces))!=len(self.xyz):
            raise ValueError('Hull requires unique, referenced vertices')
        edges = np.concatenate((faces[:,[0,1]],faces[:,[1,2]],faces[:,[2,0]]))
        pairs, counts = np.unique(np.sort(edges,axis=1),axis=0,return_counts=True)
        if np.any(counts!=2) or np.linalg.matrix_rank(self.xyz-self.xyz[0])<3:
            raise ValueError('Solid must be closed and three-dimensional')
        triangles = self.xyz[faces]
        normals = np.cross(triangles[:,1]-triangles[:,0],triangles[:,2]-triangles[:,0])
        lengths = np.linalg.norm(normals,axis=1)
        if np.any(lengths<=1e-12):
            raise ValueError('Degenerate solid face')
        normals /= lengths[:,None]
        planes = normals @ self.xyz.T - (normals*triangles[:,0]).sum(axis=1)[:,None]
        if np.any((planes.min(axis=1)<-1e-8)&(planes.max(axis=1)>1e-8)):
            raise ValueError('Nonconvex mesh: supply convex parts or an audited conservative hull')
        self.normals = _directions(normals)
        self.edges = _directions(self.xyz[pairs[:,1]]-self.xyz[pairs[:,0]])


def _separating_axes(body, obstacle):
    axes = _directions(np.vstack((body.normals, obstacle.normals,
              np.cross(body.edges[:,None],obstacle.edges[None,:]).reshape(-1,3))))
    a, b = body.xyz@axes.T, obstacle.xyz@axes.T
    return axes, b.min(0)-a.max(0), b.max(0)-a.min(0)


def _overlap(interval, start, finish, tolerance):
    axes, lo, hi = interval
    start = axes@start
    delta = axes@finish-start
    lo, hi = lo+tolerance-start, hi-tolerance-start
    moving = abs(delta)>1e-12
    if np.any((lo[~moving]>=0)|(hi[~moving]<=0)) or np.any(lo>=hi):
        return None
    if not moving.any():
        return 0.,1.
    enter = lo[moving]/delta[moving]
    leave = hi[moving]/delta[moving]
    t0=max(0.,float(np.minimum(enter,leave).max()))
    t1=min(1.,float(np.maximum(enter,leave).min()))
    return (t0,t1) if t1>t0 else None


def _timed_bounds(entry, duration):
    rows = entry.get('bounds')
    if not isinstance(rows, list) or len(rows) < 2:
        raise ValueError('Both occupied bodies need sampled bounds')
    times = np.array([row[0] for row in rows], float)
    bounds = np.array([row[1:] for row in rows], float)
    if (bounds.shape != (len(rows), 2, 3) or not np.isfinite(bounds).all()
            or not np.isfinite(times).all() or (np.diff(times) <= 0).any()
            or times[0] != 0 or abs(times[-1]-duration) > 1e-9
            or np.any(bounds[:,0] >= bounds[:,1])):
        raise ValueError('Occupied bounds need finite volume and ordered samples covering the video')
    return times, bounds.reshape(len(rows), 6)


def _posed_hits(track, obstacle, tolerance):
    ta, a = track
    tb, b = obstacle
    times = np.union1d(ta, tb)
    a = np.column_stack([np.interp(times, ta, column) for column in a.T])
    b = np.column_stack([np.interp(times, tb, column) for column in b.T])
    # Six strict slab inequalities must hold at the same instant.
    gaps = np.column_stack((a[:,3:]-b[:,:3], b[:,3:]-a[:,:3])) - tolerance
    spans = []
    for t, dt, start, finish in zip(times, np.diff(times), gaps, gaps[1:]):
        if np.any(np.maximum(start, finish) <= 0):
            continue
        delta = finish-start
        enter = start <= 0
        leave = finish <= 0
        lo = max(0., float(np.max(-start[enter]/delta[enter], initial=0.)))
        hi = min(1., float(np.min(-start[leave]/delta[leave], initial=1.)))
        if hi <= lo:
            continue
        first, last = float(t+lo*dt), float(t+hi*dt)
        if spans and abs(spans[-1][1]-first) < 1e-10:
            spans[-1] = (spans[-1][0], last)
        else:
            spans.append((first, last))
    return spans


def audit_route(route, tolerance=1.e-7):
    """Find open intervals of volumetric penetration, allowing grazing contact."""
    duration = float(route['duration'])
    if not np.isfinite(duration) or duration<=0 or tolerance<0 or not np.isfinite(tolerance):
        raise ValueError('Expected a finite positive duration and finite nonnegative tolerance')
    if not route['tracks'] or not route['obstacles']:
        raise ValueError('At least one occupied track and obstacle are required')
    entries = [*route['tracks'].values(), *route['obstacles'].values()]
    if any('bounds' in entry for entry in entries):
        tracks = {k: _timed_bounds(v, duration) for k, v in route['tracks'].items()}
        obstacles = {k: _timed_bounds(v, duration) for k, v in route['obstacles'].items()}
        hits = [dict(track=name, obstacle=other, start=start, end=end)
                for name, track in tracks.items() for other, obstacle in obstacles.items()
                for start, end in _posed_hits(track, obstacle, tolerance)]
        return dict(passed=not hits, hits=hits, duration=duration, tracks=list(tracks),
                    obstacles=list(obstacles), tolerance_m=tolerance,
                    method='Continuous overlap of paired changing occupied bounds',
                    scope='Conservative AABBs for linearly interpolated posed vertices between samples.')
    obstacles={name:Hull(value) for name,value in route['obstacles'].items()}
    hits=[]
    for name, track in route['tracks'].items():
        hull=Hull(track['hull'])
        keys=track['keys']
        times=np.array([k[0] for k in keys],float)
        coords=np.array([k[1] for k in keys],float)
        if (len(times)<2 or coords.shape!=(len(times),3) or not np.isfinite(coords).all()
                or not np.isfinite(times).all() or times[0]!=0 or abs(times[-1]-duration)>1e-9
                or (np.diff(times)<=0).any()):
            raise ValueError(f'{name}: keys must cover the entire interval in increasing order')
        for other, obstacle in obstacles.items():
            interval=_separating_axes(hull,obstacle)
            spans=[]
            for i, span in enumerate(np.diff(times)):
                contact=_overlap(interval,coords[i],coords[i+1],tolerance)
                if contact is None:
                    continue
                a,b=(float(times[i]+v*span) for v in contact)
                if spans and abs(spans[-1][1]-a)<1.e-10:
                    spans[-1]=(spans[-1][0],b)
                else:
                    spans.append((a,b))
            hits.extend(dict(track=name,obstacle=other,start=a,end=b) for a,b in spans)
    return dict(passed=not hits,hits=hits,duration=duration,tracks=list(route['tracks']),
                obstacles=list(obstacles),tolerance_m=tolerance,
                method='Continuous separating axes on closed translating convex pieces',
                scope='Linear translations between supplied keys; contact without volume overlap is allowed.')


def _sha(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream,'sha256').hexdigest()


def _record(path, root):
    path = Path(path).resolve(strict=True)
    return {'path':path.relative_to(root).as_posix(),'sha256':_sha(path)}


def _check_duration(video, duration):
    info=json.loads(subprocess.check_output(['ffprobe','-v','error','-select_streams','v:0',
                      '-show_entries','stream=duration','-of','json',str(video)],timeout=20))
    media_duration=float(info['streams'][0]['duration'])
    if not np.isfinite(media_duration) or abs(media_duration-duration)>.001:
        raise ValueError('Route must cover the complete video timeline')


def write_receipt(route_file, video_file, source_file, output_file, project_dir):
    root=Path(project_dir).resolve(strict=True)
    receipt=dict(kind='obstacle_route',schema_version=1,route=_record(route_file,root),
                 video=_record(video_file,root),source=_record(source_file,root),
                 result=audit_route(json.loads(Path(route_file).read_text(encoding='utf8'))))
    _check_duration(video_file,receipt['result']['duration'])
    Path(output_file).write_text(json.dumps(receipt,indent=2,allow_nan=False)+'\n',encoding='utf8')
    return receipt


def verify_receipt(path, project_dir, expected_video_sha256, expected_source_sha256):
    """Recompute geometry results and bind all three linked files to this review."""
    try:
        root=Path(project_dir).resolve(strict=True)
        receipt=json.loads(Path(path).read_text(encoding='utf8'))
        if receipt.get('kind')!='obstacle_route' or receipt.get('schema_version')!=1:
            return ['Unsupported obstacle receipt']
        for key in ('route','video','source'):
            record=receipt[key]
            if Path(record['path']).is_absolute() or record!=_record(root/record['path'],root):
                return [f'Obstacle receipt {key} path or digest differs']
        if (receipt['video']['sha256']!=expected_video_sha256
                or receipt['source']['sha256']!=expected_source_sha256):
            return ['Obstacle receipt belongs to another source/video revision']
        result=audit_route(json.loads((root/receipt['route']['path']).read_text(encoding='utf8')))
        _check_duration(root/receipt['video']['path'],result['duration'])
        if result!=receipt['result']:
            return ['Obstacle receipt does not match recomputed geometry']
        if not result['passed']:
            return [f"{h['track']} penetrates {h['obstacle']} at {h['start']:.4f}–{h['end']:.4f}s"
                    for h in result['hits']]
        return []
    except (KeyError, ValueError, TypeError, IndexError, OSError, OverflowError, subprocess.SubprocessError) as exc:
        return [f'Invalid obstacle receipt: {exc}']


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('route',type=Path)
    parser.add_argument('--video',type=Path,required=True)
    parser.add_argument('--source',type=Path,required=True)
    parser.add_argument('--out',type=Path,required=True)
    parser.add_argument('--project',type=Path,required=True)
    args=parser.parse_args()
    report=write_receipt(args.route,args.video,args.source,args.out,args.project)
    print(json.dumps(report['result'],indent=2))
    raise SystemExit(0 if report['result']['passed'] else 1)
