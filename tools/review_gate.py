"""Check review records against current files; this cannot judge artistic quality.

Paths in review.artifacts and requirements[].evidence_files are relative to the
project.json directory. Each record has path and sha256. Artifacts must include
roles video and source (the scene or authored input). Read-only by default;
--mark-ready records readiness after validation. The render stage checks the
plan and review.preview before an expensive render, using the same evidence
contract as final review. Validation does not produce evidence or certify that
all applicable rules were found.
"""
import argparse
from contextlib import nullcontext
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import subprocess
import tempfile
import sys

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.story_review import contract_errors, screening_errors, story_digest


ROOT = Path(__file__).resolve().parents[1]

# Coverage categories from PROJECT_GUIDE.md#quality-standard, not quality scores.
DOMAINS = ('story', 'acting', 'camera', 'motion_contacts', 'assets_environment',
           'materials', 'light_color_depth', 'effects', 'audio', 'export',
           'references', 'branding')


def initial_requirements():
    return [{'id': domain, 'domain': domain,
             'source': 'PROJECT_GUIDE.md#quality-standard', 'criterion': '',
             'status': 'not_tested', 'method': '', 'evidence_files': []}
            for domain in DOMAINS]


def enclosing_workspace(config):
    """Locate the production state shared by browser, Blender and editing jobs."""
    for parent in Path(config).resolve().parents:
        state = parent/'project.json'
        if state.is_file():
            project = json.loads(state.read_text(encoding='utf-8-sig'))
            if isinstance(project, dict) and ('story' in project or
                    ('prompt' in project and 'requirements' in project)):
                return state
    return None


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(4 * 1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def guide_anchors(text):
    anchors = set(re.findall(r'<a\s+id=[\"\']([^\"\']+)[\"\']', text))
    counts = {}
    for title in re.findall(r'^#{1,6}\s+(.+?)\s*#*$', text, re.MULTILINE):
        slug = re.sub(r'[^\w\- ]', '', title.lower()).replace(' ', '-')
        count = counts.get(slug, 0)
        anchors.add(slug if not count else f'{slug}-{count}')
        counts[slug] = count + 1
    return anchors


def validate(project_file, guide=None, stage='final', *, require_contract=False):
    """Return all metadata errors without editing the project or its evidence."""
    project_file = Path(project_file).resolve()
    guide = Path(guide) if guide is not None else ROOT / 'PROJECT_GUIDE.md'
    errors, hashes = [], {}
    try:
        project = json.loads(project_file.read_text(encoding='utf-8-sig'))
        guide_text = guide.read_text(encoding='utf-8-sig')
    except (OSError, ValueError) as exc:
        return [f'Cannot read project/guide: {exc}']
    if not isinstance(project, dict):
        return ['Project must be a JSON object']
    managed = require_contract or 'schema_version' in project or 'story' in project or 'prompt' in project
    contract = contract_errors(project, project_file.parent) if managed else []
    errors.extend(contract)
    anchors = guide_anchors(guide_text)

    requirements = project.get('requirements')
    if not isinstance(requirements, list):
        requirements = []
    covered = {r.get('domain') for r in requirements if isinstance(r, dict)
               and isinstance(r.get('domain'), str)}
    for domain in DOMAINS:
        if domain not in covered:
            errors.append(f'coverage: missing domain {domain}')
    for index, requirement in enumerate(requirements):
        if isinstance(requirement, dict) and requirement.get('domain') not in DOMAINS:
            errors.append(f'requirements[{index}]: unknown domain')
    story = project.get('story')
    sound = story.get('audio') if isinstance(story, dict) else None
    if (isinstance(sound, dict) and sound.get('mode') == 'required' and not any(
            isinstance(r, dict) and r.get('domain') == 'audio' and
            r.get('status') != 'not_applicable' for r in requirements)):
        errors.append('audio: required sound must have an applicable review criterion')

    def text(value):
        return isinstance(value, str) and bool(value.strip())

    def file_record(record, label):
        if not isinstance(record, dict):
            errors.append(f'{label}: expected path/sha256 object')
            return
        relative = record.get('path')
        if not text(relative):
            errors.append(f'{label}: file path is required')
            return
        win = PureWindowsPath(relative)
        path = Path(relative)
        if path.is_absolute() or win.drive or win.root or ':' in relative or '..' in win.parts:
            errors.append(f'{label}: path must stay inside the work directory')
            return
        try:
            target = (project_file.parent / path).resolve()
        except (OSError, RuntimeError, ValueError) as exc:
            errors.append(f'{label}: cannot resolve file path: {exc}')
            return
        if not target.is_relative_to(project_file.parent):
            errors.append(f'{label}: path resolves outside the work directory')
            return
        expected = record.get('sha256')
        if not isinstance(expected, str) or not re.fullmatch('[0-9a-f]{64}', expected):
            errors.append(f'{label}: valid SHA-256 is required')
            return
        try:
            if target not in hashes:
                hashes[target] = sha256(target)
            if hashes[target] != expected:
                errors.append(f'{label}: stale or changed file: {relative}')
        except OSError as exc:
            errors.append(f'{label}: cannot read {relative}: {exc}')

    if stage in ('plan', 'render', 'screening'):
        identifiers = set()
        for index, requirement in enumerate(requirements):
            if not isinstance(requirement, dict):
                errors.append(f'requirements[{index}]: expected an object')
                continue
            identifier = requirement.get('id')
            if not text(identifier) or identifier in identifiers:
                errors.append(f'requirements[{index}]: id must be nonempty and unique')
            else:
                identifiers.add(identifier)
            if requirement.get('status') != 'not_applicable' and not text(requirement.get('criterion')):
                errors.append(f'requirements[{index}]: concrete criterion is required')
            source = requirement.get('source', '')
            if not isinstance(source, str) or not source.startswith('PROJECT_GUIDE.md#') or source.split('#', 1)[1] not in anchors:
                errors.append(f'requirements[{index}]: valid guide source required')
            if requirement.get('status') == 'not_applicable' and not text(requirement.get('reason')):
                errors.append(f'requirements[{index}]: not_applicable requires a reason')
        brief, shots = project.get('brief'), project.get('shots')
        if not isinstance(brief, dict) or not brief:
            errors.append('plan: brief must be a nonempty object')
        if not isinstance(shots, list) or not shots or any(not isinstance(shot, dict) or not shot for shot in shots):
            errors.append('plan: shots must be a nonempty list of shot objects')
        if stage == 'plan':
            return errors

    review = project.get('review')
    if not isinstance(review, dict):
        errors.append('review must be an object')
        review = {}
    if stage in ('render', 'screening'):
        preview = review.get('preview')
        if not isinstance(preview, dict):
            errors.append('review.preview: reviewed motion preview is required before rendering')
            preview = {}
        # Keep one defect list across preview and final review. A preview cannot
        # hide known defects by supplying its own empty list.
        review = dict(preview, defects=review.get('defects'))
    if managed and not contract:
        errors.extend(screening_errors(project, project_file.parent, review))
    if stage == 'screening':
        if not managed:
            errors.append('screening: a managed story contract is required')
        defects = review.get('defects')
        if not isinstance(defects, list):
            errors.append('screening: unassessed defects')
        else:
            media = review.get('artifacts')
            media = media if isinstance(media, list) else []
            revision = {r['role']:r.get('sha256') for r in media if isinstance(r,dict)
                        and r.get('role') in ('source','video')}
            for defect in defects:
                if (not isinstance(defect,dict) or defect.get('status') != 'verified_fixed' or
                        defect.get('revision') != revision or not text(defect.get('description'))):
                    errors.append('screening: unresolved or unassessed defect')
                    continue
                file_record(defect.get('evidence'), 'screening defect')
        return errors
    if review.get('guide_sha256') != sha256(guide):
        errors.append('review: guide SHA-256 missing or stale; reassess current instructions')
    if not text(review.get('coverage_note')):
        errors.append('review: coverage_note explaining applicability review is required')
    try:
        when = datetime.fromisoformat(review.get('reviewed_at', '').replace('Z', '+00:00'))
        if when.utcoffset() is None:
            raise ValueError('timezone is required')
    except (ValueError, TypeError, AttributeError):
        errors.append('review: reviewed_at must be an ISO timestamp with timezone')
    artifacts = review.get('artifacts')
    roles = set()
    revision = {}
    if not isinstance(artifacts, list) or not artifacts:
        errors.append('review: current video and source artifacts are required')
    else:
        for index, record in enumerate(artifacts):
            if isinstance(record, dict) and text(record.get('role')):
                if record['role'] in roles:
                    errors.append(f'artifacts[{index}]: duplicate role')
                roles.add(record['role'])
                revision[record['role']] = record.get('sha256')
            else:
                errors.append(f'artifacts[{index}]: role is required')
            file_record(record, f'artifacts[{index}]')
        if not {'video', 'source'}.issubset(roles):
            errors.append('review: artifacts must include both video and source roles')

    expected_revision = {role: revision.get(role) for role in ('video', 'source')}
    observations = review.get('observations', {})
    if not isinstance(observations, dict):
        observations = {}
    audio_modes = {'listened', 'no_audio_stream'}
    if isinstance(sound, dict) and sound.get('mode') == 'silent':
        audio_modes.add('verified_silence')
    for name, allowed in [('motion', {'continuous_full_speed'}), ('audio', audio_modes)]:
        observation = observations.get(name, {})
        if not isinstance(observation, dict):
            observation = {}
        mode = observation.get('mode')
        if not isinstance(mode, str) or mode not in allowed:
            errors.append(f'{name}: actual full playback/listening required; samples or metrics are insufficient')
        if observation.get('revision') != expected_revision:
            errors.append(f'{name}: observation is not bound to current video/source')
        if not text(observation.get('note')):
            errors.append(f'{name}: observation note is required')
        file_record(observation.get('evidence'), f'{name}.evidence')
    defects = review.get('defects')
    if not isinstance(defects, list):
        errors.append('review: explicit defects list required (empty only after inspection)')
    else:
        for index, defect in enumerate(defects):
            if not isinstance(defect, dict) or defect.get('status') != 'verified_fixed':
                errors.append(f'defects[{index}]: unresolved defect; retaining a version does not certify quality')
                continue
            if not text(defect.get('description')) or defect.get('revision') != expected_revision:
                errors.append(f'defects[{index}]: description and current revision required')
            file_record(defect.get('evidence'), f'defects[{index}].evidence')

    if managed and roles.issuperset({'source','video'}):
        from tools.scene_preflight import project_checks
        try:
            blender = project_checks(project_file,review)
            if stage == 'final':
                verify_master(project_file, project, review, blender)
        except (OSError,ValueError,TypeError,KeyError,SyntaxError,subprocess.CalledProcessError) as exc:
            errors.append(f'scene preflight: {exc}')
    if stage == 'render':
        return errors

    requirements = project.get('requirements')
    if not isinstance(requirements, list) or not requirements:
        errors.append('requirements must be a nonempty applicability checklist')
        return errors
    seen = set()
    for index, requirement in enumerate(requirements):
        label = f'requirements[{index}]'
        if not isinstance(requirement, dict):
            errors.append(f'{label}: expected an object')
            continue
        identifier = requirement.get('id')
        if not text(identifier) or identifier in seen:
            errors.append(f'{label}: id must be nonempty and unique')
        else:
            seen.add(identifier)
            label = identifier
        source = requirement.get('source', '')
        if not isinstance(source, str) or not source.startswith('PROJECT_GUIDE.md#') or source.split('#', 1)[1] not in anchors:
            errors.append(f'{label}: source must reference an existing PROJECT_GUIDE.md anchor')
        if requirement.get('status') != 'not_applicable' and not text(requirement.get('criterion')):
            errors.append(f'{label}: criterion is required')
        status = requirement.get('status')
        if status == 'not_applicable':
            if not text(requirement.get('reason')):
                errors.append(f'{label}: not_applicable requires a reason')
        elif status == 'verified':
            if requirement.get('revision') != expected_revision:
                errors.append(f'{label}: verification is not bound to current video/source')
            if not text(requirement.get('method')):
                errors.append(f'{label}: verified requires a verification method')
            evidence = requirement.get('evidence_files')
            if not isinstance(evidence, list) or not evidence:
                errors.append(f'{label}: verified requires hashed evidence_files')
            else:
                for index, record in enumerate(evidence):
                    file_record(record, f'{label}.evidence_files[{index}]')
        else:
            errors.append(f'{label}: unresolved status {status!r}')
    return errors


def video_stream_hash(movie):
    """Hash compressed picture packets independently of audio, timestamps and the container."""
    result = subprocess.check_output([os.getenv('FFMPEG','ffmpeg'),'-v','error','-xerror','-i',str(movie),
             '-map','0:v:0','-c:v','copy','-f','hash','-hash','sha256','-'],text=True).strip()
    if not re.fullmatch(r'SHA256=[0-9a-f]{64}',result):
        raise ValueError('Cannot identify the picture stream')
    return result.split('=',1)[1]


def episode_digest(episode):
    return hashlib.sha256(json.dumps(episode,sort_keys=True,ensure_ascii=False,
                                     separators=(',',':')).encode('utf8')).hexdigest()


def verify_episode(root, assets, checksum):
    from tools.story_review import source_members
    for p in source_members(root,assets):
        if p.suffix.lower()=='.json' and episode_digest(json.loads(p.read_text(encoding='utf-8-sig'))) == checksum:
            return
    raise ValueError('The browser render belongs to another authored episode')


def verify_master(project_file, state, review, blender, *, compare=False):
    """Verify the actual final file, its producer and its working sources on every route."""
    from tools.finish_film import encode_picture, picture_fingerprint, picture_sources
    from tools.skit.grade import video_timing
    root = project_file.parent
    assets = {r['role']:r for r in review['artifacts']}
    movie = (root/assets['video']['path']).resolve(strict=True)
    checksum = sha256(movie)
    if not movie.is_relative_to(root) or movie.suffix.lower() != '.mp4' or checksum != assets['video']['sha256']:
        raise ValueError('The requested master must be the reviewed MP4')
    folder = root/'qa/masters'
    path = folder/(checksum+'.json')
    if not path.is_file():
        raise ValueError('Final MP4 has no production receipt. Master the checked inputs before delivery.')
    origin = json.loads(path.read_text(encoding='utf8'))
    if origin.get('master_sha256') != checksum:
        raise ValueError('Receipt belongs to another master')
    story = state['story']
    timing = video_timing(movie)
    if (list(timing['size']),timing['fps'],timing['count']) != (story['target_size'],story['fps'],story['frames']):
        raise ValueError('Final master has the wrong dimensions, cadence or number of frames')
    if blender:
        preview = {r['role']:r for r in review.get('preview',{}).get('artifacts',[])}
        expected = json.loads((folder/(preview['video']['sha256']+'.json')).read_text(encoding='utf8'))
        if not origin.get('scene_shots') or expected.get('scene_shots') != origin['scene_shots']:
            raise ValueError('Final Blender camera timeline differs from the reviewed preview')
        if not origin.get('picture_sha256'):
            raise ValueError('A camera timeline alone cannot release a Blender cut. Master its verified frames.')
    elif 'browser_episode' in origin:
        if origin.get('video_stream') != video_stream_hash(movie):
            raise ValueError('The final picture is not the recorded browser output')
        verify_episode(root, assets, origin['browser_episode'])
        return
    elif not origin.get('picture_sha256'):
        raise ValueError('Unknown source of the final picture. Use a checked production output.')
    if origin.get('picture_sha256'):
        sources = {k:assets[k]['sha256'] for k in ('source','source_manifest') if k in assets}
        if origin.get('authored_inputs') != sources:
            raise ValueError('Master was assembled using different authored inputs')
        sequences = picture_sources(origin['picture'],root,story['fps'])
        if (sum(s[2] for s in sequences)!=story['frames'] or
                picture_fingerprint(sequences,tuple(story['target_size']))!=origin['picture_sha256']):
            raise ValueError('Source picture differs from the assembled master')
        if blender:
            for (pattern,first,count), shot in zip(sequences,origin['scene_shots'],strict=True):
                manifest = json.loads((pattern.parent/'render_job.json').read_text(encoding='utf8'))
                if (manifest['source']!=shot['source'] or manifest['camera']!=shot['camera'] or
                        [first,first+count]!=shot['frames'] or pattern.name!='f%04d.png'):
                    raise ValueError('Master sequence has another scene, camera or interval')
                for f in range(first,first+count):
                    image = pattern.with_name(pattern.name%f)
                    if image.with_suffix('.sha256').read_text('ascii')!=sha256(image):
                        raise ValueError('Blender producer frame has changed')
        if compare:
            from tools.shot_colour import colour_filter
            recipe = (root/origin['colour_recipe']).resolve(strict=True) if origin.get('colour_recipe') else None
            if (sha256(recipe) if recipe else None) != origin['colour_sha256']:
                raise ValueError('Master colour correction differs from the measured frames')
            with tempfile.TemporaryDirectory() as tmp:
                work = Path(tmp)
                with (colour_filter(recipe,story['frames'],work) if recipe else nullcontext('null')) as grade:
                    encode_picture(os.getenv('FFMPEG','ffmpeg'),sequences,story['fps'],story['target_size'],
                                   story['frames'],grade,origin['signature'],work,compare=movie)


def mark_ready(project_file, guide=None, *, movie=None):
    """Explicitly mark reviewed metadata ready; preserve the file on validation failure."""
    project_file = Path(project_file).resolve()
    try:
        before = project_file.read_bytes()
        blender = False
        submitted = json.loads(before.decode('utf-8-sig'))
        review = submitted.get('review') if isinstance(submitted, dict) else None
        if movie is not None:
            videos = [r for r in (review or {}).get('artifacts',[]) if isinstance(r,dict) and r.get('role')=='video']
            if len(videos)!=1 or (project_file.parent/videos[0]['path']).resolve()!=Path(movie).resolve(strict=True):
                raise ValueError('Only the exact video in the current final review may be delivered')
        if isinstance(review, dict) and isinstance(submitted.get('story'),dict) and review.get('artifacts'):
            from tools.scene_preflight import project_checks
            blender = project_checks(project_file, review, generate=True, refresh=True)
            project_checks(project_file, review.get('preview',{}), generate=True, refresh=True)
            preview_errors = validate(project_file, guide, stage='render', require_contract=True)
            if preview_errors:
                return preview_errors
        errors = validate(project_file, guide, require_contract=True)
        if errors:
            return errors
        if isinstance(review,dict) and isinstance(submitted.get('story'),dict):
            verify_master(project_file,submitted,review,blender,compare=True)
            video = next(r for r in review['artifacts'] if r['role']=='video')
            if sha256(project_file.parent/video['path']) != video['sha256']:
                raise ValueError('Master changed during delivery verification')
        if project_file.read_bytes() != before:
            return ['Project changed during verification; retry after the writer finishes']
        project = json.loads(before.decode('utf-8-sig'))
        project['status'] = 'ready_for_user_review'
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=project_file.parent,
                                             prefix='.review-', suffix='.tmp', delete=False) as stream:
                temporary = Path(stream.name)
                json.dump(project, stream, ensure_ascii=False, indent=2)
                stream.write('\n')
                stream.flush()
                os.fsync(stream.fileno())
            if project_file.read_bytes() != before:
                return ['Project changed before readiness write; no changes applied']
            os.replace(temporary, project_file)
        finally:
            if temporary is not None and temporary.exists():
                temporary.unlink()
        return []
    except (OSError, ValueError, KeyError, TypeError, SyntaxError, subprocess.CalledProcessError) as exc:
        return [f'Cannot mark project ready: {exc}']


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('project', type=Path, help='Path to the work project.json')
    output_mode = parser.add_mutually_exclusive_group()
    output_mode.add_argument('--mark-ready', action='store_true',
                        help='Atomically set ready_for_user_review only after validation passes')
    output_mode.add_argument('--deliver',type=Path,metavar='MP4',
                             help='Recheck and return this exact final MP4 for handoff')
    parser.add_argument('--stage', choices=('plan', 'screening', 'render', 'final'), default='final')
    args = parser.parse_args(argv)
    if (args.mark_ready or args.deliver) and args.stage != 'final':
        parser.error('Delivery requires --stage final')
    errors = (mark_ready(args.project,movie=args.deliver) if args.mark_ready or args.deliver else
              validate(args.project, stage=args.stage, require_contract=True))
    success = {'plan': 'plan_ready', 'screening': 'screening_evidence_ready',
               'render': 'render_ready', 'final': 'metadata_ready'}
    output = {'status': 'blocked' if errors else success[args.stage], 'errors': errors,
              'limits': 'Hashes, decoded media and declared technical scopes do not certify artistic quality.'}
    if not errors and args.deliver:
        output.update(status='ready_for_user_review',video=str(args.deliver.resolve()))
    if args.stage == 'plan' and not errors:
        output['contract_sha256'] = story_digest(json.loads(args.project.read_text(encoding='utf-8-sig')))
    print(json.dumps(output, ensure_ascii=True, indent=2))
    return 1 if errors else 0


if __name__ == '__main__':
    raise SystemExit(main())
