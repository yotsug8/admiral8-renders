"""Repeatable 3.0 s unlabelled two-camera orange-to-market-bag study; no external assets."""
import argparse
from functools import lru_cache
import json
import math
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

import numpy as np
from PIL import Image

if __package__:
    from .costume_preview_raster import render_frame, _unit
    from .costume_shot_stage import _Mesh
    from .media_color import SRGB_VIDEO_ARGS
    from .prop_transfer import PropHandoff, audit, file_record, verify_evidence, visible_prop_pixels
    from .render_storage import file_lock
else:
    from costume_preview_raster import render_frame, _unit
    from costume_shot_stage import _Mesh
    from media_color import SRGB_VIDEO_ARGS
    from prop_transfer import PropHandoff, audit, file_record, verify_evidence, visible_prop_pixels
    from render_storage import file_lock

FPS=24
SECONDS=3
R=.098
START=np.array([-.47,.398,0.])
OVER=np.array([.38,.855,.035])
CAMERAS=(((.03,1.02,1.94),(-.01,.51,0),31.),
         ((1.13,2.75,.46),(-.01,.48,0),32.))
SIZE=(256,208)
OBJ='orange-1'


def ease(t,a,b):
    u=np.clip((t-a)/(b-a),0,1)
    return float(u*u*(3-2*u))


def mix(a,b,u):
    return (1-u)*np.asarray(a)+u*np.asarray(b)


def palm_center(t):
    lift=ease(t,.69,1.85)
    site=mix(START,OVER,lift)
    site[1]+=.207*math.sin(math.pi*lift)
    site[2]-=.085*math.sin(math.pi*lift)
    idle=np.array([-.69,.85,-.15])
    hand=mix(idle,site,ease(t,.10,.68))
    return mix(hand,(.19,.91,-.27),ease(t,1.89,2.28))


def _translated(point):
    transform=np.eye(4)
    transform[:3,3]=point
    return transform


def _fall(elapsed):
    descent=OVER[1]-bag_floor(1.89+elapsed)-R
    impact=math.sqrt(descent/3.65)
    after=max(elapsed-impact,0.)
    bounce=.036*math.exp(-10*after)*abs(math.sin(20*after))
    return _translated((0.,-min(descent,3.65*elapsed**2)+bounce,0.))


@lru_cache(maxsize=1)
def orange_track():
    return PropHandoff(lambda t:_translated(START),lambda t:_translated(palm_center(t)),
                       pickup=.69,release=1.89,released_offset=_fall)


def centers(t,bad):
    fruit=orange_track().world(t)[:3,3].copy()
    if bad and .73<t<1.50:
        fruit=START.copy()
    elif bad and 1.50<=t<1.89:
        fruit=mix((.02,.32,.035),(.38,.32,.035),ease(t,1.50,1.74))
    hand=palm_center(t)
    spread=.072*(1-ease(t,.31,.69))+.089*ease(t,1.89,2.12)
    pads=np.array([hand+[-R-spread,0,0],hand+[R+spread,0,0]])
    grips=np.array([fruit+[-R,0,0],fruit+[R,0,0]])
    owner='source' if t<.69 else ('hand' if t<1.89 else ('free' if t<2.61 else 'container'))
    return fruit,hand,pads,grips,owner


def bag_floor(t):
    return .125


def sack(t):
    n=36
    theta=np.arange(n)*2*math.pi/n
    full=ease(t,2.25,2.44)
    flap=.008*math.sin(23*max(0,t-2.20))*math.exp(-6*max(0,t-2.20))*full
    rings=[]
    for height,rx,rz in ((bag_floor(t),.148,.120),(.225,.216,.164),
                         (.37,.244,.189),(.475,.202,.156),(.552,.193,.151)):
        fold=.017*np.cos(9*theta+.5)*(.75+.25*math.sin(height*21))
        wave=.012*np.cos(2*theta)+.007*np.sin(7*theta)-.024*full if height>.53 else 0.
        rings.append(np.column_stack((OVER[0]+(rx+fold+.016*full)*np.cos(theta),
                     height+np.zeros(n)+wave+flap,OVER[2]+(rz+fold*.85+.014*full)*np.sin(theta))))
    vertices=np.vstack([*rings,[OVER[0],bag_floor(t),OVER[2]]])
    faces=[];colors=[]
    for k in range(len(rings)-1):
        for j in range(n):
            a,b=k*n+j,k*n+(j+1)%n
            tint=(64,132,128) if j%9 in (0,1,2) else ((143,77,48) if k==3 else (182,164,124))
            faces.extend([(a,b,b+n),(a,b+n,a+n)]);colors.extend([tint,tint])
    for j in range(n):
        faces.append((len(vertices)-1,j,(j+1)%n));colors.append((127,110,80))
    shell=dict(name='striped canvas bag',positions=vertices,triangles=np.asarray(faces,int),
               color=np.asarray(colors,np.uint8),cast_shadow=True)
    return shell,np.arange(4*n,5*n)


def ellipsoid(builder,center,radii,color,rows=7,sectors=14):
    center=np.asarray(center)
    sphere=[]
    for i in range(rows+1):
        lat=math.pi*(i/rows-.5)
        ring=[]
        for j in range(sectors):
            azi=2*math.pi*j/sectors
            ring.append(center+radii*np.array([math.cos(lat)*math.cos(azi),math.sin(lat),math.cos(lat)*math.sin(azi)]))
        sphere.append(ring)
    for i in range(rows):
        for j in range(sectors):
            jj=(j+1)%sectors
            rgb=color(i,j) if callable(color) else color
            if i==0:
                builder.face([sphere[i][j],sphere[i+1][jj],sphere[i+1][j]],rgb)
            elif i==rows-1:
                builder.face([sphere[i][j],sphere[i][jj],sphere[i+1][j]],rgb)
            else:
                builder.face([sphere[i][j],sphere[i][jj],sphere[i+1][jj],sphere[i+1][j]],rgb)


def link(builder,a,b,r1,r2,color):
    a,b=np.asarray(a),np.asarray(b)
    v=_unit(b-a)
    tangent=_unit(np.cross(v, [0,1,0] if abs(v[1])<.8 else [1,0,0]))
    cross=np.cross(v,tangent)
    around=[tangent*math.cos(i*math.tau/10)+cross*math.sin(i*math.tau/10) for i in range(10)]
    for i in range(10):
        j=(i+1)%10
        builder.face([a+r1*around[i],a+r1*around[j],b+r2*around[j],b+r2*around[i]],color)


def stage(t,bad):
    fruit,hand,pads,grips,owner=centers(t,bad)
    orange=_Mesh(OBJ)
    def peel(i,j):
        k=(i*11+j*9)%13
        return (210+k*2,83+k*2,16+k)
    ellipsoid(orange,fruit,(R,R,R),peel,10,20)
    # The green calyx sits on the skin within the conservative 98 mm proxy.
    for j in range(5):
        a=math.tau*j/5
        orange.face([fruit+[0,R+.0002,0],fruit+[.035*math.cos(a),R-.005,.035*math.sin(a)],
                      fruit+[.016*math.cos(a+.62),R-.0008,.016*math.sin(a+.62)]],(53,97,49))
    skin=_Mesh('gloved clerk')
    palm=hand+([0,.096,-.112] if bad else [0,.134,-.164])
    ellipsoid(skin,palm,(.124,.084,.082),(161,105,65))
    wrist=palm+[-.062,.075,-.078]
    sleeve=wrist+[-.27,.19,-.065]
    link(skin,wrist,sleeve,.070,.116,(32,86,95))
    link(skin,wrist,wrist+[-.046,.034,-.014],.074,.089,(196,161,104))
    link(skin,sleeve,sleeve+[-.35,.12,-.18],.116,.15,(34,91,102))
    for sign,pad in zip((-1,1),pads):
        tip=pad+[sign*.030,0,0]
        base=palm+[sign*.082,.008,.025]
        knuckle=tip+[sign*.021,.068,-.013]
        link(skin,base,knuckle,.035,.032,(184,128,81))
        ellipsoid(skin,knuckle,(.033,.034,.032),(181,124,79))
        link(skin,knuckle,tip,.032,.030,(197,140,89))
        ellipsoid(skin,tip,(.030,.034,.031),(209,153,101),8,16)
    for j in range(3):
        knuckle=palm+[(j-1)*.048,-.039,-.028]
        tip=knuckle+[.005,-.083,-.025]
        link(skin,knuckle,tip,.024,.019,(175-5*j,118-3*j,74))
        ellipsoid(skin,tip,(.019,.023,.020),(187,131,81))
    shell,rim=sack(t)
    # The front drawstring droops under its knot. Its contact points follow
    # the deforming lip instead of floating on the unfilled bag.
    cord=_Mesh('flax ties')
    lip=shell['positions'][rim]
    for j in range(len(lip)):
        link(cord,lip[j],lip[(j+1)%len(lip)],.006,.006,(208,174,112))
    knot=lip[8]+[0,-.024,.012]
    ellipsoid(cord,knot,(.023,.017,.015),(136,90,46))
    for side in (-1,1):
        bend=knot+[side*.030,-.040,.013]
        tip=bend+[side*.016,-.063,.011]
        link(cord,knot,bend,.0067,.0059,(186,145,88))
        link(cord,bend,tip,.0059,.0048,(178,132,75))
    furniture=_Mesh('stall')
    furniture.box((0,.065,-.08),(2.15,.088,1.04),(80,61,52))
    for i in range(8):
        furniture.box((-.9+i*.257,.116,-.075),(.255,.016,1.03),(112+4*(i%3),83+3*(i%3),60))
    furniture.box((START[0],.194,START[2]),(.31,.141,.26),(55,105,100))
    furniture.box((START[0],.281,START[2]),(.355,.037,.29),(198,160,93))
    furniture.box((0,.58,-.72),(3.45,1.30,.04),(62,94,94))
    for x in (-1.40,-.99,.95,1.31):
        furniture.box((x,.61,-.67),(.056,1.31,.07),(90,66,46))
    orange=orange.finish()
    hand_mesh=skin.finish()
    orange['owner']=owner
    return [furniture.finish(),shell,orange,hand_mesh,cord.finish()],rim


def track_for(bad=False, image_counts=None):
    ts=np.arange(FPS*SECONDS*2+1)/(2*FPS)
    pads=[];grips=[];owners=[];identities=[];walls=[];full_hand=[]
    # Bind tip and peel vertex IDs once. Track these same evaluated mesh
    # vertices throughout, including when the bad object's transform jumps.
    for i,t in enumerate(ts):
        meshes,rim=stage(t,bad)
        shell,orange,hand=meshes[1:4]
        if not i:
            stall=meshes[0]
            _,_,pad_targets,grip_targets,_=centers(t,bad)
            pad_ids=np.linalg.norm(hand['positions'][None]-pad_targets[:,None],axis=2).argmin(axis=1)
            grip_ids=np.linalg.norm(orange['positions'][None]-grip_targets[:,None],axis=2).argmin(axis=1)
        pads.append(hand['positions'][pad_ids])
        grips.append(orange['positions'][grip_ids])
        owners.append(orange['owner'])
        identities.append([m['name'] for m in meshes if m['name']==OBJ])
        walls.append(shell['positions'])
        full_hand.append(hand['positions'])
    return dict(time=ts,ids=np.array(identities),owner=np.array(owners),centers=np.mean(grips,axis=1)[:,None],
                radii=np.array([R]),pads=np.array(pads),grips=np.array(grips),walls=np.array(walls),
                faces=shell['triangles'],rim=rim,hand_vertices=np.asarray(full_hand),hand_faces=hand['triangles'],
                stall_vertices=np.broadcast_to(stall['positions'],(len(ts),*stall['positions'].shape)),
                stall_faces=stall['triangles'],
                image_time=np.arange(FPS*SECONDS)/FPS,
                visible_pixels=np.asarray(image_counts)[:,:,0] if image_counts is not None else None,
                projected_pixels=np.asarray(image_counts)[:,:,1] if image_counts is not None else None)


def settings():
    return dict(id=OBJ,terminal='container',fps=FPS,max_speed_m_s=3.8,grip_tolerance_m=.007,
                wall_tolerance_m=.002,min_visible_fraction=.20,min_visible_pixels=12,
                min_carry_m=.50,reveal_deposit=True,solid_surfaces=['hand','stall'])


def render(folder,bad):
    folder.mkdir(exist_ok=True,parents=True)
    name='broken' if bad else 'corrected'
    video=folder/(name+'.mp4')
    counts=[]
    cmd=['ffmpeg','-v','error','-y','-f','rawvideo','-pixel_format','rgb24',
         '-video_size',f'{SIZE[0]*2}x{SIZE[1]}','-framerate',str(FPS),'-i','-','-an',
         *SRGB_VIDEO_ARGS,'-c:v','libx264','-crf','18','-pix_fmt','yuv420p','-movflags','+faststart',str(video)]
    with subprocess.Popen(cmd,stdin=subprocess.PIPE) as process:
        try:
            for i in range(FPS*SECONDS):
                meshes,_=stage(i/FPS,bad)
                images=[]; measurements=[]
                for camera in CAMERAS:
                    images.append(np.asarray(render_frame(meshes,*camera,size=SIZE,background=(38,55,58))))
                    measurements.append(visible_prop_pixels(meshes,{OBJ},camera,(128,104)))
                counts.append(measurements)
                joined=np.concatenate(images,axis=1)
                process.stdin.write(joined.tobytes())
                if i in (5,25,40,49,64):
                    Image.fromarray(joined).save(folder/f'{name}-{i:02}.jpg',quality=92)
        finally:
            process.stdin.close()
        if process.wait():
            raise RuntimeError('ffmpeg could not encode the preview')
    subprocess.run(['ffmpeg','-v','error','-xerror','-i',str(video),'-f','null','-'],check=True)
    return video,counts


def build_pair(folder):
    manifest=folder/'transfer-source.json'
    dependencies=[Path(__file__),Path(__file__).with_name('prop_transfer.py'),
                  Path(__file__).with_name('costume_preview_raster.py'),Path(__file__).with_name('costume_shot_stage.py'),
                  Path(__file__).with_name('media_color.py')]
    manifest.write_text(json.dumps({'files':[file_record(f,Path(__file__).resolve().parents[1]) for f in dependencies],
                        'asset_origin':'Original procedurally authored study geometry, no third-party assets.'},indent=2),'utf8')
    records={}
    for name in ('corrected','broken'):
        bad=name=='broken'
        video,counts=render(folder,bad)
        track=track_for(bad,counts)
        source=file_record(manifest,folder); picture=file_record(video,folder)
        spec=dict(settings(),beat_id='put-orange-in-bag',source_sha256=source['sha256'],video_sha256=picture['sha256'])
        track['spec']=json.dumps(spec)
        result=audit(track)
        path=folder/(name+'-track.npz')
        np.savez_compressed(path,**track)
        receipt=dict(kind='prop_transfer',beat_id=spec['beat_id'],interval_s=[0,SECONDS],
                     source=source,video=picture,track=file_record(path,folder))
        validation=verify_evidence(folder,receipt)
        if bool(validation) != bad:
            raise ValueError((name,validation,result))
        records[name]={'receipt':receipt,'result':result,'replay_errors':validation}
    (folder/'results.json').write_text(json.dumps(records,indent=2),'utf8')
    print({name:list(values['result']['issues']) for name,values in records.items()})


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--out',type=Path,required=True)
    folder=p.parse_args().out.resolve()
    folder.mkdir(exist_ok=True,parents=True)
    with file_lock(folder/'transfer.lock'), TemporaryDirectory(dir=folder) as temp:
        staging=Path(temp)
        build_pair(staging)
        for out in sorted(staging.iterdir(),key=lambda f:f.name=='results.json'):
            out.replace(folder/out.name)


if __name__=='__main__':
    main()
