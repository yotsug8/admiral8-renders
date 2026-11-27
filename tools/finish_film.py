"""Master an edited sRGB image sequence with the project's colour and sound decisions."""
from contextlib import nullcontext
from fractions import Fraction
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory

from PIL import Image

from tools.blender.export_render_job import AUDIO_RATE, digest, mux_wav, read_wav, shot_origin
from tools.creator_brand import sample_indices, signature
from tools.media_color import SRGB_VIDEO_ARGS
from tools.render_storage import file_lock, atomic_copy
from tools.skit.grade import video_timing


def job_picture(jobs):
    return [{'pattern': str(folder / 'f%04d.png'), 'first': job['frames'][0], 'fps':job['fps'],
             'count': job['frames'][1] - job['frames'][0]}
            for job, _, folder, _ in jobs]


def picture_sources(rows, root, fps):
    if not isinstance(rows, list) or not rows:
        raise ValueError('finish.picture requires one or more ordered frame sequences')
    result = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError('Each picture sequence needs pattern, first and count')
        if row.get('fps', fps) != fps:
            raise ValueError('Render cadence differs from the edit. Retime explicitly before mastering')
        pattern, first, count = (row.get(k) for k in ('pattern', 'first', 'count'))
        if not isinstance(pattern, str) or not pattern or type(first) is not int or type(count) is not int or count < 1:
            raise ValueError('Invalid picture sequence pattern, first or count')
        path = (root / pattern).resolve()
        if not re.fullmatch(r'[^%]*%(?:0[1-9][0-9]?)?d[^%]*', path.name) or path.suffix.lower() not in ('.jpg', '.jpeg', '.png'):
            raise ValueError('Use sRGB JPEG/PNG frames with a single numeric placeholder, e.g. f%04d.png')
        result.append((path, first, count))
    return result


def picture_fingerprint(sequences, size):
    fingerprint = hashlib.sha256()
    for path, first, count in sequences:
        for frame in range(first, first + count):
            image = path.with_name(path.name % frame)
            with Image.open(image) as source:
                if source.size != size:
                    raise ValueError(f'Unexpected frame size {source.size} at {image}')
            fingerprint.update(bytes.fromhex(digest(image)))
    return fingerprint.hexdigest()


def _signature_samples(executable, sequences, frames, grade, folder):
    selected = sample_indices(frames)
    offset = 0
    for pattern, first, count in sequences:
        for i in selected:
            if offset <= i < offset + count:
                with Image.open(pattern.with_name(pattern.name % (first + i - offset))) as source:
                    image = source.convert('RGB').resize((160, 96), Image.Resampling.BOX)
                if grade != 'null':
                    look = grade.replace('between(n,', f'between({i},')
                    raw = subprocess.check_output([executable, '-v', 'error', '-f', 'rawvideo',
                        '-pix_fmt', 'rgb24', '-s', '160x96', '-i', '-', '-vf', look,
                        '-pix_fmt', 'rgb24', '-f', 'rawvideo', '-'], input=image.tobytes(), cwd=folder)
                    image = Image.frombytes('RGB', image.size, raw)
                yield image
        offset += count


def encode_picture(executable, sequences, fps, size, frames, grade, brand, folder, *, compare=None):
    cmd = [executable, '-nostdin', '-v', 'error', '-xerror', '-filter_complex_threads', '2']
    graph = []
    for i, (pattern, first, count) in enumerate(sequences):
        path = str(pattern.parent).replace('%','%%') + '/' + pattern.name
        cmd += ['-framerate', str(fps), '-start_number', str(first), '-start_number_range', '1', '-i', path]
        graph.append(f'[{i}:v]trim=end_frame={count},setpts=PTS-STARTPTS,setsar=1,format=gbrp16le[s{i}]')
    layers = ''.join(f'[s{i}]' for i in range(len(sequences)))
    graph.append(f'{layers}concat=n={len(sequences)}:v=1:a=0,{grade}[graded]')
    source = 'graded'
    if brand is not False:
        samples = _signature_samples(executable, sequences, frames, grade, folder)
        signature(*size, brand, samples=samples).save(folder / 'signature.png')
        cmd += ['-i', 'signature.png']
        graph.append(f'[graded][{len(sequences)}:v]overlay=format=gbrp:alpha=straight[signed]')
        source = 'signed'
    graph.append(f'[{source}]{SRGB_VIDEO_ARGS[1]},format=yuv420p[picture]')
    if compare is not None:
        # Compare all graded and composited source frames to a separately decoded master.
        movie_index = len(sequences) + int(brand is not False)
        cmd += ['-i', str(compare)]
        graph += [f'[picture]settb=1/{fps},setpts=N[ref]',
                  f'[{movie_index}:v]settb=1/{fps},setpts=N[delivered]',
                  '[ref][delivered]ssim=stats_file=match.log:shortest=1[match]']
        subprocess.run([*cmd,'-filter_complex',';'.join(graph),'-map','[match]','-frames:v',str(frames),
                        '-an','-f','null','-'],cwd=folder,check=True)
        scores = [float(v) for v in re.findall(r'\bAll:([\d.]+)',(folder/'match.log').read_text('ascii'))]
        if len(scores)!=frames or min(scores)<.94:
            raise ValueError(f'Decoded final picture differs from the authored frame sequence '
                             f'({len(scores)}/{frames} frames, minimum SSIM {min(scores, default=0):.3f})')
        return
    target = folder / 'picture.mp4'
    subprocess.run([*cmd, '-filter_complex', ';'.join(graph), '-map', '[picture]', '-an',
                    '-frames:v', str(frames), '-r', str(fps), '-c:v', 'libx264', '-crf', '17',
                    '-preset', 'slow', *SRGB_VIDEO_ARGS[2:], '-movflags', '+faststart', str(target)],
                   cwd=folder, check=True)
    return target


def finish_film(project, *, picture=None, output=None, source_wav=None):
    project = Path(project).resolve(strict=True)
    root = project.parent
    project_hash = digest(project)
    state = json.loads(project.read_text(encoding='utf-8-sig'))
    plan = state.get('finish')
    if not isinstance(plan, dict):
        raise ValueError('Add a finish plan to the production project')
    from tools.scene_preflight import project_checks
    preview=(state.get('review') or {}).get('preview') or {}
    blender_cut=project_checks(project,preview,generate=True,refresh=True)
    if blender_cut or state.get('schema_version') or ('prompt' in state and 'requirements' in state):
        from tools.review_gate import validate
        errors=validate(project,stage='render',require_contract=True)
        if errors:
            raise ValueError('Production preview is not cleared for mastering:\n'+'\n'.join(errors))
    story = state.get('story', {})
    fps, frames, size = (story.get(k) for k in ('fps', 'frames', 'target_size'))
    if (type(fps) is not int or fps < 1 or type(frames) is not int or frames < 1
            or not isinstance(size, list) or len(size) != 2
            or any(type(n) is not int or n < 2 or n % 2 for n in size)):
        raise ValueError('Set story.fps, frames and even target_size for this edit')
    size = tuple(size)
    sequences = picture_sources(plan.get('picture') if picture is None else picture, root, fps)
    if sum(s[2] for s in sequences) != frames:
        raise ValueError('Picture sequences do not cover the declared edit')
    target = (root / (output or plan.get('output', 'renders/master.mp4'))).resolve()
    if target.suffix.lower() != '.mp4' or not target.is_relative_to(root):
        raise ValueError('Choose an MP4 destination inside the production workspace')
    colour = plan.get('colour')
    if colour is not None and (not isinstance(colour, str) or not colour.strip()):
        raise ValueError('finish.colour must be a recipe path or null')
    recipe = (root / colour).resolve(strict=True) if colour else root / 'source/colour.json'
    if colour and not recipe.is_file():
        raise ValueError('The selected colour recipe must be a file')
    recipe = recipe if recipe.is_file() else None
    colour_hash = digest(recipe) if recipe else None
    mode = plan.get('sound', 'source')
    if mode == 'source' and state.get('sound_edit') and not plan.get('wav') and source_wav is None:
        mode = 'edit'
    if mode not in ('silent', 'source', 'edit'):
        raise ValueError('finish.sound must be silent, source or edit')
    policy = (story.get('audio') or {}).get('mode')
    wav = plan.get('wav') or source_wav
    if mode == 'edit' and wav is not None:
        raise ValueError('Choose a source WAV or the project sound edit')
    if mode == 'silent' and (wav is not None or policy == 'required'):
        raise ValueError('Intentional silence conflicts with the requested soundtrack')
    if mode == 'source' and not wav and policy == 'required':
        raise ValueError('This brief requires a soundtrack. Provide sound_edit or finish.wav')
    edit_ref = state.get('sound_edit')
    edit_path = (root / edit_ref).resolve(strict=True) if mode == 'edit' and isinstance(edit_ref, str) else None
    edit_hash = digest(edit_path) if edit_path else None
    if policy == 'silent' and (wav or mode == 'edit'):
        edit = state.get('sound_edit')
        if isinstance(edit, str) and mode == 'edit':
            edit = json.loads((root / edit).read_text(encoding='utf-8-sig'))
        if wav or not isinstance(edit, dict) or edit.get('mode') != 'silence':
            raise ValueError('Sound selection conflicts with the silent brief')
    wav = (root / wav).resolve(strict=True) if wav else None
    logo = plan.get('signature', True)
    if not isinstance(logo, (bool, dict)):
        raise ValueError('finish.signature expects a boolean or composition settings')
    ff = os.environ.get('FFMPEG') or shutil.which('ffmpeg')
    if not ff:
        raise ValueError('FFmpeg is required for mastering')
    with file_lock(target.with_suffix('.mp4.lock')), TemporaryDirectory(prefix='.master-', dir=target.parent) as tmp:
        work = Path(tmp)
        original = picture_fingerprint(sequences, size)
        audio_report = None
        if mode == 'edit':
            from tools.sound_edit import render_sound
            wav = work / 'mix.wav'
            audio_report = render_sound(project, wav, frame_count=frames, fps=fps)
            if policy == 'required' and isinstance(audio_report, dict) and audio_report.get('mode') == 'silence':
                raise ValueError('Required audible sound was replaced with a silent edit')
        audio_hash = digest(wav) if wav else None
        if wav:
            duration, channels = read_wav(wav)
            if duration > Fraction(frames, fps) + Fraction(1, 2*AUDIO_RATE):
                raise ValueError('The soundtrack exceeds the picture duration')
        colour_context = nullcontext('null')
        if recipe:
            from tools.shot_colour import colour_filter
            colour_context = colour_filter(recipe, frames, work)
        with colour_context as grade:
            movie = encode_picture(ff, sequences, fps, size, frames, grade, logo, work)
        if wav:
            voiced = work / 'master.mp4'
            mux_wav(movie, wav, voiced, round(Fraction(frames*AUDIO_RATE, fps)), channels)
            movie = voiced
        timing = video_timing(movie)
        if (timing['count'], timing['fps'], tuple(timing['size'])) != (frames, fps, size):
            raise ValueError('The encoded master does not match its edit')
        if (digest(project) != project_hash or picture_fingerprint(sequences, size) != original
                or (wav and digest(wav) != audio_hash) or (recipe and digest(recipe) != colour_hash)
                or (edit_path and digest(edit_path) != edit_hash)):
            raise ValueError('A source changed during mastering. Re-run from the saved edit')
        sha = digest(movie)
        receipt = {'master_sha256': sha, 'project_sha256': project_hash, 'picture_sha256': original,
                   'frames': frames, 'fps': fps, 'size': size, 'signature': logo,
                   'colour_sha256': colour_hash, 'sound_mode': mode, 'mix_sha256': audio_hash,
                   'sound_edit_sha256': edit_hash, 'sound_edit': audio_report, 'perceptual_review': 'pending'}
        receipt['authored_inputs'] = {a['role']:a['sha256'] for a in preview.get('artifacts',[])
                                     if a['role'] in ('source','source_manifest')}
        receipt['picture'] = [
            dict(pattern=os.path.relpath(pattern,root) if pattern.drive==root.drive else str(pattern),first=first,count=count)
            for pattern,first,count in sequences]
        receipt['colour_recipe'] = (os.path.relpath(recipe,root) if recipe and recipe.drive==root.drive
                                    else str(recipe) if recipe else None)
        if blender_cut:
            origins=[]
            for pattern,first,count in sequences:
                job=json.loads((pattern.parent/'render_job.json').read_text(encoding='utf8'))
                if pattern.name!='f%04d.png' or job['fps']!=fps or tuple(job['size'])!=size:
                    raise ValueError('Master must use the checked Blender frame sequence')
                for i in range(first,first+count):
                    frame=pattern.with_name(pattern.name%i)
                    if frame.with_suffix('.sha256').read_text('ascii')!=digest(frame):
                        raise ValueError(f'Source frame changed: {frame}')
                origins.append(shot_origin(job['source'],[first,first+count],job.get('camera')))
            preview_hash=next(a['sha256'] for a in preview['artifacts'] if a['role']=='video')
            expected=json.loads((root/'qa/masters'/(preview_hash+'.json')).read_text(encoding='utf8'))['scene_shots']
            if origins!=expected: raise ValueError('Master frames differ from the approved camera timeline')
            receipt['scene_shots']=origins
        path = work / 'receipt.json'
        path.write_text(json.dumps(receipt, ensure_ascii=False, indent=2), encoding='utf-8')
        atomic_copy(path, root / 'qa/masters' / f'{sha}.json')
        movie.replace(target)
    return target
