"""A nonverbal timing study staged on Dota's Radiant secret-shop map instance.

Run world_assets.py once to prepare its private map imports, then this file
with --out pointing to the new trial. Source models and textures stay local.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import wave

for name in ('OPENBLAS_NUM_THREADS', 'OMP_NUM_THREADS', 'MKL_NUM_THREADS'):
    os.environ[name] = '1'
import numpy as np
from PIL import Image

ROOT = next(p for p in Path(__file__).resolve().parents
            if (p/'PROJECT_GUIDE.md').is_file() and (p/'tools').is_dir())
sys.path.insert(0, str(ROOT))
from examples.engine_proofs import world_assets as world
from tools.costume_contact_mesh import Rig
from tools.costume_contact_pose import CostumeContact, _rotation, _aim, _unit
from tools.costume_preview_raster import render_frame
from tools.media_color import SRGB_VIDEO_ARGS
from tools.world_preflight import select_assets

FPS, FRAMES = 24, 162
SIZE = (512, 288)
RIGHT = np.array([.8, 0, -.6])
UP = np.array([0., 1., 0.])
FRONT = np.array([.6, 0, .8])
BASIS = np.column_stack((RIGHT, UP, FRONT))
MARK = world.HERO_MARK.copy()
STAGING_OFFSET = -2.55*RIGHT + 5.6*FRONT
WORLD = ROOT / 'out/quality-transfer/world'
OUT = ROOT / 'out/shop-crossing'
CART_SOURCE = 'models/creeps/lane_creeps/creep_bad_siege/creep_bad_siege.vmdl_c'
CART = Path(CART_SOURCE.replace('/','_')).with_suffix('.glb').name
CART_SCALE = .80/.84
CUTS = (0,14,119)


def ease(f, a, b):
    u = np.clip((f-a)/(b-a), 0, 1)
    return float(u*u*(3-2*u))


def place(x, y, z):
    return MARK + STAGING_OFFSET + BASIS @ [x, y, z]


def travel(f):
    """A braking curve with an actual dead stop, followed by a cautious restart."""
    approach = np.clip((f+6)/38, 0, 1)
    creep = ease(f, 80, 111)
    dash = ease(f, 99, 151)
    return -6.55 + 3.90*(1-(1-approach)**1.55) + 1.05*creep + 7.0*dash


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def basis_along(direction, across):
    d = _unit(np.asarray(direction, float))
    a = _unit(across - d*(np.asarray(across)@d))
    return np.column_stack((d,a,np.cross(d,a)))


class Actors:
    def __init__(self, models, cart_path, cart_scale):
        self.hero = CostumeContact(models)
        self.cart = Rig.from_gltf(cart_path)
        self.cart_scale = cart_scale
        self.cart_clip = 'creep_bad_siege_run'
        self.period = self.cart.duration(self.cart_clip)
        self.siege_turn = _rotation([0, 1, 0], math.pi/2)
        self.neutral = self.hero.rig.world(self.hero.stance)
        self.bones = self.hero.index
        def r(n):
            return self.neutral[self.bones[n],:3,3]
        self.palm = basis_along((r('ring_0_R')+r('index_0_R'))/2-r('wrist_R'),
                                r('index_0_R')-r('ring_0_R'))

    def hero_pose(self, f, ground):
        c=self.hero
        l=c.stance.copy()
        raw=lambda coord: np.asarray(coord)@c.align/c.scale+c.origin
        yaw=lambda angle: _rotation([0,1,0],math.radians(angle))
        turn = ease(f,54,77)
        double_take = ease(f,130,135)*(1-ease(f,135,140))
        surprise = ease(f,140,150)
        rebound = ease(f,149,156)
        stop = ease(f,13,27)
        pride = ease(f,45,61)
        body_turn=-43 + 48*turn + 26*ease(f,143,153)
        head_turn=-17+12*ease(f,51,67)+21*double_take+54*surprise-7*rebound
        c._rotate(l,'spine1',c.align.T@yaw(body_turn*.36)@c.align)
        c._rotate(l,'spine2',c.align.T@yaw(body_turn*.40)@c.align)
        chest_pitch=math.radians(-6*pride+3*double_take+12*surprise-4*rebound)
        c._rotate(l,'spine3',c.align.T@yaw(body_turn*.24)@_rotation([1,0,0],chest_pitch)@c.align)
        chin = -8*pride+8*double_take+19*surprise-7*rebound
        c._rotate(l,'neck1',c.align.T@yaw(head_turn*.4)@c.align)
        c._rotate(l,'head',c.align.T@yaw(head_turn*.6)@_rotation([1,0,0],math.radians(chin))@c.align)
        # Shape the salute from a hanging wrist via a bent elbow. Orient digits
        # in the hand's anatomical plane and keep the far palm raised on the gag.
        start = (self.neutral[self.bones['wrist_R'],:3,3]-c.origin)@c.align.T*c.scale
        dest=np.array([-.65,1.60,.22])
        wrist=start*(1-stop)+dest*stop
        wrist += np.array([-.02,.12,.03])*math.sin(stop*math.pi)
        wrist += np.array([.035,.04,-.015])*surprise
        c._ik(l,('bicep_R','elbow_R','wrist_R'),raw(wrist),raw([-.83,1.06,-.16]))
        w=c.rig.world(l);idx=self.bones['wrist_R']
        orientation = basis_along(c.align.T@[-.10,.99,.03],c.align.T@[.45,.04,-.89])
        initial=self.neutral[idx,:3,:3]
        rel=(orientation@self.palm.T@initial)@np.linalg.inv(w[idx,:3,:3])
        # Axis/angle blending keeps the palm turning continuously throughout the lift.
        from tools.costume_contact_pose import _partial_turn
        c._rotate(l,'wrist_R',_partial_turn(rel,stop,c.align.T@[0,0,1]))
        for digit,spread in [('index',.17),('ring',-.12),('thumb',.76)]:
            for i in (0,1):
                w=c.rig.world(l)
                joint=f'{digit}_{i}_R'
                delta=w[self.bones[f'{digit}_{i+1}_R'],:3,3]-w[self.bones[joint],:3,3]
                direction=orientation@np.array([1,spread,.08])
                c._rotate(l,joint,_aim(delta,direction,stop*.92))
        # Free hand settles on the belt for the self-satisfied turn.
        left=c.rig.world(l)[self.bones['wrist_L'],:3,3]
        c._ik(l,('bicep_L','elbow_L','wrist_L'),
              left*(1-pride)+raw([.31,1.00,.23])*pride,raw([.88,1.23,-.12]))
        w=c.rig.world(l)
        result=[]
        for key,part in c.rig.parts.items():
            pos,norm=c.rig.skin(c.hand if key=='hands' else part,w)
            mat=BASIS@c.align
            result.append(dict(name=key,positions=(pos-c.origin)@mat.T*c.scale+ground,
                               normals=norm@mat.T,triangles=part.faces,texture=part.texture,
                               uv=part.uv,cast_shadow=True,**part.surface))
        return result

    def cart_pose(self,f,ground):
        x=travel(f)
        progress=(x-travel(0))
        w=self.cart.world(self.cart.local(self.cart_clip,(.26+progress*.43)%self.period))
        part=self.cart.parts['body'];pos,norm=self.cart.skin(part,w)
        rotation=BASIS@self.siege_turn
        # Use the admiral's canonical unit conversion for both game imports.
        vertices=pos@rotation.T*(self.hero.scale*self.cart_scale)
        # Native suspension bobs in the gait. Keep the lowest contact on the route.
        vertices[:,1]-=vertices[:,1].min()
        return [dict(name='siege',positions=vertices+ground,normals=norm@rotation.T,
                    texture=part.texture,uv=part.uv,triangles=part.faces,
                    cast_shadow=True,**part.surface)]


def original_trees(site,world_dir,out):
    entities=world_dir/'entities/maps/dota/entities/default_ents.vents'
    tree_list=[]
    conv=np.eye(3)[[1,2,0]]
    shop=np.array(site['source_instance_3x4'])
    rotation=conv@shop[:,:3]@conv.T
    origin=conv@shop[:,3]*.0254
    models={}
    receipts=[]
    for entry in re.split(r'====\d+====',entities.read_text('utf8')):
        if '"ent_dota_tree"' not in entry:
            continue
        def vector(key):
            value=re.search(r'(?m)^'+key+r'\s+\[([^\]]+)\]',entry)
            return np.fromstring(value.group(1),sep=',')
        loc=(conv@vector('origin')*.0254-origin)@rotation
        local=(loc-MARK)@BASIS
        if not (-49<local[2]<-.5 and abs(local[0])<23-.30*local[2]):
            continue
        source=re.search(r'(?m)^model\s+resource_name:"([^"]+)"',entry).group(1)+'_c'
        if source not in models:
            p=out/'assets/trees'/Path(source).with_suffix('.glb')
            if not p.exists():
                p=world.extract(Path(world.paths.GAME)/'pak01_dir.vpk',source,out/'assets/trees','glb')
            models[source]=world.material_meshes(p)
            receipts.append({'source':source,'path':str(p.relative_to(out)),'sha256':sha(p)})
        angles=vector('angles'); scale=vector('scales')
        # Positive Source yaw turns +X toward +Y, corresponding to +Z toward +X.
        turn=rotation.T@_rotation([0,1,0],math.radians(angles[1]))@np.diag(conv@scale)
        for m in models[source]:
            tree_list.append(dict(m,positions=m['positions']@turn.T+loc,
                                  normals=m['normals']@np.linalg.inv(turn),cast_shadow=False))
    return tree_list,receipts


class Scene:
    def __init__(self, world_dir=WORLD, models=None, out=OUT):
        self.out=Path(out)
        self.models=Path(models) if models else ROOT/'_game/models/render'
        self.world_dir=Path(world_dir)
        site_file = self.world_dir/'site.json'
        previous = self.world_dir/'result.json'
        if site_file.is_file() or previous.is_file():
            site = (json.loads(site_file.read_text('utf8')) if site_file.is_file()
                    else json.loads(previous.read_text('utf8'))['site'])
            if site['model'] != world.SHOP:
                raise ValueError('Expected the Radiant secret shop in its map instance')
            shop=self.world_dir/'mapshop'/Path(world.SHOP).with_suffix('.glb')
            self.terrain,_=world.map_context(site,None,self.world_dir,
                    load_model=lambda src:self.world_dir/'surroundings'/Path(src).with_suffix('.glb'),
                    entity_cache=self.out/'assets/shop-entities',radius=65.)
        else:
            site,shop,(self.terrain,_)=world.prepare_map(self.world_dir,radius=65.)
        actor_names = ['models_heroes_kunkka_kunkka'+s+'.glb' for s in ('','_feet','_hands','_hair','_shoulders')]
        if not all((self.models/n).is_file() for n in actor_names):
            self.models=self.world_dir/'actor'
            if not all((self.models/n).is_file() for n in actor_names):
                self.models=world.prepare_hero(self.world_dir).parent
        self.site=site
        self.merchant=[m for m in self.terrain if m.get('entity_role')=='merchant']
        self.flags=[m for m in self.terrain if m.get('entity_role')=='flags']
        self.terrain=[m for m in self.terrain if 'entity_role' not in m]
        self.booth=world.material_meshes(shop)
        self.trees,self.tree_receipts=original_trees(site,self.world_dir,self.out)
        self.selection=None
        cart_source,cart_scale=CART_SOURCE,CART_SCALE
        if (self.out/'project.json').is_file():
            project=json.loads((self.out/'project.json').read_text('utf8'))
            self.selection=select_assets(project,self.out)
            if self.selection['unresolved']:
                raise ValueError(self.selection['unresolved'])
            entries=self.selection['matches']
            for kind,identity in [('character',world.HERO),('location',world.SHOP),('prop',CART_SOURCE)]:
                if not any(row['kind']==kind and 'dota:'+identity in row['identities'] for row in entries):
                    raise ValueError(f'This story needs a resolved canonical {kind}: {identity}')
            prop=next(row for row in entries if row['kind']=='prop' and 'dota:'+CART_SOURCE in row['identities'])
            unit=prop.get('unit_definitions',{}).get('npc_dota_badguys_siege')
            if unit:
                cart_source=unit['model'].removeprefix('dota:')
                cart_scale=unit['scale']/.84
        cart_name=Path(cart_source.replace('/','_')).with_suffix('.glb').name
        self.cart_path=next((p for p in (self.models/cart_name,
                    self.out/'asset-qa/game-models'/cart_name,self.out/'assets'/cart_name)
                    if p.is_file()),None)
        if self.cart_path is None:
            self.cart_path=world.extract(Path(world.paths.GAME)/'pak01_dir.vpk',
                                         cart_source,self.out/'assets','actor')
        self.actors=Actors(self.models,self.cart_path,cart_scale)
        expected=cart_source.replace('/','\\')
        if self.actors.cart.names[0]!=expected:
            raise ValueError(f'Expected game unit {expected} in the selected file')
        self.map_frame=world.MapFrame(MARK,self.actors.hero.scale,.84)
        self.raw_booth=self.booth
        self.terrain=[self.map_frame.mesh(m) for m in self.terrain]
        self.booth=[self.map_frame.mesh(m) for m in self.booth]
        self.merchant=[self.map_frame.mesh(m) for m in self.merchant]
        self.flags=[self.map_frame.mesh(m) for m in self.flags]
        self.trees=[self.map_frame.mesh(m) for m in self.trees]
        for entity in self.site['placed_entities']:
            entity['film_matrix_3x4']=self.map_frame.affine(entity['scene_matrix_3x4']).tolist()
        self.ground=[]
        for g in self.terrain:
            if 'agg_merge' in g['name']:
                self.ground.extend(g['positions'][g['triangles']])
        self.ground=np.asarray(self.ground)
        self.hero_pos=self.on_ground(0,0)
        self.main_camera='street'
        self.cameras={'market':(place(.8,2.1,1.1),place(2.65,2.1,-8.3),32.),
                      'street':(place(-.8,3.30,5.20),place(-.93,1.18,-1.05),41.),
                      'raised':(place(-.8,4.40,7.40),place(-.93,1.10,-1.05),32.),
                      'diagonal':(place(-5.4,2.25,6.4),place(-.95,1.31,-1.1),34.),
                      'reaction':(place(.65,1.74,2.70),place(-.08,1.54,0),31.)}

    def on_ground(self,x,z):
        p=place(x,0,z); a,b,c=self.ground.transpose(1,0,2)
        area=lambda u,v:u[...,0]*v[...,2]-u[...,2]*v[...,0]
        det=area(b-a,c-a)
        good=np.abs(det)>1.e-10
        inv=np.divide(1,det,out=np.zeros_like(det),where=good)
        u=area(p-a,c-a)*inv;v=area(b-a,p-a)*inv
        hit=good&(u>=-1e-6)&(v>=-1e-6)&(u+v<=1.000001)
        if not hit.any():raise ValueError(f'Route outside stock map at {x}, {z}')
        p[1]=np.max((a[:,1]+u*(b[:,1]-a[:,1])+v*(c[:,1]-a[:,1]))[hit])
        return p

    def groups(self,f):
        return {'location':self.booth,'environment':[*self.terrain,*self.trees],
                'merchant':world.pose_placed_entities(self.merchant,f/FPS),'flags':self.flags,
                'character':self.actors.hero_pose(f,self.hero_pos),
                'siege':self.actors.cart_pose(f,self.on_ground(travel(f),-2.3))}

    def camera(self,f):
        name='market' if f<CUTS[1] else self.main_camera if f<CUTS[2] else 'reaction'
        return self.cameras[name]

    def picture(self,f,size=SIZE,*,masked=None,omit=()):
        groups=self.groups(f)
        meshes=[]
        for name in ('environment','location','flags','merchant','character','siege'):
            if name in omit:continue
            for g in groups[name]:
                if masked is None:
                    meshes.append(g)
                else:
                    value=255 if name==masked else 0
                    label=dict(g,color=(value,)*3,emission=1.,cast_shadow=False)
                    if g.get('alpha_cutoff'):
                        tex=np.empty_like(g['texture'])
                        tex[:,:,:3]=255
                        tex[:,:,3]=g['texture'][:,:,3]
                        label['texture']=tex
                    else:
                        label.pop('texture',None)
                    meshes.append(label)
        eye,aim,fov=self.camera(f)
        if masked is not None:
            return render_frame(meshes,eye,aim,fov,size=size,lighting='flat',background=(0,0,0))
        return render_frame(meshes,eye,aim,fov,size=size,background=(169,196,192),
                    point_lights=[(place(-2.7,2.7,-.80),[7.4,5.5,3.3],1.65),
                                  (place(.5,2.3,3.0),[.45,.67,1.04],2.1)],
                    exposure=1.03)


def movement_sounds(out):
    names=['sounds/weapons/creep/bad/engine_move01','sounds/weapons/creep/bad/engine_move02']
    for root in (out/'asset-qa/game-sounds',out/'assets/sounds'):
        files=[root/(name+'.wav') for name in names]
        if all(p.is_file() for p in files):
            return files
    root.mkdir(parents=True,exist_ok=True)
    world.command(world.paths.S2V,'-i',str(world.paths.VPK),'-f',
                  ','.join(n+'.vsnd_c' for n in names),'-d','-o',str(root))
    if not all(p.is_file() for p in files):
        raise ValueError('Missing canonical Creep_Bad_Engine.Move PCM after extraction')
    return files


def soundtrack(folder,out):
    rate=48000
    s=np.arange(FRAMES*rate//FPS)/rate
    noise=np.random.default_rng(8301)
    audio=np.zeros((len(s),2))
    def cue(start,duration,fn,gain,pan=.5):
        i=int(start*rate);n=min(int(duration*rate),len(s)-i)
        t=np.arange(n)/rate
        sig=fn(t)*gain*np.minimum(1,t/.004)*np.minimum(1,(duration-t)/.012)
        audio[i:i+n] += sig[:,None]*np.sqrt([1-pan,pan])
    # Sparse plucked ostinato. Keep the standoff almost empty.
    for when,hz in [(0.0,147),(.47,220),(.84,247),(1.28,110),(2.43,196),
                    (3.55,131),(3.92,147),(4.14,165),(4.38,196),(4.64,220),(5.08,247),
                    (5.64,123),(6.03,98)]:
        cue(when,.38,lambda t,h=hz: (np.sin(2*np.pi*h*t)+.38*np.sin(4*np.pi*h*t))*np.exp(-12*t),.10)
    for f in range(1,FRAMES):
        a,b=travel(f-1),travel(f)
        if int((a+10)*3.8)==int((b+10)*3.8):continue
        cue(f/FPS,.13,lambda t: (np.sin(2*np.pi*(69*t-36*t*t))+
            .36*noise.normal(0,1,len(t)))*np.exp(-29*t),.19,float(np.clip(.3+b*.07,.1,.9)))
    cue(1.08,.31,lambda t:np.sin(2*np.pi*(900*t-620*t*t))*np.exp(-9*t),.10,.25)
    cue(2.64,.26,lambda t:np.sin(2*np.pi*(330*t+190*t*t))*np.exp(-14*t),.058,.59)
    for f in (114,123,135):
        cue(f/FPS,.08,lambda t: (np.sin(2*np.pi*710*t)+.5*np.sin(2*np.pi*984*t))*np.exp(-42*t),.08,.66)
    cue(5.68,.38,lambda t:np.sin(2*np.pi*(403*t-316*t*t))*np.exp(-10*t),.11,.55)
    sounds=movement_sounds(out)
    cues=[]
    for path,frame,end,gain,pan in zip(sounds,(0,81),(32,119),(.26,.32),(.24,.62)):
        with wave.open(str(path),'rb') as src:
            if src.getnchannels()!=1 or src.getsampwidth()!=2:
                raise ValueError('Expected mono PCM16 from Creep_Bad_Engine.Move')
            hz=src.getframerate()
            track=np.frombuffer(src.readframes(src.getnframes()),dtype='<i2').astype(float)/32768
        duration=(end-frame)/FPS
        start=frame*rate//FPS
        t=np.arange((end-frame)*rate//FPS)/rate
        envelope=np.minimum(1.,t/.04)*np.minimum(1.,(duration-t)/.15)
        signal=np.interp(t*hz,np.arange(len(track)),track,right=0)*gain*envelope
        audio[start:start+len(t)] += signal[:,None]*np.sqrt([1-pan,pan])
        cues.append({'event':'Creep_Bad_Engine.Move','wav':path.relative_to(out).as_posix(),
                     'sha256':sha(path),'source_rate':hz,'output_rate':rate,'frames':[frame,end],
                     'gain':gain,'pan':pan,'attack_s':.04,'release_s':.15,
                     'resampling':'linear; first source sample at first output sample'})
    with wave.open(str(folder/'mix.wav'),'wb') as waveout:
        waveout.setparams((2,2,rate,0,'NONE','not compressed'))
        waveout.writeframes((np.clip(audio,-.95,.95)*32767).astype('<i2').tobytes())
    return cues


def film(scene,folder):
    folder.mkdir(parents=True,exist_ok=True)
    movie=folder/'cut.mp4'
    if movie.exists():raise FileExistsError(f'Preserve existing cut: {movie}')
    native=folder/'native.png'
    source=folder/'source.py'
    source_bytes=Path(__file__).read_bytes()
    if source.is_file() and source.read_bytes()!=source_bytes:
        raise FileExistsError('Use a new take directory for a new source')
    if scene.selection is None:
        raise ValueError('Prepare the workspace project.json with its original prompt before rendering')
    source.write_bytes(source_bytes)
    from examples.engine_proofs import crossing_framing
    from tools import costume_contact_mesh, costume_contact_pose, costume_preview_raster, screen_motion
    dependencies=[world,costume_contact_mesh,costume_contact_pose,costume_preview_raster,
                  crossing_framing,screen_motion]
    versions={}
    for module in dependencies:
        modpath=Path(module.__file__).resolve()
        rel=modpath.relative_to(ROOT)
        dest=folder/'source-deps'/rel
        dest.parent.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(modpath,dest)
        versions[rel.as_posix()]=sha(dest)
    framing=crossing_framing.choose_camera(scene,sys.modules[__name__],first=15,last=118,
                                          candidates=('street','raised'))
    if not framing['selected']:
        raise ValueError('No working blocking camera covers approach, hold and restart')
    scene.main_camera=framing['selected']
    (folder/'framing.json').write_text(json.dumps(framing,indent=2),encoding='utf8')
    frames=folder/'frames';frames.mkdir(exist_ok=True)
    def render(i):
        scene.picture(i).save(frames/f'{i:03d}.png')
        if i%24==0: print(i,flush=True)
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(render, range(FRAMES)))
    scene.picture(24,(1024,576)).save(native)
    native_cues=soundtrack(folder,scene.out)
    temporary=folder/'encoding.mp4'
    subprocess.run(['ffmpeg','-y','-hide_banner','-loglevel','error','-framerate',str(FPS),
        '-i',str(frames/'%03d.png'),'-i',str(folder/'mix.wav'),'-c:v','libx264',
        *SRGB_VIDEO_ARGS,'-crf','16','-pix_fmt','yuv420p','-c:a','aac','-b:a','192k',
        '-movflags','+faststart',str(temporary)],check=True)
    temporary.replace(movie)
    stage={'fps':FPS,'frames':FRAMES,'preview':SIZE,'cut_sha256':sha(movie),'source_sha256':sha(source),
           'native_frame':24,'native_sha256':sha(native),'camera_cut_frames':list(CUTS),
           'selected_master':scene.main_camera,'asset_selection':scene.selection,
           'native_sound_events':native_cues,
           'scale_m_per_gltf_unit':scene.actors.hero.scale,
           'map_origin':scene.site['source_instance_3x4'],'hero_world_m':scene.hero_pos.tolist(),
           'tree_sources':scene.tree_receipts,'placed_entities':scene.site['placed_entities'],
           'world_to_film_scale':scene.map_frame.scale,'world_scale_anchor':scene.map_frame.anchor.tolist(),
           'native_unit_to_film':{'hero':{'source_scale':.84,'applied':scene.actors.hero.scale},
                                  'siege':{'source_scale':.84*scene.actors.cart_scale,
                                           'applied':scene.actors.hero.scale*scene.actors.cart_scale}},
           'cart_lane_depth_m':-2.3,'model':CART,
           'cart_scale_relative_to_hero':scene.actors.cart_scale,
           'dependencies':versions,
           'changed_during_render':[p for p,d in versions.items() if sha(ROOT/p)!=d],
           'cart_sha256':sha(scene.cart_path)}
    (folder/'stage.json').write_text(json.dumps(stage,indent=2),encoding='utf8')


def route(scene,folder):
    from tools.scene_obstacles import route_from_posed_meshes, write_receipt
    source=folder/'source.py'
    stage=json.loads((folder/'stage.json').read_text('utf8'))
    if (sha(source)!=sha(Path(__file__)) or sha(source)!=stage['source_sha256']
        or sha(scene.cart_path)!=stage['cart_sha256']
        or any(sha(ROOT/name)!=digest for name,digest in stage['dependencies'].items())):
        raise ValueError('Run route with the same scene and source dependencies that produced the movie')
    def samples():
        for half in range(FRAMES*2+1):
            f=min(half*.5,FRAMES-1)
            groups=scene.groups(f)
            yield half/(2*FPS),{name:[{'positions':(g['positions']-MARK)@BASIS} for g in groups[key]]
                                  for name,key in [('captain','character'),('siege','siege')]}
    data=route_from_posed_meshes(samples(),FRAMES/FPS,mover='siege',obstacle='captain')
    p=folder/'route.json'
    p.write_text(json.dumps(data,indent=2),encoding='utf8')
    write_receipt(p,folder/'cut.mp4',source,folder/'route-receipt.json',scene.out)


if __name__=='__main__':
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('action',choices=['block','render','route'])
    ap.add_argument('--out',type=Path,default=OUT)
    ap.add_argument('--world',type=Path,default=WORLD)
    ap.add_argument('--models',type=Path)
    ap.add_argument('--take',default='B2')
    args=ap.parse_args()
    scene=Scene(args.world,args.models,args.out)
    destination=args.out/args.take
    if args.action=='render':film(scene,destination)
    elif args.action=='route':route(scene,destination)
    else:
        from tools.detail_capture import backdrop_run
        dest=args.out/'qa'/('blocking-'+args.take);dest.mkdir(parents=True,exist_ok=True)
        for frame in [0,28,65,104,125,134,142,151]:
            scene.picture(frame).save(dest/f'{frame}.png')
        edges={}
        for frame in CUTS:
            plate=scene.picture(frame,omit=('character','siege'))
            plate.save(dest/f'env-{frame}.png')
            edges[str(frame)]=backdrop_run((np.asarray(plate)==[169,196,192]).all(axis=2))
        (dest/'backdrop.json').write_text(json.dumps(edges,indent=2),encoding='utf8')
