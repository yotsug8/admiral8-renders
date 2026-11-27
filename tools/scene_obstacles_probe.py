"""A courier and a loaded case pass a station doorway. Same camera for both routes."""
import argparse
import json
from pathlib import Path
import subprocess
import sys

import numpy as np
from PIL import Image, ImageDraw

if __package__:
    from .scene_obstacles import box, write_receipt
    from .costume_preview_raster import render_frame
    from .media_color import SRGB_VIDEO_ARGS
else:
    from scene_obstacles import box, write_receipt
    from costume_preview_raster import render_frame
    from media_color import SRGB_VIDEO_ARGS


FPS, DURATION, SIZE = 24, 2, (224, 224)
STONE=(90,109,119)
COAT=(47,120,127)
LEATHER=(165,83,43)
TRIM=(217,169,88)


def convex_ellipsoid(center, radii, sides=10, bands=4):
    points=[(0,-1,0)]
    triangles=[]
    for ring in range(1,bands):
        latitude=-np.pi/2+np.pi*ring/bands
        for a in np.arange(sides)*2*np.pi/sides:
            points.append((np.cos(latitude)*np.cos(a),np.sin(latitude),np.cos(latitude)*np.sin(a)))
    end=len(points)
    points.append((0,1,0))
    for j in range(sides):
        nxt=(j+1)%sides
        triangles.append([0,1+j,1+nxt])
        for ring in range(bands-2):
            a=1+sides*ring
            triangles += [[a+j,a+j+sides,a+nxt],[a+nxt,a+j+sides,a+nxt+sides]]
        a=1+sides*(bands-2)
        triangles.append([end,a+nxt,a+j])
    return {'vertices':(np.asarray(center)+np.asarray(points)*radii).tolist(),'faces':triangles}


def scene(good):
    barriers={
        'left pier':box((-1.015,1.03,0),(.60,2.06,.36)),
        'right pier':box((1.015,1.03,0),(.60,2.06,.36)),
        'lintel':box((0,2.19,0),(2.68,.26,.42)),
        'packing table':box((-1.01,.64,1.07),(.56,.14,.77)),
        'packing table pedestal':box((-1.01,.29,1.07),(.26,.58,.53)),
    }
    parts={
        'coat':(convex_ellipsoid((0,.97,0),(.30,.42,.23)),COAT),
        'head':(convex_ellipsoid((0,1.54,.015),(.18,.205,.165)),(184,127,90)),
        'peak':(convex_ellipsoid((0,1.70,.055),(.205,.080,.20)),(45,60,63)),
        'left sleeve':(convex_ellipsoid((-.273,1.00,.01),(.101,.26,.112)),COAT),
        'right sleeve':(convex_ellipsoid((.28,1.04,.035),(.11,.25,.11)),COAT),
        'glove':(convex_ellipsoid((.357,.84,.045),(.094,.116,.096)),(98,69,50)),
        'loaded case':(box((.53,.548,.035),(.47,.44,.49)),LEATHER),
        'case binding':(box((.53,.548,.04),(.07,.445,.49)),TRIM),
        'handle':(box((.43,.776,.043),(.22,.06,.074)),(83,58,38)),
        'left leg':(convex_ellipsoid((-.13,.44,-.015),(.10,.30,.11)),(59,65,71)),
        'right leg':(convex_ellipsoid((.13,.44,-.015),(.10,.30,.11)),(59,65,71)),
        'left boot':(convex_ellipsoid((-.13,.111,.05),(.109,.102,.174)),(80,58,46)),
        'right boot':(convex_ellipsoid((.13,.111,.05),(.109,.102,.174)),(80,58,46)),
    }
    # A root marker alone clears the right jamb. The case and shoulder do not.
    anchors=np.array([[0.,.22,-1.65],[.55,-.13,-.68],[1.,-.14,.00],
                      [1.45,-.10,.83],[2.,.27,1.73]] if good else
                     [[0.,.22,-1.65],[.55,.46,-.68],[1.,.57,.00],
                      [1.45,-.60,.83],[2.,.27,1.73]])
    tracks={}
    for name,(hull,color) in parts.items():
        keys=[]
        for frame in range(DURATION*FPS+1):
            t=frame/FPS
            x=np.interp(t,anchors[:,0],anchors[:,1]); z=np.interp(t,anchors[:,0],anchors[:,2])
            phase=t*np.pi*3
            y=.017*(1-np.cos(2*phase))
            if name in ('loaded case','case binding','handle'):
                x+=.022*np.sin(phase)
            if name.endswith(('leg','boot')):
                side=1 if name.startswith('left') else -1
                z+=side*.19*np.sin(phase)
                y=.06*max(0.,side*np.cos(phase))
            keys.append([t,[x,y,z]])
        tracks[name]=dict(hull=hull,keys=keys,color=color)
    return dict(duration=DURATION,obstacles=barriers,tracks=tracks)


def mesh(hull,color,delta=(0,0,0),**kw):
    return dict(positions=np.asarray(hull['vertices'])+delta,triangles=np.asarray(hull['faces']),
                color=color,**kw)


def picture(route,frame):
    static=[mesh(h,STONE if 'packing' not in n else (130,92,61))
            for n,h in route['obstacles'].items()]
    ground=[mesh(box((0,-.095,0),(10,.16,12)),(122,118,103))]
    # Embedded lane markings are on the floor and are not above-ground obstacles.
    for z in np.arange(-4.,4.,.50):
        ground.append(mesh(box((0,-.012,z),(.076,.003,.23)),(200,167,98)))
    actor=[mesh(v['hull'],v['color'],v['keys'][frame][1],cast_shadow=True)
           for v in route['tracks'].values()]
    return render_frame([*ground,*static,*actor],(-3.36,2.96,4.18),(.02,.99,.02),37.,
                        size=SIZE,background=(103,137,151),exposure=1.02)


def build(out):
    out.mkdir(exist_ok=True,parents=True)
    rows=[scene(False),scene(True)]
    result=[]
    for route,label in zip(rows,('blocked','clear')):
        source=out/(label+'.json')
        source.write_text(json.dumps(route,separators=(',',':')),encoding='utf8')
        movie=out/(label+'.mp4')
        tmp=out/(label+'.pending.mp4')
        command=['ffmpeg','-hide_banner','-loglevel','error','-y','-f','rawvideo',
                 '-pixel_format','rgb24','-video_size',f'{SIZE[0]}x{SIZE[1]}',
                 '-framerate',str(FPS),'-i','pipe:0',*SRGB_VIDEO_ARGS,'-c:v','libx264',
                 '-preset','veryfast','-crf','18','-pix_fmt','yuv420p','-an','-movflags','+faststart',str(tmp)]
        with subprocess.Popen(command,stdin=subprocess.PIPE) as proc:
            for i in range(FPS*DURATION):
                proc.stdin.write(picture(route,i).tobytes())
            proc.stdin.close()
            if proc.wait():raise RuntimeError('FFmpeg failed')
        tmp.replace(movie)
        receipt=write_receipt(source,movie,source,out/(label+'-receipt.json'),out)
        result.append(receipt['result']['passed'])
    if result!=[False,True]:
        raise RuntimeError('Doorway negative/positive controls did not separate')
    subprocess.run(['ffmpeg','-hide_banner','-loglevel','error','-y',
                    '-i',str(out/'blocked.mp4'),'-i',str(out/'clear.mp4'),'-filter_complex',
                    'hstack=inputs=2','-c:v','libx264','-preset','veryfast','-crf','17',
                    '-pix_fmt','yuv420p','-movflags','+faststart',str(out/'doorway-comparison.mp4')],check=True)
    proof=Image.new('RGB',(3*SIZE[0],2*(SIZE[1]+19)),(22,31,38))
    draw=ImageDraw.Draw(proof)
    for y,route in enumerate(rows):
        for x,i in enumerate((12,24,35)):
            left=x*SIZE[0];top=y*(SIZE[1]+19)
            proof.paste(picture(route,i),(left,top))
            draw.text((left+5,top+SIZE[1]+1),f'{"A" if not y else "B"}  {i/FPS:.2f}s',fill='white')
    proof.save(out/'doorway-comparison.jpg',quality=92)
    print(out/'doorway-comparison.mp4')


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out',type=Path,required=True)
    build(parser.parse_args().out)
