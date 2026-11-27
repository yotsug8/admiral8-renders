"""Last Post: an original six-second miniature, Y-up/+Z toward the lens."""
import argparse
from concurrent.futures import ProcessPoolExecutor
from functools import lru_cache
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import wave
from tempfile import TemporaryDirectory

for key in ('OPENBLAS_NUM_THREADS','OMP_NUM_THREADS','MKL_NUM_THREADS'):
    os.environ[key]='1'
import numpy as np
from PIL import Image, ImageDraw
ROOT=next((p for p in Path(__file__).resolve().parents if (p/'tools/costume_preview_raster.py').is_file()),None)
if ROOT is None:
    # A renderer snapshot may be replayed from a separate project workspace.
    from tools import costume_preview_raster
    ROOT=Path(costume_preview_raster.__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from tools.costume_preview_raster import render_frame
from tools.media_color import SRGB_VIDEO_ARGS
from tools.screen_motion import chase_measurements

FPS,FRAMES=24,144
OUT=ROOT/'out/quality-transfer/story'
CREAM=(247,219,165)
NAVY=(28,48,67)
DARK=(43,37,40)
BRASS=(208,147,64)
TEAL=(40,129,132)
COAT=(171,52,49)
FUR=(204,113,63)


def vec(x,y,z): return np.array((x,y,z),dtype=float)


def ease(t,a,b):
    u=np.clip((t-a)/(b-a),0,1)
    return u*u*(3-2*u)


def pulse(t,a,b):
    return math.sin(math.pi*np.clip((t-a)/(b-a),0,1))**2


@lru_cache(maxsize=16)
def sphere_template(sides,stacks):
    phi=np.linspace(-math.pi/2,math.pi/2,stacks+1)[:,None]
    theta=np.arange(sides)[None,:]*math.tau/sides
    x=np.cos(phi)*np.cos(theta);z=np.cos(phi)*np.sin(theta)
    pts=np.stack((x,np.broadcast_to(np.sin(phi),x.shape),z),axis=2).reshape(-1,3)
    faces=[]
    for i in range(stacks):
        for j in range(sides):
            a=i*sides+j;b=i*sides+(j+1)%sides
            if i: faces.append((a,a+sides,b))
            if i<stacks-1: faces.append((b,a+sides,b+sides))
    return pts,np.asarray(faces)


class Shapes:
    """Merge many small closed shapes into batches, keeping their vertex normals."""
    def __init__(self,name):
        self.name=name
        self.positions=[];self.normals=[];self.triangles=[];self.colors=[];self.offset=0

    def add(self,p,n,f,c):
        self.positions.append(p);self.normals.append(n);self.triangles.append(f+self.offset)
        self.colors.append(np.broadcast_to(c,(len(f),3)));self.offset+=len(p)

    def face(self,p,c):
        p=np.asarray(p,dtype=float); n=np.cross(p[1]-p[0],p[2]-p[0]);n/=max(np.linalg.norm(n),1e-12)
        self.add(p,np.broadcast_to(n,p.shape),np.array([(0,i,i+1) for i in range(1,len(p)-1)]),c)

    def box(self,p,size,c):
        p=np.asarray(p); r=np.asarray(size)/2
        v=p+np.array([(i,j,k) for k in (-1,1) for j in (-1,1) for i in (-1,1)])*r
        for ids in ((4,5,7,6),(1,0,2,3),(0,4,6,2),(5,1,3,7),(2,6,7,3),(0,1,5,4)):
            self.face(v[list(ids)],c)

    def oval(self,p,size,c,angle=0, *, sides=14,stacks=8):
        base,f=sphere_template(sides,stacks); size=np.asarray(size)
        a,b=math.cos(angle),math.sin(angle); rot=np.array([[a,b,0],[-b,a,0],[0,0,1]])
        self.add((base*size)@rot+np.asarray(p),(base/size)@rot,f,c)

    def rod(self,a,b,r,c,r2=None,n=12):
        a,b=np.asarray(a,dtype=float),np.asarray(b,dtype=float);axis=b-a
        axis/=max(np.linalg.norm(axis),1e-12)
        tangent=np.cross(axis,[0,0,1] if abs(axis[2])<.85 else [1,0,0]);tangent/=np.linalg.norm(tangent)
        theta=np.arange(n)*math.tau/n
        circle=np.cos(theta)[:,None]*tangent+np.sin(theta)[:,None]*np.cross(axis,tangent)
        bottom=a+r*circle; top=b+(r if r2 is None else r2)*circle
        ids=np.arange(n); nxt=(ids+1)%n
        side=np.vstack((np.column_stack((ids,nxt,ids+n)),np.column_stack((nxt,nxt+n,ids+n))))
        self.add(np.vstack((bottom,top)),np.vstack((circle,circle)),side,c)
        self.face(bottom[::-1],c);self.face(top,c)

    def mesh(self, *, metal=0,shadow=False):
        return dict(name=self.name,positions=np.vstack(self.positions),triangles=np.vstack(self.triangles),
                    color=np.vstack(self.colors),normals=np.vstack(self.normals),metallic=metal,cast_shadow=shadow)


def movement(t, variant):
    dt=max(0,t-3.0);ramp=min(dt,.82)
    if variant=='flat':
        return -1.46+.66*t
    # Ground-space acceleration, then plant a foot beyond the post to brake.
    cruise=min(max(0,dt-.82),.75)
    brake=np.clip(t-4.57,0,.45)
    return (-1.46+.095*ease(t,.51,1.15)-.09*ease(t,2.66,2.99)
            +3.4*ramp*ramp+5.576*(cruise+brake-brake*brake/.90))


def engine_front(t):
    # Departure is visible against the fixed platform clock before its last bell.
    knots=((1.05,0.,0.),(1.72,.23,.30),(2.40,.36,.28),(2.80,.674475,1.173))
    if t<knots[0][0]:return .31
    for (a,x,v),(b,y,w) in zip(knots,knots[1:]):
        if t<b:
            u=(t-a)/(b-a)
            return .31+(2*u**3-3*u**2+1)*x+(u**3-2*u**2+u)*(b-a)*v+(-2*u**3+3*u**2)*y+(u**3-u*u)*(b-a)*w
    return .984475+1.173*(t-2.8)


def footing(x,offset,stride):
    step=(x/stride+offset)%1
    if step < .54:
        return stride*(.27-step),0.
    swing=(step-.54)/.46
    return stride*(-.27+.54*ease(swing,0,1)),.285*math.sin(math.pi*swing)


def pose(t,variant='staged'):
    x=movement(t,variant); speed=ease(t,3,3.67)*(1-ease(t,4.69,5.09)) if variant=='staged' else .42
    bow=pulse(t,.08,1.12)+.75*pulse(t,2.35,2.82)
    recoil=pulse(t,1.08,1.62)
    wind=pulse(t,2.52,3.03)
    travel=max(0,x-movement(3,variant)); phase=math.tau*travel/.99
    hips=vec(x,.57-.12*bow-.17*wind+.042*speed*math.cos(phase),.42)
    chest=hips+vec(.07+.16*speed-.25*bow+.16*recoil,.34+.05*recoil,.012)
    head=chest+vec(.045+.09*speed-.08*bow,.34-.13*bow,0)
    ear=ease(t,1.86,2.06)*(1-ease(t,2.42,2.70))
    strain=pulse(t,.51,1.58)+.65*wind
    parked_x=-2.13
    carried_x=x-.67-.12*speed
    bag=vec(parked_x+ease(t,2.60,2.85)*(carried_x-parked_x),
            .31+.115*ease(t,.49,.94)-.115*ease(t,1.09,1.24)
            +.185*ease(t,2.63,2.94)+.07*speed*math.sin(phase-.85)-.18*ease(t,5.02,5.31),.65)
    handle=bag+vec(.11+.055*speed,.322-.018*strain,.0)
    lift=ease(t,.11,.41)*(1-ease(t,1.08,1.25))+ease(t,2.34,2.62)
    palm=(1-lift)*(chest+vec(-.16,-.075+.15*recoil,.14))+lift*handle
    free=chest+vec(.22+.11*speed*math.sin(phase+.7),-.12+.20*ear+.10*speed*math.cos(phase),.23)
    free+=vec(-.16,.35,.02)*ease(t,5.12,5.47)
    brace=ease(t,.19,.52)*(1-ease(t,1.08,1.27))+.84*ease(t,2.44,2.63)*(1-ease(t,2.81,3.01))
    free=(1-brace)*free+brace*(handle+vec(.081,.016,.017))
    feet=[]
    for j in range(2):
        dx,dy=footing(travel,j*.50,.99)
        feet.append(vec(x+(-.12+.25*j)*(1-speed)+speed*dx,.09+speed*dy,.42+(-.11+.22*j)))
    return dict(root=x,hips=hips,chest=chest,head=head,ear=ear,strain=strain,speed=speed,
                handle=handle,palm=palm,free=free,bag=bag,feet=feet)


def camera(t,variant='staged'):
    if t < 1.875:
        x=-1.29+.12*ease(t,0,1.875)
        return (vec(x+.15,1.19,4.06),vec(x,.84,.12),33)
    if t < 3.0:
        x=movement(t,variant)
        # Pull back in the same shot: the raised empty paw travels back to
        # the landed sack, then both sack and courier rise at the second grip.
        u=ease(t,2.08,2.47)
        return (vec(x+.24,1.34,2.48+1.60*u), vec(x-.10-.18*u,1.30-.52*u,.29),37)
    if variant=='flat':
        cx=movement(t,variant)
        return (vec(cx+.25,1.25,5.90),vec(cx,.96,-.35),37)
    if t < 4.833333333:
        return (vec(.98,1.42,16),vec(.98,1.15,-.6),13.4)
    return (vec(4.76,1.29,6.02),vec(4.68,1.,-.35),39)


def elbow(start,end,length,bend):
    d=end-start;mid=(start+end)*.5;axis=d/max(np.linalg.norm(d),1e-10)
    pole=np.asarray(bend,dtype=float);side=pole-np.dot(pole,axis)*axis
    return mid+side/max(np.linalg.norm(side),1e-10)*math.sqrt(max(0,length**2-np.dot(d,d)*.25))


def porter(t,variant):
    k=pose(t,variant);h=k['head'];ch=k['chest'];hips=k['hips'];e=k['ear'];s=k['speed']
    a=Shapes('Postal fox')
    a.oval(hips,(.195,.15,.16),NAVY)
    for j,end in enumerate(k['feet']):
        hip=hips+vec(-.065+.13*j,-.025,-.09+.18*j)
        knee=elbow(hip,end,.277,(1,0,.05))
        a.rod(hip,knee,.069,NAVY,.055);a.rod(knee,end,.052,NAVY,.046)
        a.oval(end+vec(.044,-.022,.008),(.134,.068,.082),(55,40,39))
        a.oval(end+vec(.064,-.056,.01),(.125,.031,.084),DARK)
    a.oval(ch+vec(0,-.06,0),(.224,.285,.183),COAT,angle=-.12-.28*s)
    for k0 in range(3):
        a.oval(ch+vec(.011,.07-k0*.082,.179),(.019,.020,.014),BRASS,sides=8)
    a.rod(ch+vec(-.16,.155,.04),ch+vec(.29,.13,.08),.055,(230,182,85),.026)
    scarf=ch+vec(-.12,.16,0)
    a.face((scarf,scarf+(-.12-.22*s,.045+.06*s,0),scarf+(-.15-.18*s,-.055+.07*s,.015),scarf+(0,-.08,.015)),(232,155,54))
    grip_pads=[]
    for j,hand in enumerate((k['palm'],k['free'])):
        shoulder=ch+vec(-.15+.32*j,.065,.038+.015*j)
        el=elbow(shoulder,hand,.327,(-.4+.56*j,-.7,.6))
        a.rod(shoulder,el,.077,COAT,.067);a.oval(el,(.068,.072,.067),COAT)
        a.rod(el,hand,.062,COAT,.048);a.rod(.16*el+.84*hand,hand,.055,CREAM,.052)
        for sign in (-1,1):
            begin=a.offset
            a.oval(hand+vec(.035*sign,.005,.020),(.040,.057,.042),DARK,sides=10)
            if j==0:grip_pads.append((begin,a.offset))
    head_start=len(a.positions)
    a.oval(h,(.248,.216,.193),FUR,-.09)
    for side in (-1,1):
        tip=h+vec(side*(.18+.035*k['strain']),.29+.085*e,.0)
        low=h+vec(side*.157,.115,-.023)
        a.rod(low,tip,.086,FUR,.012,n=3)
        a.face((low+vec(-.047,.022,.046),low+vec(.047,.024,.046),tip+vec(0,-.028,.023)),(112,58,51))
        cheek=h+vec(.055+side*.112,-.052,.150)
        a.oval(cheek,(.113,.088,.073),CREAM,angle=side*.22)
        eye=h+vec(.051+side*.090,.042,.165)
        squint=.57*k['strain']-.21*e
        a.oval(eye,(.054,.062*(1-squint),.033),(250,236,196))
        a.oval(eye+vec(.012+.013*e,.004+.013*e,.023),(.028,.039*(1-squint),.021),DARK)
        a.oval(eye+vec(.018+.013*e,.019+.013*e,.041),(.009,.01,.006),(255,249,220),sides=8)
        brow=eye+vec(0,.059+.028*e,0)
        a.rod(brow+vec(-.044,-side*.009,.008),brow+vec(.04,side*.012,.008),.012,DARK,.008,n=6)
    a.oval(h+vec(.10,-.014,.225),(.056,.035,.037),DARK,-.14)
    a.oval(h+vec(.084,-.101,.204),(.031+.018*e,.010+.023*e,.011),(82,45,43))
    cap=h+vec(-.016,.17,-.014)
    a.oval(cap,(.207,.073,.158),NAVY,-.11)
    a.oval(cap+vec(.053,-.028,.086),(.203,.022,.112),(36,51,58),-.08)
    a.oval(cap+vec(.04,.016,.133),(.031,.030,.012),BRASS)
    yaw=(-.42*pulse(t,.15,1.09)-.63*pulse(t,1.77,2.31)+.36*ease(t,2.21,2.53)
         -1.58*ease(t,5.12,5.55))
    co,si=math.cos(yaw),math.sin(yaw)
    turn=np.array([[co,0,-si],[0,1,0],[si,0,co]])
    for i in range(head_start,len(a.positions)):
        a.positions[i]=(a.positions[i]-h)@turn+h
        a.normals[i]=a.normals[i]@turn
    result=a.mesh(shadow=True)
    result['grip_pads']=grip_pads
    return result


def parcel(t,variant):
    k=pose(t,variant);b=k['bag'];h=k['handle'];s=k['speed']; g=Shapes('Mail sack')
    # Stitched canvas with a wider, flat resting bottom and a gathered throat.
    sections=[(-.31,.13),(-.275,.237),(-.19,.297),(.01,.291),(.17,.239),(.225,.132),(.251,.098)]
    n=20;angle=np.arange(n)*math.tau/n
    rings=[]
    for y,r in sections:
        rr=r*(1+.067*np.cos(5*angle+1.3*y))
        rings.append(b+np.stack((np.cos(angle)*rr+.12*(y+.22)*s,np.zeros(n)+y,
                                 .73*np.sin(angle)*rr),axis=1))
    for i in range(len(rings)-1):
        for j in range(n):
            c=np.clip(np.array(TEAL)*(1+.065*math.sin(j*2.7)+.036*i),0,255)
            z=(j+1)%n
            g.face((rings[i][j],rings[i+1][j],rings[i+1][z],rings[i][z]),c)
    g.face(rings[-1],(41,72,63));g.face(rings[0][::-1],(62,104,102))
    neck=b+vec(.05*s,.233,0)
    for side in (-1,1):
        anchor=neck+vec(side*.087,0,.02)
        g.rod(anchor,h+vec(side*.035,0,0),.025,(123,77,51),.022,n=8)
    grip_start=g.offset
    g.rod(h+vec(-.037,0,0),h+vec(.037,0,0),.022,(139,88,54),n=10)
    grip_stop=g.offset
    for y in (-.16,.115):
        for j in range(n):
            q=j*math.tau/n;w=(j+1)*math.tau/n;r=.292 if y<0 else .262
            g.rod(b+vec(r*math.cos(q)+.12*(y+.22)*s,y,.73*r*math.sin(q)),
                  b+vec(r*math.cos(w)+.12*(y+.22)*s,y,.73*r*math.sin(w)),.009,(101,170,157),n=5)
    center=b+vec(.025,.004,.219)
    g.box(center,(.215,.138,.014),(240,219,167))
    for dx in (-.105,.105):
        g.rod(center+vec(dx,.063,.009),center+vec(0,-.014,.009),.008,(163,103,68),n=5)
    result=g.mesh(shadow=True)
    result['grip_socket']=(grip_start,grip_stop)
    return result



@lru_cache(maxsize=1)
def landscape():
    distant=Shapes('Dawn valley')
    for row,(z,height,base,tint) in enumerate([(-16,3.85,-.2,(158,162,157)),(-11,2.55,-.20,(129,153,148)),(-8,1.57,-.21,(110,138,130))]):
        xx=np.linspace(-45,45,171)
        profile=height+.55*np.sin(xx*.31+row)+.35*np.sin(xx*.79+row*1.7)+.17*np.sin(xx*1.43)
        for x0,x1,y0,y1 in zip(xx,xx[1:],profile,profile[1:]):
            distant.face([(x0,base,z),(x1,base,z),(x1,y1,z),(x0,y0,z)],tint)
    for i in range(-24,27):
        x=i*1.06+.33*math.sin(3.9*i)
        h=.75+.33*math.sin(i*1.14)
        for j in range(3):
            w=.28-j*.064; low=.05+j*h*.21
            distant.face([(x-w,low,-7.4),(x,low+h*(.57-.08*j),-7.4),(x+w,low,-7.4)],(91,123,113))
    env=Shapes('Station platform and rails')
    env.box((2,-.22,-2.3),(44,.29,9),(110,104,95))
    env.box((3,-.135,.68),(35,.27,2.40),(155,128,103))
    for i in range(-14,21):
        x=i*.88
        env.box((x,.002,.65),(.016,.003,2.28),(122,104,89))
        env.box((x+.43,.009,-.494),(.83,.011,.10),(218,183,117))
    env.box((3,.002,1.05),(35,.003,.012),(132,109,92))
    for z in (-1.76,-2.93):
        env.box((3,.023,z),(38,.094,.075),(68,76,76))
    for i in range(-31,41):
        env.box((i*.51,-.029,-2.34),(.115,.095,1.65),(89,73,68))
    for x in (-5.1,5.95):
        env.box((x,.37,-.46),(1.12,.089,.22),(143,86,59))
        env.box((x,.57,-.57),(1.12,.13,.065),(151,94,65))
        for side in (-.43,.43):
            env.box((x+side,.17,-.48),(.063,.34,.16),(61,78,76))
    # A near-side iron mast is the fixed station landmark in the race view.
    for x in (-6.8,-2.87,3.82,9.5):
        env.box((x,.084,-.62),(.24,.17,.26),NAVY)
        env.rod((x,.14,-.62),(x,2.70,-.62),.060,(66,95,95),.042,n=10)
        for y,r in ((.35,.074),(2.31,.069),(2.56,.077)):
            env.rod((x,y,-.62),(x,y+.052,-.62),r,BRASS,n=10)
        for side in (-1,1):
            env.rod((x,2.29,-.62),(x+.56*side,2.86,-.62),.028,(70,93,93),n=6)
            env.rod((x+.15*side,2.60,-.62),(x+.15*side,2.84,-.62),.015,BRASS,n=6)
    env.box((1.5,2.83,-.64),(20,.12,.24),(58,82,83))
    env.box((1.5,2.93,-1.10),(20,.075,1.40),(92,105,96))
    env.box((1.5,2.86,.17),(20,.10,.07),(177,117,71))
    # Cream clock face with raised metal hands, independent of the train.
    env.rod((-2.85,2.04,-.59),(-2.85,2.04,-.45),.285,NAVY,n=36)
    env.rod((-2.85,2.04,-.45),(-2.85,2.04,-.431),.249,CREAM,n=36)
    for j in range(12):
        a=math.tau*j/12
        env.rod((-2.85+.205*math.cos(a),2.04+.205*math.sin(a),-.417),
                (-2.85+.231*math.cos(a),2.04+.231*math.sin(a),-.417),.008,NAVY,n=5)
    env.rod((-2.85,2.04,-.403),(-2.85,2.21,-.403),.012,NAVY,n=5)
    env.rod((-2.85,2.04,-.39),(-2.99,2.02,-.39),.009,NAVY,n=5)
    # A single stripe runs across both lanes at the station marker. Each
    # performer crosses it independently, so crossing order survives the cut.
    env.box((3.82,.009,.63),(.11,.014,2.05),CREAM)
    for j in range(7):
        y=.35+j*.23
        env.rod((3.82,y,-.62),(3.82,y+.215,-.62),.070,
                COAT if j%2==0 else CREAM,n=12)
    env.rod((3.82,1.97,-.61),(4.35,1.97,-.61),.029,BRASS)
    env.face([(3.86,1.94,-.59),(4.34,1.94,-.59),(4.34,1.67,-.59),(3.86,1.76,-.59)],COAT)
    env.box((4.108,1.845,-.583),(.16,.082,.010),CREAM)
    env.rod((-2.55,1.78,-.19),(-1.99,1.78,-.19),.018,BRASS,n=8)
    env.rod((-2.55,.02,-.19),(-2.55,1.79,-.19),.031,NAVY,n=8)
    return (distant.mesh(),env.mesh())


def train(t):
    f=engine_front(t);a=Shapes('Steam locomotive');light=Shapes('Nose lamp');z=-2.27
    # Tiny caboose and its windows stretch behind the cab, on the same rails.
    for n in range(3):
        cx=f-3.35-2.33*n
        a.box((cx,.91,z),(2.14,.91,.82),(145,76,57))
        a.box((cx,1.42,z),(2.26,.14,.95),(52,73,77))
        a.box((cx,.48,z),(2.15,.12,.87),BRASS)
        for d in (-.75,-.25,.25,.75):
            a.box((cx+d,1.05,z+.418),(.36,.44,.026),(102,159,156))
            a.box((cx+d-.11,1.05,z+.435),(.028,.44,.015),CREAM)
        for dx in (-.73,.73):
            a.rod((cx+dx,.28,z+.28),(cx+dx,.28,z+.44),.23,NAVY,n=18)
    cab=f-1.69
    a.box((f-.91,.54,z),(2.16,.16,.84),NAVY)
    a.box((cab,.97,z),(.74,.81,.76),(76,116,108))
    a.box((cab,1.542,z),(.92,.13,.95),(48,74,73))
    for x in (cab-.30,cab+.31):
        a.box((x,1.34,z+.33),(.060,.36,.072),BRASS)
    a.rod((f-1.36,.94,z),(f-.17,.94,z),.339,(65,104,104),n=24)
    for dx in (-1.18,-.70,-.29):
        a.rod((f+dx,.94,z),(f+dx+.032,.94,z),.345,BRASS,n=24)
    a.rod((f-.19,.94,z),(f-.10,.94,z),.314,(47,69,75),n=24)
    a.rod((f-.38,1.13,z),(f-.38,1.66,z),.10,NAVY,.14)
    a.rod((f-.38,1.62,z),(f-.38,1.72,z),.18,BRASS)
    a.oval((f-.84,1.26,z),(.13,.14,.13),BRASS)
    for k in range(3):
        cx=f-.41-.57*k
        for zz in (z-.33,z+.36):
            a.rod((cx,.337,zz),(cx,.337,zz+.055),.278,NAVY,n=22)
            a.rod((cx,.337,zz+.057),(cx,.337,zz+.072),.221,(147,83,60),n=22)
            for j in range(4):
                rad=j*math.pi/4+(f-.31)/.278
                delta=vec(.18*math.cos(rad),.18*math.sin(rad),0)
                center=vec(cx,.337,zz+.084);a.rod(center-delta,center+delta,.013,BRASS,n=5)
    a.rod((f-1.60,.33,z+.48),(f-.34,.33,z+.48),.029,(212,185,138))
    for dx in (0,-.11,-.22):
        a.rod((f+dx,.46,z+.32),(f+.07+dx,.18,z+.34),.020,BRASS,n=5)
    a.rod((f-.23,1.09,z+.08),(f-.04,1.09,z+.08),.097,BRASS,n=16)
    light.oval((f-.026,1.09,z+.09),(.035,.080,.085),(255,217,136))
    return [a.mesh(),light.mesh()]


def signal(t):
    s=Shapes('Departure semaphore')
    pivot=vec(3.82,2.16,-.53);a=.46-.97*ease(t,1.78,2.09)
    direction=vec(math.cos(a),math.sin(a),0)
    s.rod(pivot,pivot+.48*direction,.041,COAT,.054,n=6)
    s.rod(pivot+.32*direction,pivot+.40*direction,.051,CREAM,n=6)
    # Brass bell on the clock post rocks before the porter turns.
    p=vec(-2.02,1.77,-.18);a=.86*math.sin((t-1.77)*21)*math.exp(-max(0,t-1.77)*2.25) if t>1.77 else 0.
    end=p+vec(.20*math.sin(a),-.20*math.cos(a),0)
    s.rod(p,end,.039,BRASS,.104);s.rod(end,end+vec(0,-.031,0),.124,BRASS,.127)
    s.oval(end+vec(-.03*math.sin(a),-.044,0),(.027,.045,.027),DARK)
    return s.mesh()


def scene(t,variant):
    return [*landscape(),*train(t),signal(t),parcel(t,variant),porter(t,variant)]


def project(point,cam,size):
    eye,aim,fov=cam;f=aim-eye;f=f/np.linalg.norm(f)
    r=np.cross(f,[0,1,0]);r/=np.linalg.norm(r);u=np.cross(r,f)
    p=point-eye;d=p@f
    scale=size[1]/(2*math.tan(math.radians(fov)*.5)*d)
    return [size[0]*.5+scale*(p@r),size[1]*.5-scale*(p@u)]


def render_at(t,variant,size):
    cam=camera(t,variant)
    im=render_frame(scene(t,variant),*cam,size=size,background=(242,201,153),exposure=.89,
                    point_lights=(((-1.7,2.5,2.10),(1.55,.90,.44),1.3),),
                    focus_distance=np.linalg.norm(cam[0]-cam[1])+.07,aperture_px=size[0]*.009)
    ar=np.asarray(im).astype(np.float32); y,x=np.ogrid[-1:1:complex(size[1]),-1:1:complex(size[0])]
    ar*=(1-.08*np.clip((x*x+y*y-.40)/1.5,0,1))[...,None]
    return Image.fromarray(np.uint8(np.clip(ar,0,255)))


def audio(dest):
    sr=48000;seconds=FRAMES/FPS;time=np.arange(round(sr*seconds))/sr
    rng=np.random.default_rng(27315);mix=np.zeros((len(time),2))
    def hit(at,dur,freq,gain,kind,pan=0):
        start=round(at*sr); end=min(len(time),start+round(dur*sr))
        tt=np.arange(end-start)/sr
        if not len(tt):return
        if kind=='bell':
            sig=sum(amp*np.sin(2*np.pi*freq*ratio*tt)*np.exp(-tt*dec)
                    for ratio,amp,dec in [(1,1,4.6),(2.71,.39,6.7),(4.13,.18,11.5)])
        elif kind=='step':
            sig=(.48*np.sin(2*np.pi*(freq*tt+1.6*(1-np.exp(-25*tt))))+
                 .36*rng.normal(size=len(tt))*np.exp(-tt*27))*np.exp(-tt*29)
        elif kind=='air':
            sig=np.convolve(rng.normal(size=len(tt)),np.ones(11)/11,mode='same')*np.sin(np.pi*np.arange(len(tt))/len(tt))**2
        else:
            sig=(np.sin(2*np.pi*freq*tt)+.23*np.sin(4*np.pi*freq*tt)+.10*np.sin(6*np.pi*freq*tt))*np.exp(-4*tt/dur)
        env=np.minimum(1,tt/.008)*np.minimum(1,(len(tt)/sr-tt)/.018)
        mix[start:end]+=sig[:,None]*env[:,None]*gain*np.sqrt([(.5-.5*pan),(.5+.5*pan)])
    # Original waltz that loses a beat to the platform bell and leaves in double time.
    for i,(midi,at) in enumerate([(43,.07),(55,.37),(62,.66),(58,.97),(46,1.23),(53,1.51),
                                   (59,2.25),(62,2.50),(45,2.74),(52,2.94),(57,3.08)]):
        hit(at,.34,440*2**((midi-69)/12),.14,'note',-.18)
    for a in (1.78,2.01): hit(a,.92,888,.23,'bell',-.31)
    for a in (.48,.78,1.12,1.44):hit(a,.17,64,.17,'step',-.26)
    hit(.52,.55,0,.12,'air',-.48);hit(3.02,.40,0,.22,'air',-.42)
    for i,a in enumerate(np.arange(3.16,5.80,.168)):
        hit(a,.13,76+(i%2)*16,.15,'step',np.clip((a-4.4)/2,-.7,.7))
        if i%2==0: hit(a,.24,440*2**(([62,65,69,72,74][(i//2)%5]-69)/12),.14,'note')
    for a in np.arange(1.90,6,.31):hit(a,.19,0,.14,'air',.46)
    hit(5.64,.34,176,.18,'note',.30);hit(5.80,.19,352,.12,'bell',.38)
    mix*=.86/max(.86,np.max(np.abs(mix)))
    with wave.open(str(dest),'wb') as w:
        w.setnchannels(2);w.setsampwidth(2);w.setframerate(sr);w.writeframes((mix*32767).astype('<i2').tobytes())


def encode(folder,wav,movie):
    pending=movie.with_name(movie.stem+'.pending.mp4')
    subprocess.run(['ffmpeg','-v','error','-y','-framerate',str(FPS),'-i',str(folder/'%03d.jpg'),
          '-i',str(wav),'-map','0:v:0','-map','1:a:0',*SRGB_VIDEO_ARGS,
          '-c:v','libx264','-crf','17','-preset','veryfast','-pix_fmt','yuv420p',
          '-c:a','aac','-b:a','160k','-movflags','+faststart',str(pending)],check=True)
    pending.replace(movie)


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def frame_job(job):
    i,variant,size,folder=job
    p=folder/f'{i:03}.jpg'
    proof=p.with_suffix('.sha256')
    if p.is_file() and proof.exists() and digest(p)==proof.read_text('ascii'): return
    temp=p.with_suffix('.tmp')
    render_at(i/FPS,variant,size).save(temp,'JPEG',quality=96,subsampling=0)
    temp.replace(p);proof.write_text(digest(p),'ascii')


def movies(out,workers):
    for n in ('qa','audio','renders','source'): (out/n).mkdir(parents=True,exist_ok=True)
    wav=out/'audio/platform-bell.wav';audio(wav)
    size=(512,288)
    sources=[Path(__file__),ROOT/'tools/costume_preview_raster.py',ROOT/'tools/media_color.py',ROOT/'tools/screen_motion.py']
    ident=hashlib.sha256(''.join(digest(p) for p in sources).encode()).hexdigest()[:12]
    for variant in ('staged','flat'):
        folder=out/'qa'/f'{variant}-{ident}';folder.mkdir(exist_ok=True)
        with ProcessPoolExecutor(workers) as pool:
            for i,_ in enumerate(pool.map(frame_job,((i,variant,size,folder) for i in range(FRAMES)))):
                if i%48==47: print(f'{variant}: {i+1}/{FRAMES}',flush=True)
        encode(folder,wav,out/'renders'/('last-post.mp4' if variant=='staged' else 'constant-speed.mp4'))
        if variant=='staged':
            for t,stem in ((2.12,'portrait'),(4.20,'platform')):
                i=round(t*FPS)
                render_at(i/FPS,variant,(1280,720)).save(out/'qa'/f'{stem}-{i}.png',optimize=True)
    import shutil
    p=out/'source/station_sprint.py'
    if Path(__file__).resolve()!=p.resolve():shutil.copyfile(__file__,p)


def masks(t,variant,size=(160,90)):
    meshes=scene(t,variant);cam=camera(t,variant)
    # Keep occlusion from train and station in the same camera. Evaluate actual
    # visible (near opaque) pixels; designate the engine front lamp as pace.
    marker=Shapes('Mast pin')
    marker.rod((3.82,.14,-.62),(3.82,2.68,-.62),.068,(255,255,255),.051,n=8)
    rows=[]
    for mesh in [*meshes,marker.mesh()]:
        name=mesh['name']
        c={'Postal fox':(250,0,0),'Nose lamp':(0,250,0),'Mast pin':(0,0,250),'Mail sack':(250,250,0)}.get(name,(8,8,8))
        if name=='Steam locomotive':
            c=np.broadcast_to(c,(len(mesh['triangles']),3)).copy()
            xyz=mesh['positions'][mesh['triangles']].mean(axis=1)
            c[(np.abs(xyz[:,0]-(engine_front(t)-.38))<.19)&
              (xyz[:,1]>1.61)&(xyz[:,1]<1.74)]=(240,0,240)
        rows.append(dict(positions=mesh['positions'],triangles=mesh['triangles'],color=c))
    im=np.asarray(render_frame(rows,*cam,size=size,lighting='flat',background=(8,8,8)))
    rr,gg,bb=(im[...,i].astype(int) for i in range(3))
    def xmean(m):
        y,x=np.where(m)
        return float(x.mean()/size[0]) if len(x) else None
    bag_mask=(rr>130)&(gg>130)&(bb<20)
    nose=xmean((gg>130)&(rr<20))
    if nose is None:
        # The passing fox covers the lamp for one frame. The chimney crown
        # remains visible; use the fixed offset on the same rigid locomotive.
        chimney=xmean((rr>130)&(bb>130))
        if chimney is not None:
            f=engine_front(t)
            nx=project(vec(f-.026,1.09,-2.18),cam,size)[0]
            cx=project(vec(f-.38,1.67,-2.27),cam,size)[0]
            nose=chimney+(nx-cx)/size[0]
    return (xmean((rr>130)&(gg<20)&(bb<20)),nose,xmean((bb>130)&(rr<20)),int(bag_mask.sum()))


def motion_report(out):
    (out/'qa').mkdir(parents=True,exist_ok=True)
    rows={}
    for variant in ('staged','flat'):
        samples=[]
        # The exit belongs to the continuous race shot, before the cut back
        # to the courier already waiting beyond the shared marker.
        for i in range(72,116):
            t=i/FPS;x,pace,mark,_=masks(t,variant)
            samples.append([t,x,pace,mark,float(movement(t,variant))])
        measures=chase_measurements(samples,launch_time=3.09,body_width=.51)
        # The fox rocks back slightly before launch. Bound the size of that
        # preload rather than rejecting an intentional reverse anticipation.
        passed=bool(measures['preload_body_widths'] < .25 and measures['peak_body_widths_s'] > 5 and
                    (measures['screen_widths_s_vs_landmark'] or 0) > .38 and
                    measures['crossed_pace_in_view'] and measures['exited_after_motion'])
        rows[variant]={'passed':passed,'measurements':measures,'samples':samples}
    rows['scope']='Case thresholds implement this specific race, fixed mast and train nose. Unlabelled shots and other performance tempos require different criteria. Alternate whole-film cuts are in renders/.'
    (out/'qa/sprint.json').write_text(json.dumps(rows,indent=2,allow_nan=False),'utf8')
    if rows['flat']['passed'] or not rows['staged']['passed']:raise ValueError(str([rows[k]['measurements'] for k in ('flat','staged')]))


if __name__=='__main__':
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument('action',choices=('render','motion'))
    cli.add_argument('--out',type=Path,default=OUT)
    cli.add_argument('--workers',type=int,choices=range(1,9),default=4)
    opts=cli.parse_args()
    if opts.action=='render':
        from tools.review_gate import validate
        errors=validate(opts.out/'project.json',stage='plan')
        if errors:cli.error('Prepare the station workspace via station_review.py plan: '+str(errors))
        movies(opts.out,opts.workers)
    else:motion_report(opts.out)
