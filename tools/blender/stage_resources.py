"""Build a packed, editable cast from the selected production resource recipe."""
import json
import math
import base64
from pathlib import Path
import struct
import sys
import tempfile
from urllib.parse import quote, unquote

import bpy

sys.path.insert(0,str(Path(__file__).resolve().parent))
sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from native_performance import apply_native_performance
from tools.media_color import relight_baked_surface
from tools.production_resources import gltf_header


def import_gltf(path):
    """Give NLA the author's defaults for channels absent from some actions.

    Blender's lower NLA stack uses the property's RNA default when a later
    strip mentions it. A glTF joint or morph often has a different rest value.
    Let the glTF importer itself convert that authored value to Blender space.
    The wrapper references the original buffers and never alters the asset.
    """
    doc = gltf_header(path)
    clips = doc.get('animations',[])
    paths = [{(c['target']['node'],c['target']['path']) for c in a['channels']
              if 'node' in c['target'] and c['target']['path'] in {'rotation','scale','translation','weights'}}
             for a in clips]
    sparse = set.union(*paths)-set.intersection(*paths) if paths else set()
    if not sparse:
        bpy.ops.import_scene.gltf(filepath=str(path))
        return None
    for ref in [*doc.get('buffers',[]),*doc.get('images',[])]:
        uri = ref.get('uri')
        if uri and not uri.startswith('data:'):
            ref['uri'] = quote((path.parent/unquote(uri)).resolve().as_posix(),safe='/:')
    if path.suffix.lower()=='.glb' and not doc['buffers'][0].get('uri'):
        with path.open('rb') as original:
            original.seek(12)
            bin_start = 28+struct.unpack('<I',original.read(4))[0]
        doc['buffers'][0].update(uri=quote(path.as_posix(),safe='/:'),byteLength=path.stat().st_size)
        for view in doc.get('bufferViews',[]):
            if view['buffer']==0:
                view['byteOffset']=bin_start+view.get('byteOffset',0)
            # EXT_meshopt_compression also has an independent compressed-buffer offset.
            ext = view.get('extensions',{}).get('EXT_meshopt_compression')
            if ext and ext['buffer']==0:
                ext['byteOffset'] = bin_start+ext.get('byteOffset',0)
    data = bytearray()
    def accessor(values, kind, count):
        payload = struct.pack('<'+'f'*len(values),*values)
        doc['bufferViews'].append({'buffer':len(doc['buffers']),'byteOffset':len(data),'byteLength':len(payload)})
        data.extend(payload)
        doc['accessors'].append({'bufferView':len(doc['bufferViews'])-1,'componentType':5126,'type':kind,'count':count})
        return len(doc['accessors'])-1
    clock = accessor([0.,1.],'SCALAR',2)
    doc['accessors'][clock].update(min=[0],max=[1])
    clip_name = 'Admiral8 | authored glTF rest'
    while any(a.get('name')==clip_name for a in clips):
        clip_name+='.'
    clip = {'name':clip_name,'channels':[],'samplers':[]}
    defaults = {'rotation':[0.,0.,0.,1.], 'scale':[1.,1.,1.], 'translation':[0.,0.,0.]}
    for index, prop in sorted(sparse):
        node = doc['nodes'][index]
        if prop=='weights':
            mesh = doc['meshes'][node['mesh']]
            values = node.get('weights',mesh.get('weights',[0.]*len(mesh['primitives'][0].get('targets',[]))))
            if not values:
                continue
            kind, count = 'SCALAR',2*len(values)
        else:
            values = node.get(prop,defaults[prop])
            kind, count = 'VEC'+str(len(values)),2
        clip['channels'].append({'target':{'node':index,'path':prop},'sampler':len(clip['samplers'])})
        clip['samplers'].append({'input':clock,'output':accessor(values+values,kind,count),'interpolation':'STEP'})
    doc['buffers'].append({'byteLength':len(data),'uri':'data:application/octet-stream;base64,'+
                          base64.b64encode(data).decode('ascii')})
    clips.append(clip)
    with tempfile.TemporaryDirectory() as tmp:
        wrapper = Path(tmp)/(path.stem+'.gltf')
        wrapper.write_text(json.dumps(doc,separators=(',',':')),encoding='utf8')
        bpy.ops.import_scene.gltf(filepath=str(wrapper))
    return clip_name


def append_asset(asset, scene, collection):
    path = Path(asset['file'])
    if path.suffix.lower() in {'.hdr','.exr'}:
        world = bpy.data.worlds.new(asset['name'])
        world.use_nodes = True
        node = world.node_tree.nodes.new('ShaderNodeTexEnvironment')
        node.image = bpy.data.images.load(str(path))
        world.node_tree.links.new(node.outputs['Color'],world.node_tree.nodes['Background'].inputs['Color'])
        scene.world = world
        return [], None, None
    old = set(bpy.data.objects)
    rest = None
    if path.suffix.lower() == '.blend':
        with bpy.data.libraries.load(str(path),link=False) as (src,dst):
            if asset.get('collection'):
                if asset['collection'] not in src.collections:
                    raise ValueError(f"{path.name}: missing collection {asset['collection']!r}")
                dst.collections = [asset['collection']]
            else:
                dst.objects = src.objects
        if asset.get('collection'):
            collection.children.link(dst.collections[0])
        else:
            for obj in dst.objects:
                if obj:
                    collection.objects.link(obj)
    else:
        rest = import_gltf(path)
    objects = [obj for obj in scene.objects if obj not in old]
    if not any(obj.type == 'MESH' for obj in objects):
        raise ValueError(f"{path.name}: no mesh in the selected model or collection")
    anchor = bpy.data.objects.new(asset['id'],None)
    collection.objects.link(anchor)
    for obj in objects:
        if not obj.parent:
            obj.parent = anchor
        # glTF import allocates collections relative to Blender's active layer.
        if path.suffix.lower() != '.blend':
            for old_collection in list(obj.users_collection):
                old_collection.objects.unlink(obj)
            collection.objects.link(obj)
    anchor.location = asset.get('location',[0,0,0])
    anchor.rotation_euler = [math.radians(v) for v in asset.get('rotation_degrees',[0,0,0])]
    scale = asset.get('scale',1)
    if not isinstance(scale,(int,float)) or not math.isfinite(scale) or scale <= 0:
        raise ValueError('Asset scale must be positive')
    anchor.scale = (scale,)*3
    return objects, anchor, rest


def bind(objects, asset, scene, rest):
    owners = list(dict.fromkeys([*objects, *(obj.data.shape_keys for obj in objects
                              if obj.type=='MESH' and obj.data.shape_keys)]))
    active = [o for o in owners if o.animation_data]
    actions = {}
    for owner in active:
        ad = owner.animation_data
        for track in ad.nla_tracks:
            for strip in track.strips:
                if strip.action:
                    actions.setdefault(track.name,{})[owner] = strip.action
                    actions.setdefault(strip.action.name,{})[owner] = strip.action
        if ad.action:
            actions.setdefault(ad.action.name,{})[owner] = ad.action
    # Keep imported stashes for later editorial changes. An arbitrary first
    # glTF action (often alphabetical) is not the performance of the brief.
    for owner in active:
        ad = owner.animation_data
        if ad.action and not any(s.action == ad.action and s.action_slot==ad.action_slot
                                 for t in ad.nla_tracks for s in t.strips):
            track = ad.nla_tracks.new()
            track.name = ad.action.name
            strip = track.strips.new(ad.action.name,1,ad.action)
            strip.action_slot = ad.action_slot
        ad.action = None
        for track in ad.nla_tracks:
            track.mute = True
            track.is_solo = False
    cues = []
    next_start = 1
    # The glTF importer converts seconds to the current scene FPS. Blend
    # Actions have native frame units and may declare a different source FPS.
    source_fps = scene.render.fps
    if Path(asset['file']).suffix.lower() == '.blend' and asset.get('performance'):
        source_fps = asset.get('source_fps')
        if not source_fps:
            raise ValueError(f"{asset['id']}: specify the source blend's native FPS")
    if rest and rest in actions:
        rest_owners = list(actions[rest])
        apply_native_performance(rest_owners,rest,source_fps=source_fps,target_fps=scene.render.fps,cue='00 Rest')
        for owner in rest_owners:
            owner.animation_data.nla_tracks['Admiral8 native performance | 00 Rest'].strips[0].extrapolation='HOLD'
    for i, cue in enumerate(asset.get('performance',[])):
        name = cue['name']
        bindings = actions.get(name,{})
        if not bindings:
            raise ValueError(f"{asset['id']}: requested clip {name!r} has no bound slots")
        source_start = cue.get('source_start',max(a.frame_range[0] for a in bindings.values()))
        rate = cue.get('speed',1)
        if not isinstance(rate,(int,float)) or not math.isfinite(rate) or rate<=0:
            raise ValueError('Clip speed must be positive')
        source_end = cue.get('source_end',min(a.frame_range[1] for a in bindings.values()))
        length = (source_end-source_start)*scene.render.fps/(rate*source_fps)
        # Ease between adjacent native performances unless editing specifies
        # a hard cut, absolute cue or another overlap.
        automatic = 0
        if i and 'start_frame' not in cue:
            previous_length = cues[-1]['frame_end'] - cues[-1]['frame_start']
            automatic = min(round(scene.render.fps*.125),length*.2,previous_length*.2)
        blend = cue.get('blend_in',automatic)
        info = apply_native_performance(bindings.keys(),name,source_start=source_start,
                source_end=source_end,source_fps=source_fps*rate,target_fps=scene.render.fps,
                start_frame=cue.get('start_frame',next_start-blend),cue=f'{i+1:02d}',blend_in=blend)
        info.update(name=name, speed=rate, native_fps=source_fps, blend_in=blend)
        cues.append(info)
        next_start = info['frame_end']
    return cues


def bounds(objects):
    low, high = [math.inf]*3, [-math.inf]*3
    graph = bpy.context.evaluated_depsgraph_get()
    for obj in objects:
        if obj.type == 'MESH' and not obj.hide_render:
            ev = obj.evaluated_get(graph)
            for vertex in ev.data.vertices:
                point = ev.matrix_world @ vertex.co
                for i in range(3):
                    low[i] = min(low[i], point[i])
                    high[i] = max(high[i], point[i])
    if not math.isfinite(low[0]):
        raise ValueError('Staged asset has no renderable mesh surface')
    return low, high


def relight(objects, settings):
    """Resolve explicit node/socket addresses on an asset-local material copy."""
    slots = [slot for obj in objects if obj.type=='MESH' for slot in obj.material_slots if slot.material]
    applied = []
    for name, edit in settings.items():
        materials = {s.material for s in slots if s.material.name==name}
        if len(materials)!=1:
            raise ValueError(f'Relight material must occur in the selected asset: {name}')
        source = materials.pop()
        mat = source.copy()
        mat.name = name+' | lighting edit'
        tree = mat.node_tree
        if not tree:
            raise ValueError(f'{name}: material needs a node tree')
        def socket(key, direction):
            node, index = edit[key]
            return getattr(tree.nodes[node],direction)[index]
        relight_baked_surface(socket('surface','inputs'),socket('albedo','outputs'),edit['weight'],
                             normal=socket('normal','outputs') if 'normal' in edit else None)
        for slot in slots:
            if slot.material==source:
                slot.link='OBJECT'
                slot.material=mat
        applied.append(mat.name)
    return applied


def build(recipe, output, receipt):
    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene
    scene.render.fps = recipe['fps']
    assets, end = [], 1
    staged = []
    for asset in recipe['assets']:
        collection = bpy.data.collections.new(asset['name'])
        scene.collection.children.link(collection)
        collection['source'] = asset['source']
        collection['rights'] = asset['rights']
        collection['source_sha256'] = asset['sha256']
        if asset.get('credit'):
            collection['credit'] = json.dumps(asset['credit'],ensure_ascii=False)
        objects, anchor, rest = append_asset(asset,scene,collection)
        lights = relight(objects,asset.get('relight',{}))
        cues = bind(objects,asset,scene,rest)
        for cue in cues:
            end = max(end,cue['frame_end'])
        row = dict(id=asset['id'],source_sha256=asset['sha256'],object_count=len(objects),clips=cues,
                   relit_materials=lights)
        assets.append(row)
        if anchor:
            staged.append((asset,anchor,objects,row))
    if end>1:
        scene.frame_end = math.ceil(end)
    scene.frame_set(scene.frame_start)
    # A neutral cast layout prevents every unplaced prop intersecting the
    # character at the origin. Authored sets and explicit blocking keep their
    # coordinate system; the artist edits the collection anchor for each asset.
    right = None
    for asset,anchor,objects,row in sorted(staged,key=lambda s:('location' not in s[0],s[0]['kind']!='character')):
        goal = asset.get('height_m')
        if goal is not None:
            low,high = bounds(objects)
            if not isinstance(goal,(int,float)) or not math.isfinite(goal) or goal<=0 or high[2]-low[2]<1e-7:
                raise ValueError(f"{asset['id']}: target height and source height must be positive")
            anchor.scale *= goal/(high[2]-low[2])
            bpy.context.view_layer.update()
        low,high = bounds(objects)
        if 'location' not in asset and asset['kind'] in {'character','prop'}:
            left,edge = low[0],high[0]
            anchor.location.x = -(left+edge)/2 if right is None else right-left+max(.25,(edge-left)*.2)
            anchor.location.z = -low[2]
        if asset['kind'] in {'character','prop'}:
            edge = high[0]+(anchor.location.x if 'location' not in asset else 0)
            right = max(edge,right) if right is not None else edge
        row['anchor'] = anchor.name
        row['location'] = list(anchor.location)
        row['dimensions_m'] = [b-a for a,b in zip(low,high)]
    bpy.context.view_layer.update()
    bpy.ops.file.pack_all()
    bpy.ops.wm.save_as_mainfile(filepath=str(output),compress=True)
    bpy.ops.wm.open_mainfile(filepath=str(output),load_ui=False,use_scripts=False)
    scene = bpy.context.scene
    unpacked = [im.name for im in bpy.data.images if im.source in {'FILE','TILED'} and not im.packed_files]
    linked = [item.name for item in bpy.data.user_map() if item.library]
    if unpacked or linked:
        raise ValueError(f'Unpacked images {unpacked} or linked Blender data {linked[:8]}')
    receipt.write_text(json.dumps({'assets':assets,'fps':scene.render.fps,'frames':scene.frame_end,
                                    'packed_images':sum(bool(i.packed_files) for i in bpy.data.images)},
                                    indent=2,ensure_ascii=False),encoding='utf8')


if __name__ == '__main__':
    plan, dest, receipt = map(Path,sys.argv[sys.argv.index('--')+1:])
    build(json.loads(plan.read_text(encoding='utf8')),dest,receipt)
