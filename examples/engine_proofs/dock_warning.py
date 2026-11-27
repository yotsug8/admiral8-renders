"""A silent harbour gag in two shots. Frame times are zero-based, Y is up."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import wave

for variable in ('OPENBLAS_NUM_THREADS', 'OMP_NUM_THREADS', 'MKL_NUM_THREADS'):
    os.environ[variable] = '1'
import numpy as np
from PIL import Image

ROOT = next(p for p in Path(__file__).resolve().parents if (p/'tools/costume_preview_raster.py').is_file())
sys.path.insert(0, str(ROOT))
from examples.engine_proofs.station_sprint import Shapes, vec, ease, elbow, pulse, encode
from tools.costume_preview_raster import render_frame

FPS, FRAMES, SIZE = 24, 108, (512, 288)
NAVY, BRASS, BONE = (26, 58, 73), (231, 165, 62), (248, 216, 158)
COAT, RUST, TEAL = (31, 106, 117), (194, 74, 42), (64, 104, 109)
FUR, SEAL, INK = (194, 118, 65), (112, 131, 133), (37, 44, 48)


def unit(v):
    return v/max(1e-12, np.linalg.norm(v))


def mix(a, b, u):
    return (1-u)*a+u*b


def rotation(yaw=0.,roll=0.,pitch=0.):
    c, s = math.cos(yaw), math.sin(yaw)
    a, b = math.cos(roll), math.sin(roll)
    d, e = math.cos(pitch), math.sin(pitch)
    return np.array([[c,0,s],[0,1,0],[-s,0,c]]) @ np.array([[1,0,0],[0,d,e],[0,-e,d]]) @ np.array([[a,-b,0],[b,a,0],[0,0,1]])


def transform(mesh, origin, yaw=0., roll=0., pitch=0.):
    matrix = rotation(yaw,roll,pitch)
    return dict(mesh, positions=mesh['positions']@matrix.T+origin, normals=mesh['normals']@matrix.T)


def phase(f):
    return (ease(f, 11, 18)*(1-ease(f, 47, 53)), ease(f, 31, 38)*(1-ease(f, 46, 51)),
            ease(f, 47, 61)*(1-.10*ease(f, 78, 88)), ease(f, 82, 89)*(1-ease(f, 98, 103)))


def pose(f, sender):
    warn, question, duck, tip = phase(f)
    duck = .72*ease(f,17,27)*(1-ease(f,36,49)) if sender else duck
    x, z = (-.90,.54) if sender else (.95,-.02)
    hips = vec(x+.045*duck, .70-.34*duck, z-.085*duck)
    chest = hips+vec(.015+.16*duck,.47-.21*duck,.025+.085*duck)
    head = chest+vec(.005+.075*duck,.36-.15*duck,.02+.07*duck)
    if sender:
        yaw = .28+1.07*ease(f, 0, 8)+.40*ease(f,10,15)-1.59*ease(f,74,82)
        roll = -.09*pulse(f,2,13)
        pitch = .32*ease(f,0,6)*(1-ease(f,9,14))+.17*duck
    else:
        yaw = -.12-.86*ease(f,13,25)+1.01*ease(f,44,53)-.47*ease(f,77,89)
        roll = .20*question-.21*duck
        pitch = .07*question
    face_axes=rotation(yaw,roll,pitch)
    local_right,local_up,front=face_axes.T
    cap_roll=.44*(1-ease(f,90,97)) if sender else 0.
    cap_origin=vec(0,.145,0)
    cap_axes=rotation(0,cap_roll)
    def on_cap(point):
        return head+face_axes@(cap_origin+cap_axes@(np.asarray(point)-cap_origin))
    brim=on_cap((.207,.192,.165))
    chest_point = chest+vec(-.045,.02,.181)
    if sender:
        hand = chest+vec(.29,-.24,.12)
        raised = chest+vec(.32,.52,.12)
        aimed = chest+vec(.46,.21,.12)
        hand = mix(hand, mix(raised,aimed,ease(f,18,26)), warn)
        hand = mix(hand, brim+vec(.095,-.082,.028), tip)
        finger = mix(hand+mix(vec(.047,-.036,.034),vec(.13,-.014,.0),warn),brim,tip)
        other = chest+vec(-.29,-.23-.08*duck,.08+.03*duck)
    else:
        rest = chest+vec(-.33,-.24,.13)
        hand = mix(rest,chest_point+vec(-.105,-.032,.070), question)
        hand = mix(hand,chest+vec(-.22,.14,.21),duck)
        finger = mix(hand+vec(-.025,-.050,.024),chest_point,question)
        other = chest+vec(.31+.055*question,-.21+.22*question,.11+.08*duck)
    return dict(hips=hips,chest=chest,head=head,yaw=yaw,roll=roll,pitch=pitch,front=front,
                eye=head+.065*local_up+.18*front,brim=brim,wr=hand,finger=finger,
                other=other,chest_point=chest_point,duck=duck,cap_roll=cap_roll,
                brim_left=on_cap((-.207,.192,.165)),brim_right=brim)


def landmarks(frame):
    a,b = pose(frame,True),pose(frame,False)
    return dict(sender_eye=a['eye'], sender_forward=a['front'], sender_hand=a['finger'],
                receiver_eye=b['eye'], receiver_hand=b['finger'], receiver_chest=b['chest_point'])


def camera(f):
    if f < 82:
        return vec(.13,1.41,5.63), vec(.12,1.12,0), 29.5
    u = ease(f,82,107)
    return vec(-.90-.045*u,1.64,2.72-.035*u), vec(-.85,1.55,.53), 26.


def load_x(f):
    # An already travelling load swings into the increasingly narrow gap.
    return 2.70-.006*f-3.2*ease(f,50,97)-2.65*ease(f,76,91)


@lru_cache(maxsize=2)
def cargo(f):
    x=load_x(f)
    y=1.325+.018*math.sin(f/20)
    a=Shapes('Iron bundle')
    a.box((x,y+.022,-.035),(.92,.044,.54),(80,69,60))
    for j in range(3):
        for level in range(2 if j<2 else 1):
            a.rod((x-.43,y+.123+level*.16,-.20+j*.16),
                  (x+.43,y+.123+level*.16,-.20+j*.16),.093,(67,91,101),n=12)
    for xoff in (-.36,.36):
        a.box((x+xoff,y+.177,-.035),(.062,.30,.49),(176,114,53))
        a.box((x+xoff,y+.18,.217),(.066,.06,.026),(233,185,83))
    b=Shapes('Bridle and hoist')
    peak=vec(x+.065*math.sin(f/19),y+.99,-.035)
    for off in (-.36,.36):
        b.rod((x+off,y+.33,-.035),peak,.011,(59,71,71),n=7)
    b.oval(peak,(.042,.072,.035),(154,102,47))
    b.rod(peak+vec(0,.04,0),(x+.11,3.35,-.035),.012,(81,78,68),n=6)
    return [a.mesh(metal=.35,shadow=True)], [b.mesh(metal=.26)]


def character(f, sender):
    p = pose(f,sender); duck=p['duck']
    h,ch,hip=p['head'],p['chest'],p['hips']
    a=Shapes('Harbour pilot' if sender else 'Stevedore')
    fingertips=Shapes('Pilot pinch' if sender else 'Worker index')
    shirt=COAT if sender else RUST
    fur=FUR if sender else SEAL
    a.oval(hip,(.205,.145,.155),NAVY)
    for side in (-1,1):
        foot=vec((-.90 if sender else .95)+side*.145,.086,(.54 if sender else -.02)+side*.042)
        root=hip+vec(side*.103,.0,0);knee=elbow(root,foot,.332,(side*.40,-.04,1.0))
        a.rod(root,knee,.092,(41,63,73),.071);a.rod(knee,foot,.076,NAVY,.06)
        a.oval(foot+vec(0,-.015,.052),(.106,.067,.16),INK)
        a.oval(foot+vec(0,-.068,.057),(.110,.018,.155),(40,42,41))
    a.oval(ch+vec(0,-.08,0),(.248 if sender else .274,.299,.186),shirt,angle=-.15*duck)
    a.oval(ch+vec(0,.17,.002),(.145,.055,.145),NAVY)
    if sender:
        for k in range(3):
            for side in (-1,1):
                a.oval(ch+vec(side*.082,.06-.083*k,.174),(.016,.018,.012),BRASS,sides=8)
        a.rod(ch+vec(-.17,.115,.137),ch+vec(.136,-.205,.14),.024,(181,118,61),n=7)
    else:
        for side in (-1,1):
            a.rod(ch+vec(side*.125,.159,.117),ch+vec(side*.16,-.17,.135),.028,(249,185,93),n=8)
        a.rod(ch+vec(-.202,-.095,.133),ch+vec(.202,-.095,.133),.025,(250,196,112),n=7)
    for idx,(w,side) in enumerate([(p['wr'],1 if sender else -1),(p['other'],-1 if sender else 1)]):
        sh=ch+vec(side*.196,.07,.002)
        bend=(side*.78,-.88,.20)
        el=elbow(sh,w,.322,bend)
        a.rod(sh,el,.092,shirt,.075);a.oval(el,(.075,.075,.075),shirt)
        a.rod(el,w,.073,shirt,.050);a.rod(.28*el+.72*w,w,.061,(208,153,74),.053)
        a.oval(w,(.068,.053,.054),fur)
        if idx==0:
            fingertips.rod(w,p['finger'],.030,fur,.019,n=8)
            if sender:
                pinch=phase(f)[3]
                for offset in (-.036,-.012,.013):
                    # Fingers travel together as one broad flat palm during the warning.
                    begin=w+vec(0,0,offset)
                    end=mix(p['finger']+vec(.008,-.006,offset),w+vec(-.015,-.020,offset),pinch)
                    fingertips.rod(begin,end,.021,fur,.016,n=7)
                thumb_tip=mix(w+vec(.015,-.012,.068),p['brim']+vec(-.006,-.022,.001),pinch)
                fingertips.rod(w+vec(.014,-.012,.033),thumb_tip,.024,fur,.016,n=7)
    b=Shapes('Pilot face' if sender else 'Worker face')
    b.oval((0,0,0),(.225,.208,.182),fur)
    for side in (-1,1):
        if sender:
            b.rod((side*.147,.108,-.012),(side*.183,.284,-.022),.076,fur,.013,n=3)
        else:
            b.oval((side*.197,.018,0),(.042,.052,.044),fur)
        eye=vec(side*.082,.058,.154)
        opened=1+.37*pulse(f,32,49) if not sender else 1-.25*ease(f,78,95)
        b.oval(eye,(.050,.058*opened,.032),(248,234,197))
        b.oval(eye+vec((.010 if sender else -.012),.001,.027),(.025,.038*opened,.014),INK)
        b.oval(eye+vec((.015 if sender else -.006),.013,.039),(.008,.009,.004),BONE,sides=6)
        brow=eye+vec(0,.065+.022*pulse(f,31,48)*(not sender),.007)
        b.rod(brow+vec(-.047,-side*.010,0),brow+vec(.046,side*.011,.005),.014,INK,.009,n=7)
        b.oval((side*.082,-.050,.159),(.102,.078,.075),BONE,side*.12)
        if not sender:
            b.rod((side*.093,-.07,.211),(side*.085,-.165,.206),.024,(250,226,180),.005,n=7)
    b.oval((0,.002,.226),(.060,.036,.038),INK)
    b.oval((.002,-.112,.180),(.049,.012+.022*pulse(f,31,48)*(not sender),.016),(90,54,49))
    cap=Shapes('Pilot cap' if sender else 'Hard hat')
    if sender:
        cap.oval((0,.201,-.010),(.221,.084,.173),NAVY)
        cap.oval((0,.184,.0),(.226,.026,.181),(184,126,51))
        cap.oval((0,.201,.104),(.235,.021,.162),NAVY)
        cap.oval((0,.196,.133),(.232,.009,.149),BRASS)
        cap.oval((0,.227,.150),(.034,.032,.019),BRASS)
    else:
        cap.oval((0,.173,0),(.219,.099,.176),(203,116,50))
        cap.oval((0,.147,.026),(.231,.037,.193),(232,148,69))
        cap.rod((0,.163,.171),(0,.25,.071),.015,(248,185,105),n=8)
    cap_mesh=cap.mesh(shadow=True)
    hinge=vec(0,.145,0)
    cap_mesh=dict(cap_mesh,positions=cap_mesh['positions']-hinge)
    cap_mesh=transform(cap_mesh,hinge,roll=p['cap_roll'])
    heads=[transform(mesh,h,p['yaw'],p['roll'],p['pitch']) for mesh in (b.mesh(shadow=True),cap_mesh)]
    return [a.mesh(shadow=True),fingertips.mesh(shadow=True)], heads


def hat_meshes(frame):
    body,head=character(frame,True)
    return {'face':[head[0]],'hat':[head[1]],'finger':[body[1]]}


def hat_landmarks(frame):
    p=pose(frame,True)
    return {k:p[k] for k in ('eye','head','front','brim_left','brim_right','finger','wr','cap_roll')}


def cap_adjustment():
    from tools.prop_transfer import measure_adjustment
    def sample(frame):
        meshes=hat_meshes(frame)
        # The first oval is the rigid cranium; moving eyes and brows are separate surfaces.
        return meshes['face'][0]['positions'][:126],meshes['hat'],hat_landmarks(frame)['finger']
    def projected(frame,points):
        eye,aim,fov=camera(frame)
        forward=unit(aim-eye)
        right=unit(np.cross(forward,(0,1,0)))
        up=np.cross(right,forward)
        delta=points-eye
        k=SIZE[1]/(2*math.tan(math.radians(fov)/2)*(delta@forward))
        return np.column_stack((SIZE[0]/2+(delta@right)*k,SIZE[1]/2-(delta@up)*k))
    return measure_adjustment(range(82,108),sample,projected,before=(82,85),
           manipulation=(86,102),released=(104,108),touch_m=.024,clear_m=.045,
           min_move_m=.018,min_move_px=3.,settle_m=.01)


@lru_cache(maxsize=1)
def harbour():
    ground=Shapes('Pier and bollards')
    ground.box((0,-.10,.05),(14,.18,3.75),(107,85,70))
    for i in range(-13,14):
        col=np.array((165,128,93))*(.95+.045*math.sin(12*i))
        ground.box((i*.53,-.012,.05),(.524,.023,3.73),col)
        for z in (-1.52,1.59):
            ground.oval((i*.53-.17,.001,z),(.016,.004,.016),(94,83,70),sides=6,stacks=4)
    for x in (-2.94,3.22):
        ground.rod((x,.001,-1.19),(x,.37,-1.19),.113,(96,96,86),.085)
        ground.oval((x,.37,-1.19),(.145,.06,.114),TEAL)
    water=Shapes('Harbour water')
    water.box((0,-.41,-8),(42,.06,15),(93,154,163))
    for i in range(82):
        x=math.sin(i*4.1)*13;z=-2.1-((i*17)%89)*.1
        water.box((x,-.369,z),(.24+.65*abs(math.sin(i*1.9)),.003,.024),(157,191,179))
    sky=Shapes('Sky over the estuary')
    for i in range(44):
        y=-.6+i*.35
        tint=mix(np.array((227,199,156)),np.array((139,174,190)),1-math.exp(-i*.10))
        sky.face(((-55,y,-26),(55,y,-26),(55,y+.35,-26),(-55,y+.35,-26)),tint)
    sky_mesh=sky.mesh()
    sky_mesh['emission']=.45
    skyline=Shapes('Distant quay')
    skyline.box((0,.05,-13),(39,.35,1.2),(143,159,153))
    for i in range(-12,13):
        x=i*1.17;h=.49+.29*(1+math.sin(i*4.76))
        skyline.box((x,h/2,-13),(.99,h,.8),(151,159,149))
        skyline.face(((x-.62,h,-12.5),(x+.61,h,-12.5),(x,h+.25,-12.5)),(138,150,144))
    for x in (-7.,6.5):
        skyline.rod((x,0,-8),(x,2.0,-8),.047,(128,141,136),n=6)
        skyline.rod((x-.28,1.38,-8),(x+1.15,2.33,-8),.045,(128,141,136),n=6)
        skyline.rod((x,2.,-8),(x+1.15,2.33,-8),.023,(128,141,136),n=6)
    crane=Shapes('Riveted travelling crane')
    for x in (-3.72,3.9):
        crane.box((x,1.52,-1.57),(.16,3.05,.18),(78,106,109))
        crane.rod((x-.44,0,-1.57),(x,1.45,-1.57),.046,(80,109,106),n=6)
    crane.box((0,3.06,-1.57),(8.13,.22,.2),(104,116,107))
    return [sky_mesh,water.mesh(),skyline.mesh(),crane.mesh(),ground.mesh()]


def occupied(frame):
    body,head=character(frame,False)
    return {'worker':body+head,'worker_head':head,'load':cargo(frame)[0]}


def groups(frame):
    a,h=character(frame,True);b,j=character(frame,False);load,lines=cargo(frame)
    return {'sender':a+h,'worker':b+j,'load':load,'environment':harbour()+lines}


def picture(frame,size=SIZE):
    g=groups(frame)
    return render_frame([m for k in ('environment','load','worker','sender') for m in g[k]],
                        *camera(frame),size=size, background=(220,203,169),exposure=1.03,
                        point_lights=[(vec(-2.7,3.2,2.),(2.25,1.58,.94),1.5)])


def score(path):
    rate=44100
    t=np.arange(round(FRAMES/FPS*rate))/rate
    rng=np.random.default_rng(401)
    noise=np.convolve(rng.normal(0,1,len(t)),np.ones(45)/45,mode='same')
    mix=np.stack((noise, np.roll(noise,150)),axis=1)*.085
    def hit(start,length,freq,level,pan=0.,kind='wood'):
        n=min(round(length*rate),len(t)-round(start*rate))
        u=np.arange(n)/rate
        env=np.minimum(1,u/.006)*np.exp(-u/(length*.25))
        sound=np.sin(math.tau*freq*u)+.33*np.sin(math.tau*(2.67 if kind=='metal' else 2)*freq*u)
        if kind=='scrape':sound=noise[:n]*4
        mix[round(start*rate):round(start*rate)+n]+=level*(env*sound)[:,None]*np.array([1-pan*.45,1+pan*.45])
    for f in range(3,84,8):
        hit(f/FPS,.126,310+f%3*92,.037,.61-f*.013,'metal')
    for f,n,v in [(5,311,.095),(18,233,.14),(28,156,.17),(39,392,.11),(44,415,.07),(55,130,.12),(94,523,.10),(101,261,.12)]:
        hit(f/FPS,.24,n,v,-.17)
    hit(2.46,.26,100,.23,.36,'scrape');hit(2.64,.24,78,.18,.33)
    whoosh=np.exp(-((t-2.95)/.39)**2)
    mix+=whoosh[:,None]*(noise*.45+.024*np.sin(math.tau*(71*t+3*t*t)))[:,None]
    mix*=np.minimum(1,(4.5-t)*13)[:,None]
    with wave.open(str(path),'wb') as w:
        w.setnchannels(2);w.setsampwidth(2);w.setframerate(rate);w.writeframes(np.int16(np.clip(mix,-.96,.96)*32767).tobytes())


def build(out):
    if (out/'cut.mp4').exists():raise FileExistsError(out/'cut.mp4')
    frames=out/'frames';frames.mkdir(exist_ok=True,parents=True)
    from examples.engine_proofs.station_sprint import project
    from tools.screen_motion import warning_sample, warning_exchange
    samples=[]
    for f in range(66):
        bodies=groups(f)
        bodies['receiver']=bodies.pop('worker')
        samples.append(warning_sample(f,'wide',landmarks(f),bodies,camera(f),project,(192,108)))
    blocking=warning_exchange(samples,signal=(12,32),respond=(32,47),duck=(47,63),hazard_first=63)
    (out/'blocking.json').write_text(json.dumps(blocking,indent=2),encoding='utf8')
    if blocking['issues']:raise ValueError(blocking['issues'])
    cap=cap_adjustment()
    (out/'cap-adjustment.json').write_text(json.dumps(cap,indent=2),encoding='utf8')
    if cap['issues']:raise ValueError(cap['issues'])
    shutil.copyfile(__file__,out/'source.py')
    def frame(n):picture(n).save(frames/f'{n:03}.jpg','JPEG',quality=97,subsampling=0)
    with ThreadPoolExecutor(3) as pool:list(pool.map(frame,range(FRAMES)))
    picture(40,(1024,576)).save(out/'native.png')
    score(out/'score.wav');encode(frames,out/'score.wav',out/'cut.mp4')
    subprocess.run(['ffmpeg','-v','error','-xerror','-i',str(out/'cut.mp4'),'-f','null','-'],check=True)
    sha=lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
    (out/'stage.json').write_text(json.dumps(dict(fps=FPS,frames=FRAMES,preview=SIZE,
        native_frame=40,camera_cut_frames=[0,82],source_sha256=sha(out/'source.py'),
        cut_sha256=sha(out/'cut.mp4'),native_sha256=sha(out/'native.png')),indent=2),encoding='utf8')


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=['block','render'])
    parser.add_argument('--out',type=Path,default=ROOT/'out/dock-warning/A')
    args=parser.parse_args()
    if args.action=='render':build(args.out)
    else:
        args.out.mkdir(exist_ok=True,parents=True)
        for f in (4,24,40,56,68,94):picture(f).save(args.out/f'block-{f}.png')
