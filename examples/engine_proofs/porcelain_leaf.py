"""A silent studio macro shot. Dimensions are in mm; height and lighting stay editable."""
import argparse
from functools import lru_cache
import hashlib
import json
import math
from pathlib import Path
import shutil
import subprocess
import sys
import time

import numpy as np
from PIL import Image

ROOT = next(p for p in Path(__file__).resolve().parents if (p / 'tools/media_color.py').is_file())
sys.path.insert(0, str(ROOT))
from tools.costume_gltf import _Writer, _verify
from tools.costume_preview_raster import _specular
from tools.media_color import SRGB_VIDEO_ARGS

FPS, FRAMES, SIZE = 24, 120, (512, 288)
HALF_WIDTH, HALF_DEPTH, CORNER, THICKNESS = 62., 33., 7.5, 2.65
ANGLE = math.radians(9.)
COS, SIN = math.cos(ANGLE), math.sin(ANGLE)
ELEVATION = math.radians(53.)
INCLINE, RISE = math.cos(ELEVATION), math.sin(ELEVATION)
# Linear base colour and roughness feed both the editable glTF and the film.
GLAZE = {'name':'Milk porcelain glaze', 'pbrMetallicRoughness': {
    'baseColorFactor':[.93,.91,.875,1.], 'metallicFactor':0., 'roughnessFactor':.29}}
# Light travels from the upper left of the image, leaving the cast's shadow on the opposite face.
RAKE = np.array([-.57,.805,.166])
RAKE /= np.linalg.norm(RAKE)


def smooth(x):
    u = np.clip(x, 0, 1)
    return u*u*(3-2*u)


def distance_to_edge(x, y):
    a = abs(x) - (HALF_WIDTH-CORNER)
    b = abs(y) - (HALF_DEPTH-CORNER)
    return np.hypot(np.maximum(a, 0), np.maximum(b, 0)) + np.minimum(np.maximum(a,b),0) - CORNER


def surface(x, y, flat=False):
    """One continuous, unpainted porcelain surface, including the cast margin and relief."""
    inside = -distance_to_edge(x,y)
    base = THICKNESS - .63*(1-smooth(inside/1.35))
    if flat:
        return base
    # The blade tapers asymmetrically; each raised rib branches from the same central ridge.
    t = np.clip((x+39)/82, 0, 1)
    middle = .075*x + 2.8*np.sin(2.6*t-.3)-1.6
    v = y-middle
    side = np.where(v>=0, 1., -1.)
    blade_width = np.power(np.maximum(np.sin(np.pi*t),0), .84)
    width = blade_width * (17.6 - 3.4*t) * (1+.075*side*np.cos(3.5*t))
    width += .52*blade_width*np.cos(2*np.pi*(t*13 + side*.18))
    dist = width-abs(v)
    blade = smooth(dist/.85)*smooth((x+40)/1.4)*smooth((44-x)/1.5)
    relative = np.minimum(abs(v)/np.maximum(width,.1),1)
    h = blade * (.28 + .55*(1-relative**1.4)*blade_width)
    h += .58*np.exp(-((v/np.maximum(.28,1.05-.58*t))**2))*smooth((x+50)/2.2)*smooth((44-x)/3.)
    h += .12*np.exp(-((dist-.55)/.40)**2)*blade
    for index in range(7):
        origin = .07 + .116*index + np.where(side<0,.024,0)
        branch = (t-origin-.026*relative**2) - (.075+.065*(1-origin))*relative
        width_t = .0048-.0015*t
        h += blade*.39*(1-relative*.67)*np.exp(-(branch/width_t)**2)*smooth(relative/.09)
        for fork in (.43,.70):
            offset = np.maximum(relative-fork, 0)
            h += blade*.125*np.exp(-((branch-.092*offset)/(width_t*.65))**2)*smooth(offset/.12)
    return base+h


def field_noise(x, y, step):
    """Continuous value noise anchored to the object, identical at any render size."""
    x=x/step; y=y/step
    i=np.floor(x); j=np.floor(y)
    a=smooth(x-i); b=smooth(y-j)
    def value(u,v):
        h=np.sin(u*127.1+v*311.7)*43758.5453
        return h-np.floor(h)
    return (1-b)*((1-a)*value(i,j)+a*value(i+1,j))+b*((1-a)*value(i,j+1)+a*value(i+1,j+1))-.5


def raking_visibility(x, y, height, flat):
    # The same top surface is marched towards the key. The penumbra widens with distance.
    # Evaluate it on a reusable sample grid to keep the native-resolution pass affordable.
    xs=np.linspace(-HALF_WIDTH-2,HALF_WIDTH+2,697,dtype=np.float32)
    ys=np.linspace(-HALF_DEPTH-2,HALF_DEPTH+2,387,dtype=np.float32)
    gx,gy=np.meshgrid(xs,ys)
    sheet=np.where(distance_to_edge(gx,gy)<0,surface(gx,gy,flat),0)
    occluded=np.zeros_like(x)
    xy=RAKE[:2]/np.linalg.norm(RAKE[:2])
    slope=RAKE[2]/np.linalg.norm(RAKE[:2])
    for distance in (.28,.49,.76,1.12,1.62,2.30,3.24,4.60,6.60,9.00):
        qx=np.clip((x+distance*xy[0]-xs[0])/(xs[1]-xs[0]),0,len(xs)-1.001)
        qy=np.clip((y+distance*xy[1]-ys[0])/(ys[1]-ys[0]),0,len(ys)-1.001)
        ix=qx.astype(np.intp); iy=qy.astype(np.intp)
        fx=qx-ix;fy=qy-iy
        hit=((1-fy)*((1-fx)*sheet[iy,ix]+fx*sheet[iy,ix+1])+
             fy*((1-fx)*sheet[iy+1,ix]+fx*sheet[iy+1,ix+1]))
        horizon=hit-height-distance*slope
        occluded=np.maximum(occluded,smooth(horizon/(.065+distance*.052)))
    return 1-.82*occluded


@lru_cache(maxsize=6)
def setup(size, flat=False):
    w,h=size
    pixel=156/w
    col,row=np.meshgrid(np.arange(w,dtype=np.float32)+.5,np.arange(h,dtype=np.float32)+.5)
    u=(col-w*.497)*pixel
    sy=(h*.51-row)*pixel
    def at(z):
        v=(sy-z*INCLINE)/RISE
        return u*COS+v*SIN, -u*SIN+v*COS
    x0,y0=at(0)
    base_d=distance_to_edge(x0,y0)
    x,y=at(THICKNESS)
    for _ in range(2):
        x,y=at(surface(x,y,flat))
    height=surface(x,y,flat)
    drow,dcol=np.gradient(height)  # Image-space slopes to local millimetres, beneath the fixed camera.
    dv=-drow*RISE/pixel
    du=dcol/pixel
    zx=du*COS+dv*SIN
    zy=-du*SIN+dv*COS
    zfactor=1/np.sqrt(1+zx*zx+zy*zy)
    nx,ny,nz=-zx*zfactor,-zy*zfactor,zfactor
    top=smooth(.5-distance_to_edge(x,y)/pixel)
    body=np.maximum(top,smooth(.5-base_d/pixel))
    # A fine brushed nap and broad folds, anchored on the cloth plane in millimetres.
    phase=(x0*.68+y0*.73)
    fine=field_noise(x0,y0,.48)+.62*field_noise(x0,y0,1.18)
    folds=(.018*np.exp(-((phase-53)/6.1)**2)-.012*np.exp(-((phase-45)/4.5)**2)
           +.013*np.exp(-((phase+55)/8.3)**2)-.008*np.exp(-((phase+65)/6.2)**2))
    nap=.025+folds+.012*fine+.009*field_noise(x0,y0,10.)
    nap*=.56+.44*smooth((base_d+1.4)/4.5)
    nap*=.60+.40*smooth((distance_to_edge(x0+1.1,y0+1.55)+1.1)/3.6)
    fiber=np.sin(phase*13.6+1.6*field_noise(x0,y0,2.3))*.0015
    fabric=np.stack([nap*.77+fiber,nap*.88+fiber,nap*1.11+fiber],axis=-1)
    glaze=.004*field_noise(x,y,.68)+.003*field_noise(x,y,2.1)
    visibility=raking_visibility(x,y,height,flat)
    return x,y,top,body,fabric,glaze,nx,ny,nz,visibility



def beam(frame, fixed=False):
    p=smooth((float(frame)-10)/99)
    return 0. if fixed else -94+188*p


def render(frame, size=SIZE, *, flat=False, fixed_light=False, material=None):
    size=tuple(size)
    working=(size[0]*2,size[1]*2) if size[0]<800 else size
    x,y,top,body,fabric,grain,nx,ny,nz,visibility=setup(working,flat)
    pbr=(GLAZE if material is None else material)['pbrMetallicRoughness']
    albedo=np.asarray(pbr['baseColorFactor'][:3])
    metal=pbr['metallicFactor']
    roughness=pbr['roughnessFactor']
    # Dielectric F0 = .04 is the glTF metallic/roughness default; metallic bodies carry
    # no diffuse component. The material is shared, while this studio rig is shot-specific.
    f0=.04*(1-metal)+albedo*metal
    center=beam(frame,fixed_light)
    strip=x+.24*y-center
    spot=.78*np.exp(-.5*(strip/17.8)**2)+.22*np.exp(-.5*(strip/28.)**2)
    spot*=np.exp(-.5*((y-2)/43.)**2)
    # A large overhead diffuser makes the unloaded body milky even off the moving key.
    # The base colour stays constant. Light and self-shadow provide the motif's contrast.
    fill=.61+.050*(nz-.9)+.025*np.clip(y/38,-1,1)+grain
    key=np.maximum(0,RAKE[0]*nx+RAKE[1]*ny+RAKE[2]*nz)
    diffuse=(fill + spot*1.75*key*visibility)[:,:,None]*np.array([.974,1.,1.065])
    outgoing=np.array([-SIN*INCLINE,-COS*INCLINE,RISE])
    half=RAKE+outgoing;half/=np.linalg.norm(half)
    nh=np.maximum(0,nx*half[0]+ny*half[1]+nz*half[2])
    key_spec=_specular(nh,roughness,32)*key*visibility*spot
    # The reflected overhead softbox is strongest near the rounded lip.
    soft_nh=np.clip(.20*nx+.10*ny+.9747*nz,0,1)
    soft_spec=_specular(soft_nh,roughness,32)
    top_rgb=albedo*(1-metal)*diffuse + f0*(.32*soft_spec+3.4*key_spec)[:,:,None]
    side_rgb=albedo*(1-metal)*((.32+.075*spot+.035*np.clip(y/32,-1,1))[:,:,None])*[1.025,1.,1.025]
    side_rgb+=f0*(.35+.20*spot)[:,:,None]
    linear=fabric*(1-body[:,:,None])+side_rgb*(body-top)[:,:,None]+top_rgb*top[:,:,None]
    linear=np.where(linear>.78,.78+.22*(1-np.exp(-np.maximum(linear-.78,0)/.22)),linear)
    display=np.where(linear<=.0031308,12.92*linear,1.055*np.maximum(linear,0)**(1/2.4)-.055)
    image=Image.fromarray(np.round(255*np.clip(display,0,1)).astype('uint8'))
    return image if working==size else image.resize(size,Image.Resampling.LANCZOS)


def export_mesh(path, material=None):
    """A one-piece, closed, Y-up relief at its actual scale, with its editable PBR glaze."""
    cols,rows=521,275
    ys=np.linspace(-HALF_DEPTH,HALF_DEPTH,rows)
    off=np.maximum(abs(ys)-(HALF_DEPTH-CORNER),0)
    extent=HALF_WIDTH-CORNER+np.sqrt(np.maximum(0,CORNER**2-off**2))
    x=np.linspace(-1,1,cols)[None,:]*extent[:,None]
    y=np.broadcast_to(ys[:,None],x.shape)
    grid=np.arange(rows*cols,dtype=np.uint32).reshape(rows,cols)
    a,b,c,d=grid[:-1,:-1],grid[:-1,1:],grid[1:,:-1],grid[1:,1:]
    faces=np.stack([np.stack([a,b,c],-1),np.stack([b,d,c],-1)],-2).reshape(-1,3)
    per=np.concatenate([grid[0],grid[1:,-1],grid[-1,-2::-1],grid[-2:0:-1,0]])
    coords=np.column_stack([x.ravel(),surface(x,y).ravel(),-y.ravel()])
    lower=coords[per].copy();lower[:,1]=0
    ids=np.arange(len(per),dtype=np.uint32)+len(coords); nxt=np.roll(ids,-1)
    faces=np.concatenate([faces,np.column_stack([per,ids,np.roll(per,-1)]),
                          np.column_stack([np.roll(per,-1),ids,nxt]),
                          np.column_stack([nxt,ids,np.full(len(per),len(coords)+len(per))])])
    coords=np.concatenate([coords,lower,[[0.,0.,0.]]])*.001
    tri=coords[faces]; norm=np.cross(tri[:,1]-tri[:,0],tri[:,2]-tri[:,0])
    normals=np.zeros_like(coords)
    for k in range(3): np.add.at(normals,faces[:,k],norm)
    normals/=np.maximum(np.linalg.norm(normals,axis=1,keepdims=True),1e-14)
    w=_Writer()
    mat=w.add('materials',GLAZE if material is None else material)
    attrs={'POSITION':w.accessor(coords.astype('<f4'),bounds=True,target=34962),
           'NORMAL':w.accessor(normals.astype('<f4'),target=34962)}
    prim={'attributes':attrs,'indices':w.accessor(faces.ravel().astype('<u4'),target=34963),'material':mat}
    w.node('Cast porcelain / leaf relief',mesh=w.add('meshes',{'name':'Carved face, bevel and foot','primitives':[prim]}))
    with path.open('wb') as out:w.serialize(out)
    _verify(path)
    return len(coords),len(faces)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def evidence(directory):
    """Read the relief response at fixed world locations in matched renders."""
    sample=list(range(0,120,3));w,h=384,216
    x,y,*_=setup((w,h))
    masks=[(abs(x-center)<6)&(abs(y-.075*x)<10) for center in (-23,0,23)]
    def amplitude(f,flat=False,fixed=False):
        img=np.asarray(render(f,(w,h),flat=flat,fixed_light=fixed),float)
        control=np.asarray(render(f,(w,h),flat=True,fixed_light=fixed),float)
        delta=img.mean(-1)-control.mean(-1)
        return [float(np.sqrt(np.mean(delta[mask]**2))) for mask in masks]
    def score(flat=False,fixed=False):
        values=np.array([amplitude(f,flat,fixed) for f in sample])
        peaks=[sample[i] for i in np.argmax(values,axis=0)]
        return {'peak_frames':peaks,'rms_peak_8bit':values.max(axis=0).round(2).tolist(),
                'endpoint_rms_8bit':values[[0,-1]].round(2).tolist(),
                'sequential_reveal':bool(peaks[0]+3<peaks[1]<peaks[2]-3 and
                       np.min(values.max(axis=0)-np.max(values[[0,-1]],axis=0))>4)}
    checks={'method':'Pixel RMS vs matched flat porcelain in three stationary world regions, 8 Hz.',
            'swept_relief':score(),'flat_tile':score(flat=True),'static_light':score(fixed=True)}
    (directory/'light-controls.json').write_text(json.dumps(checks,indent=2)+'\n',encoding='utf8')
    return checks


def build(directory, blocking):
    directory.mkdir(parents=True,exist_ok=True)
    if blocking:
        for f in (4,40,61,81,116):render(f).save(directory/f'frame-{f}.jpg',quality=94)
        print(evidence(directory));return
    movie=directory/'cut.mp4'
    if movie.exists():raise FileExistsError(f'Preserve the first complete film: {movie}')
    start=time.perf_counter()
    source=directory/'source.py';shutil.copyfile(__file__,source)
    with subprocess.Popen(['ffmpeg','-nostdin','-hide_banner','-loglevel','error','-f','rawvideo',
            '-pix_fmt','rgb24','-s','512x288','-r',str(FPS),'-i','pipe:0','-an',*SRGB_VIDEO_ARGS,
            '-c:v','libx264','-threads','2','-preset','fast','-crf','15','-pix_fmt','yuv420p',
            '-movflags','+faststart','-y',str(directory/'encoding.mp4')],stdin=subprocess.PIPE) as proc:
        for f in range(FRAMES):proc.stdin.write(render(f).tobytes())
        proc.stdin.close()
        if proc.wait():raise RuntimeError('Video encoder failed')
    (directory/'encoding.mp4').replace(movie)
    native=directory/'native.png';render(62,(1024,576)).save(native)
    mesh=directory/'porcelain.glb';verts,tris=export_mesh(mesh)
    subprocess.run(['ffmpeg','-v','error','-xerror','-i',str(movie),'-f','null','-'],check=True)
    streams=json.loads(subprocess.check_output(['ffprobe','-v','error','-show_streams','-of','json',str(movie)]))['streams']
    assert len(streams)==1 and streams[0]['codec_type']=='video' and int(streams[0]['nb_frames'])==FRAMES
    controls=evidence(directory)
    assert controls['swept_relief']['sequential_reveal'] and not controls['flat_tile']['sequential_reveal'] and not controls['static_light']['sequential_reveal']
    stage={'fps':FPS,'frames':FRAMES,'preview':SIZE,'native_frame':62,'camera_cut_frames':[0],
           'source_sha256':digest(source),'native_sha256':digest(native),'cut_sha256':digest(movie),
           'mesh_sha256':digest(mesh),'mesh_vertices':verts,'mesh_triangles':tris,
           'duration_s':FRAMES/FPS,'audio_streams':0,'wall_time_s':round(time.perf_counter()-start,2)}
    (directory/'stage.json').write_text(json.dumps(stage,indent=2)+'\n',encoding='utf8')
    print(stage)


if __name__=='__main__':
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('action',choices=['block','render'])
    ap.add_argument('--out',type=Path,required=True)
    args=ap.parse_args()
    build(args.out,args.action=='block')
