"""Inspect evaluated shot geometry. Blender entry point; never renders or saves the input."""
import argparse
from collections import Counter
from contextlib import contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import sys
import uuid

import bpy
from mathutils import Vector
from mathutils.bvhtree import BVHTree
from mathutils.geometry import barycentric_transform, closest_point_on_tri
from bpy_extras.object_utils import world_to_camera_view

sys.path.insert(0, str(Path(__file__).resolve().parent))
from contact_metrics import containment


class Surface:
    def __init__(self, obj, graph, matrix=None):
        self.obj = obj.evaluated_get(graph)
        self.matrix = matrix.copy() if matrix is not None else self.obj.matrix_world.copy()
        corners = [self.matrix @ Vector(p) for p in self.obj.bound_box]
        self.low = Vector([min(p[k] for p in corners) for k in range(3)])
        self.high = Vector([max(p[k] for p in corners) for k in range(3)])
        self.points = None
        self.closed = False

    def load(self):
        if self.points is None:
            mesh = self.obj.to_mesh()
            try:
                self.points = [self.matrix @ v.co for v in mesh.vertices]
                faces = [tuple(f.vertices) for f in mesh.polygons]
                self.faces = faces
                self.tree = BVHTree.FromPolygons(self.points, faces)
                # UV seams can duplicate a geometric vertex. Count welded face edges.
                welded = [tuple(round(x,6) for x in v.co) for v in mesh.vertices]
                edges = Counter(tuple(sorted((welded[a],welded[b]))) for f in faces
                                for a,b in zip(f, f[1:]+f[:1]) if welded[a]!=welded[b])
                self.closed = bool(edges) and all(n==2 for n in edges.values())
            finally:
                self.obj.to_mesh_clear()
        return self

    def overlaps(self, other):
        return all(self.high[i] >= other.low[i] and other.high[i] >= self.low[i] for i in range(3))


def penetration(moving, obstacle, tolerance, accept=None):
    """Confirm vertex inclusion on closed surfaces; an AABB or a touch is insufficient."""
    target = obstacle.load()
    if not target.closed:
        return None
    worst = None
    for i,p in enumerate(moving.load().points):
        if any(p[k] <= target.low[k]+tolerance or p[k] >= target.high[k]-tolerance for k in range(3)):
            continue
        _,_,_,d = target.tree.find_nearest(p)
        if d is None or d <= (worst[0] if worst else tolerance):
            continue
        if accept is not None and not accept(p): continue
        if containment(target.tree,p,max(1e-8,tolerance*.0005))=='inside':
            worst = d,i,p
    return worst


def crossing(a,b,tolerance):
    """Proper edge crossings on open shells. Coplanar faces and edge touches do not count."""
    a.load()
    b.load()
    pairs=a.tree.overlap(b.tree)
    worst=None
    for source,target,indices in [(a,b,{i for i,_ in pairs}),(b,a,{j for _,j in pairs})]:
        for idx in indices:
            face=source.faces[idx]
            for i,j in zip(face,face[1:]+face[:1]):
                p,q=source.points[i],source.points[j]
                edge=q-p
                if edge.length<2*tolerance: continue
                point,normal,_,dist=target.tree.ray_cast(p,edge.normalized(),edge.length)
                if point is None: continue
                transverse=min(dist,edge.length-dist)*abs(normal.dot(edge.normalized()))
                if transverse>tolerance and (worst is None or transverse>worst[0]):
                    worst=transverse,point
    return worst


def rigid_root(obj):
    while obj.parent:
        obj=obj.parent
    return obj


def animated(obj):
    while obj:
        if obj.animation_data or obj.constraints: return True
        obj=obj.parent
    return False


def motion_samples(obj, graph):
    evaluated=obj.evaluated_get(graph)
    verts=evaluated.data.vertices
    if not verts: return []
    stride=max(1,len(verts)//48)
    return [evaluated.matrix_world @ verts[i].co for i in range(0,len(verts),stride)]


def rays(scene, camera, graph, region, near, far, nx=12, ny=9):
    if camera.data.type not in ('PERSP','ORTHO'):
        raise ValueError('Camera ray check needs a perspective or orthographic working camera')
    tr,br,bl,tl=camera.data.view_frame(scene=scene)
    for j in range(ny):
        v=region[1]+(region[3]-region[1])*(j+.5)/ny
        for i in range(nx):
            u=region[0]+(region[2]-region[0])*(i+.5)/nx
            p=tl.lerp(tr,u).lerp(bl.lerp(br,u),v)
            eye=Vector((p.x,p.y,0)) if camera.data.type=='ORTHO' else Vector((0,0,0))
            ray=(camera.matrix_world.to_3x3() @ (p-eye)).normalized()
            start=camera.matrix_world @ eye
            hit,pos,normal,_,obj,matrix=scene.ray_cast(graph,start+near*ray,ray,distance=far-near)
            if hit and not obj.hide_render:
                yield obj,matrix,(pos-start).length,pos,normal


def coincident_faces(hits,surfaces,scale):
    """A second, similarly facing polygon directly under two separate camera samples."""
    overlaps={}
    def occurrence(obj,matrix):
        return obj.name,tuple(value for row in matrix for value in row)
    labels={}
    for name,s in surfaces.items():
        labels.setdefault(occurrence(s.obj.original,s.matrix),name)
    for front,matrix,distance,p,normal in hits:
        front_name=labels.get(occurrence(front,matrix),front.name)
        epsilon=min(.002/scale,distance*.00015)
        for name,s in surfaces.items():
            if name==front_name or any(p[k]<s.low[k]-epsilon or p[k]>s.high[k]+epsilon for k in range(3)):
                continue
            point,n,_,gap=s.load().tree.find_nearest(p,epsilon)
            if point is None or n.dot(normal)<.995: continue
            # Points beside a common edge are adjacent faces, not competing layers.
            if gap>1e-7 and abs((point-p).normalized().dot(normal))<.97: continue
            pair=tuple(sorted((front_name,name)))
            overlaps.setdefault(pair,[]).append(p)
    for pair,points in overlaps.items():
        if len(points)>=2 and any((p-points[0]).length*scale>.005 for p in points[1:]):
            yield pair,len(points),points[0]


def anchor(surface, index):
    points=surface.load().points
    if type(index) is not int or not 0<=index<len(points):
        raise ValueError(f'Invalid evaluated vertex {index!r} on {surface.obj.name}')
    return points[index]


def plane_step(a, b, face, target_face):
    """Mismatch perpendicular to the reference face, including tilted assemblies."""
    def corners(surface, index):
        surface.load()
        if type(index) is not int or not 0 <= index < len(surface.faces):
            raise ValueError(f'Invalid evaluated face {index!r} on {surface.obj.name}')
        return [surface.points[i] for i in surface.faces[index]]
    points = corners(a, face)
    other = corners(b, target_face)
    normal = (points[1]-points[0]).cross(points[2]-points[0])
    if normal.length < 1e-12:
        raise ValueError('A flush joint requires a nondegenerate planar reference face')
    normal.normalize()
    point = max(other, key=lambda p: abs(normal.dot(p-points[0])))
    gap = normal.dot(point-points[0])
    return abs(gap), point, point-gap*normal


def rest_offset(owner, support, surface):
    """Smallest vertical translation to seat a rigid assembly on the specified top surface."""
    parts=[surface(o).load() for o in [owner,*owner.children_recursive]
           if o.type in ('MESH','CURVE','SURFACE') and not o.hide_render]
    support.load()
    above=support.high.z+max(.01,(support.high-support.low).length*.001)
    best=None
    for part in parts:
        for p in part.points:
            if not (support.low.x<=p.x<=support.high.x and support.low.y<=p.y<=support.high.y): continue
            q,_,_,_=support.tree.ray_cast(Vector((p.x,p.y,above)),Vector((0,0,-1)))
            if q is not None and (best is None or q.z-p.z>best[0]):
                best=q.z-p.z,p,q
    if best is None: raise ValueError(f'No support under the footprint of {owner.name}')
    return best


@contextmanager
def render_surfaces(scene):
    """Evaluate render visibility and subdivision levels in memory, including instances."""
    saved={}
    hidden=[]
    def set_value(owner,attr,value):
        if getattr(owner,attr)!=value:
            saved.setdefault((owner,attr),getattr(owner,attr))
            setattr(owner,attr,value)
    def sync():
        for col in bpy.data.collections:
            set_value(col,'hide_viewport',col.hide_render)
        for obj in bpy.data.objects:
            set_value(obj,'hide_viewport',obj.hide_render)
            if obj.instance_type!='NONE':
                set_value(obj,'show_instancer_for_viewport',obj.show_instancer_for_render)
            for mod in obj.modifiers:
                set_value(mod,'show_viewport',mod.show_render)
                if mod.type in ('SUBSURF','MULTIRES') and mod.show_render:
                    set_value(mod,'levels',mod.render_levels)
        if scene.render.use_simplify:
            set_value(scene.render,'simplify_subdivision',scene.render.simplify_subdivision_render)
        bpy.context.view_layer.update()
    frame,sub=scene.frame_current,scene.frame_subframe
    try:
        for obj in bpy.context.view_layer.objects:
            if obj.hide_get():
                hidden.append(obj)
                obj.hide_set(False)
        yield sync
    finally:
        for (owner,attr),value in reversed(saved.items()): setattr(owner,attr,value)
        for obj in hidden: obj.hide_set(True)
        scene.frame_set(frame,subframe=sub)


def inspect(scene,rules,start,stop,step,override):
    with render_surfaces(scene) as sync:
        return inspect_frames(scene,rules,start,stop,step,override,sync)


def inspect_frames(scene, rules, start, stop, step, override, sync):
    scale=scene.unit_settings.scale_length
    events={}
    cameras=[]
    backgrounds=[]
    sheet_candidates=set()
    outside={}
    def finding(kind, subjects, t, value, **extra):
        key=(kind,*subjects)
        row=events.setdefault(key,dict(kind=kind,subjects=list(subjects),samples=[]))
        row['samples'].append([t,round(value,6)])
        if value>=row.get('peak',-1):
            row.update(peak=value,frame=t,**extra)
    for spec in rules:
        kind=spec.get('kind')
        if kind not in ('support','joint','plant','backdrop','rest','socket','clearance','flush'):
            raise ValueError(f'Unknown physical relation {kind!r}')
        if not start<=spec['frames'][0]<spec['frames'][1]<=stop:
            raise ValueError('Physical relation must have a nonempty half-open interval in this shot')
        if kind!='backdrop':
            for key in (('a',) if kind=='socket' else ('a','b')):
                if scene.objects.get(spec[key]) is None: raise ValueError(f'Missing {key}: {spec[key]}')
        limit=spec.get('tolerance_m',.008)
        if not math.isfinite(limit) or limit<0: raise ValueError('Invalid tolerance')
    cut_frames={m.frame for m in scene.timeline_markers if m.camera and start<=m.frame<stop}
    survey=set(range(start,stop,step))|{stop-1}|cut_frames|{f-1 for f in cut_frames if f>start}
    times=set(range(start,stop))
    for spec in rules:
        a,b=spec['frames']
        if spec['kind']=='backdrop': times.update((a,b-1))
        else: times.update(x/2 for x in range(2*a,2*b-1))
    planted={}
    skinned=[o for o in scene.objects if o.type=='MESH' and (o.find_armature() or o.data.shape_keys or
             any(m.type in ('CLOTH','NODES','MESH_DEFORM','SURFACE_DEFORM','LATTICE','MESH_SEQUENCE_CACHE') for m in o.modifiers))]
    deformers=set(skinned)
    history={}
    motion_frames=0
    for t in sorted(times):
        scene.frame_set(math.floor(t),subframe=t%1)
        sync()
        graph=bpy.context.evaluated_depsgraph_get()
        cam=(override or scene.camera)
        if not cam: raise ValueError(f'No working camera at frame {t}')
        cam=cam.evaluated_get(graph)
        if t==int(t):
            motion_frames+=1
            for obj in skinned:
                if obj.hide_render or not obj.visible_get():
                    history.pop(obj.name,None)
                    continue
                points=motion_samples(obj,graph)
                prior=history.get(obj.name)
                span=max(.001/scale,obj.evaluated_get(graph).dimensions.length)
                if prior and prior[0]==cam.name and len(points)==len(prior[1]):
                    previous,older=prior[1:]
                    if any((p-q).length>.065*span for p,q in zip(points,previous)): survey.add(t)
                    if older:
                        worst=0
                        for p,q,r in zip(points,previous,older):
                            incoming,outgoing=q-r,p-q
                            if incoming.dot(outgoing)<-.50*incoming.length*outgoing.length:
                                worst=max(worst,min(incoming.length,outgoing.length)/span)
                        if worst>.025:
                            finding('pose_reversal',[obj.name],t-1,worst,camera=cam.name)
                    history[obj.name]=(cam.name,points,previous)
                else:
                    history[obj.name]=(cam.name,points,None)
        cache={}
        def surf(obj):
            if obj.name not in cache: cache[obj.name]=Surface(obj,graph)
            return cache[obj.name]
        if t in survey:
            cameras.append([t,cam.name])
            hits=list(rays(scene,cam,graph,(0,0,1,1),cam.data.clip_start,cam.data.clip_end))
            # Look beyond the near dressing as well as at the first visible surface.
            # Large areas of legitimate sky are handled by using the lower image band.
            distances=sorted(hit[2] for hit in hits)
            mid=distances[len(distances)//2] if distances else cam.data.clip_start
            near=min(cam.data.clip_end*.98,max(cam.data.clip_start*2,mid*1.6))
            behind=list(rays(scene,cam,graph,(.04,.42,.96,.92),near,cam.data.clip_end))
            backgrounds.append(dict(frame=t,first_hits=len(hits),first_objects=len({h[0].name for h in hits}),
                                    far_hits=len(behind),far_objects=len({h[0].name for h in behind}),
                                    rays=108,far_start_m=near*scale))
            if len(hits)>=65 and len(behind)<8:
                finding('empty_depth',[cam.name],t,1-len(behind)/108,region=[.04,.42,.96,.92],
                        far_start_m=near*scale,hits=len(behind))
            actors=[]
            hit_rigid={h[0] for h in hits if h[0].type=='MESH' and not h[0].find_armature() and animated(h[0])}
            for o in scene.objects:
                if o.type=='MESH' and (o in deformers or o in hit_rigid) and not o.hide_render and o.visible_get():
                    body=surf(o)
                    projected=[world_to_camera_view(scene,cam,body.matrix @ Vector(p)) for p in body.obj.bound_box]
                    if not any(all(test(p) for p in projected) for test in
                               (lambda p:p.x<0,lambda p:p.x>1,lambda p:p.y<0,lambda p:p.y>1,lambda p:p.z<0)):
                        actors.append((o,body))
            # Include off-screen support geometry adjacent to an on-screen performer.
            # Instance transforms belong to the occurrence, not to the shared mesh.
            checked=set()
            if actors or hits:
                rigid_surfaces={}
                for inst in graph.object_instances:
                    ob=inst.object.original
                    if ob.type not in ('MESH','CURVE','SURFACE') or ob.hide_render or not inst.show_self:
                        continue
                    if inst.is_instance and inst.parent and inst.parent.original.hide_render: continue
                    if inst.is_instance and inst.parent and inst.parent.original==ob and inst.object.type!=ob.type:
                        continue  # Blender also exposes the tessellated representation of this very curve.
                    label=ob.name
                    if inst.is_instance:
                        label=f'{inst.parent.name}/{ob.name}@'+'.'.join(str(n) for n in inst.persistent_id if n<2147483647)
                    rigid=Surface(ob,graph,inst.matrix_world) if inst.is_instance else surf(ob)
                    if not ob.find_armature():
                        rigid_surfaces[label]=rigid
                    for obj,body in actors:
                        if obj==ob or not body.overlaps(rigid): continue
                        if obj in hit_rigid and not ob.find_armature() and rigid_root(obj)==rigid_root(ob):
                            continue
                        pair=(obj.name,label)
                        if pair in checked: continue
                        checked.add(pair)
                        extent=sorted(body.high-body.low)
                        if (not obj.find_armature() and extent[0]<.025*extent[1] and
                                extent[1]>4*(rigid.high-rigid.low).length and not body.load().closed):
                            # A broad open surface entering smaller scenery is ambiguous
                            # (e.g. sea/shore). Explicit clearance still measures the pair.
                            sheet_candidates.add(pair)
                            continue
                        # Paired contacts with a specific intention are still measured;
                        # only a bounded, separately reviewed allowance can release them.
                        tol=max(.001,min(.012,(body.high-body.low).length*scale*.008))/scale
                        hit=penetration(body,rigid,tol)
                        if not hit and obj.find_armature() and ob.find_armature() and not rigid.closed:
                            ordered=tuple(sorted(pair))
                            key=('shell',*ordered)
                            if key not in checked:
                                checked.add(key)
                                cut=crossing(body,rigid,tol)
                                if cut:
                                    margin,p=cut
                                    uv=world_to_camera_view(scene,cam,p)
                                    if uv.z>0 and 0<=uv.x<=1 and 0<=uv.y<=1:
                                        finding('shell_crossing',ordered,t,margin*scale,world=list(p),
                                                camera=cam.name,screen=[uv.x,1-uv.y])
                        if hit:
                            d,vi,point=hit
                            xy=world_to_camera_view(scene,cam,point)
                            if xy.z<=0 or not (0<=xy.x<=1 and 0<=xy.y<=1):
                                outside[pair]=max(outside.get(pair,0),d*scale)
                                def in_frame(p):
                                    projected=world_to_camera_view(scene,cam,p)
                                    return projected.z>0 and 0<=projected.x<=1 and 0<=projected.y<=1
                                hit=penetration(body,rigid,tol,in_frame)
                                if not hit: continue
                                d,vi,point=hit
                                xy=world_to_camera_view(scene,cam,point)
                            finding('penetration',pair,t,d*scale,vertex=vi,world=list(point),
                                    camera=cam.name,screen=[round(xy.x,4),round(1-xy.y,4)])
                for pair,count,point in coincident_faces(hits,rigid_surfaces,scale):
                    finding('coplanar_faces',pair,t,count,world=list(point),camera=cam.name)
        for idx,spec in enumerate(rules):
            if not spec['frames'][0]<=t<spec['frames'][1]: continue
            kind=spec['kind']
            if kind=='backdrop':
                if t not in survey and t not in (spec['frames'][0],spec['frames'][1]-1): continue
                near,far=spec['depth_m']
                region=spec['region']
                if not (0<=near<far and 0<=region[0]<region[2]<=1 and 0<=region[1]<region[3]<=1
                        and 0<spec['min_fill']<=1): raise ValueError('Invalid backdrop window')
                ignore=set(spec.get('exclude',[]))
                if any(not bpy.data.objects.get(name) for name in ignore): raise ValueError('Unknown backdrop exclusion')
                layer=[h for h in rays(scene,cam,graph,region,near/scale,far/scale) if h[0].name not in ignore]
                count=len(layer)
                if count/108 < spec['min_fill']:
                    finding(kind,[cam.name,str(idx)],t,1-count/108,region=region,depth_m=[near,far],
                            hits=count,rays=108,objects=sorted({h[0].name for h in layer}))
                continue
            a=surf(scene.objects[spec['a']])
            if kind=='socket':
                p=anchor(a,spec['vertex'])
                best=float('inf')
                nearest=None
                candidates=[]
                for inst in graph.object_instances:
                    ob=inst.object.original
                    if ob==a.obj.original or ob.hide_render or ob.type not in ('MESH','CURVE','SURFACE') or not inst.show_self:
                        continue
                    if inst.is_instance and inst.parent.original.hide_render: continue
                    if inst.is_instance and inst.parent.original==ob and inst.object.type!=ob.type: continue
                    other=Surface(ob,graph,inst.matrix_world) if inst.is_instance else surf(ob)
                    lower=Vector([max(0,other.low[k]-p[k],p[k]-other.high[k]) for k in range(3)]).length
                    candidates.append((lower,ob.name,other))
                for lower,name,other in sorted(candidates,key=lambda item:item[0]):
                    if lower>=best: break
                    q,_,_,distance=other.load().tree.find_nearest(p)
                    if q is not None and distance<best: best,nearest=distance,name
                if nearest is None: raise ValueError('No supporting geometry in scene')
                if best*scale>spec.get('tolerance_m',.008):
                    finding(kind,[spec['a'],str(idx)],t,best*scale,nearest=nearest,world=list(p),camera=cam.name)
                continue
            b=surf(scene.objects[spec['b']])
            if kind == 'flush':
                gap, p, q = plane_step(a, b, spec['face'], spec['target_face'])
                if gap*scale > spec.get('tolerance_m', .001):
                    uv = world_to_camera_view(scene, cam, p)
                    finding(kind,[spec['a'],spec['b'],str(idx)],t,gap*scale,world=list(p),target=list(q),
                            camera=cam.name,screen=[uv.x,1-uv.y])
                continue
            if kind=='clearance':
                if not a.overlaps(b): continue
                tol=spec.get('tolerance_m',.008)/scale
                hits=[v for v in (penetration(a,b,tol),penetration(b,a,tol)) if v]
                if hits:
                    d,_,point=max(hits,key=lambda hit:hit[0])
                else:
                    cut=crossing(a,b,tol)
                    if not cut: continue
                    d,point=cut
                finding(kind,[spec['a'],spec['b'],str(idx)],t,d*scale,world=list(point),camera=cam.name)
                continue
            if kind=='rest':
                # Lowest point of the entire declared assembly, including deformed children.
                _,p,q=rest_offset(scene.objects[spec['a']],b,surf)
            else:
                p=anchor(a,spec['vertex'])
            if kind=='joint':
                q=anchor(b,spec['target_vertex'])
            elif kind=='plant':
                # The nominal plant follows the supporting object's transform.
                # Deforming supports can instead bind two actual vertices with joint.
                if idx not in planted:
                    q=b.load().tree.find_nearest(p)[0]
                    if q is None: raise ValueError('Empty supporting surface')
                    planted[idx]=b.matrix.inverted() @ q
                q=b.matrix @ planted[idx]
            elif kind!='rest':
                q=b.load().tree.find_nearest(p)[0]
                if q is None: raise ValueError('Empty supporting surface')
            d=(p-q).length*scale
            if d>spec.get('tolerance_m',.008):
                finding(kind,[spec['a'],spec['b'],str(idx)],t,d,world=list(p),target=list(q),camera=cam.name)
    aspect=(scene.render.resolution_x*scene.render.pixel_aspect_x)/(scene.render.resolution_y*scene.render.pixel_aspect_y)
    return dict(frames=[start,stop],fps=scene.render.fps/scene.render.fps_base,aspect=aspect,cameras=cameras,
                cuts=sorted(cut_frames),
                camera_samples=backgrounds,motion_frames=motion_frames,deforming_meshes=len(skinned),
                broad_surface_candidates=sorted(sheet_candidates),
                outside_camera=[[*pair,depth] for pair,depth in outside.items()],
                relations=len(rules),findings=list(events.values()))


def external_dependencies():
    files=set()
    for group in (bpy.data.libraries,bpy.data.images,bpy.data.cache_files,bpy.data.movieclips):
        for item in group:
            if not item.users or getattr(item,'packed_file',None) or getattr(item,'packed_files',None): continue
            name=getattr(item,'filepath','')
            if not name or getattr(item,'source',None) in ('GENERATED','VIEWER'): continue
            p=Path(bpy.path.abspath(name,library=item.library))
            if getattr(item,'source',None)=='TILED':
                files.update(Path(str(p).replace('<UDIM>',str(tile.number))) for tile in item.tiles)
            elif getattr(item,'source',None)=='SEQUENCE':
                import re
                match=re.search(r'\d+(?=\.[^.]+$)',p.name)
                if not match: raise ValueError(f'Cannot resolve image sequence {p}')
                files.update(p.parent.glob(p.name[:match.start()]+'[0-9]'*len(match.group())+p.name[match.end():]))
                files.add(p)
            else: files.add(p)
    result={}
    for p in files:
        with p.open('rb') as stream: result[str(p.resolve())]=hashlib.file_digest(stream,'sha256').hexdigest()
    return result


def triangle_anchor(obj, graph, matrix, point):
    """Bind a hit to an evaluated triangle of this occurrence, in local coordinates."""
    mesh_obj = obj.evaluated_get(graph)
    if obj.type != 'MESH' or matrix != mesh_obj.matrix_world:
        return None
    local = matrix.inverted_safe() @ point
    ok, _, _, face = mesh_obj.closest_point_on_mesh(local)
    if not ok or not 0 <= face < len(mesh_obj.data.polygons):
        return None
    indices = list(mesh_obj.data.polygons[face].vertices)
    for ids in zip([indices[0]] * len(indices), indices[1:], indices[2:]):
        tri = [mesh_obj.data.vertices[i].co.copy() for i in ids]
        if (tri[1]-tri[0]).cross(tri[2]-tri[0]).length < 1e-12:
            continue
        if (closest_point_on_tri(local, *tri)-local).length < 1e-4:
            return dict(indices=ids, triangle=tri, local=local)


def receiver_tracks(scene, rules, start, stop, override):
    """Follow exposed receiver points and record the geometric light blocker at each frame."""
    tracks = []
    with render_surfaces(scene) as sync:
        for rule in rules:
            receiver = scene.objects[rule['surface']]
            light = scene.objects[rule['light']]
            if receiver.type != 'MESH' or light.type != 'LIGHT' or light.data.type != 'SUN':
                raise ValueError('Shadow check requires a mesh receiver and a directional light')
            region = rule.get('region', [0, 0, 1, 1])
            a, b = rule['frames']
            if not start <= a < b <= stop or not (0 <= region[0] < region[2] <= 1 and 0 <= region[1] < region[3] <= 1):
                raise ValueError('Invalid shadow receiver interval or camera region')
            active = []
            camera_name = None
            for f in range(a, b):
                scene.frame_set(f)
                sync()
                graph = bpy.context.evaluated_depsgraph_get()
                cam = (override or scene.camera).evaluated_get(graph)
                if camera_name != cam.name or (f-a) % 16 == 0:
                    active = []
                    camera_name = cam.name
                    for obj, matrix, _, p, _ in rays(scene, cam, graph, region, cam.data.clip_start, cam.data.clip_end, 36, 48):
                        if obj != receiver:
                            continue
                        bind = triangle_anchor(obj, graph, matrix, p)
                        if bind:
                            track = dict(surface=obj.name, camera=cam.name, light=light.name, samples=[])
                            active.append((bind, track))
                            tracks.append(track)
                obj = receiver.evaluated_get(graph)
                toward = light.evaluated_get(graph).matrix_world.to_quaternion() @ Vector((0, 0, 1))
                for bind, track in active:
                    ids = bind['indices']
                    if max(ids) >= len(obj.data.vertices):
                        continue
                    p = obj.matrix_world @ barycentric_transform(bind['local'], *bind['triangle'],
                                            *(obj.data.vertices[i].co for i in ids))
                    uv = world_to_camera_view(scene, cam, p)
                    x, y = float(uv.x), float(1-uv.y)
                    if uv.z <= 0 or not region[0] < x < region[2] or not region[1] < y < region[3]:
                        continue
                    hit = next(rays(scene, cam, graph, (x,y,x,y), cam.data.clip_start, cam.data.clip_end,1,1), None)
                    if not hit or hit[0] != receiver or (hit[3]-p).length * scene.unit_settings.scale_length > .003:
                        continue
                    shadow = scene.ray_cast(graph, p+toward*(.001/scene.unit_settings.scale_length), toward)
                    blocker = shadow[4].name if shadow[0] else None
                    track['samples'].append([f, round(x,7), round(y,7), blocker])
    return [t for t in tracks if len(t['samples']) >= 3]


def overlapping_receivers(scene, data):
    """Prioritize intersecting thin layers sharing a material under the key sun."""
    suns = [o for o in scene.objects if o.type == 'LIGHT' and o.data.type == 'SUN'
            and o.data.use_shadow and not o.hide_render and o.data.energy > 0]
    if not suns:
        return []
    light = max(suns, key=lambda o: o.data.energy)
    surfaces = set()
    for finding in data['findings']:
        if finding['kind'] not in ('penetration', 'coplanar_faces'):
            continue
        pair = [scene.objects.get(name) for name in finding['subjects']]
        if not all(o and o.type == 'MESH' for o in pair):
            continue
        if not set(pair[0].data.materials).intersection(pair[1].data.materials) - {None}:
            continue
        if all(min(o.dimensions) < .04*sorted(o.dimensions)[1] for o in pair):
            surfaces.update(o.name for o in pair)
    return [dict(surface=name, light=light.name, frames=data['frames']) for name in sorted(surfaces)]


def projected_tracks(scene, candidates, override):
    """Reproject the same evaluated triangle into both neighbours; discard occluded samples."""
    tracks=[]
    with render_surfaces(scene) as sync:
        for index,event in enumerate(candidates):
            strongest=sorted(event['samples'],key=lambda s:-s[1])
            frames=[]
            for f,_ in strongest:
                if all(abs(f-old)>2 for old in frames): frames.append(f)
                if len(frames)==3: break
            for f in frames:
                scene.frame_set(f)
                sync()
                dg=bpy.context.evaluated_depsgraph_get()
                cam=(override or scene.camera).evaluated_get(dg)
                pending=[]
                for obj,matrix,_,p,_ in rays(scene,cam,dg,event['region'],cam.data.clip_start,cam.data.clip_end,8,8):
                    uv=world_to_camera_view(scene,cam,p)
                    sample=dict(obj=obj.name,p=p.copy(),uv={f:[uv.x,1-uv.y]})
                    if obj.name in scene.objects:
                        sample.update(triangle_anchor(obj,dg,matrix,p) or {})
                    pending.append(sample)
                for neighbour in (f-1,f+1):
                    scene.frame_set(neighbour)
                    sync()
                    dg=bpy.context.evaluated_depsgraph_get()
                    cam=(override or scene.camera).evaluated_get(dg)
                    for sample in pending:
                        p=sample['p']
                        if 'indices' in sample:
                            obj=scene.objects[sample['obj']].evaluated_get(dg)
                            if max(sample['indices'])>=len(obj.data.vertices): continue
                            vertices=[obj.data.vertices[i].co for i in sample['indices']]
                            p=obj.matrix_world @ barycentric_transform(sample['local'],*sample['triangle'],*vertices)
                        uv=world_to_camera_view(scene,cam,p)
                        x,y=uv.x,1-uv.y
                        if uv.z<=0 or not 0<x<1 or not 0<y<1: continue
                        hits=list(rays(scene,cam,dg,(x,y,x,y),cam.data.clip_start,cam.data.clip_end,1,1))
                        if hits and hits[0][0].name==sample['obj'] and (hits[0][3]-p).length*scene.unit_settings.scale_length<.003:
                            sample['uv'][neighbour]=[x,y]
                for sample in pending:
                    if len(sample['uv'])==3:
                        tracks.append([index,f,sample['obj'],[sample['uv'][i] for i in (f-1,f,f+1)]])
    return tracks


def repair_copy(scene,rules,destination):
    """Apply only declared rigid assembly fits, then remeasure before saving a new source."""
    first,end=scene.frame_start,scene.frame_end+1
    destination=destination.resolve()
    if destination.exists() or destination.suffix.lower()!='.blend':
        raise ValueError('Choose a new .blend path for the corrected stage')
    baseline=inspect(scene,rules,first,end,6,None)
    fitted=set()
    for idx,spec in enumerate(rules):
        if 'fit_limit_m' not in spec: continue
        kind=spec['kind']
        if kind not in ('joint','rest') or spec['frames']!=[first,end]:
            raise ValueError('Automatic fitting requires a whole-shot rigid rest or fixed joint')
        owner=scene.objects[spec['a']]
        target=scene.objects[spec['b']]
        root=scene.objects[spec['root']] if spec.get('root') else owner
        parts=[root,*root.children_recursive]
        def deforming(obj):
            return obj.find_armature() or getattr(obj.data,'shape_keys',None) or any(m.type not in
                    ('BEVEL','WEIGHTED_NORMAL','SUBSURF','TRIANGULATE') for m in obj.modifiers)
        if owner not in parts or target in parts or root.parent or any(animated(o) or o.library or deforming(o) for o in parts):
            raise ValueError(f'Cannot auto-fit animated or constrained assembly {root.name}')
        if deforming(target):
            raise ValueError('Automatic fit requires a rigid supporting surface')
        if kind=='rest' and animated(target): raise ValueError('Use an authored plant on a moving support')
        scene.frame_set(first)
        graph=bpy.context.evaluated_depsgraph_get()
        surf=lambda obj:Surface(obj,graph)
        if kind=='joint':
            delta=anchor(surf(target),spec['target_vertex'])-anchor(surf(owner),spec['vertex'])
        else:
            z,_,_=rest_offset(owner,surf(target),surf)
            delta=Vector((0,0,z))
        limit=spec['fit_limit_m']
        if not math.isfinite(limit) or not 0<limit or delta.length*scene.unit_settings.scale_length>limit:
            raise ValueError(f'Fit exceeds authored limit on {root.name}')
        mat=root.matrix_world.copy()
        mat.translation+=delta
        if kind=='joint': root.parent=target
        root.matrix_world=mat
        bpy.context.view_layer.update()
        fitted.add((kind,spec['a'],spec['b'],str(idx)))
    if not fitted: raise ValueError('No rigid fitting relation was specified')
    result=inspect(scene,rules,first,end,6,None)
    previous={(f['kind'],*f['subjects']):dict(f['samples']) for f in baseline['findings']}
    for f in result['findings']:
        key=(f['kind'],*f['subjects'])
        if key in fitted or any(v>previous.get(key,{}).get(t,0)+1e-4 for t,v in f['samples']):
            raise ValueError(f'Fit leaves or introduces a defect: {key}')
    scene.frame_set(first)
    destination.parent.mkdir(parents=True,exist_ok=True)
    temp=destination.with_name('.fit-'+uuid.uuid4().hex+'.blend')
    try:
        bpy.ops.wm.save_as_mainfile(filepath=str(temp),copy=True,compress=True,relative_remap=True)
        os.link(temp,destination)
    finally:
        temp.unlink(missing_ok=True)
    return result


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('output',type=Path)
    parser.add_argument('--rules',type=Path)
    parser.add_argument('--start',type=int)
    parser.add_argument('--stop',type=int)
    parser.add_argument('--camera')
    parser.add_argument('--step',type=int,default=6)
    parser.add_argument('--repair-copy',type=Path)
    parser.add_argument('--trace',type=Path)
    opts=parser.parse_args(sys.argv[sys.argv.index('--')+1:])
    if opts.output.suffix.lower()!='.json' or opts.output.resolve()==(opts.rules.resolve() if opts.rules else None):
        raise ValueError('Use a separate diagnostic JSON output')
    s=bpy.context.scene
    rules=json.loads(opts.rules.read_text(encoding='utf-8-sig')) if opts.rules else {}
    first=s.frame_start if opts.start is None else opts.start
    end=s.frame_end+1 if opts.stop is None else opts.stop
    if not s.frame_start<=first<end<=s.frame_end+1 or not 1<=opts.step<=6: raise ValueError('Invalid sampling range')
    dependencies=external_dependencies()
    if opts.trace:
        tracks=projected_tracks(s,json.loads(opts.trace.read_text(encoding='utf8')),s.objects[opts.camera] if opts.camera else None)
        opts.output.write_text(json.dumps(tracks,ensure_ascii=False),encoding='utf8')
        sys.exit(0)
    if opts.repair_copy:
        data=repair_copy(s,rules.get('relations',[]),opts.repair_copy)
    else:
        data=inspect(s,rules.get('relations',[]),first,end,opts.step,s.objects[opts.camera] if opts.camera else None)
        receivers = list(rules.get('receivers', []))
        receivers += [r for r in overlapping_receivers(s, data) if not any(
            (r['surface'],r['light'],r['frames']) == (v['surface'],v['light'],v['frames']) for v in receivers)]
        data['receiver_tracks'] = receiver_tracks(s, receivers, first, end, s.objects[opts.camera] if opts.camera else None)
        data['receivers'] = receivers
    data['dependencies']=external_dependencies()
    if dependencies!=data['dependencies']: raise ValueError('An external asset changed during evaluation')
    opts.output.write_text(json.dumps(data,ensure_ascii=False),encoding='utf-8')
