"""A two-second identity proof using one installed Dota map, hero and item.

No game content is distributed. Source2Viewer and the local game data are
required. The location is a fragment of the stock map, not the entire terrain.
"""
import argparse
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

for key in ('OPENBLAS_NUM_THREADS','OMP_NUM_THREADS','MKL_NUM_THREADS'):
    os.environ[key] = '1'
import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT/'tools'))
from costume_contact_mesh import _GLB, Rig, material_image, material_surface
from costume_contact_pose import CostumeContact
from costume_preview_raster import render_frame
from media_color import SRGB_VIDEO_ARGS
import paths
from world_preflight import file_hash, inspect_gltf, validate_project_assets, validate_screen_assets

SHOP = 'maps/dota/worldnodes/n0_lr0_agg_prop_secretshop_radiant001_0.vmdl_c'
RAPIER = 'models/props_gameplay/divine_rapier.vmdl_c'
HERO = 'models/heroes/kunkka/kunkka.vmdl_c'
NODE = 'maps/dota/worldnodes/n0.vwnod_c'
ENTS = 'maps/dota/entities/default_ents.vents_c'
WORLDNODES = SHOP.rsplit('/',1)[0]


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2)+'\n', encoding='utf8')


def command(*args):
    result = subprocess.run(args, capture_output=True, check=True)
    return result.stdout.decode('utf8','replace').replace('\r','')


def extract(archive, original, folder, mode):
    folder.mkdir(exist_ok=True, parents=True)
    opts = []
    extension = None
    if mode == 'glb':
        opts = ['-d','--gltf_export_format','glb','--gltf_export_materials',
                '--game',str(Path(paths.GAME,'gameinfo.gi'))]
        extension = '.glb'
    elif mode == 'entities':
        opts = ['-d']
        extension = '.vents'
    # A previous product with the same filename cannot prove a fresh extraction.
    with tempfile.TemporaryDirectory(dir=folder) as temporary:
        stage=Path(temporary)
        if mode=='actor':
            dest=Path(original.replace('/','_')).with_suffix('.glb')
            command(paths.S2V,'-i',str(archive),'-d','--vpk_filepath',original,'-o',str(stage/dest),
                    '--gltf_export_format','glb','--gltf_export_materials',
                    '--gltf_textures_adapt','--gltf_export_animations')
        else:
            command(paths.S2V,'-i',str(archive),'-f',original,'-o',str(stage),*opts)
            dest=Path(original)
            if extension:
                dest=dest.with_suffix(extension)
        if not (stage/dest).is_file():
            raise ValueError(f'Resource missing in installed package: {original}')
        for file in stage.rglob('*'):
            if file.is_file():
                target=folder/file.relative_to(stage)
                target.parent.mkdir(parents=True,exist_ok=True)
                file.replace(target)
    return folder/dest


def map_site(map_file,out):
    node = extract(map_file, NODE, out/'node', 'raw')
    entities = extract(map_file, ENTS, out/'entities', 'entities')
    text = command(paths.S2V,'-i',str(node),'-b','DATA')
    marker = f'm_renderableModel = resource:"{SHOP[:-2]}"'
    end = text.index(marker)
    start = text.rindex('m_fragmentTransforms',0,end)
    transform = [float(v) for v in re.findall(r'-?\d+\.\d+',text[start:end])]
    if len(transform) != 12:
        raise ValueError('map shop no longer has one affine instance; reidentify the location')
    affine = np.array(transform).reshape(3,4)
    positions = []
    for entity in re.split(r'====\d+====', entities.read_text('utf8')):
        if re.search(r'(?m)^classname\s+"trigger_shop"', entity):
            match = re.search(r'(?m)^origin\s+\[\s*([^]]+)', entity)
            positions.append(np.array([float(v) for v in match[1].split(',')]))
    closest = min(positions,key=lambda p:np.linalg.norm(p-affine[:,3]))
    distance = float(np.linalg.norm(closest-affine[:,3]))
    if distance > 256:
        raise ValueError('secret shop mesh has no nearby shopping trigger on this map build')
    neighbors = {}
    permitted = {'candles001_0','campfire_rocks001_0','flowers_00_0','plants001_0','tree_oak_leaves_05_0'}
    aggregates = text[text.index('m_aggregateSceneObjects'):]
    for block in aggregates.split('\n\t\t},\n\t\t{'):
        source_match=re.search(r'm_renderableModel\s*= resource:"([^"]+)"',block)
        if not source_match:
            continue
        model=source_match[1]
        if model.rsplit('_agg_prop_',1)[-1].removesuffix('.vmdl') not in permitted:
            continue
        rows=block.split('m_fragmentTransforms =',1)[1].split('m_renderableModel',1)[0]
        indices=re.findall(r'm_nDrawCallIndex = (\d+)',block)
        if 'm_bHasTransform = false' in block:
            raise ValueError('mixed baked/instanced props need a new mapping')
        for row,index in zip(re.findall(r'\[([^][]+)\]',rows),indices,strict=True):
            numbers = [float(x) for x in re.findall(r'-?\d+\.\d+',row)]
            if len(numbers) == 12:
                matrix = np.array(numbers).reshape(3,4)
                if np.linalg.norm(matrix[:,3]-affine[:,3])*.0254 < 16:
                    neighbors.setdefault(model+'_c',[]).append({'matrix':matrix.tolist(),'draw':int(index)})
    return dict(map='maps/dota.vpk',map_sha256=file_hash(map_file),node=NODE,
                node_evidence={'path':node.relative_to(out).as_posix(),'sha256':file_hash(node)},
                model=SHOP,source_instance_3x4=affine.tolist(),
                entity_lump=ENTS,nearest_shop_trigger_xyz=closest.tolist(),distance_in_game_units=distance,
                neighbors=neighbors)


def material_meshes(path):
    glb = _GLB(path)
    doc = glb.doc
    surfaces = {}
    meshes=[]
    for node in doc['nodes']:
        if 'mesh' not in node: continue
        matrix=np.array(node.get('matrix',np.eye(4).ravel())).reshape(4,4).T
        for primitive in doc['meshes'][node['mesh']]['primitives']:
            a = primitive['attributes']
            material_index = primitive.get('material')
            if material_index not in surfaces:
                mat = doc['materials'][material_index] if material_index is not None else {}
                pbr = mat.get('pbrMetallicRoughness', {})
                surface = material_surface(glb, mat)
                tint = np.array(pbr.get('baseColorFactor', [1., 1., 1., 1.]))
                if 'baseColorTexture' in pbr:
                    texture = material_image(glb, pbr['baseColorTexture'], mode='RGBA')
                else:
                    texture = np.full((1, 1, 4), 255, dtype=np.uint8)
                if mat.get('alphaMode') == 'MASK' and tint[3] != 1.:
                    texture = texture.copy()
                    texture[:, :, 3] = np.rint(texture[:, :, 3] * tint[3]).astype(np.uint8)
                # Raster colours are sRGB bytes. glTF baseColorFactor is linear.
                rgb = tint[:3]
                srgb = np.where(rgb <= .0031308, 12.92 * rgb, 1.055 * np.power(rgb, 1 / 2.4) - .055)
                color = np.rint(255 * srgb)
                vmat = mat.get('extras', {}).get('vmat', {})
                if vmat.get('ShaderName') == 'multiblend.vfx':
                    # The identity preview uses the first ground layer. Blender's
                    # dota_map shader implements the four authored blends.
                    color = color * np.array(vmat['VectorParams']['g_vColorTint0'][:3])
                surface.update(texture=texture, color=np.rint(color),
                               alpha_cutoff=mat.get('alphaCutoff', .5) if mat.get('alphaMode') == 'MASK' else 0)
                surfaces[material_index] = surface
            mesh = dict(name=node['name'], positions=glb.array(a['POSITION'])@matrix[:3,:3].T+matrix[:3,3],
                        triangles=glb.array(primitive['indices']).astype(int).reshape(-1,3),
                        uv=glb.array(a['TEXCOORD_0']), cast_shadow=True, **surfaces[material_index])
            if 'NORMAL' in a:
                mesh['normals'] = glb.array(a['NORMAL']) @ np.linalg.inv(matrix[:3,:3])
            meshes.append(mesh)
    return meshes


def shop_entities(site, entity_file):
    """Read the shop actor and structural flags placed beside this actual map instance."""
    center=np.asarray(site['source_instance_3x4'])[:,3]
    anchors=[]
    for record in re.split(r'====\d+====',Path(entity_file).read_text('utf8')):
        def field(key):
            match=re.search(r'(?m)^'+re.escape(key)+r'\s+(.+)$',record)
            return match[1].strip() if match else ''
        kind=field('classname').strip('"')
        model=re.fullmatch(r'resource_name:"([^"]+\.vmdl)"',field('model'))
        if not model:continue
        source=model[1]+'_c'
        if kind=='ent_dota_shop' and field('shoptype').strip('"')=='2':
            role='merchant'
        elif kind=='prop_dynamic_clientside' and '/secretshop_' in source and 'flag' in source:
            role='flags'
        else:continue
        def xyz(k):
            values=np.fromstring(field(k).strip('[]'),sep=',')
            if values.shape!=(3,) or not np.isfinite(values).all():
                raise ValueError(f'{source}: invalid entity placement {k}')
            return values
        origin=xyz('origin')
        if np.linalg.norm((center-origin)[:2])>256:
            continue
        anchors.append(dict(role=role,source=source,entity_id=int(field('compile_source_id')),
                       classname=kind,origin=origin.tolist(),angles=xyz('angles').tolist(),
                       scales=xyz('scales').tolist(),requested_clip=field('defaultanim').strip('"')))
    if not any(e['role']=='merchant' for e in anchors):
        raise ValueError('The nearby secret-shop merchant was not identified in the entity lump')
    return anchors


def pose_placed_entities(meshes,seconds):
    """Replay the imported merchant's idle while preserving the entity's map transform."""
    poses={}
    output=[]
    for m in meshes:
        rig=m.get('_entity_rig')
        if rig is None:
            output.append(m)
            continue
        key=(rig,m['entity_clip'])
        if key not in poses:
            clip=m['entity_clip']
            poses[key]=rig.world(rig.local(clip,(.63+seconds)%rig.duration(clip)))
        pos,norm=rig.skin(m['_entity_part'],poses[key])
        mat=m['_entity_matrix']
        output.append(dict(m,positions=pos@mat.T+m['_entity_offset'],
                             normals=norm@np.linalg.inv(mat)))
    return output


class MapFrame:
    """Use one metric for map geometry, placed entities and normalized scene actors."""
    def __init__(self,anchor,actor_stage_scale,actor_game_scale):
        self.anchor=np.asarray(anchor,dtype=float)
        if (self.anchor.shape!=(3,) or not np.isfinite(self.anchor).all() or
            not np.isfinite([actor_stage_scale,actor_game_scale]).all() or
            min(actor_stage_scale,actor_game_scale)<=0):
            raise ValueError('Expected an anchor and positive, finite actor and game scales')
        self.scale=actor_stage_scale/actor_game_scale

    def points(self,positions):
        return (np.asarray(positions)-self.anchor)*self.scale+self.anchor

    def affine(self,matrix):
        matrix=np.asarray(matrix,dtype=float)
        return np.column_stack((matrix[:,:3]*self.scale,self.points(matrix[:,3])))

    def mesh(self,source):
        # A uniform change of unit preserves directions and inverse-transpose
        # normals up to their normalization. Animated mesh poses use the same map.
        mesh=dict(source,positions=self.points(source['positions']))
        if '_entity_matrix' in source:
            mesh['_entity_matrix']=source['_entity_matrix']*self.scale
            mesh['_entity_offset']=self.points(source['_entity_offset'])
        return mesh


def map_context(site, map_file, out, *, load_model=None, entity_cache=None, radius=30.):
    # Source units: X/Y ground plane, Z up. Source2Viewer exports X=Y, Y=Z, Z=X.
    basis = np.eye(3)[[1,2,0]]
    shop=np.array(site['source_instance_3x4'])
    rotation=basis@shop[:,:3]@basis.T
    origin=basis@shop[:,3]*.0254
    meshes=[]
    sources={}
    def from_map(source):
        path=(load_model(source) if load_model else extract(map_file,source,out/'surroundings','glb'))
        sources[source]=path
        return material_meshes(path)
    for group in ('mod_radiant_path_000_0','mod_radiant_000_0','mod_radiant_base_angled_000_0'):
        source=f'{WORLDNODES}/n0_lr0_agg_merge_{group}.vmdl_c'
        for m in from_map(source):
            pos=(m['positions']-origin)@rotation
            faces=m['triangles']
            bounds=pos[faces]
            keep=(bounds.min(1)[:,[0,2]]<radius).all(1)&(bounds.max(1)[:,[0,2]]>-radius).all(1)
            if np.any(keep):
                used, indices=np.unique(faces[keep],return_inverse=True)
                meshes.append(dict(m,positions=pos[used],normals=m['normals'][used]@rotation,
                                   uv=m['uv'][used],triangles=indices.reshape(-1,3)))
    for source,instances in site['neighbors'].items():
        originals=from_map(source)
        for instance in instances:
            affine=np.array(instance['matrix'])
            mat=basis@affine[:,:3]@basis.T
            scale_and_rotation=mat.T@rotation
            offset=(basis@affine[:,3]*.0254-origin)@rotation
            m=originals[instance['draw']]
            meshes.append(dict(m,positions=m['positions']@scale_and_rotation+offset,
                               normals=m['normals']@np.linalg.inv(scale_and_rotation).T))
    # Static aggregate draw lists omit all ent_dota_shop and prop_dynamic_clientside
    # instances. Resolve this second scene source from the same compiled map.
    from costume_contact_pose import _rotation
    anchors=shop_entities(site,Path(out)/'entities'/Path(ENTS).with_suffix('.vents'))
    site['placed_entities']=anchors
    cache=Path(entity_cache) if entity_cache else Path(out)/'shop-entities'
    opened={}
    placed=[]
    for entry in anchors:
        source=entry['source']
        if source not in opened:
            path=cache/Path(source.replace('/','_')).with_suffix('.glb')
            if not path.is_file():
                path=extract(paths.VPK,source,cache,'actor')
            geo=material_meshes(path)
            rig=Rig.from_gltf(path) if entry['role']=='merchant' else None
            clip=None
            if rig is not None:
                wanted=entry['requested_clip'].casefold()
                names=[n for n in rig.clips if wanted and wanted in n.casefold()]
                if not names:raise ValueError(f'{source}: entity idle clip {wanted!r} missing')
                clip=next((n for n in names if n.casefold()==wanted),names[0])
            opened[source]=(geo,rig,clip)
            sources[source]=path
        geometry,rig,clip=opened[source]
        pitch,yaw,roll=np.radians(entry['angles'])
        rot_src=(_rotation([0,0,1],yaw)@_rotation([0,1,0],pitch)@_rotation([1,0,0],roll))
        linear=rotation.T@basis@rot_src@np.diag(entry['scales'])@basis.T
        offset=(basis@np.array(entry['origin'])*.0254-origin)@rotation
        entry.update(clip=clip,scene_matrix_3x4=np.column_stack((linear,offset)).tolist())
        for i,m in enumerate(geometry):
            instance=dict(m,positions=m['positions']@linear.T+offset,
                          normals=m['normals']@np.linalg.inv(linear),entity_role=entry['role'],
                          entity_id=entry['entity_id'],entity_source=source,entity_clip=clip)
            if rig is not None:
                instance.update(_entity_rig=rig,_entity_part=list(rig.parts)[i],
                                _entity_matrix=linear,_entity_offset=offset)
            placed.append(instance)
    return [*meshes,*pose_placed_entities(placed,0)],sources


WIDE_EYE = np.array((13.8,6.7,17.5))
WIDE_TARGET = np.array((.8,3.7,0))
HERO_MARK = np.array((4.4,.15,5.0))


def import_scene(shop, sword, hero_file, terrain, out):
    terrain, terrain_sources = terrain
    booth, = material_meshes(shop)
    rapier, = material_meshes(sword)
    shot = CostumeContact(hero_file.parent)
    # An identity slate: block the actor and prop in the open side of the actual shop.
    # The map's aggregate is in object-local metric coordinates. Keep that origin;
    # the captured original world transform is in the site receipt.
    center = HERO_MARK
    pose = shot.frame(1, 'base')
    hero = [dict(mesh, positions=(mesh['positions']+center),cast_shadow=True)
            for mesh in pose['meshes'].values()]
    xyz = rapier['positions']
    # The authored prop is diagonal in mesh space. Put its grip inside the
    # opposing finger pads and turn the blade outwards from the actor's leg.
    centered = (xyz-(xyz.min(0)+xyz.max(0))/2)*.32
    hilt = centered[centered[:,1] > np.quantile(centered[:,1],.94)].mean(0)
    palm = (pose['bones']['index_1_L'] + pose['bones']['thumb_1_L'])/2
    yaw = math.radians(-115)
    turn = np.array([[math.cos(yaw),0,math.sin(yaw)],[0,1,0],[-math.sin(yaw),0,math.cos(yaw)]])
    prop = dict(rapier,positions=(centered-hilt)@turn.T+center+palm,normals=rapier['normals']@turn.T)
    groups = {'location':[booth], 'character':hero, 'prop':[prop]}
    # Obtain source identifiers from the meshes/node names actually opened by
    # the loaders. A label from the wanted asset list is not use evidence.
    opened=[]
    for role, name, path in [('location', booth['name'],shop),('character',shot.rig.names[0],hero_file),
                            ('prop',rapier['name'],sword)]:
        original=name.replace('\\','/').split('.vmdl_c')[0]+'.vmdl_c'
        identity='dota:'+original
        opened.append(dict(id=role,identity=identity,asset_sha256=file_hash(path),
                           dependencies=inspect_gltf(path,role,identity)['dependencies']))
    def component(path, root, kind, original):
        identity = 'dota:'+original
        return dict(path=path.relative_to(root).as_posix(),sha256=file_hash(path),identity=identity,
                    dependencies=inspect_gltf(path,kind,identity)['dependencies'])
    opened[0]['components'] = [
        component(path,out,'location',source) for source,path in sorted(terrain_sources.items())]
    opened[1]['components'] = [
        component(hero_file.with_stem(hero_file.stem+'_'+part),out,'character',
                  HERO.replace('.vmdl_c','_'+part+'.vmdl_c'))
        for part in shot.rig.parts if part != 'body']
    geo = [*terrain,booth,*hero,prop]
    proof = out/'import-view.png'
    render_frame(geo,WIDE_EYE,WIDE_TARGET,39.,size=(640,360),background=(105,135,151)).save(proof)
    return proof,geo,groups,opened


def render_movie(geo,groups,out):
    movie = out/'world-originals.mp4'
    with tempfile.TemporaryDirectory(dir=out) as folder:
        for index in range(48):
            time=index/24
            if index < 24:
                eye=WIDE_EYE+[0,0,-.45*time]
                aim=WIDE_TARGET
                fov=39.
            else:
                eye=HERO_MARK+[2.65,1.90,4.1-.29*(time-1)]
                aim=HERO_MARK+[.45,1.12,0]
                fov=38.
            picture=render_frame(geo,eye,aim,fov,size=(384,216),background=(105,135,151))
            picture.save(Path(folder)/f'{index:03}.png')
            if index in (12,36):
                picture.save(out/f'frame-{index}.png')
                for key,objects in groups.items():
                    if (key=='location') != (index==12):
                        continue
                    ids = {id(m) for m in objects}
                    labels=[]
                    for m in geo:
                        white = id(m) in ids
                        label=dict(m,color=(255,255,255) if white else (0,0,0),emission=1.,
                                   cast_shadow=False)
                        tex=m.get('texture')
                        if white:
                            if m.get('alpha_cutoff') and tex is not None:
                                opaque=tex.copy(); opaque[:,:,:3]=255; label['texture']=opaque
                            else:
                                label.pop('texture',None)
                        labels.append(label)
                    mask=render_frame(labels,eye,aim,fov,size=(384,216),lighting='flat',
                                      background=(0,0,0)).convert('L')
                    mask.save(out/f'{key}-mask.png')
                    if key=='prop':
                        render_frame([m for m in geo if id(m) not in ids],eye,aim,fov,size=(384,216),
                                     background=(105,135,151)).save(out/'missing-object.png')
        dest=Path(folder)/'world.mp4'
        encode=('ffmpeg','-hide_banner','-loglevel','error','-framerate','24',
                '-i',str(Path(folder)/'%03d.png'),*SRGB_VIDEO_ARGS,'-c:v','libx264',
                '-pix_fmt','yuv420p','-crf','17','-movflags','+faststart')
        command(*encode,str(dest))
        dest.replace(movie)
        (Path(folder)/'036.png').write_bytes((out/'missing-object.png').read_bytes())
        command(*encode,str(dest))
        dest.replace(out/'world-missing-object.mp4')


def prepare_map(out, *, radius=30.):
    """Open the stock shop and its placed surroundings without rendering a test movie."""
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    map_file = Path(paths.GAME, 'maps/dota.vpk')
    site = map_site(map_file, out)
    shop = extract(map_file, SHOP, out/'mapshop', 'glb')
    terrain = map_context(site, map_file, out,radius=radius)
    write_json(out/'site.json', site)
    return site, shop, terrain


def prepare_hero(out):
    """Open Kunkka and the exact pieces of his default costume used in this scene."""
    actor = Path(out)/'actor'
    body = extract(paths.VPK, HERO, actor, 'actor')
    for part in ('hands','feet','shoulders','hair'):
        extract(paths.VPK, HERO.replace('.vmdl_c','_'+part+'.vmdl_c'), actor, 'actor')
    return body


def do_probe(out):
    out.mkdir(parents=True,exist_ok=True)
    map_file = Path(paths.GAME,'maps/dota.vpk')
    required = [Path(paths.S2V),map_file,Path(paths.VPK),Path(paths.GAME,'steam.inf')]
    if not all(p.is_file() for p in required):
        raise ValueError('missing installed game data/tools: '+', '.join(p.name for p in required if not p.is_file()))
    version = re.search(r'(?m)^ClientVersion=(\d+)',required[-1].read_text('utf8'))[1]
    s2v=command(paths.S2V,'--version').splitlines()[0]
    site,shop,terrain=prepare_map(out)
    sword=extract(paths.VPK,RAPIER,out/'rapier','glb')
    hero=prepare_hero(out)
    proof,geo,groups,opened=import_scene(shop,sword,hero,terrain,out)
    loader='Source 2 Viewer / CPU glTF 2.0'
    project={'prompt':'Кункка у потайной лавки Dota 2 и Divine Rapier. Проба идентичности.',
             'story':{'world':'Radiant secret shop on the stock Dota 2 map','hero':'Kunkka',
                      'items':['Divine Rapier'],'named_assets':[]},'assets':[]}
    for kind,source,local in [('location',SHOP,shop),('character',HERO,hero),('prop',RAPIER,sword)]:
        identity='dota:'+source
        raw=extract(map_file if kind=='location' else paths.VPK,source,out/'original', 'raw')
        versions='installed Dota '+version
        source_uri=f'{"maps/dota.vpk" if kind=="location" else "pak01_dir.vpk"}!/{source}'
        receipt=dict(identity=identity,game_resource=source,asset_sha256=file_hash(local),
                     source=source_uri,version=versions,status='imported',loader=loader,
                     loader_version=s2v,game_resource_sha256=file_hash(raw),
                     original={'path':raw.relative_to(out).as_posix(),'sha256':file_hash(raw)},
                     observation='Native mesh in the two-shot identity proof; materials decoded from local glTF dependencies.',
                     proof={'path':proof.name,'sha256':file_hash(proof)},**inspect_gltf(local,kind,identity))
        if kind=='location':
            receipt['map_site']=site
        components = next(entry for entry in opened if entry['id']==kind).get('components')
        if components:
            receipt['components']=components
        receipt_path=out/(kind+'-import.json')
        write_json(receipt_path,receipt)
        want=dict(id=kind,identity=identity,kind=kind)
        project['story']['named_assets'].append(want)
        project['assets'].append(dict(**want,root='project',path=local.relative_to(out).as_posix(),sha256=receipt['asset_sha256'],
            source=source_uri,version=versions,rights='Valve/Steam game assets, private local use; do not redistribute source files',
            rights_source='https://store.steampowered.com/video_policy/?l=english',
            import_evidence={'path':receipt_path.name,'sha256':file_hash(receipt_path)}))
    errors=validate_project_assets(project,out)
    if errors:
        raise ValueError(errors)
    render_movie(geo,groups,out)
    def record(path):
        return {'path':path.relative_to(out).as_posix(),'sha256':file_hash(path)}
    movie=out/'world-originals.mp4'
    source=out/'world-scene.json'
    write_json(source,dict(builder=Path(__file__).name,builder_sha256=file_hash(__file__),
               renderer_sha256=file_hash(ROOT/'tools/costume_preview_raster.py'),site=site,
               opened=opened))
    revision={'source':file_hash(source),'video':file_hash(movie)}
    for load in opened:
        role=load['id']
        frame=12 if role=='location' else 36
        load['frames']=[dict(frame=frame,method='object_id',mask=record(out/f'{role}-mask.png'),
                             picture=record(out/f'frame-{frame}.png'))]
    placement=out/'placement.json'
    write_json(placement,dict(revision=revision,assets=opened))
    screening={'artifacts':[dict(role='video',**record(movie)),dict(role='source',**record(source))],
               'placement_evidence':record(placement)}
    project['review']={'preview':screening}
    if issues:=validate_screen_assets(project,out,screening,revision):
        raise ValueError(issues)
    write_json(out/'project.json',project)
    import copy
    bad=copy.deepcopy(project)
    bad['assets'][0].update(root='resources',path='sets/tavern.glb')
    bad['assets'][2].update(root='repo',path='assets/items/rapier.png')
    for i,path in ((0,Path(paths.RESOURCES)/'sets/tavern.glb'),(2,ROOT/'assets/items/rapier.png')):
        if path.exists():
            bad['assets'][i]['sha256']=file_hash(path)
    reasons=validate_project_assets(bad,out)
    if len(reasons)<2:
        raise RuntimeError('wrong setting or icon accepted')
    write_json(out/'rejected-project.json',bad)
    # Same inventory, different delivered pixels. Deliberately retain the
    # claimed intake and original prop witness; the movie itself must refute it.
    absent=out/'world-missing-object.mp4'
    altered={'source':revision['source'],'video':file_hash(absent)}
    forged=out/'missing-object-placement.json'
    write_json(forged,dict(revision=altered,assets=opened))
    wrong_screen={'artifacts':[dict(role='video',**record(absent)),dict(role='source',**record(source))],
                  'placement_evidence':record(forged)}
    missing=validate_screen_assets(project,out,wrong_screen,altered)
    if not missing:
        raise ValueError('incorrect on-screen asset accepted for correct inventory')
    write_json(out/'result.json',dict(ready=True,positive=errors,negative=reasons,site=site,
               wrong_screen=missing,
               movie='world-originals.mp4',frames=48,fps=24,sha256=file_hash(out/'world-originals.mp4'),
               limits='Original shop, map terrain and nearby placed props in local coordinates; staged visits. CPU terrain uses first native layer and tint, not full Valve multiblend or gameplay lighting.'))
    print(out/'result.json')


if __name__=='__main__':
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--out',type=Path,required=True)
    args=ap.parse_args()
    try:
        do_probe(args.out.resolve())
    except (OSError,ValueError,subprocess.CalledProcessError) as exc:
        args.out.mkdir(parents=True,exist_ok=True)
        write_json(args.out/'result.json',dict(ready=False,error=str(exc)))
        ap.exit(1,f'World proof blocked: {exc}\n')
