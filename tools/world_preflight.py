"""Verify required named assets against the files opened for the production.

story.named_assets contains stable {id, identity, kind} requirements. Matching
project.assets entries add root, path, sha256, source, version, rights and an
import_evidence {path, sha256} in the work folder. A successful check establishes
file/receipt integrity. It does not grant a licence or certify visual similarity.
"""
import argparse
from functools import lru_cache
import hashlib
import io
import json
from pathlib import Path, PureWindowsPath
import re
import struct
import subprocess
from urllib.parse import unquote

try:
    from .resource_paths import ROOT, RESOURCES
except ImportError:
    from resource_paths import ROOT, RESOURCES


FORMATS = {
    'location': {'.glb', '.gltf', '.blend', '.fbx', '.usd', '.usda', '.usdc'},
    'character': {'.glb', '.gltf', '.blend', '.fbx', '.usd', '.usda', '.usdc'},
    'prop': {'.glb', '.gltf', '.blend', '.fbx', '.obj', '.usd', '.usda', '.usdc'},
    'animation': {'.glb', '.gltf', '.blend', '.fbx', '.bvh', '.dmx'},
    'sound': {'.wav', '.ogg', '.mp3', '.flac', '.aac', '.vsnd_c'},
    'vfx': {'.vpcf_c', '.blend', '.usd', '.vdb', '.glb', '.png', '.exr'},
}


def file_hash(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def contained(root, relative):
    if not isinstance(relative, str) or not relative.strip():
        raise ValueError('a relative path is required')
    parts = PureWindowsPath(relative)
    if parts.drive or parts.root or '..' in parts.parts or ':' in relative:
        raise ValueError(f'path outside asset root: {relative}')
    root = Path(root).resolve(strict=True)
    path = (root / relative).resolve(strict=True)
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError(f'not a file inside asset root: {relative}')
    return path


def _open_record(root, record):
    if not isinstance(record, dict):
        raise ValueError('expected path/sha256 record')
    path = contained(root, record.get('path'))
    if file_hash(path) != record.get('sha256'):
        raise ValueError(f'changed file: {path.name}')
    return path


def inspect_gltf(path, kind, identity):
    """Read the actual import, geometry, referenced image bytes and Source 2 identity."""
    from PIL import Image
    if __package__:
        from .costume_contact_mesh import _GLB
    else:
        from costume_contact_mesh import _GLB
    path = Path(path)
    glb = _GLB(path) if path.suffix.lower() == '.glb' else None
    doc = glb.doc if glb else json.loads(path.read_text(encoding='utf-8-sig'))
    if doc['asset']['version'] != '2.0':
        raise ValueError('expected glTF 2.0')
    if kind == 'animation' and not any(a.get('channels') for a in doc.get('animations', [])):
        raise ValueError('no animation channels in prepared asset')
    primitive_count = 0
    for mesh in doc.get('meshes', []):
        for primitive in mesh.get('primitives', []):
            if primitive.get('mode', 4) != 4 or 'POSITION' not in primitive['attributes']:
                continue
            position = primitive['attributes']['POSITION']
            accessor = doc['accessors'][position]
            if accessor['type'] != 'VEC3' or accessor['count'] < 3:
                raise ValueError('invalid position accessor')
            if glb:
                import numpy as np
                xyz = glb.array(position)
                if not np.isfinite(xyz).all() or not np.any(np.ptp(xyz, axis=0)):
                    raise ValueError('empty or non-finite geometry')
            primitive_count += 1
    if kind in ('location','character','prop') and not primitive_count:
        raise ValueError('no triangle geometry for named 3D resource')

    if identity.startswith('dota:'):
        original = identity[5:].casefold()
        pending = list(doc['scenes'][doc.get('scene',0)].get('nodes',[]))
        visited, identifiers = set(), []
        while pending:
            node_id = pending.pop()
            if node_id in visited:
                continue
            visited.add(node_id)
            node = doc['nodes'][node_id]
            pending.extend(node.get('children',[]))
            if 'mesh' in node:
                for part in (node,doc['meshes'][node['mesh']]):
                    identifiers.append(part.get('name','').casefold().replace('\\','/'))
        if not any(name == original or name.startswith(original+'.') for name in identifiers):
            raise ValueError(f'game resource identity absent from imported glTF: {original}')

    dependencies = {}
    for ref in doc.get('buffers', []) + doc.get('images', []):
        uri = ref.get('uri')
        if uri and not uri.startswith('data:'):
            dep = contained(path.parent, unquote(uri))
            dependencies[uri] = file_hash(dep)
            if ref in doc.get('images', []):
                with Image.open(dep) as im:
                    im.verify()
    return {'mesh_primitives':primitive_count, 'dependencies':dependencies}


def _meaningful(value):
    return isinstance(value, str) and bool(value.strip())


def _matches_source_transform(node_text, resource, matrix):
    """A model's affine transform must belong to its own aggregate in the source world node."""
    import numpy as np
    locator = resource.removesuffix('_c')
    marker = re.compile(r'm_renderableModel\s*=\s*resource:"'+re.escape(locator)+'"')
    for match in marker.finditer(node_text):
        start = node_text.rfind('m_fragmentTransforms',0,match.start())
        if start < 0:
            continue
        field = node_text[start:match.start()]
        if 'm_renderableModel' in field or '}' in field:
            continue
        for text in re.findall(r'\[([^\[\]]+)\]',field):
            values = [float(value) for value in re.findall(r'[-+]?(?:\d*\.\d+|\d+)(?:[eE][-+]?\d+)?',text)]
            if len(values) == 12 and np.allclose(np.reshape(values,(3,4)),matrix,rtol=0,atol=.00002):
                return True
    return False


@lru_cache(maxsize=4)
def _node_data(node, digest):
    # digest is part of the cache key. A retaken native file cannot reuse the previous decode.
    if __package__:
        from . import paths
    else:
        import paths
    try:
        return subprocess.check_output([paths.S2V,'-i',str(node),'-b','DATA'],
                                       stderr=subprocess.PIPE,timeout=45).decode('utf8')
    except (OSError,subprocess.SubprocessError) as err:
        raise ValueError('cannot decode the source world node with Source2Viewer') from err


@lru_cache(maxsize=2)
def _entity_text(node, digest):
    import tempfile
    if __package__:
        from . import paths
    else:
        import paths
    with tempfile.TemporaryDirectory() as tmp:
        text=Path(tmp)/'map.vents'
        subprocess.run([paths.S2V,'-i',str(node),'-d','-o',str(text)],check=True,capture_output=True,timeout=45)
        return text.read_text('utf-8-sig')


@lru_cache(maxsize=8)
def _check_map_member(archive,archive_stat,map_digest,locator,member,member_digest):
    """The same entity-lump basename is present across many maps. Bind its actual bytes to the exact VPK."""
    import zlib
    if __package__:
        from . import paths
    else:
        import paths
    if file_hash(archive)!=map_digest:
        raise ValueError('map package differs from the one used for placement')
    listing=subprocess.check_output([paths.S2V,'-i',str(archive),'-l','-f',locator],
                                    stderr=subprocess.PIPE,timeout=45).decode('utf8')
    match=re.search(r'^'+re.escape(locator)+r' CRC:([0-9a-fA-F]+) size:(\d+)\s*$',listing,re.M)
    if not match or int(match[2])!=member.stat().st_size or int(match[1],16)!=zlib.crc32(member.read_bytes()):
        raise ValueError('native map member bytes differ from the verified map package')


def _verify_pack_member(root,site,locator,member,digest):
    if __package__:
        from . import paths
    else:
        import paths
    archive=(_open_record(root,site['map_archive']) if 'map_archive' in site
             else contained(Path(paths.GAME),site['map']))
    _check_map_member(archive,archive.stat().st_mtime_ns,site['map_sha256'],locator,member,digest)


def native_site_entities(text, origin, selectors):
    """Recover all requested instances from the entity lump around this actual map point."""
    import numpy as np
    result=[]
    for entity in re.split(r'====\d+====',text):
        props={}
        for k,v in re.findall(r'^(classname|model|origin|angles|scales|defaultanim|shoptype)\s+(.+)$',entity,re.M):
            props[k]=v.strip().removeprefix('resource_name:').strip('"')
        if 'model' not in props or 'origin' not in props:
            continue
        for rule in selectors:
            if any(props.get(k)!=rule[k] for k in ('classname','model','shoptype') if k in rule):
                continue
            vectors={k:[float(x) for x in props[k].strip('[] ').split(',')] for k in ('origin','angles','scales')}
            if not all(len(v)==3 and np.isfinite(v).all() for v in vectors.values()):
                raise ValueError('invalid native entity transform')
            if np.linalg.norm(np.array(vectors['origin'])[:2]-np.array(origin)[:2]) <= rule['radius_xy_units']:
                result.append(dict(group=rule['group'],model=props['model']+'_c',default_clip=props.get('defaultanim',''),**vectors))
    return result


def _site_witnesses(root, use, receipt, selectors, selection, asset_root=None):
    """Validate loaded context geometry and instances before reusing the same on-screen frame verifier."""
    import numpy as np
    context=use.get('site_context')
    if not isinstance(context,dict):
        raise ValueError('location requires its separately placed native map entities')
    site=receipt['map_site']
    ref=context['entity_lump']
    lump=_open_record(root,ref)
    if lump.name!=Path(site['entity_lump']).name or lump.suffix!='.vents_c':
        raise ValueError('site context has a different native entity lump')
    _verify_pack_member(root,site,site['entity_lump'],lump,ref['sha256'])
    node=_open_record(root,site['node_evidence'])
    _verify_pack_member(root,site,site['node'],node,site['node_evidence']['sha256'])
    center=np.asarray(site['source_instance_3x4'])[:,3]
    expected=native_site_entities(_entity_text(lump,ref['sha256']),center,selectors)
    def key(r):
        return (r['group'],r['model'],*(tuple(round(float(x),4) for x in r[k]) for k in ('origin','angles','scales')))
    originals={key(r):r for r in expected}
    if sorted(map(key,expected))!=sorted(map(key,context['instances'])) or any(not any(
            e['group']==rule['group'] for e in expected) for rule in selectors):
        raise ValueError('missing or displaced canonical map entity (model, origin, angles or scale)')
    mapping=context['world_mapping']
    factor=float(mapping['scale'])
    anchor=np.asarray(mapping['anchor'],dtype=float)
    if not np.isfinite(factor) or factor<=0 or anchor.shape!=(3,) or not np.isfinite(anchor).all():
        raise ValueError('invalid shared game-to-film unit conversion')
    unit_scales=mapping.get('actor_scales',{})
    for match in selection['matches']:
        applicable=[v for v in match.get('unit_definitions',{}).values() if v['model'] in unit_scales]
        if match.get('unit_definitions') and not applicable:
            raise ValueError(f'no measured scale for requested game unit {match["quote"]}')
        for definition in applicable:
            if not np.isclose(unit_scales[definition['model']],definition['scale']*factor,rtol=.001):
                raise ValueError('actor and canonical location use different game-to-film scales')
    basis=np.eye(3)[[1,2,0]]
    transform=basis@np.asarray(site['source_instance_3x4'])[:,:3]@basis.T
    for entity in context['instances']:
        p,y,r=np.radians(entity['angles']); cp,cy,cr=np.cos([p,y,r]);sp,sy,sr=np.sin([p,y,r])
        rotation=np.array([[cy*cp,cy*sp*sr-sy*cr,cy*sp*cr+sy*sr],
                           [sy*cp,sy*sp*sr+cy*cr,sy*sp*cr-cy*sr],[-sp,cp*sr,cp*cr]])
        matrix=np.column_stack((transform.T@basis@rotation@np.diag(entity['scales'])@basis.T,
                                transform.T@basis@(np.array(entity['origin'])-center)*.0254))
        if not np.allclose(entity['scene_matrix_3x4'],matrix,rtol=0,atol=.0002):
            raise ValueError('rendered map entity transform differs from native placement')
        film=matrix*factor
        film[:,3]+=anchor*(1-factor)
        if not np.allclose(entity['film_matrix_3x4'],film,rtol=0,atol=.0002):
            raise ValueError('canonical location uses inconsistent film units')
        original=originals[key(entity)]
        if original['default_clip']:
            clip=(entity.get('clip') or '')
            needle=original['default_clip'].casefold().replace('_',' ')
            matched=re.search(r'(?<!\w)'+re.escape(needle)+r'(?!\w)',clip.casefold().replace('_',' '))
            part=next((c for c in receipt.get('components',[]) if c['identity']=='dota:'+entity['model']),None)
            if not matched or not part:
                raise ValueError('native entity pose missing from rendered instance')
            if __package__:
                from .costume_contact_mesh import _GLB
            else:
                from costume_contact_mesh import _GLB
            opened=_GLB(_open_record(asset_root or root,part))
            if not any(a.get('name')==clip and a.get('channels') for a in opened.doc.get('animations',[])):
                raise ValueError('selected native entity pose has no channels in the verified import')
    models={c['identity'] for c in receipt.get('components',[])}
    if any('dota:'+e['model'] not in models for e in expected):
        raise ValueError('site entity model is absent from the opened location components')
    frames=[]
    for rule in selectors:
        if rule.get('must_be_seen'):
            witnesses=context.get('witnesses',{}).get(rule['group'])
            if not witnesses or not all(isinstance(r,dict) and 'without' in r for r in witnesses):
                raise ValueError(f'no on-screen witness for native {rule["group"]}')
            frames.extend(witnesses)
    return frames


def _context_selectors(project,identity,selectors):
    exclusions=project['story'].get('site_omissions',[])
    if not exclusions:
        return selectors
    retained={r['group']:r for r in selectors}
    for entry in exclusions:
        if entry.get('identity')!=identity:
            continue
        rule=retained.get(entry.get('group'))
        quote=entry.get('quote')
        if not rule or not _meaningful(quote) or quote not in project['prompt']:
            raise ValueError('site omission requires a precise group and an exact original prompt quote')
        words='|'.join(re.escape(a).replace(r'\*',r'\w*') for a in rule.get('aliases',[]))
        absence=r'(?:без|нет|убрать|отсутствует|безо|without|no|omit|removed|missing)'
        if not words or not re.search(r'\b'+absence+r'\s+(?:the\s+|a\s+)?(?:'+words+r')\b|\b(?:'+words+r')\s+(?:нет|отсутствует|is missing|is absent)\b',quote,re.I):
            raise ValueError('site omission is not an explicit requested departure from the native setting')
        del retained[rule['group']]
    return list(retained.values())


def _sample_audio(path, start, duration):
    import numpy as np
    cmd = ['ffmpeg','-nostdin','-v','error','-ss',str(start),'-i',str(path),'-t',str(duration),
           '-map','0:a:0','-ac','1','-ar','16000','-f','f32le','pipe:1']
    try:
        data = subprocess.check_output(cmd,stderr=subprocess.PIPE,timeout=30)
    except subprocess.SubprocessError as err:
        raise ValueError(f'cannot decode an audio signal from {path.name}') from err
    return np.frombuffer(data,dtype='<f4')


def _audible_placement(source, movie, use):
    """Dry, time-aligned source compared to an actual mixed excerpt. Retimed/reverberant audio needs separate evidence."""
    import math
    import numpy as np
    window = use.get('audio_window')
    if not isinstance(window,dict):
        raise ValueError('missing source/mix audio window')
    start,at,length = (float(window[k]) for k in ('source_start_s','movie_start_s','duration_s'))
    if not all(math.isfinite(n) for n in (start,at,length)) or min(start,at)<0 or not .08<=length<=12:
        raise ValueError('invalid audio window')
    dry = _sample_audio(source,start,length)
    mixed = _sample_audio(movie,at,length)
    if min(len(dry),len(mixed)) < math.floor(length*16000)-2:
        raise ValueError('audio window exceeds decoded samples')
    n = min(len(dry),len(mixed))
    dry, mixed = dry[:n]-dry[:n].mean(), mixed[:n]-mixed[:n].mean()
    dry_norm, mix_norm = np.linalg.norm(dry),np.linalg.norm(mixed)
    if min(dry_norm,mix_norm)/np.sqrt(n)<.0005 or np.dot(dry,mixed)/(dry_norm*mix_norm)<.5:
        raise ValueError('named sound is absent or indistinct in decoded mix')


def _literal_matches(text, alias):
    """Match catalog labels in affirmative clauses. * is a word ending, never a raw regex."""
    expression = re.escape(alias).replace(r'\*', r'\w*').replace(r'\ ', r'[\s_-]+')
    for match in re.finditer(r'(?<!\w)' + expression + r'(?!\w)', text, re.I):
        before = re.split(r'[.!?;\n]', text[:match.start()].casefold())[-1]
        if re.search(r'(?:\bне(?: использовать| показывать| добавлять)?|\bбез|without|\bno|\bnot(?: use| include)?|в стиле|как в|похоже на|референс\w*|in the style of|inspired by)\s*[,«" ]*$', before):
            continue
        if re.match(r'\s*(?:только как референс|only as (?:a )?reference)', text[match.end():], re.I):
            continue
        yield match


def _catalogs(story, root):
    default = ROOT/'examples/engine_proofs/dota_assets.json'
    dota = json.loads(default.read_text('utf8'))
    installed = RESOURCES/'dota-content/asset-index.json'
    unit_catalog = json.loads(installed.read_text('utf8')) if installed.is_file() else None
    units = {row['unit']:row for row in unit_catalog['entries']} if unit_catalog else {}
    for row in dota['entries']:
        if row.get('unit') in units:
            row['identities'] = units[row['unit']]['identities']
            row.update({k:units[row['unit']].get(k) for k in ('model_scale','sound_set','sound_events','projectile_effects')})
    # Read the actual body from its game definition. Internal unit IDs often
    # differ from the model folder; synthesizing a filename invents provenance.
    hero_dir = ROOT/'_game/data/scripts/npc/heroes'
    for path in sorted(hero_dir.glob('npc_dota_hero_*.txt')):
        name = path.stem.removeprefix('npc_dota_hero_').replace('_', ' ')
        match = re.search(r'^\s*"Model"\s+"([^"]+\.vmdl)"', path.read_text('utf-8-sig'), re.M | re.I)
        if match and not any(name.casefold() == row['name'].casefold() for row in dota['entries']):
            dota['entries'].append(dict(name=name, aliases=[name], kind='character',
                                        identities=['dota:' + match[1].lower() + '_c']))
    yield dota
    if unit_catalog:
        yield unit_catalog
    for record in story.get('resource_catalogs', []):
        roots = {'project':root, 'resources':RESOURCES, 'repo':ROOT}
        path = _open_record(roots[record.get('root','project')],record)
        external = json.loads(path.read_text('utf-8-sig'))
        if external['world'] != 'dota':
            for row in external['entries']:
                for identity in row['identities']:
                    if not re.fullmatch('[0-9a-f]{64}',row.get('original_sha256',{}).get(identity,'')):
                        raise ValueError(f'{identity}: catalog needs a pinned original file hash')
        yield external


def _dota_unit_index(destination):
    """Read NPC definitions and their EN/RU labels from the installed game, via Source2Viewer."""
    import tempfile
    if __package__:
        from . import paths
    else:
        import paths
    definitions = 'scripts/npc/npc_units.txt'
    sound_events = 'soundevents/game_sounds_creeps.vsndevts_c'
    strings = [f'resource/localization/abilities_{lang}.txt' for lang in ('english','russian')]
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        subprocess.run([paths.S2V,'-i',str(paths.VPK),'-f',','.join([definitions,*strings,'scripts/npc/heroes/']),
                        '-o',str(folder)],check=True,capture_output=True,timeout=45)
        subprocess.run([paths.S2V,'-i',str(paths.VPK),'-f',sound_events,'-d','-o',str(folder)],
                       check=True,capture_output=True,timeout=45)
        event_file = folder/sound_events.removesuffix('_c')
        sounds = {}
        if event_file.is_file():
            for bound in re.finditer(r'^\t([\w]+)\.([\w.]+)\s*=\s*\{(.*?)^\t\}',event_file.read_text('utf8'),re.M|re.S):
                sources = re.findall(r'"(sounds/[^"]+\.vsnd)"',bound[3])
                if sources:
                    sounds.setdefault(bound[1].casefold(),{})[bound[2]] = [s+'_c' for s in sources]
        units = (folder/definitions).read_text('utf-8-sig')
        names = {}
        for file in strings:
            for key, label in re.findall(r'^\s*"(npc_dota_[^"]+)"\s+"([^"]+)"',
                                         (folder/file).read_text('utf-8-sig'), re.M | re.I):
                names.setdefault(key.casefold(),set()).add(label)
        # npc_units has one top-level unit per indented block. Nested ability
        # fields cannot supply a unit Model. Missing/inherited models stay unresolved.
        entries = []
        for block in re.finditer(r'^\t"(npc_dota_[^"]+)"\s*\n\t\{(.*?)^\t\}', units, re.M|re.S):
            key, fields = block.groups()
            model = re.search(r'^\t\t"Model"\s+"([^"]+\.vmdl)"',fields,re.M|re.I)
            if not model:
                continue
            labels = {key,*names.get(key.casefold(),())}
            faction = 'Dire' if key.startswith('npc_dota_badguys_') else 'Radiant' if key.startswith('npc_dota_goodguys_') else None
            if faction:
                labels.update(f'{label} {faction}' for label in list(labels) if label != key)
            scale = re.search(r'^\t\t"ModelScale"\s+"([^"]+)"',fields,re.M|re.I)
            sound = re.search(r'^\t\t"SoundSet"\s+"([^"]+)"',fields,re.M|re.I)
            particles = re.findall(r'^\t\t"ProjectileModel"\s+"([^"]+\.vpcf)"',fields,re.M|re.I)
            entries.append(dict(name=key, aliases=sorted(labels), unit=key,
                                kind='prop' if 'siege' in key else 'character',
                                identities=['dota:' + model[1].lower() + '_c'],
                                sound_set=sound[1] if sound else None,
                                sound_events=sounds.get(sound[1].casefold(),{}) if sound else {},
                                projectile_effects=[p+'_c' for p in particles],
                                model_scale=float(scale[1]) if scale else None))
        if not entries:
            raise ValueError('no model bindings found in installed NPC definitions')
        for path in sorted((folder/'scripts/npc/heroes').glob('npc_dota_hero_*.txt')):
            text=path.read_text('utf-8-sig')
            model=re.search(r'^\s*"Model"\s+"([^"]+\.vmdl)"',text,re.M|re.I)
            if model:
                scale=re.search(r'^\s*"ModelScale"\s+"([^"]+)"',text,re.M|re.I)
                aliases={path.stem,path.stem.removeprefix('npc_dota_hero_').replace('_',' '),*names.get(path.stem,())}
                entries.append(dict(unit=path.stem,name=path.stem,kind='character',aliases=sorted(aliases),
                                    identities=['dota:'+model[1].lower()+'_c'],model_scale=float(scale[1]) if scale else None,
                                    definition_sha256=file_hash(path)))
        result = dict(world='dota',aliases=['Dota 2','Dota','Дота','Доты','Доте','Доту'],entries=entries,
                      source='pak01_dir.vpk',source_files={f:file_hash(folder/f) for f in (definitions,*strings)})
        if event_file.exists():
            result['decoded_sound_table']={sound_events:file_hash(event_file)}
        version = Path(paths.GAME,'steam.inf')
        if version.is_file():
            build = re.search(r'(?m)^ClientVersion=(\d+)',version.read_text('utf8'))
            if build:
                result['game_build'] = build[1]
    destination.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=destination.parent,delete=False,suffix='.tmp',mode='w',encoding='utf8') as stream:
        json.dump(result,stream,ensure_ascii=False)
        staged = Path(stream.name)
    staged.replace(destination)
    return len(entries)


def select_assets(project, root):
    """Select native candidates before a scene exists. The preflight separately verifies the opened bytes."""
    story = project.get('story', {})
    prompt = project.get('prompt','')
    fields = [prompt,story.get('world'),story.get('hero'),story.get('subject'),*(story.get('items') or [])]
    text = '\n'.join(v for v in fields if isinstance(v,str))
    mentions, errors = [], []
    worlds = set()
    declared_world = story.get('game_world')
    for catalog in _catalogs(story,root):
        namespace = catalog['world']
        if not _meaningful(namespace) or not isinstance(catalog['entries'], list):
            raise ValueError('invalid world catalog')
        active = declared_world == namespace or any(next(_literal_matches(text,a),None) for a in catalog['aliases'])
        distinctive = any(next(_literal_matches(text,a),None) for row in catalog['entries']
                          if row.get('distinctive') for a in row['aliases'])
        if not (active or distinctive):
            continue
        worlds.add(namespace)
        for row in catalog['entries']:
            if row['kind'] not in FORMATS or not row['identities'] or not all(
                    isinstance(i,str) and i.startswith(namespace+':') for i in row['identities']):
                raise ValueError('invalid identities or kind in catalog: '+str(row.get('name')))
            for alias in row['aliases']:
                for match in _literal_matches(text,alias):
                    mentions.append((match.start(),match.end(),row,match[0]))
    # A faction-qualified or full label takes precedence over the nested generic
    # phrase. Equal-span alternative native identities remain visible to planning.
    choices = {}
    occupied = []
    for start,end,row,quote in sorted(mentions,key=lambda m: m[0]-m[1]):
        if any(a<=start and end<=b and (a,b)!=(start,end) for a,b in occupied):
            continue
        occupied.append((start,end))
        key=(quote.casefold(),row['kind'])
        entry=choices.setdefault(key,dict(quote=quote,kind=row['kind'],name=row['name'],identities=[]))
        if row.get('unit') and row.get('model_scale') is not None:
            entry.setdefault('unit_definitions',{})[row['unit']] = {'scale':row['model_scale'],'model':row['identities'][0]}
            for k in ('sound_set','sound_events','projectile_effects'):
                if row.get(k):
                    entry['unit_definitions'][row['unit']][k] = row[k]
        for identity in row['identities']:
            if identity not in entry['identities']:
                entry['identities'].append(identity)
        for identity,sha in row.get('original_sha256',{}).items():
            hashes = entry.setdefault('original_sha256',{})
            if identity in hashes and hashes[identity] != sha:
                raise ValueError(f'conflicting original hashes for {identity}')
            hashes[identity] = sha
            prepared = row.get('prepared_sha256',{}).get(identity,sha)
            if not re.fullmatch('[0-9a-f]{64}',prepared):
                raise ValueError(f'{identity}: invalid prepared asset hash in catalog')
            entry.setdefault('prepared_sha256',{})[identity] = prepared
    # For names outside the installed indexes the story author can identify
    # an exact prompt span. Keep it open until an external catalog resolves it.
    for item in story.get('resource_mentions', []):
        if not isinstance(item,dict) or not _meaningful(item.get('quote')) or item.get('kind') not in FORMATS:
            errors.append('invalid unresolved resource mention')
            continue
        quote = item['quote']
        if quote.casefold() not in prompt.casefold():
            errors.append(f'resource mention absent from original prompt: {quote}')
        elif (quote.casefold(),item['kind']) not in choices:
            errors.append(f'unresolved resource mention: {quote} ({item["kind"]}); identify a source or retain the limitation')
    if declared_world and declared_world not in worlds:
        errors.append(f'no matching source catalog for declared game world: {declared_world}')
    elif not worlds and re.search(r'\b(?:из игры|на карте игры|in the game|from the game)\s+[\w«"]',prompt,re.I):
        errors.append('named game in the prompt has no matching world catalog; resolve the world before choosing assets')
    # Preserve the specific Dota-map obligation even when the spot is open.
    if 'dota' in worlds and not any(e['kind']=='location' for e in choices.values()):
        world = story.get('world','')
        if (any(next(_literal_matches(text,a),None) for a in ('Dota 2 map','Dota 2 world','карта Dota 2','мир Dota 2','map of Dota 2'))
                or any(next(_literal_matches(world,a),None) for a in ('Dota 2','Дота 2'))):
            choices['map','location'] = dict(name='declared Dota world',kind='location',
                                             quote=world or 'Dota 2 map',world='dota',identities=[])
    return dict(worlds=sorted(worlds),matches=list(choices.values()),unresolved=errors)


def search_installed(query, archive, maximum=20):
    """Search real native member paths when a name is absent from the local vocabulary."""
    if __package__:
        from . import paths
    else:
        import paths
    terms = re.findall(r'[\w]+',query.casefold())
    if not terms:
        raise ValueError('at least one resource search term is required')
    pack = Path(paths.VPK) if archive=='game' else Path(paths.GAME)/'maps/dota.vpk'
    suffixes = 'vmdl_c,vpcf_c,vsnd_c,vanim_c,vagrp_c,vwnod_c,vwrld_c,vmat_c,vtex_c'
    output = subprocess.check_output([paths.S2V,'-i',str(pack),'-l','-e',suffixes],
                                     timeout=90,stderr=subprocess.PIPE).decode('utf8')
    matches = []
    for line in output.splitlines():
        m = re.fullmatch(r'(.+) CRC:([\da-fA-F]+) size:(\d+)',line.strip())
        if m and all(t in m[1].casefold() for t in terms):
            matches.append(dict(resource=m[1],crc32=m[2],bytes=int(m[3])))
    matches.sort(key=lambda row:(-sum(t in Path(row['resource']).stem for t in terms),len(row['resource']),row['resource']))
    return dict(archive=pack.name,query=query,total=len(matches),candidates=matches[:maximum])


def _validate_asset(asset, wanted, project_dir):
    kind, identity = wanted['kind'], wanted['identity']
    if asset.get('identity') != identity or asset.get('kind') != kind:
        raise ValueError('prepared identity/kind differs from the requirement')
    for key in ('source','version','rights'):
        if not _meaningful(asset.get(key)):
            raise ValueError(f'missing {key}')
    roots = {'project':project_dir, 'repo':ROOT, 'resources':RESOURCES, 'game':ROOT/'_game'}
    root_name = asset.get('root','project')
    if not isinstance(root_name, str) or root_name not in roots:
        raise ValueError('unknown asset root')
    path = _open_record(roots[root_name], asset)
    if path.suffix.lower() not in FORMATS[kind]:
        raise ValueError(f'{path.suffix} is not an imported {kind} representation')
    if identity.startswith('dota:') and kind in ('character','location','prop') and path.suffix.lower() not in {'.glb','.gltf'}:
        raise ValueError('Dota 3D identity verification requires the Source 2 glTF import used by the scene')
    receipt_path = _open_record(project_dir, asset.get('import_evidence'))
    receipt = json.loads(receipt_path.read_text(encoding='utf-8-sig'))
    if not isinstance(receipt,dict) or receipt.get('status') != 'imported':
        raise ValueError('missing successful import')
    for key, value in [('identity',identity),('asset_sha256',asset['sha256']),
                       ('source',asset['source']),('version',asset['version'])]:
        if receipt.get(key) != value:
            raise ValueError(f'import receipt differs: {key}')
    if not all(_meaningful(receipt.get(key)) for key in ('loader','observation')):
        raise ValueError('missing loader or observation of import')
    proof = _open_record(project_dir, receipt.get('proof'))
    if kind == 'sound':
        audio_source = proof if path.suffix.lower()=='.vsnd_c' else path
        if len(_sample_audio(audio_source,0,.1)) == 0:
            raise ValueError('imported sound contains no decoded samples')
    else:
        from PIL import Image
        with Image.open(proof) as image:
            image.verify()
    if path.suffix.lower() in {'.gltf','.glb'}:
        actual = inspect_gltf(path, kind, identity)
        if receipt.get('dependencies') != actual['dependencies']:
            raise ValueError('glTF texture/buffer hashes differ from the import')
    for component in receipt.get('components', []):
        part = _open_record(roots[root_name],component)
        actual = inspect_gltf(part, kind, component['identity'])
        if actual['dependencies'] != component.get('dependencies'):
            raise ValueError(f'component texture/buffer differs from the import: {part.name}')
    if identity.startswith('dota:') and not _meaningful(receipt.get('game_resource')):
        raise ValueError('missing original game resource locator')
    if identity.startswith('dota:') and receipt['game_resource'] != identity[5:]:
        raise ValueError('receipt points to a different original game resource')
    if identity.startswith('dota:'):
        original = _open_record(project_dir,receipt.get('original'))
        if original.name.casefold() != Path(receipt['game_resource']).name.casefold():
            raise ValueError('original game resource does not match its locator')
        if receipt.get('game_resource_sha256', receipt['original']['sha256']) != receipt['original']['sha256']:
            raise ValueError('original game resource differs from the extraction hash')
        if kind=='location':
            site=receipt.get('map_site',{})
            if site.get('model')!=identity[5:] or not _meaningful(site.get('map')):
                raise ValueError('Dota location lacks placement in its source map')
            node=_open_record(project_dir,site.get('node_evidence'))
            if (node.name!=Path(site.get('node','')).name or node.suffix not in {'.vwnod_c','.vwrld_c','.vents_c'}
                    or not re.fullmatch('[0-9a-f]{64}',site.get('map_sha256',''))):
                raise ValueError('invalid source world node or map identity')
            import numpy as np
            matrix=np.asarray(site.get('source_instance_3x4'),dtype=float)
            if matrix.shape!=(3,4) or not np.isfinite(matrix).all() or abs(np.linalg.det(matrix[:,:3]))<1e-9:
                raise ValueError('invalid source world placement transform')
            if node.suffix != '.vwnod_c':
                raise ValueError('native placement replay currently requires a compiled world node')
            if not _matches_source_transform(_node_data(node,site['node_evidence']['sha256']),site['model'],matrix):
                raise ValueError('claimed model/placement does not occur in the native world node')


def validate_project_assets(project, project_dir):
    """Return blocking provenance/import failures. A legacy project has no story contract."""
    if 'story' not in project:
        return []
    story = project.get('story')
    if not isinstance(story, dict):
        return ['story must be an object']
    required = story.get('named_assets')
    if not isinstance(required, list):
        return ['story.named_assets must list the exact named assets (or [] for none)']
    records = project.get('assets', [])
    errors, seen = [], set()
    if not isinstance(records, list):
        return ['assets must be an array']
    for entry in required:
        if not isinstance(entry,dict) or not all(_meaningful(entry.get(k)) for k in ('id','identity','kind')):
            errors.append('invalid named asset requirement')
            continue
        asset_id = entry['id']
        if asset_id in seen or entry['kind'] not in FORMATS:
            errors.append(f'{asset_id}: duplicate required id or unknown kind')
            continue
        seen.add(asset_id)
        matches = [r for r in records if isinstance(r,dict) and r.get('id') == asset_id]
        if len(matches) != 1:
            errors.append(f'{asset_id}: expected exactly one prepared asset')
            continue
        try:
            _validate_asset(matches[0], entry, Path(project_dir))
        except (ValueError, OSError, KeyError, TypeError, IndexError, OverflowError, ImportError, struct.error) as err:
            errors.append(f'{asset_id}: {err}')
    try:
        selection = select_assets(project,project_dir)
    except (OSError, KeyError, ValueError, TypeError, AttributeError) as err:
        errors.append(f'cannot resolve requested world resources: {err}')
        return errors
    errors.extend(selection['unresolved'])
    for item in selection['matches']:
        allowed = item['identities']
        candidates = [r['identity'] for r in required if isinstance(r,dict)
                      and r.get('kind') == item['kind'] and _meaningful(r.get('identity'))]
        matches = [i for i in candidates if (i in allowed if allowed else i.startswith(item['world']+':'))]
        if not matches:
            errors.append(f'explicit {item["name"]} missing from named asset requirements ({item["quote"]})')
        for identity in matches:
            expected = item.get('original_sha256',{}).get(identity)
            for asset in (r for r in records if expected and isinstance(r,dict) and r.get('identity') == identity):
                try:
                    receipt = json.loads(_open_record(project_dir,asset.get('import_evidence')).read_text('utf8'))
                    original = _open_record(project_dir,receipt.get('original'))
                    if file_hash(original) != expected:
                        raise ValueError('original bytes differ from the world catalog')
                    if asset.get('sha256') != item['prepared_sha256'][identity]:
                        raise ValueError('prepared asset differs from the cataloged representation')
                except (ValueError,OSError,TypeError,KeyError) as err:
                    errors.append(f'{identity}: {err}')
    return errors


def validate_screen_assets(project, root, screening, revision):
    """Bind the renderer's opened resources and visibility pass to the decoded shot."""
    requirements = project.get('story', {}).get('named_assets', [])
    if not requirements:
        return []
    from PIL import Image
    import numpy as np
    errors = []
    try:
        context_by_site={}
        if project.get('story',{}).get('beats') or project.get('story',{}).get('require_site_context'):
            context_by_site=json.loads((ROOT/'examples/engine_proofs/dota_assets.json').read_text('utf8')).get('site_context',{})
        report = json.loads(_open_record(root,screening.get('placement_evidence')).read_text('utf8'))
        expected = {key:revision.get(key) for key in ('source','video')}
        if report.get('revision') != expected or not all(expected.values()):
            raise ValueError('placement evidence is for a different scene or movie')
        opened = {}
        for role, sha in expected.items():
            artifact, = [r for r in screening['artifacts'] if r.get('role') == role]
            opened[role] = _open_record(root,artifact)
            if artifact['sha256'] != sha:
                raise ValueError(f'placement {role} differs from review revision')
        movie = opened['video']
        uses = report['assets']
        prepared = {r['id']:r for r in project['assets'] if isinstance(r,dict) and 'id' in r}
        decoded = {}
        for named in requirements:
            key = named['id']
            entries = [e for e in uses if e.get('id') == key]
            if len(entries) != 1 or key not in prepared:
                errors.append(f'{key}: no unique renderer use')
                continue
            use, = entries
            asset = prepared[key]
            receipt = json.loads(_open_record(root,asset['import_evidence']).read_text('utf8'))
            if (use.get('identity') != named['identity'] or use.get('asset_sha256') != asset['sha256']
                    or use.get('dependencies',{}) != receipt.get('dependencies',{})
                    or use.get('components',[]) != receipt.get('components',[])):
                errors.append(f'{key}: renderer opened different bytes or game identity')
                continue
            if named['kind'] == 'sound':
                roots = {'project':root,'repo':ROOT,'resources':RESOURCES,'game':ROOT/'_game'}
                source = _open_record(roots[asset.get('root','project')],asset)
                if source.suffix.lower()=='.vsnd_c':
                    source = _open_record(root,receipt['proof'])
                _audible_placement(source,movie,use)
                continue
            frames = use.get('frames')
            if not isinstance(frames,list) or not frames:
                errors.append(f'{key}: no visible evidence in the movie')
                continue
            if named['identity'] in context_by_site:
                selectors=_context_selectors(project,named['identity'],context_by_site[named['identity']])
                if selectors:
                    roots={'project':root,'repo':ROOT,'resources':RESOURCES,'game':ROOT/'_game'}
                    frames=frames+_site_witnesses(root,use,receipt,selectors,select_assets(project,root),roots[asset.get('root','project')])
            for record in frames:
                frame = record['frame']
                if type(frame) is not int or frame < 0:
                    raise ValueError('expected a nonnegative, zero-based frame number')
                method = record.get('method')
                if method != 'object_id' and not (
                        method == 'independent_visual' and _meaningful(record.get('observer'))
                        and _meaningful(record.get('observation'))):
                    raise ValueError(f'{key}: missing visibility pass or independent observation')
                with Image.open(_open_record(root,record['mask'])) as im:
                    mask = np.array(im.convert('L')) > 127
                with Image.open(_open_record(root,record['picture'])) as im:
                    picture = np.array(im.convert('RGB'))
                if mask.shape != picture.shape[:2] or not np.any(mask):
                    raise ValueError(f'{key}: empty or mismatched on-screen object mask')
                if 'without' in record:
                    with Image.open(_open_record(root,record['without'])) as im:
                        other=np.array(im.convert('RGB'))
                    if other.shape!=picture.shape or np.abs(other.astype(np.int16)-picture)[mask].mean()<3:
                        raise ValueError(f'{key}: marked native entity has no visible effect on the actual geometry pass')
                if frame not in decoded:
                    raw = subprocess.check_output(['ffmpeg','-nostdin','-v','error','-i',str(movie),
                        '-vf',f'select=eq(n\\,{frame})','-frames:v','1','-c:v','png',
                        '-f','image2pipe','-'],stderr=subprocess.PIPE,timeout=90)
                    with Image.open(io.BytesIO(raw)) as im:
                        decoded[frame] = np.array(im.convert('RGB'))
                if decoded[frame].shape != picture.shape:
                    raise ValueError('picture dimensions differ from decoded movie')
                error = np.abs(decoded[frame].astype(np.int16)-picture)
                # Only a codec tolerance. This does not measure recognition, style or beauty.
                if error.mean() > 12 or error[mask].mean() > 18:
                    raise ValueError(f'{key}: witness pixels do not match the decoded frame')
    except (ValueError,OSError,KeyError,AttributeError,TypeError,IndexError,
            subprocess.SubprocessError) as err:
        errors.append(f'placement: {err}')
    return errors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('project', type=Path)
    parser.add_argument('--select',action='store_true',help='Resolve prompt names against local catalogs before building the scene.')
    parser.add_argument('--index-dota',action='store_true',help='Refresh the private installed-unit and localization index in A8_RESOURCES/dota-content.')
    parser.add_argument('--lookup',metavar='WORDS',help='Find alternative native animation, sound, particle, map or model locators by path words.')
    parser.add_argument('--archive',choices=('game','map'),default='game')
    args = parser.parse_args()
    project = json.loads(args.project.read_text(encoding='utf-8-sig'))
    if args.index_dota:
        _dota_unit_index(RESOURCES/'dota-content/asset-index.json')
    if args.lookup:
        matches=search_installed(args.lookup,args.archive)
        print(json.dumps(matches,ensure_ascii=False,indent=2))
        return int(not matches['total'])
    if args.select:
        selection = select_assets(project,args.project.resolve().parent)
        print(json.dumps(selection,ensure_ascii=False,indent=2))
        return int(bool(selection['unresolved']))
    if not isinstance(project.get('story'), dict):
        parser.error('missing story contract')
    errors = validate_project_assets(project,args.project.resolve().parent)
    print(json.dumps({'ready':not errors,'errors':errors},ensure_ascii=False,indent=2))
    return int(bool(errors))


if __name__ == '__main__':
    raise SystemExit(main())
