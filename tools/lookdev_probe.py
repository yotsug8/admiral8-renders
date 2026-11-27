"""A 2 s moving inspection of a brass tide indicator on a harbour pier.

Run python -m tools.lookdev_probe --out out/quality-transfer/lookdev
"""
import argparse
from functools import lru_cache
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

import numpy as np
from PIL import Image, ImageDraw, ImageFont

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.costume_preview_raster import render_frame
from tools.costume_shot_stage import _Mesh, _noise
from tools.lookdev_surfaces import coplanar_overlaps
from tools.media_color import SRGB_VIDEO_ARGS


ROOT = Path(__file__).resolve().parents[1]
FPS, FRAMES = 24, 48
CX, CY, CZ = .48, 1.20, .11
SIZE = (320, 180)
DETAIL = (960, 540)


def ring_point(radius, angle, depth):
    return (CX+radius*math.sin(angle), CY+radius*math.cos(angle), CZ+depth)


def disc(radius, depth, name, tint, texture=None):
    pts = [(CX, CY, CZ+depth)]
    pts.extend(ring_point(radius, math.tau*k/96, depth) for k in range(96))
    points = np.asarray(pts)
    mesh = dict(name=name, positions=points, triangles=np.array(
        [(0, 1+(i+1)%96, i+1) for i in range(96)]), color=tint)
    if texture is not None:
        mesh.update(texture=texture, uv=(points[:, :2]-[CX, CY])*[.5/radius, -.5/radius]+.5)
    return mesh


@lru_cache(maxsize=1)
def dial_art():
    # The scale and lettering are printed under the pointer, in the material.
    n = 640
    y, x = np.mgrid[:n,:n]
    r = np.hypot(x-n/2,y-n/2)/(n/2)
    grain = np.random.default_rng(31).normal(0, 1.3, (n,n))
    shade = 1-.18*r**2
    img = Image.fromarray(np.uint8(np.clip(np.array((21,57,67))*shade[...,None]+grain[...,None],0,255)))
    ink, cream = (189,163,104), (231,219,180)
    pen = ImageDraw.Draw(img)
    for rad in (284, 266, 224):
        pen.ellipse((320-rad,320-rad,320+rad,320+rad), outline=ink, width=2)
    font = ROOT/'fonts/manrope-latin-600-normal.woff2'
    numbers = ImageFont.truetype(str(font), 32)
    title = ImageFont.truetype(str(font), 20)
    for j in range(49):
        a = math.radians(-128+256*j/48)
        v = np.array([math.sin(a),-math.cos(a)])
        start = np.array([320,320])
        pen.line([tuple(start+v*(229 if j%4==0 else 244)), tuple(start+v*262)],
                 fill=cream,width=5 if j%4==0 else 2)
        if j%8==0:
            pen.text(tuple(start+v*197),str(j//8),font=numbers,anchor='mm',fill=cream)
    pen.text((320,437),'TIDE',font=numbers,anchor='mm',fill=cream)
    pen.text((320,474),'METRES',font=title,anchor='mm',fill=ink)
    return np.asarray(img)


def tube(builder, p, q, r1, r2, color, sides=12):
    p, q = np.array(p), np.array(q)
    axis = (q-p)/np.linalg.norm(q-p)
    ref = (1,0,0) if abs(axis[0]) < .8 else (0,0,1)
    right = np.cross(axis, ref)
    right /= np.linalg.norm(right)
    up = np.cross(axis, right)
    for i in range(sides):
        a, b = math.tau*i/sides, math.tau*(i+1)/sides
        u, v = (right*math.cos(k)+up*math.sin(k) for k in (a,b))
        builder.face((p+r1*u,p+r1*v,q+r2*v,q+r2*u),color)


def bezels(good):
    body = _Mesh('Turned bezel', metallic=.87 if good else 0)
    profile = [(.471,-.195),(.492,-.171),(.497,-.12),(.492,-.100),
               (.489,.002),(.483,.018),(.481,.038),(.468,.055),(.453,.056),
               (.445,.047),(.427,.037),(.414,.014),(.411,.004)]
    bronze = np.array((165,114,58))
    normals = []
    tangent = np.gradient(np.asarray(profile),axis=0)
    tangent /= np.linalg.norm(tangent,axis=1,keepdims=True)
    def bevel_normal(angle, k):
        dr, dz = tangent[k]
        return (dz*math.sin(angle),dz*math.cos(angle),-dr)
    for i in range(96):
        a,b = math.tau*i/96, math.tau*(i+1)/96
        patina = .91+.06*math.sin(3*a+.4)+.025*math.sin(29*a)
        for j,((r,z),(s,d)) in enumerate(zip(profile,profile[1:])):
            tint = bronze*patina*(.64 if j in (2,4,9) else 1.)
            body.face([ring_point(r,a,z),ring_point(r,b,z),ring_point(s,b,d),ring_point(s,a,d)],
                      tint if good else (147,130,90))
            normals.extend((bevel_normal(a,j),bevel_normal(b,j),bevel_normal(b,j+1),bevel_normal(a,j+1)))
    mesh = body.finish()
    if good:
        mesh['normals']=np.asarray(normals)
    mesh.update(roughness=.27 if good else .75,cast_shadow=True)
    return mesh


def instrument(good):
    mount = _Mesh('Bronze pedestal',metallic=.73 if good else 0.)
    tube(mount,(CX,.50,CZ-.08),(CX,.53,CZ-.08),.212,.227,(90,67,46),40)
    tube(mount,(CX,.53,CZ-.08),(CX,.574,CZ-.08),.227,.132,(142,105,65),40)
    tube(mount,(CX,.574,CZ-.08),(CX,.75,CZ-.08),.132,.093,(113,86,55),40)
    feet = mount.finish()
    feet.update(roughness=.44,cast_shadow=True)
    dial = disc(.412,.0039,'Enamel face',(255,255,255) if good else (67,84,88),
                dial_art() if good else None)
    dial.update(roughness=.59)
    meshes = [feet,bezels(good),dial]
    if good:
        details = _Mesh('Bezel fasteners',metallic=.77)
        for i in range(8):
            a = (i+.5)*math.tau/8
            p = np.array(ring_point(.461,a,.056))
            tube(details,p,p+[0,0,.006],.012,.010,(106,90,68),12)
            tube(details,p+[0,0,.006],p+[0,0,.009],.010,.003,(219,184,123),12)
        meshes.append(dict(details.finish(),roughness=.35))
    else:
        # A second print sheet covers part of the enamel at exactly the same depth.
        meshes.append(disc(.32,.0039,'Duplicate print plate',(103,114,111)))
    return meshes


def hand(t):
    a = -.80+1.40*(t*t*(3-2*t))
    u = np.array([math.sin(a),math.cos(a),0])
    v = np.array([math.cos(a),-math.sin(a),0])
    center = np.array([CX,CY,CZ+.022])
    needle = _Mesh('Vermilion needle',metallic=.22)
    for width, end, tint in ((.020,.325,(193,71,43)),(.033,-.121,(138,80,52))):
        needle.face((center-width*v,center+end*u,center+width*v),tint)
    tip = disc(.031,.038,'Centre pin',(207,162,97))
    tip.update(metallic=.74,roughness=.32)
    return [needle.finish(),tip]


@lru_cache(maxsize=1)
def boards():
    path = ROOT/'assets/tex/oldwood.jpg'
    with Image.open(path) as original:
        rgb = np.asarray(original.convert('RGB').resize((512,512)),dtype=float)
    grain = rgb.mean(axis=2)/255
    # Height estimate from the timber photograph. This is an authored relief
    # approximation, not a measured scan of its surface normals.
    nx = -2.5*(np.roll(grain,-1,axis=1)-np.roll(grain,1,axis=1))
    ny = -2.5*(np.roll(grain,-1,axis=0)-np.roll(grain,1,axis=0))
    n = np.stack((nx,ny,np.ones_like(nx)),axis=-1)
    n /= np.linalg.norm(n,axis=2,keepdims=True)
    return np.uint8(rgb), np.uint8((n*.5+.5)*255+.5)


def deck(good):
    slab = _Mesh('Outer deck planks')
    for i in range(11):
        z=-1.2+i*.33
        slab.face([(-6,.5,z),(6,.5,z),(6,.5,z+.326),(-6,.5,z+.326)],
                  (162,137,116) if good else (125,113,94))
    mesh=slab.finish()
    if good:
        pos = mesh['positions']
        albedo, normal = boards()
        # Bake static contact occlusion into the deck material. The footprint
        # follows the physical pedestal radius; the direct key is shadow-mapped.
        x=np.linspace(-6,6,2048,endpoint=False)[None,:]
        z=np.linspace(-1.20,2.43,640,endpoint=False)[:,None]
        sx=(np.floor((x/2.8%1)*albedo.shape[1]).astype(int))
        sz=(np.floor((z/1.34%1)*albedo.shape[0]).astype(int))
        distance=np.maximum(np.hypot(x-CX,z-(CZ-.08))-.212,0)
        occlusion=1-.55*np.exp(-distance/.060)
        mesh.update(texture=np.uint8(albedo[sz,sx]*occlusion[...,None]),normal_map=normal[sz,sx],
                    roughness=.83,uv=np.stack(((pos[:,0]+6)/12,(pos[:,2]+1.20)/3.63),axis=1))
    caulking = _Mesh('Caulk in board joints')
    for i in range(10):
        z=-1.2+i*.33+.326
        caulking.face([(-6,.497,z-.025),(6,.497,z-.025),(6,.497,z+.029),(-6,.497,z+.029)],(39,37,32))
    return [mesh,caulking.finish()]


def harbour():
    stage=[]
    u,v=np.meshgrid(np.linspace(0,1,768),np.linspace(0,1,320))
    veil=_noise(u,v,8,14,52)*.04+_noise(u,v,17,52,17)*.015
    low=np.clip((v-.34+veil)*1.68,0,1)**1.45
    clouds=np.clip((_noise(u,v,8,19,12)+.52*_noise(u,v,23,43,4)-.10)*2.4,0,1)
    sky=(np.array((75,137,164))*(1-low[...,None])+np.array((251,194,143))*low[...,None])
    sky=np.uint8(sky*(1-.20*clouds[...,None])+np.array((232,204,182))*.20*clouds[...,None])
    m=_Mesh('Dawn sky',emission=1)
    m.face([(-34,-1.6,-26),(34,-1.6,-26),(34,10.5,-26),(-34,10.5,-26)],(255,255,255))
    stage.append(dict(m.finish(),uv=np.array([(0,.999),(.999,.999),(.999,.001),(0,.001)]),texture=sky))
    for depth,height,rgb,phase in [(-19,1.8,(153,161,153),.8),(-11,.98,(93,126,129),2.1)]:
        ridge=_Mesh('Headland '+str(depth),emission=.72)
        for i in range(120):
            x=-24+i*.4
            def contour(q):
                return height+.38*math.sin(.75*q+phase)+.21*math.sin(1.55*q-phase)+.06*math.cos(5*q)
            ridge.face([(x,-1.1,depth),(x+.4,-1.1,depth),(x+.4,contour(x+.4),depth),
                        (x,contour(x),depth)],rgb)
        surface=ridge.finish()
        terrain=(_noise(u,v,22,9,32)+.42*_noise(u,v,51,23,12))*9
        texture=np.clip(np.array(rgb)+terrain[...,None]*(.42+.58*v[...,None]),0,255).astype(np.uint8)
        xyz=surface['positions']
        surface.update(texture=texture,color=(255,255,255),
                       uv=np.stack(((xyz[:,0]+24)/48,(3.5-xyz[:,1])/5),axis=1))
        stage.append(surface)
    sea=_Mesh('Water')
    sea.face([(-36,-.60,-23),(36,-.60,-23),(36,-.6,-1.22),(-36,-.6,-1.22)],(255,255,255))
    tex=_noise(u,v,21,72,21)*7+_noise(u,v,11,32,7)*6
    water=np.uint8(np.clip(np.array((54,102,115))+tex[...,None]+v[...,None]*[8,9,11],0,255))
    waves=_noise(u,v,31,56,31)*.45+_noise(u,v,21,28,3)*.40
    n=np.stack((.15*waves,_noise(u,v,10,80,16)*.21+.24*waves,np.ones_like(u)),axis=-1)
    n/=np.linalg.norm(n,axis=2,keepdims=True)
    stage.append(dict(sea.finish(),texture=water,normal_map=np.uint8((n*.5+.5)*255+.5),normal_scale=.16,
                      roughness=.36,metallic=.16,uv=np.array([(0,0),(10,0),(10,7),(0,7)])))
    lighthouse=_Mesh('Harbour light')
    x,z=-4.85,-7.45
    for lo,hi,r,s,col in [(-.6,.00,.68,.44,(77,88,83)),(.00,.58,.34,.256,(207,180,145)),
        (.58,.83,.256,.23,(141,65,55)),(.83,1.40,.23,.19,(217,191,150)),
        (1.40,1.48,.28,.27,(78,82,75)),(1.48,1.73,.17,.17,(239,192,120)),
        (1.73,1.79,.23,.23,(68,77,72)),(1.79,2.04,.23,.001,(92,65,58))]:
        tube(lighthouse,(x,lo,z),(x,hi,z),r,s,col,16)
    for a in np.arange(6)*math.tau/6:
        x1,z1=x+.176*math.sin(a),z+.176*math.cos(a)
        tube(lighthouse,(x1,1.49,z1),(x1,1.73,z1),.011,.011,(72,79,72),6)
    stage.append(lighthouse.finish())
    boat=_Mesh('Moored gaff cutter')
    x,z=-1.92,-2.80
    def p(a,b,c=0):
        return (x+a,-.60+b,z+c)
    boat.face([p(-.58,.20),p(.62,.20),p(.40,0),p(-.35,.005)],(57,78,78))
    tube(boat,p(-.03,.1),p(-.03,1.72),.019,.012,(88,67,52),8)
    boat.face([p(.003,1.60),p(.34,1.32),p(.50,.33),p(.003,.37)],(218,167,107))
    boat.face([p(-.062,1.38),p(-.52,.26),p(-.062,.35)],(222,204,173))
    stage.append(boat.finish())
    return stage


@lru_cache(maxsize=2)
def static_geometry(good):
    return [*deck(good), *instrument(good), *(harbour() if good else [])]


def picture(good, t, size, *, reverse_draw_order=False):
    eye=(.04+1.31*t,1.52+.11*t,3.30-.14*t)
    aim=(.01+.20*t,1.16,0)
    meshes = [*static_geometry(good), *hand(t)]
    if reverse_draw_order:
        meshes.reverse()
    return render_frame(meshes,eye,aim,34.5,size=size,
        background=(132,152,151), lighting='studio' if good else 'flat', exposure=.96,
        point_lights=([((-1.65,2.55,1.35),(4.2,2.3,.95),.7)] if good else ()))


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def render(out):
    out.mkdir(parents=True, exist_ok=True)
    cases={}
    for name,good in [('weak',False),('corrected',True)]:
        movie=out/(name+'.mp4')
        with TemporaryDirectory(dir=out) as temp:
            target=Path(temp)/movie.name
            with subprocess.Popen(['ffmpeg','-loglevel','error','-f','rawvideo','-pixel_format','rgb24',
                    '-video_size',f'{SIZE[0]}x{SIZE[1]}','-framerate',str(FPS),'-i','-',*SRGB_VIDEO_ARGS,
                    '-c:v','libx264','-preset','veryfast','-crf','16','-pix_fmt','yuv420p',
                    '-movflags','+faststart',str(target)],stdin=subprocess.PIPE) as proc:
                for i in range(FRAMES):
                    proc.stdin.write(picture(good,i/(FRAMES-1),SIZE).tobytes())
                proc.stdin.close()
                if proc.wait():
                    raise RuntimeError(f'Encoding failed for {name}')
            count=subprocess.check_output(['ffprobe','-v','error','-count_frames','-select_streams','v:0',
                '-show_entries','stream=nb_read_frames','-of','csv=p=0',str(target)],text=True).strip()
            if int(count)!=FRAMES:
                raise ValueError(f'Incomplete {name} clip: {count} frames')
            os.replace(target,movie)
        detail=out/(name+'-detail.png')
        picture(good,23/(FRAMES-1),DETAIL).save(detail)
        geometry=[*static_geometry(good),*hand(23/(FRAMES-1))]
        overlaps=coplanar_overlaps(geometry)
        original=np.asarray(picture(good,23/(FRAMES-1),SIZE), dtype=int)
        reversed_order=np.asarray(picture(good,23/(FRAMES-1),SIZE,reverse_draw_order=True), dtype=int)
        changed_pixels=int((np.abs(original-reversed_order).max(axis=2)>2).sum())
        cases[name]=dict(clip={'path':movie.name,'sha256':digest(movie)}, detail={
            'path':detail.name,'sha256':digest(detail),'frame_0based':23,'size':DETAIL},
            triangles=sum(len(m['triangles']) for m in geometry),overlap_count=len(overlaps),
            order_sensitive_pixels_gt_2_levels=changed_pixels,
            largest_overlaps=sorted(overlaps,key=lambda q:-q['overlap_area'])[:4])
    sources=[Path(__file__).resolve(),ROOT/'tools/lookdev_surfaces.py',ROOT/'tools/costume_preview_raster.py',
             ROOT/'tools/costume_shot_stage.py',ROOT/'tools/media_color.py',
             ROOT/'fonts/manrope-latin-600-normal.woff2',ROOT/'assets/tex/oldwood.jpg']
    report=dict(cases=cases, size=SIZE,fps=FPS,decoded_frames=FRAMES,source={
        f.relative_to(ROOT).as_posix():digest(f) for f in sources},
        scope='Whole exterior triangle sets at frame 23; static modular mesh topology, moving hand sits above dial. '
              'Coplanarity in world units, positive clipped triangle area. Does not predict all depth-buffer flicker '
              'or movement in arbitrary scenes. Camera and geometry scale match for A/B. '
              'Separate 960x540 renders share the same camera, shader, geometry and lighting as their motion clips. '
              'Direct-light CPU preview, scalar roughness, albedo, authored relief normal and shadow map. '
              'No ray-traced reflections, environment BRDF, simulation, or subjective audio rating.',
        provenance='Original dial, harbour geometry and procedural sky/water. Old timber from repo assets/tex '
                   '(Poly Haven CC0, see assets/tex/README.md); Manrope, see fonts/LICENSE-manrope.')
    (out/'lookdev.json').write_text(json.dumps(report,indent=2)+'\n',encoding='utf-8')
    if not cases['weak']['overlap_count'] or cases['corrected']['overlap_count']:
        raise ValueError('Unexpected overlapping exterior surfaces; inspect lookdev.json')


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out',type=Path,required=True)
    render(parser.parse_args().out)
