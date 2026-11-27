"""Find production assets in local libraries and stage the selected cast in Blender."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import tempfile
from urllib.parse import unquote
from urllib.request import Request, urlopen

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.resource_paths import RESOURCES, ROOT
from tools.render_storage import file_lock
from tools.world_preflight import _literal_matches, file_hash


MODEL_FORMATS = {'.glb', '.gltf', '.blend'}
FORMATS = MODEL_FORMATS | {'.hdr', '.exr'}
# Private or third-party libraries can supply their own aliases and clip vocabulary.
ALIASES = {
    'robot expressive': ['робот*', 'robot*'],
    'ratchet wrench': ['гаечн* ключ*', 'трещотк*', 'wrench'],
    'metal tool chest': ['ящик* с инструмент*', 'шкаф* для инструмент*', 'tool chest'],
    'hanging industrial lamp': ['подвесн* ламп*', 'hanging lamp'],
    'industrial wall sconce': ['настенн* светильник*', 'wall sconce'],
    'old tyre': ['шин*', 'покрышк*', 'tire', 'tyre'],
    'shrub': ['куст*', 'shrub*'], 'grass medium': ['трав*', 'grass'],
    'modular factory facade': ['фабрик*', 'завод*', 'factory'],
    'bench vice': ['тиск*', 'vise', 'vice'],
    'metal jerrycan green': ['канистр*', 'jerrycan'],
    'steel frame shelves': ['стеллаж*', 'shelves'],
    'sunny country road': ['загородн* дорог*', 'country road'],
    'fox': ['лиса', 'лису', 'лисиц*', 'лисён*', 'лисен*'],
    'lantern': ['фонар*'], 'sheen chair': ['бархатн* кресл*'],
}
CLIPS = {
    'walking': ['идёт', 'идет', 'шага*', 'ходит', 'проходит', 'walk*'],
    'running': ['бежит', 'пробега*', 'run*'],
    'wave': ['машет', 'помаха*', 'приветству*', 'wav*'],
    'jump': ['прыга*', 'прыгну*', 'перепрыг*', 'jump*'],
    'sitting': ['садится', 'сидит', 'sit*'], 'standing': ['встаёт', 'встает', 'stand*'],
    'dance': ['танцу*', 'dance*', 'dancing'], 'idle': ['стоит', 'ждёт', 'ждет', 'wait*', 'idle'],
    'yes': ['кива*', 'nod*'], 'thumbs up': ['большой палец', 'thumbs up'],
}
CLIPS.update(walk=CLIPS['walking'],run=CLIPS['running'],survey=['осматривает*','оглядывает*','survey*'])


def khronos_catalog():
    return read(ROOT/'docs/gltf_library.json')


def remote_matches(text):
    matches = []
    for row in khronos_catalog()['assets']:
        hit = match(text,terms(row['label'],[row['name']],ALIASES))
        if hit:
            matches.append({'name':row['name'],'label':row['label'],'matched':hit[2],'tags':row['tags']})
    return matches


def fetch_sample(name):
    """Install a selected Khronos binary and its attribution, both pinned Git objects."""
    catalog = khronos_catalog()
    row = next((r for r in catalog['assets'] if r['name'].casefold()==name.casefold()),None)
    if row is None:
        raise ValueError(f'No indexed binary asset named {name!r}')
    revision = catalog['revision']
    name = row['name']
    relative = f'Models/{name}'
    source = f"{catalog['repository']}/tree/{revision}/{relative}"
    base = f'https://raw.githubusercontent.com/KhronosGroup/glTF-Sample-Assets/{revision}/{relative}/'
    parent = RESOURCES/'production/Khronos'
    parent.mkdir(parents=True,exist_ok=True)
    with file_lock(parent/(name+'.lock'),timeout=180):
        return _install_sample(parent,name,row,source,base,revision)


def _install_sample(parent, name, row, source, base, revision):
    dest = parent/name
    model = row['file']

    def download(suffix, target, expected):
        with urlopen(Request(base+suffix,headers={'User-Agent':'Admiral8-Renders/1.0'}),timeout=45) as response:
            with target.open('xb') as out:
                while block := response.read(1024*1024):
                    out.write(block)
        if git_blob(target)!=expected:
            raise ValueError(f'Published file differs from the pinned Git tree: {suffix}')

    def git_blob(path):
        digest = hashlib.sha1(f'blob {path.stat().st_size}\0'.encode())
        with path.open('rb') as stream:
            while block := stream.read(1024*1024):
                digest.update(block)
        return digest.hexdigest()

    if dest.exists():
        if git_blob(dest/model)!=row['blob'] or git_blob(dest/'metadata.json')!=row['metadata_blob']:
            raise ValueError(f'Existing library entry differs from pinned assets: {dest}')
        sidecar = read(dest/(model+'.asset.json'))
        if sidecar['source']!=source or sidecar['sha256']!=file_hash(dest/model):
            raise ValueError(f'Existing asset metadata differs from the registered source: {dest}')
        return dest/model
    with tempfile.TemporaryDirectory(dir=parent) as tmp:
        pending = Path(tmp)/name
        pending.mkdir()
        download('metadata.json',pending/'metadata.json',row['metadata_blob'])
        legal = read(pending/'metadata.json').get('legal',[])
        licences = sorted({line.get('spdx') or line.get('license','') for line in legal})
        if not licences or not set(licences)<={'CC0-1.0','CC-BY-4.0','CC-BY-3.0'}:
            raise ValueError(f'{name}: automatic acquisition requires CC0 or CC-BY terms; inspect {source}')
        download('glTF-Binary/'+model,pending/model,row['blob'])
        meta = {'name':row['label'],'source':source,'version':revision,'sha256':file_hash(pending/model),
                'rights':', '.join(licences),'credit':legal}
        write(pending/(model+'.asset.json'),meta)
        pending.rename(dest)
    return dest/model


def words(name):
    return re.sub(r'[^\w]+|_', ' ', re.sub(r'(?<=[a-z])(?=[A-Z])', ' ', name)).strip().casefold()


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def write(path, value):
    path = Path(path)
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, encoding='utf8', delete=False) as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
        temp = Path(stream.name)
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def gltf_header(path):
    if path.suffix.lower() == '.gltf':
        return read(path)
    with path.open('rb') as stream:
        header = stream.read(20)
        if len(header) != 20:
            raise ValueError('truncated GLB')
        magic, version, length, chunk, kind = struct.unpack('<4s4I', header)
        if (magic, version, kind) != (b'glTF', 2, 0x4e4f534a) or length != path.stat().st_size or chunk > length - 20:
            raise ValueError('invalid GLB header')
        return json.loads(stream.read(chunk))


def roots(libraries):
    locations = {'builtins': ROOT/'assets/models', 'props': RESOURCES/'props',
                 'sets': RESOURCES/'sets', 'library': RESOURCES/'production'}
    for i, folder in enumerate(libraries):
        locations[f'extra-{i+1}'] = (RESOURCES / Path(folder).expanduser()).resolve()
    return locations


def resource_path(root, relative):
    path = (root / relative).resolve()
    if Path(relative).is_absolute() or not path.is_relative_to(root.resolve()):
        raise ValueError(f'asset path outside library: {relative}')
    if not path.is_file():
        raise ValueError(f'missing asset file: {relative}')
    return path


def metadata(path):
    custom = path.with_name(path.name+'.asset.json')
    if custom.is_file():
        return read(custom)
    if path.resolve() == (ROOT/'assets/models/RobotExpressive.glb').resolve():
        pin = read(ROOT/'examples/engine_proofs/acting_resources.json')
        source = pin['files'][path.name]
        return dict(name='Robot Expressive', kind='character', aliases=['RobotExpressive'],
                    source=source['url'], rights=pin['license'], sha256=source['sha256'],
                    credit=pin['credit'], version='three.js '+source['sha256'][:12])
    manifest = path.parent/'source.json'
    if manifest.is_file():
        record = read(manifest)
        files = record.get('files', [])
        if isinstance(files, list):
            files = {x['path']: x for x in files}
        else:
            files = {x.get('name',key):x for key,x in files.items()}
        entry = files.get(path.name, {})
        if entry:
            name = record.get('id', path.stem)
            return dict(name=name, source=record.get('page') or entry.get('url'),
                        rights=record.get('license'), sha256=entry.get('sha256'),
                        version=record.get('retrieved') or entry.get('sha256','')[:12],
                        dependencies={k:v['sha256'] for k,v in files.items() if v.get('sha256') and k!=path.name})
    return {}


def terms(name, aliases, vocabulary):
    label = words(name)
    matches = [label, *aliases]
    for term, extra in vocabulary.items():
        if re.search(r'\b'+re.escape(term)+r'\b', label):
            matches.extend(extra)
    return list(dict.fromkeys(x for x in matches if x))


def match(text, labels):
    hits = [(len(m[0].split()), m.start(), m[0]) for label in labels for m in _literal_matches(text,label)]
    if hits:
        return max(hits,key=lambda row:(row[0],-row[1]))


def describe(path, base, prefix, text):
    meta = metadata(path)
    name = meta.get('name',path.stem)
    labels = terms(name,meta.get('aliases',[]),ALIASES)
    hit = match(text, labels)
    if not hit:
        return None
    model = path.suffix.lower() in {'.glb','.gltf'}
    doc = gltf_header(path) if model else {}
    clips = [a['name'] for a in doc.get('animations',[]) if a.get('name') and a.get('channels')]
    if not model:
        clips = list(meta.get('clips', []))
    kind = meta.get('kind') or ('lighting' if path.suffix.lower() in {'.hdr','.exr'}
                                 else 'character' if doc.get('skins') else 'prop')
    selection = {}
    for clip in clips:
        label = words(clip)
        phrases = [label, *meta.get('clip_aliases',{}).get(clip,[]), *CLIPS.get(label,[])]
        found = match(text, phrases)
        if found:
            selection.setdefault(found[1],{'name':clip, 'matched':found[2]})
    rel = path.relative_to(base).as_posix()
    asset = dict(id=f'{prefix}/{rel}', name=name, kind=kind, root=prefix, path=rel,
                 source=meta.get('source'), rights=meta.get('rights'), clips=clips,
                 performance=[selection[pos] for pos in sorted(selection)], matched=hit[2])
    for key in ('sha256','credit','version','source_fps','collection','dependencies','height_m',
                'location','rotation_degrees','scale','relight'):
        if key in meta:
            asset[key] = meta[key]
    return asset


def discover(prompt, libraries=()):
    configured = [p for p in os.environ.get('A8_ASSET_LIBRARIES','').split(os.pathsep) if p]
    registry = RESOURCES/'production/libraries.json'
    if registry.is_file():
        configured.extend(registry.parent / Path(entry).expanduser()
                          for entry in read(registry)['libraries'])
    directories = dict.fromkeys(Path(p).expanduser().resolve() for p in [*libraries, *configured])
    # Project files can move together with A8_RESOURCES. External libraries keep their full path.
    libraries = [p.relative_to(RESOURCES).as_posix() if p.is_relative_to(RESOURCES) else str(p)
                 for p in directories]
    locations = roots(libraries)
    candidates, issues = [], []
    for key, base in locations.items():
        if not base.is_dir():
            if key.startswith('extra-'):
                issues.append(f'Missing library: {base}')
            continue
        for path in sorted(base.rglob('*')):
            if path.suffix.lower() not in FORMATS or not path.is_file():
                continue
            try:
                row = describe(path,base,key,prompt)
                if row:
                    candidates.append(row)
            except (OSError, ValueError, KeyError, TypeError, struct.error) as err:
                issues.append(f'{key}/{path.relative_to(base)}: {err}')
    # A source whose licence/identity is unknown remains available for inspection.
    ranked = sorted(candidates,key=lambda r:(-len(r['matched'].split()),-len(r['performance']),r['id']))
    selected, used = [], set()
    for row in ranked:
        group = (row['kind'],row['matched'].casefold())
        if group in used or not row['rights'] or not row['source']:
            continue
        base = locations[row['root']]
        try:
            verified = verify_source(base,row)
        except (ValueError,OSError) as err:
            issues.append(f"{row['id']}: {err}")
            continue
        row.update(verified)
        used.add(group)
        selected.append(row.copy())
    used_terms = {r['matched'].casefold() for r in selected}
    available = [r for r in remote_matches(prompt) if r['matched'].casefold() not in used_terms]
    recipe = {'libraries':libraries,'selected':selected,'acquire':[r['name'] for r in available]}
    return recipe, {'candidates':ranked,'available_to_fetch':available,'issues':issues}


def verify_source(base, asset):
    path = resource_path(base,asset['path'])
    actual = file_hash(path)
    if asset.get('sha256') and actual != asset['sha256']:
        raise ValueError('model/lighting file differs from recorded SHA-256')
    deps = dict(asset.get('dependencies') or {})
    if path.suffix.lower() in {'.gltf','.glb'}:
        doc = gltf_header(path)
        for item in [*doc.get('buffers',[]),*doc.get('images',[])]:
            uri = item.get('uri')
            if uri and not uri.startswith('data:'):
                deps.setdefault(unquote(uri),None)
    measured = {}
    for relative, expected in deps.items():
        local = resource_path(base,path.parent.relative_to(base)/relative)
        measured[relative] = file_hash(local)
        if expected and measured[relative] != expected:
            raise ValueError(f'dependency differs from recorded SHA-256: {relative}')
    return {'sha256':actual, 'dependencies':measured}


def install_selection(project, name):
    installed = fetch_sample(name)
    root = RESOURCES/'production'
    # An explicit choice also works if the brief names the performer in
    # another language or the artist chose a model for its visual properties.
    label = metadata(installed)['name']
    row = describe(installed,root,'library',project['prompt']+'\n'+label)
    row.update(verify_source(root,row))
    cast = project['production_resources']
    if not any(r['id']==row['id'] for r in cast['selected']):
        cast['selected'].append(row)
        cast.pop('stage',None)
    cast['acquire'] = [v for v in cast.get('acquire',[]) if v.casefold()!=name.casefold()]
    return installed


def stage(project_path):
    p = Path(project_path).resolve()
    with file_lock(p.parent/'qa/resource-stage.lock',timeout=180):
        return stage_locked(p)


def stage_locked(p):
    from tools.paths import BLENDER
    project = read(p)
    casting = project['production_resources']
    for name in list(casting.get('acquire',[])):
        install_selection(project,name)
        write(p,project)
    locations = roots(casting['libraries'])
    selections = casting['selected']
    if not selections:
        raise ValueError('No selected assets. Add a matching library or choose a verified candidate.')
    recipe = {'fps':project.get('story',{}).get('fps') or 24,'assets':[]}
    if recipe['fps'] <= 0 or not isinstance(recipe['fps'],int):
        raise ValueError('Use a positive integer FPS for this staging scene')
    for row in selections:
        if not row.get('sha256') or not row.get('source') or not row.get('rights'):
            raise ValueError(f"{row.get('id')}: source, rights and checksum are required")
        base = locations[row['root']]
        verified = verify_source(base,row)
        asset = dict(row,**verified)
        asset['file'] = str(resource_path(base,row['path']))
        recipe['assets'].append(asset)
    recipe['builder'] = {name:file_hash(ROOT/'tools'/name) for name in
                         ('blender/stage_resources.py','blender/native_performance.py','media_color.py')}
    fingerprint = hashlib.sha256(json.dumps(recipe,sort_keys=True).encode()).hexdigest()[:16]
    scenes = p.parent/'scenes'
    scenes.mkdir(exist_ok=True)
    base = 'resources-'+fingerprint
    version = 1
    while True:
        directory = scenes/(base if version==1 else f'{base}-{version}')
        dest = directory/'assets.blend'
        receipt_path = directory/'import.json'
        if not directory.exists():
            break
        if dest.is_file() and receipt_path.is_file():
            try:
                if file_hash(dest)==read(receipt_path).get('scene_sha256'):
                    break
            except (OSError, ValueError):
                pass
        # Preserve edits and any partial output from prior versions. Publish
        # the clean baseline alongside the original, in a fresh directory.
        version += 1
    if not directory.exists():
        with tempfile.TemporaryDirectory(dir=scenes,prefix='.stage-') as tmp:
            tmp = Path(tmp)
            publish = tmp/'publish'
            publish.mkdir()
            write(tmp/'plan.json',recipe)
            subprocess.run([BLENDER,'-b','--factory-startup','--disable-autoexec','--python-exit-code','2',
                            '-P',str(ROOT/'tools/blender/stage_resources.py'),'--',str(tmp/'plan.json'),
                            str(publish/'assets.blend'),str(publish/'import.json')],check=True)
            if not (publish/'assets.blend').is_file() or not (publish/'import.json').is_file():
                raise ValueError('Blender did not produce the editable scene and import receipt')
            receipt = read(publish/'import.json')
            receipt['scene_sha256'] = file_hash(publish/'assets.blend')
            write(publish/'import.json',receipt)
            publish.rename(directory)
    receipt = read(receipt_path)
    latest = read(p)
    if latest['production_resources']!=casting:
        raise ValueError(f'Selections changed during staging. The completed scene is preserved at {dest}')
    prior = casting.get('stage')
    if prior:
        prior_file = (p.parent/prior['path']).resolve()
        if prior_file!=dest and prior_file.is_relative_to(scenes) and prior_file.is_file():
            live_sha = file_hash(prior_file)
            if live_sha!=prior['sha256']:
                latest['production_resources']['working_edit'] = {'path':prior['path'],'sha256':live_sha,
                                                                  'baseline_sha256':prior['sha256']}
    latest['production_resources']['stage'] = {'path':dest.relative_to(p.parent).as_posix(),
            'sha256':receipt['scene_sha256'],'receipt':receipt_path.relative_to(p.parent).as_posix()}
    write(p,latest)
    return dest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('project',type=Path)
    parser.add_argument('--stage',action='store_true',help='Import the current selections into an editable packed blend')
    parser.add_argument('--search',help='Find available binary models in the pinned free Khronos catalog')
    parser.add_argument('--fetch',metavar='MODEL',help='Install one chosen catalog entry and add it to this project')
    parser.add_argument('--refresh',action='store_true',help='Search again and add new matches; preserve chosen cues and transforms')
    parser.add_argument('--asset-library',type=Path,action='append',default=[],help='Add a local library to this project')
    args = parser.parse_args()
    try:
        if args.search:
            query = words(args.search)
            for row in khronos_catalog()['assets']:
                if query in words(row['label']) or query in words(row['name']) or match(query,terms(row['label'],[],ALIASES)):
                    print(f"{row['name']}: {row['label']} ({', '.join(row['tags'])})")
            return
        if args.refresh or args.asset_library:
            project = read(args.project)
            prior = project.get('production_resources',{})
            library = [RESOURCES / Path(folder).expanduser() for folder in prior.get('libraries', [])]
            library.extend(args.asset_library)
            result, candidates = discover(project['prompt'],library)
            chosen = prior.get('selected',[])
            ids = {r['id'] for r in chosen}
            result['selected'] = [*chosen,*(r for r in result['selected'] if r['id'] not in ids)]
            project['production_resources'] = result
            write(args.project,project)
            write(args.project.parent/'qa/resource-candidates.json',candidates)
        if args.fetch:
            project = read(args.project)
            print(install_selection(project,args.fetch))
            write(args.project,project)
        if args.stage:
            print(stage(args.project))
        elif not args.fetch:
            print(json.dumps(read(args.project)['production_resources'],ensure_ascii=False,indent=2))
    except (OSError,ValueError,KeyError,RuntimeError,subprocess.CalledProcessError) as err:
        parser.error(str(err))


if __name__ == '__main__':
    main()
