"""Validate the story carried by a production workspace and the evidence for its edit.

Frame intervals are zero based, with an exclusive end. A blind reader describes
what they saw before the author maps their observations to the requested beats.
This checks the files and coverage, not the truth of a reader's interpretation.
"""
import ast
import hashlib
import json
import math
import os
from pathlib import Path, PureWindowsPath
import re
import subprocess


INTERACTIONS = {'observation','prop_transfer','obstacle_route','grip_sequence','screen_motion'}
MOTION_EVENTS = {'acceleration','overtake','exit','stop','start'}


def initial_story():
    return {'form': '', 'subject': '', 'intent': '', 'world': '', 'items': [], 'freedom': '',
            'fps': None, 'frames': None, 'target_size': [], 'named_assets': [], 'beats': []}


def story_digest(project):
    contract = {k: project.get(k) for k in ('prompt', 'story', 'shots')}
    story = project.get('story')
    if isinstance(story, dict) and _uses_direction(story):
        contract['brief'] = project.get('brief')
        criteria = []
        for req in project.get('requirements') or []:
            if isinstance(req, dict):
                scope = {key:req.get(key) for key in ('id','domain','criterion')}
                if req.get('status') == 'not_applicable':
                    scope['not_applicable'] = req.get('reason')
                criteria.append(scope)
        contract['criteria'] = criteria
    canonical = json.dumps(contract, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _uses_direction(story):
    # An existing hero/payoff contract keeps its original rules and hash.
    return 'hero' not in story or any(story.get(k) for k in ('form', 'subject', 'intent'))


def direction_errors(story):
    """Validate the artistic choice without inferring a style from a prompt keyword."""
    problems = []
    if _uses_direction(story):
        for key in ('form', 'subject', 'intent'):
            if not _text(story.get(key)):
                problems.append(f'story.{key}: describe this work in your own terms')
    elif 'audio' not in story:
        return problems
    audio = story.get('audio')
    if (not isinstance(audio, dict) or audio.get('mode') not in ('open', 'silent', 'required')
            or not _text(audio.get('reason'))):
        problems.append('story.audio: choose open, silent or required and explain why')
    return problems


def _span(value, stop):
    return (isinstance(value, list) and len(value) == 2 and
            all(type(n) is int for n in value) and 0 <= value[0] < value[1] <= stop)


def _size(value):
    return (isinstance(value, list) and len(value) == 2 and
            all(type(n) is int and n > 0 for n in value))


def _names(value):
    return isinstance(value, list) and bool(value) and all(_text(v) for v in value)


def _types(beat):
    value = beat.get('interaction')
    return [value] if isinstance(value, str) else value


def _required(beat):
    return ({'prop_transfer' if k == 'transfer' else k for k in beat.get('checks', [])}
            | (set(_types(beat)) - {'observation'}))


def contract_errors(project, root):
    story = project.get('story')
    if not isinstance(story, dict):
        return ['story: add a current story contract to this workspace before production admission']
    problems = []
    directional = _uses_direction(story)
    problems.extend(direction_errors(story))
    for key in (('freedom',) if directional else ('world', 'hero', 'payoff', 'freedom')):
        if not _text(story.get(key)):
            problems.append(f'story.{key}: state the creative intent')
    if not _text(project.get('prompt')):
        problems.append('story: original prompt required')
    pixel_style = story.get('pixel_grid_request')
    if pixel_style is not None and (not _text(pixel_style) or pixel_style not in project.get('prompt','')):
        problems.append('story.pixel_grid_request: cite the requested deliberate native pixel treatment')
    items = story.get('items')
    if not isinstance(items, list) or not all(_text(item) for item in items):
        problems.append('story.items: expected names of story objects (empty for a prop-free story)')
    total = story.get('frames')
    if type(total) is not int or total <= 0:
        problems.append('story.frames: positive duration in frames required')
        total = 0
    fps = story.get('fps')
    if type(fps) is not int or fps <= 0 or not _size(story.get('target_size')):
        problems.append('story: expected positive fps and intended target_size')
    shots = {}
    cursor = 0
    raw_shots = project.get('shots')
    for shot in raw_shots if isinstance(raw_shots, list) else []:
        if not isinstance(shot, dict):
            problems.append('shots: expected an object describing each cut')
            continue
        name, interval = shot.get('id'), shot.get('frames')
        if not _text(name) or name in shots or not _text(shot.get('purpose')) or not _span(interval, total):
            problems.append('shots: unique id, purpose and a valid frame range required')
            continue
        shots[name] = interval
        if interval[0] != cursor:
            problems.append(f'shots.{name}: cut leaves a gap or overlaps the previous shot')
        cursor = interval[1]
    if not shots or cursor != total:
        problems.append('shots: edit must cover the entire story including the ending')
    beats = story.get('beats')
    if not isinstance(beats, list) or not beats:
        problems.append('story.beats: specify the essential visible states or actions')
        beats = []
    ids = set()
    for beat in beats:
        if not isinstance(beat, dict):
            problems.append('story.beats: expected an action object')
            continue
        name, shot, interval = beat.get('id'), beat.get('shot'), beat.get('frames')
        if not _text(name) or name in ids or not _text(beat.get('action')):
            problems.append('story.beats: unique id and observable action required')
            continue
        ids.add(name)
        if not _text(shot) or shot not in shots or not _span(interval, total):
            problems.append(f'beat {name}: action must have a real shot and frame interval')
        elif interval[0] < shots[shot][0] or interval[1] > shots[shot][1]:
            problems.append(f'beat {name}: action falls outside its shot')
        types = _types(beat)
        if not _names(types) or not set(types).issubset(INTERACTIONS):
            problems.append(f'beat {name}: declare a supported interaction type')
            continue
        checks = beat.get('checks', [])
        if not isinstance(checks, list) or any(not _text(k) or k not in
                (INTERACTIONS-{'observation'}) | {'transfer'} for k in checks):
            problems.append(f'beat {name}: specify applicable machine checks, or an empty list')
            continue
        if 'screen_motion' in _required(beat):
            events = beat.get('motion_events')
            if not _names(events) or not set(events).issubset(MOTION_EVENTS):
                problems.append(f'beat {name}: name the requested visible motion_events')
        if 'obstacle_route' in _required(beat):
            scope = beat.get('route_scope')
            if not isinstance(scope, dict) or not all(_names(scope.get(k)) for k in ('tracks','obstacles')):
                problems.append(f'beat {name}: name occupied bodies/cargo and barriers in route_scope')
    try:
        from tools.world_preflight import validate_project_assets
        problems.extend(validate_project_assets(project, root))
    except ImportError as exc:
        problems.append(f'asset preflight is unavailable: {exc}')
    return problems


def _verified(root, record):
    if not isinstance(record, dict) or not _text(record.get('path')):
        raise ValueError('expected a project-relative path and SHA-256')
    rel = PureWindowsPath(record['path'])
    if rel.anchor or '..' in rel.parts or ':' in str(rel):
        raise ValueError('path outside the workspace')
    path = (root / record['path']).resolve(strict=True)
    if not path.is_relative_to(root):
        raise ValueError('path resolves outside the workspace')
    with path.open('rb') as stream:
        actual = hashlib.file_digest(stream, 'sha256').hexdigest()
    if actual != record.get('sha256'):
        raise ValueError(f'file changed: {record["path"]}')
    return path


def _json(root, record):
    data = json.loads(_verified(root, record).read_text(encoding='utf-8-sig'))
    if not isinstance(data, dict):
        raise ValueError('evidence must be a JSON object')
    return data


def _linked_uris(path):
    """Read linked media from common editable documents without loading their dependencies."""
    from xml.etree import ElementTree
    import struct

    suffix = path.suffix.lower()
    if suffix in ('.gltf', '.glb'):
        if suffix == '.glb':
            with path.open('rb') as stream:
                header = stream.read(20)
                if len(header) != 20:
                    raise ValueError(f'Truncated glTF header in {path.name}')
                magic, version, total, size, kind = struct.unpack('<4s4I', header)
                if ((magic,version,kind) != (b'glTF',2,0x4e4f534a)
                        or total != path.stat().st_size or size > total - 20):
                    raise ValueError(f'Invalid glTF JSON chunk in {path.name}')
                doc = json.loads(stream.read(size))
        else:
            doc = json.loads(path.read_text(encoding='utf-8-sig'))
        for kind in ('images', 'buffers'):
            for item in doc.get(kind, []):
                if 'uri' in item:
                    yield item['uri']
    elif suffix == '.svg':
        try:
            doc = ElementTree.parse(path)
        except ElementTree.ParseError as exc:
            raise ValueError(f'Invalid SVG in {path.name}') from exc
        for node in doc.iter():
            tag = node.tag.rsplit('}', 1)[-1]
            if '{http://www.w3.org/XML/1998/namespace}base' in node.attrib:
                raise ValueError(f'Use document-relative assets before packaging {path.name}')
            for key, value in node.attrib.items():
                if tag != 'a' and key.rsplit('}', 1)[-1] == 'href':
                    yield value
            styles = [node.attrib.get('style','')]
            if tag == 'style':
                styles.append(node.text or '')
            for css in styles:
                for match in re.finditer(r'url\(\s*([^)]*?)\s*\)', css, re.I):
                    yield match.group(1).strip('"\'')


def _verify_portable_links(members):
    from urllib.parse import unquote, urlsplit

    for document in members:
        for uri in _linked_uris(document):
            if not isinstance(uri, str):
                raise ValueError(f'Invalid linked asset in {document.name}')
            if uri.startswith('#') or uri.lower().startswith('data:'):
                continue
            parsed = urlsplit(uri)
            rel = unquote(parsed.path)
            if not rel or parsed.scheme or parsed.netloc or PureWindowsPath(rel).anchor:
                raise ValueError(f'{document.name}: absolute or external asset is not packaged')
            if (document.parent / rel).resolve() not in members:
                raise ValueError(f'{document.name}: linked asset missing from source manifest: {rel}')


def source_members(root, artifacts):
    """Verify declared inputs and statically imported local authoring modules."""
    source = _verified(root, artifacts.get('source'))
    members = {source}
    local_packages = set()
    if 'source_manifest' in artifacts:
        manifest = _json(root, artifacts['source_manifest'])
        files = manifest.get('files')
        if not isinstance(files, list) or not files:
            raise ValueError('source_manifest.files must list the current authored inputs')
        members.update(_verified(root, item) for item in files)
        if manifest.get('portable') is True:
            _verify_portable_links(members)
            local_packages = {p.relative_to(source.parent).parts[0] for p in members
                              if p.is_relative_to(source.parent) and p.suffix == '.py'
                              and len(p.relative_to(source.parent).parts) > 1}
    if source.suffix.lower() == '.py':
        seen = set()
        pending = [source]
        while pending:
            module = pending.pop()
            if module in seen:
                continue
            seen.add(module)
            tree = ast.parse(module.read_text(encoding='utf-8-sig'), filename=str(module))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imports = [entry.name for entry in node.names]
                    base = source.parent
                elif isinstance(node, ast.ImportFrom):
                    base = module.parent if node.level else source.parent
                    for _ in range(max(node.level-1,0)):
                        base = base.parent
                    imports = [node.module] if node.module else []
                    imports += ['.'.join(filter(None,(node.module,entry.name))) for entry in node.names]
                else:
                    continue
                # A missing sibling was invisible to a search that considered only existing files.
                # Where the manifest ships a Python namespace, its own imported modules must travel.
                required = ([item.name for item in node.names] if isinstance(node, ast.Import)
                            else [node.module] if node.module and not node.level else [])
                for name in required:
                    target = base.joinpath(*name.split('.'))
                    if (name.split('.')[0] in local_packages
                            and not (target.is_dir() or target.with_suffix('.py').is_file())):
                        raise ValueError(f'missing portable Python module: {name}')
                for name in imports:
                    target = base.joinpath(*name.split('.'))
                    for candidate in (target.with_suffix('.py'), target/'__init__.py'):
                        if candidate.is_relative_to(root) and candidate.is_file():
                            resolved = candidate.resolve(strict=True)
                            if not resolved.is_relative_to(root):
                                raise ValueError('local source import resolves outside the workspace')
                            pending.append(resolved)
        missing = seen - members
        if missing:
            raise ValueError('missing authored module hashes: ' + ', '.join(sorted(p.name for p in missing)))
    return members


def _check_video(path, story, audio_mode):
    from tools.skit.grade import video_timing
    timing = video_timing(path)
    if timing['fps'] != story['fps'] or timing['count'] != story['frames']:
        raise ValueError('decoded cadence or duration differs from the story timeline')
    w, h = timing['size']
    tw, th = story['target_size']
    if w*th != h*tw:
        raise ValueError('framing aspect differs from intended format')
    probe = os.environ.get('FFPROBE') or 'ffprobe'
    info = subprocess.check_output([probe, '-v', 'error', '-select_streams', 'a',
                                    '-show_entries', 'stream=index', '-of', 'json', str(path)])
    has_audio = bool(json.loads(info)['streams'])
    sound = story.get('audio', {}).get('mode', 'open')
    if sound == 'required' and not has_audio:
        raise ValueError('required sound is absent from the delivered file')
    if has_audio and audio_mode == 'no_audio_stream':
        raise ValueError('the delivered file has audio; listening is outstanding')
    if not has_audio and audio_mode == 'listened':
        raise ValueError('file contains no audio stream to listen to')
    if audio_mode == 'verified_silence' and (sound != 'silent' or not has_audio):
        raise ValueError('verified_silence describes a silent encoded audio stream')
    if has_audio:
        measured = sound in ('required', 'silent')
        cmd = [os.environ.get('FFMPEG') or 'ffmpeg', '-nostdin', '-nostats', '-v',
               'info' if measured else 'error', '-xerror', '-i', str(path), '-map', '0:a']
        if measured:
            cmd += ['-af', 'astats=metadata=0:measure_perchannel=none:measure_overall=Peak_level']
        result = subprocess.run([*cmd, '-f','null','-'], check=True, capture_output=True)
        if measured:
            values = [float(v) for v in re.findall(rb'Peak level dB:\s*(\S+)', result.stderr)]
            if not values or any(math.isnan(v) or v == math.inf for v in values):
                raise ValueError('could not verify decoded audio samples')
            has_signal = any(math.isfinite(v) for v in values)
            if sound == 'required' and not has_signal:
                raise ValueError('required sound contains only digital silence')
            if sound == 'silent' and has_signal:
                raise ValueError('decoded audio signal contradicts the planned silence')


def _check_detail(root, artifacts, data, story, shots):
    from PIL import Image
    note = data.get('lookdev')
    if not isinstance(note, dict) or not _text(note.get('note')):
        raise ValueError('describe the visible material, face or environment in a native detail render')
    frame = note.get('frame')
    if type(frame) is not int or not 0 <= frame < story['frames']:
        raise ValueError('detail frame falls outside the current edit')
    expected = story['target_size']
    crop = note.get('crop')
    if crop is not None:
        if (not isinstance(crop, list) or len(crop) != 4 or not all(type(n) is int for n in crop)
                or min(crop[:2]) < 0 or min(crop[2:]) <= 0 or crop[0]+crop[2] > expected[0]
                or crop[1]+crop[3] > expected[1]):
            raise ValueError('invalid detail crop in native target pixels')
        expected = crop[2:]
    with Image.open(_verified(root, artifacts.get('lookdev'))) as im:
        im.load()
        if list(im.size) != expected:
            raise ValueError(f'decoded detail dimensions {im.size} differ from native pixels {expected}')
    expected_revision = {k: artifacts[k]['sha256'] for k in ('source','video','lookdev')}
    if note.get('revision') != expected_revision:
        raise ValueError('lookdev review belongs to different source, video or detail image')
    from tools.detail_capture import verify_capture, verify_shot_views
    verify_capture(root,note.get('capture'),artifacts,note,story,_verified)
    verify_shot_views(root, artifacts, data, story, shots, _verified)


def _check_reader(root, data, story, author, revision):
    reading = _json(root, data.get('reading'))
    if (not _text(author) or not _text(reading.get('reviewer')) or
            reading['reviewer'].strip().casefold() == author.strip().casefold()):
        raise ValueError('independent observer and shot author must be identified separately')
    if reading.get('mode') != 'muted_unprompted' or not _text(reading.get('account')):
        raise ValueError('preserve the independent description of the unprompted muted viewing')
    if reading.get('video_sha256') != revision['video']:
        raise ValueError('reading describes another edit')
    maps = data.get('beat_observations')
    observations = reading.get('observations')
    if not isinstance(maps, dict) or not isinstance(observations, list):
        raise ValueError('map each essential beat to actual observations in the reading')
    problems = []
    for beat in story['beats']:
        match = maps.get(beat['id'])
        if isinstance(match, dict):
            if match.get('verdict') != 'recognized':
                problems.append(f'beat {beat["id"]} was missed or remained unclear')
                continue
            index = match.get('index')
        else:
            index = match
        if type(index) is not int or not 0 <= index < len(observations):
            problems.append(f'beat {beat["id"]} was not identified in the independent reading')
            continue
        obs = observations[index]
        if not isinstance(obs, dict) or not _text(obs.get('text')) or not _span(obs.get('frames'),story['frames']):
            problems.append(f'beat {beat["id"]}: provide what the observer saw and when')
            continue
        if obs.get('uncertain') is True:
            problems.append(f'beat {beat["id"]}: the observer marked this observation uncertain')
            continue
        quote = obs.get('quote', obs['text'])
        if not _text(quote) or ' '.join(quote.split()) not in ' '.join(reading['account'].split()):
            problems.append(f'beat {beat["id"]}: cite the observer’s words in the original blind account')
            continue
        a,b = obs['frames']
        x,y = beat['frames']
        if a >= y or x >= b:
            problems.append(f'beat {beat["id"]}: independent observation belongs to a different interval')
    if problems:
        raise ValueError('; '.join(problems))


def _check_prompt(root, data, project):
    """After the unprompted account, compare it with actual clauses of the original request."""
    evidence = _json(root,data.get('prompt_review'))
    author = project['review'].get('author')
    reader = evidence.get('reviewer')
    if (not _text(reader) or not _text(author) or reader.strip().casefold() == author.strip().casefold()
            or evidence.get('reading_sha256') != data['reading']['sha256']
            or evidence.get('contract_sha256') != story_digest(project)):
        raise ValueError('independent prompt comparison is missing, stale or self-reviewed')
    if evidence.get('unmapped_requirements') != []:
        raise ValueError('unmapped requirements from the prompt remain open')
    if _uses_direction(project['story']):
        intent = evidence.get('intent')
        account = _json(root, data['reading']).get('account', '')
        if (not isinstance(intent, dict) or intent.get('verdict') != 'observed'
                or not _text(intent.get('assessment')) or not _text(intent.get('quote'))
                or ' '.join(intent['quote'].split()) not in ' '.join(account.split())):
            raise ValueError('intended impression: compare the creative intent with the blind observer’s own words')
    beats = {beat['id']:beat for beat in project['story']['beats']}
    addressed = set()
    for match in evidence.get('decisions',[]):
        quote, name = match.get('quote'), match.get('beat')
        if not _text(quote) or quote not in project['prompt'] or not _text(name) or name not in beats:
            raise ValueError('prompt comparison must cite the original request and a specific beat')
        if match.get('verdict') != 'observed':
            raise ValueError(f'prompt action missing or unclear in the cut: {name}')
        needed = _types(match)
        if not _names(needed) or not set(needed).issubset(_types(beats[name])):
            raise ValueError(f'beat {name} does not cover the independently identified interaction')
        if 'screen_motion' in needed:
            events = match.get('motion_events')
            if not _names(events) or not set(events).issubset(beats[name].get('motion_events',[])):
                raise ValueError(f'beat {name}: a requested motion event was dropped')
        addressed.add(name)
    if addressed != set(beats):
        raise ValueError('independent prompt comparison does not cover every required story beat')


def _check_receipts(root, data, story, revision):
    requested = {}
    for beat in story['beats']:
        for kind in _required(beat):
            requested.setdefault(kind, {})[beat['id']] = beat
    records = data.get('machine_checks', [])
    if not isinstance(records, list):
        raise ValueError('machine_checks must be a list of hashed evidence files')
    covered = {kind:set() for kind in requested}
    for record in records:
        path = _verified(root,record)
        doc = _json(root,record)
        kind = doc.get('kind')
        if kind != record.get('kind') or not _text(kind) or kind not in INTERACTIONS-{'observation'}:
            raise ValueError('unsupported machine result; expected the checker receipt')
        if kind == 'obstacle_route':
            from tools.scene_obstacles import verify_receipt
            defects = verify_receipt(path,root,revision['video'],revision['source'])
            duration = doc.get('result', {}).get('duration')
            if type(duration) not in (int,float) or abs(duration-story['frames']/story['fps']) > 1e-6:
                defects = [*defects, 'route does not cover the full edit']
            if kind in covered:
                for name, beat in requested[kind].items():
                    if all(set(beat['route_scope'][key]).issubset(doc['result'][key])
                           for key in ('tracks', 'obstacles')):
                        covered[kind].add(name)
        else:
            beat_id = doc.get('beat_id')
            if not _text(beat_id) or beat_id not in requested.get(kind,{}):
                raise ValueError(f'{kind}: receipt has no corresponding required beat')
            beat = requested[kind][beat_id]
            a,b = beat['frames']
            if kind == 'screen_motion':
                from tools.screen_motion import verify_evidence
                defects = verify_evidence(root,doc,required_events=beat['motion_events'])
            elif kind == 'grip_sequence':
                from tools.prop_transfer import verify_evidence
                defects = verify_evidence(root,doc,expected_final_interval=(a/story['fps'],b/story['fps']))
            else:
                from tools.prop_transfer import verify_evidence
                defects = verify_evidence(root,doc)
            if any(doc.get(k,{}).get('sha256') != revision[k] for k in ('source','video')):
                defects = [*defects,'receipt belongs to a different source/video']
            span = doc.get('interval_s')
            if (not isinstance(span,list) or len(span)!=2 or
                    not all(type(v) in (int,float) for v in span) or
                    (kind != 'grip_sequence' and abs(span[0]-a/story['fps']) > 1/story['fps']+1e-7)
                    or span[0] > (a+1)/story['fps']+1e-7 or
                    not (b-1)/story['fps']-1e-7 <= span[1] <= (b+1)/story['fps']+1e-7):
                defects = [*defects, f'{kind}: evidence does not cover the declared beat']
            covered[kind].add(beat_id)
        if defects:
            raise ValueError(f'{kind}: ' + '; '.join(map(str,defects)))
    for kind,names in requested.items():
        missing = set(names)-covered[kind]
        if missing:
            raise ValueError(f'{kind}: missing replayable evidence for ' + ', '.join(sorted(missing)))


def screening_errors(project, root, data):
    story = project['story']
    raw = data.get('artifacts')
    if not isinstance(raw, list):
        return ['screening: current video, lookdev and authored source artifacts required']
    artifacts = {r['role']:r for r in raw if isinstance(r,dict) and _text(r.get('role'))}
    errors = []
    if len(artifacts) != len(raw):
        errors.append('screening: duplicate or missing artifact role')
    if data.get('contract_sha256') != story_digest(project):
        errors.append('screening: prompt, shots or story changed since the screening')
    try:
        revision = {role:artifacts[role]['sha256'] for role in ('source','video')}
        video = _verified(root,artifacts['video'])
        source_members(root, artifacts)
    except (ValueError,KeyError,OSError,TypeError,SyntaxError) as exc:
        return [f'screening: current video and authored source required: {exc}']
    if 'source_manifest' in artifacts and data.get('source_manifest_sha256') != artifacts['source_manifest']['sha256']:
        errors.append('screening: source manifest changed since the screening')
    obs = data.get('observations') or {}
    audio = obs.get('audio',{}) if isinstance(obs,dict) else {}
    tasks = [
        ('preview media', lambda: _check_video(video, story, audio.get('mode') if isinstance(audio,dict) else None)),
        ('lookdev', lambda: _check_detail(root,artifacts,data,story,project['shots'])),
        ('blind reading', lambda: _check_reader(root,data,story,project['review'].get('author'),revision)),
        ('prompt comparison', lambda: _check_prompt(root,data,project)),
        ('machine checks', lambda: _check_receipts(root,data,story,revision))]
    if story['named_assets']:
        def check_placement():
            from tools.world_preflight import validate_screen_assets
            failures=validate_screen_assets(project,root,data,revision)
            if failures:
                raise ValueError('; '.join(failures))
        tasks.append(('asset placement',check_placement))
    for label, check in tasks:
        try:
            check()
        except (ValueError,KeyError,TypeError,AttributeError,OSError,RuntimeError,ImportError,subprocess.SubprocessError) as exc:
            errors.append(f'{label}: {exc}')
    return errors
