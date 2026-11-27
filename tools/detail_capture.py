"""Capture native lookdev and a same-camera witness from a scene renderer.

The callback receives (zero-based frame, (width,height)). Call during authoring.
Verification only decodes evidence; it never executes a script from project.json.
"""
import argparse
from contextlib import ExitStack
import hashlib
import io
import json
from pathlib import Path
import os
import subprocess
import tempfile

from PIL import Image, ImageChops, ImageStat


def backdrop_run(uncovered):
    """Locate a long, nearly level sky-to-geometry edge on an actor-free render.

    Supply the renderer's mask of uncovered background pixels. Useful for
    ranking candidate views of a finite set. A sea horizon or a roof can also
    produce a long run. The result alone cannot identify a missing world.
    """
    import numpy as np
    mask = np.asarray(uncovered)
    if mask.ndim != 2 or mask.dtype != np.bool_ or min(mask.shape) < 2:
        raise ValueError('expected a two-dimensional boolean backdrop mask')
    h, w = mask.shape
    step = max(1, round(h * .01))
    boundary = mask[:-step] & ~mask[step:]
    best = {'pixels':0, 'fraction_of_width':0., 'segment':None}
    for y, row in enumerate(boundary):
        transitions = np.diff(np.pad(row, (1,1)).astype(np.int8))
        starts = np.flatnonzero(transitions == 1)
        ends = np.flatnonzero(transitions == -1)
        if len(starts):
            k = int(np.argmax(ends - starts))
            width = int(ends[k] - starts[k])
            if width > best['pixels']:
                best = {'pixels':width, 'fraction_of_width':width / w,
                        'segment':[int(starts[k]), y, int(ends[k]), y + step]}
    return best


def _shot_samples(shots):
    """Sample both cut boundaries and the interior, including single-frame inserts."""
    result = []
    cursor = 0
    seen = set()
    for shot in shots:
        name = shot.get('id')
        start, stop = shot['frames']
        if (not isinstance(name, str) or not name or name in seen or type(start) != int or
                type(stop) != int or start != cursor or start >= stop):
            raise ValueError('shot strips require distinct, contiguous shots in edit order')
        seen.add(name)
        result.append((name, list(dict.fromkeys((start, (start + stop - 1) // 2, stop - 1)))))
        cursor = stop
    if not result:
        raise ValueError('at least one shot is required')
    return result


def _decoded_strips(video, samples):
    """One decode of all shots; keep thumbnails at or below the draft resolution."""
    stream = json.loads(subprocess.check_output([
        os.environ.get('FFPROBE') or 'ffprobe', '-v','error','-select_streams','v:0',
        '-show_entries','stream=width,height','-of','json',str(video)]))['streams'][0]
    w, h = stream['width'], stream['height']
    scale = min(1, 256 / max(w, h))
    size = (max(1, round(w * scale)), max(1, round(h * scale)))
    terms = [f'eq(n\\,{f})' for _, frames in samples for f in frames]
    # FFmpeg bounds expression depth even when the filter is read from a file.
    while len(terms) > 1:
        terms = ['(' + '+'.join(terms[i:i+8]) + ')' for i in range(0, len(terms), 8)]
    selected = terms[0]
    stride = size[0] * size[1] * 3
    # A filter file and streamed thumbnails keep long edits within Windows command
    # length and memory limits. Each cut is sampled in a single decoder pass.
    with ExitStack() as stack:
        temp = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        filters = temp / 'select.txt'
        filters.write_text(f'select={selected},scale={size[0]}:{size[1]}:flags=area',encoding='ascii')
        command = [os.environ.get('FFMPEG') or 'ffmpeg','-v','error','-nostdin','-i',str(video),
                   '-map','0:v:0','-filter_script:v',str(filters),'-fps_mode','passthrough',
                   '-an','-pix_fmt','rgb24','-f','rawvideo','-']
        process = stack.enter_context(subprocess.Popen(command, stdout=subprocess.PIPE))
        try:
            for name, frames in samples:
                strip = Image.new('RGB', (size[0] * len(frames), size[1]))
                for index in range(len(frames)):
                    raw = process.stdout.read(stride)
                    if len(raw) != stride:
                        raise ValueError('not every requested shot sample was decoded')
                    strip.paste(Image.frombytes('RGB',size,raw), (index * size[0],0))
                yield name, frames, strip
            if process.stdout.read(1) or process.wait():
                raise ValueError('shot sample decoding did not finish cleanly')
        finally:
            if process.poll() is None:
                process.kill()


def capture_shot_views(root, video, shots, output):
    """Prepare evidence for an actual viewing of every cut; assigns no verdict."""
    root = Path(root).resolve(strict=True)
    target = (root / output).resolve()
    movie = (root / video).resolve(strict=True)
    if not all(p.is_relative_to(root) for p in (movie, target)) or target == root:
        raise ValueError('expected a movie and evidence folder inside the workspace')
    receipt = {'kind':'shot_views', 'video':_proof(movie, root), 'shots':[]}
    for i, (name, frames, image) in enumerate(_decoded_strips(movie, _shot_samples(shots))):
        path = target / f'view-{i+1:03}.png'
        buf = io.BytesIO()
        image.save(buf, format='PNG')
        _save(path, buf.getvalue())
        receipt['shots'].append({'id':name, 'frames':frames, 'image':_proof(path, root)})
    if _proof(movie, root) != receipt['video']:
        raise ValueError('video changed during shot capture')
    path = target / 'views.json'
    _save(path, (json.dumps(receipt, ensure_ascii=False, indent=2) + '\n').encode('utf8'))
    return _proof(path, root)


def verify_shot_views(root, artifacts, data, story, shots, check_file):
    """Check actual images, their cut/frame mapping and the observer's disposition."""
    if len(shots) == 1 and not shots[0].get('detail_risk') and not data.get('shot_views'):
        return  # The already-verified primary native capture covers this sole camera.
    views = data.get('shot_views') or {}
    if not views.get('capture'):
        raise ValueError('missing decoded shot views across the edit')
    proof = json.loads(check_file(root, views['capture']).read_text(encoding='utf8'))
    if proof.get('kind') != 'shot_views' or proof.get('video') != {
            k:artifacts['video'][k] for k in ('path','sha256')}:
        raise ValueError('shot views describe a different movie')
    samples = _shot_samples(shots)
    entries = proof.get('shots', [])
    if len(entries) != len(samples):
        raise ValueError('missing or extra shot views')
    notes = views.get('observations') or {}
    errors = []
    movie = check_file(root, artifacts['video'])
    for shot, entry, (name, frames, decoded) in zip(shots, entries, _decoded_strips(movie, samples)):
        if entry.get('id') != name or entry.get('frames') != frames:
            raise ValueError(f'{name}: wrong shot id or frame range')
        with Image.open(check_file(root, entry['image'])) as image:
            if image.size != decoded.size or max(ImageStat.Stat(ImageChops.difference(
                    decoded, image.convert('RGB'))).rms) > 2:
                raise ValueError(f'{name}: shot strip does not match the decoded edit')
        note = notes.get(name) or {}
        if (note.get('view_sha256') != entry['image']['sha256'] or
                not isinstance(note.get('observation'), str) or not note['observation'].strip()):
            errors.append(f'{name}: missing observation on these shot pixels')
            continue
        status = note.get('status')
        if status not in ('clear','checked_native'):
            errors.append(f'{name}: unresolved shot appearance')
            continue
        if shot.get('detail_risk') and status != 'checked_native':
            errors.append(f'{name}: examine the identified detail risk at native size')
            continue
        if status == 'checked_native':
            native = note.get('native') or {}
            record = native.get('capture')
            if not record and shot['frames'][0] <= data['lookdev']['frame'] < shot['frames'][1]:
                native, record = data['lookdev'], data['lookdev']['capture']
            if not record:
                raise ValueError(f'{name}: native evidence missing for this camera')
            receipt = json.loads(check_file(root, record).read_text(encoding='utf8'))
            frame = native.get('frame')
            if type(frame) is not int or not shot['frames'][0] <= frame < shot['frames'][1]:
                raise ValueError(f'{name}: native frame belongs to another camera')
            verify_capture(root, record, {**artifacts, 'lookdev':receipt['native']},
                           native, story, check_file)
    if errors:
        raise ValueError('; '.join(errors))


def _save(path, raw):
    path.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        name = f.name
        try:
            f.write(raw)
        except BaseException:
            f.close()
            Path(name).unlink(missing_ok=True)
            raise
    try:
        os.replace(name,path)
    finally:
        Path(name).unlink(missing_ok=True)


def _proof(path, root):
    with path.open('rb') as f:
        return {'path':path.relative_to(root).as_posix(),'sha256':hashlib.file_digest(f,'sha256').hexdigest()}


def capture_detail(root, renderer, frame, preview_size, target_size, source, output, *, crop=None):
    """Write PNGs and a receipt for one genuine two-resolution rendering call."""
    root=Path(root).resolve(strict=True)
    output=(root / output).resolve()
    source=(root / source).resolve(strict=True)
    if not all(p.is_relative_to(root) for p in (source,output)) or source == output:
        raise ValueError('Expected separate source and output paths inside the work directory')
    if output.suffix.lower() != '.png':
        raise ValueError('Expected an output PNG')
    preview_size,target_size = tuple(preview_size),tuple(target_size)
    record_source = _proof(source,root)
    witness = renderer(frame,preview_size).convert('RGB')
    native = renderer(frame,target_size).convert('RGB')
    if witness.size != preview_size or native.size != target_size or _proof(source,root) != record_source:
        raise ValueError('Renderer dimensions or source changed during the capture')
    if crop is not None:
        x,y,w,h = crop
        if min(x,y)<0 or min(w,h)<=0 or x+w>native.width or y+h>native.height:
            raise ValueError('Detail crop falls outside the native render')
        native=native.crop((x,y,x+w,y+h))
    witness_path=output.with_name(output.stem+'-witness.png')
    for path,im in ((witness_path,witness),(output,native)):
        stream=io.BytesIO()
        im.save(stream,format='PNG')
        _save(path,stream.getvalue())
    receipt={'kind':'native_detail','frame':frame,'target_size':list(target_size),
             'source':record_source,'native':_proof(output,root),'witness':_proof(witness_path,root),
             'crop':list(crop) if crop is not None else None}
    report=output.with_suffix('.capture.json')
    _save(report,(json.dumps(receipt,indent=2)+'\n').encode('utf-8'))
    return _proof(report,root)


def _distance(a,b):
    # Compare broad image registration, ignoring JPEG/H.264 and sampling noise.
    size=(min(64,a.width,b.width), min(64,a.height,b.height))
    a=a.convert('RGB').resize(size,Image.Resampling.BOX)
    b=b.convert('RGB').resize(size,Image.Resampling.BOX)
    return sum(ImageStat.Stat(ImageChops.difference(a,b)).mean)/3


def verify_capture(root, capture, artifacts, detail, story, check_file):
    path=check_file(root,capture)
    proof=json.loads(path.read_text(encoding='utf-8'))
    if (proof.get('kind')!='native_detail' or proof.get('frame')!=detail['frame']
            or proof.get('target_size')!=story['target_size'] or proof.get('crop')!=detail.get('crop')
            or proof['source'].get('sha256')!=artifacts['source']['sha256']
            or proof['native'].get('sha256')!=artifacts['lookdev']['sha256']):
        raise ValueError('native capture does not describe this image, frame and source')
    native_path=check_file(root,proof['native'])
    witness_path=check_file(root,proof['witness'])
    video=check_file(root,artifacts['video'])
    ff=os.environ.get('FFMPEG') or 'ffmpeg'
    raw=subprocess.check_output([ff,'-v','error','-i',str(video),'-map','0:v:0','-an',
                                 '-vf',f"select=eq(n\\,{detail['frame']})",'-frames:v','1',
                                 '-f','image2pipe','-c:v','png','-'])
    with Image.open(io.BytesIO(raw)) as decoded, Image.open(witness_path) as witness, Image.open(native_path) as native:
        expected_size = tuple(story['target_size'])
        crop = detail.get('crop')
        if crop is not None:
            if (not isinstance(crop, (tuple,list)) or len(crop) != 4 or
                    not all(type(v) is int for v in crop) or min(crop[:2]) < 0 or
                    min(crop[2:]) <= 0 or crop[0] + crop[2] > expected_size[0] or
                    crop[1] + crop[3] > expected_size[1]):
                raise ValueError('invalid native detail crop')
            expected_size = tuple(crop[2:])
        if native.size != expected_size:
            raise ValueError('native camera detail has the wrong pixel dimensions')
        native_delivery = list(decoded.size)==story['target_size']
        same_frame_shape = decoded.width*witness.height == decoded.height*witness.width
        if ((decoded.size!=witness.size and not (native_delivery and same_frame_shape))
                or _distance(decoded,witness)>18):
            raise ValueError('same-camera witness is inconsistent with the specified decoded video frame')
        if crop:
            x,y,w,h=crop
            sx,sy=witness.width/story['target_size'][0],witness.height/story['target_size'][1]
            witness=witness.crop((int(x*sx),int(y*sy),max(int(x*sx)+1,round((x+w)*sx)),
                                  max(int(y*sy)+1,round((y+h)*sy))))
        if _distance(native,witness)>20:
            raise ValueError('native lookdev and its same-renderer witness show different framing or appearance')
        if native.width>witness.width or native.height>witness.height:
            for method in (Image.Resampling.NEAREST,Image.Resampling.BILINEAR,
                           Image.Resampling.BICUBIC,Image.Resampling.LANCZOS):
                diff=ImageChops.difference(native.convert('RGB'),witness.convert('RGB').resize(native.size,method))
                if not diff.getbbox() and not story.get('pixel_grid_request'):
                    raise ValueError('detail is identical to an enlargement of the witness; provide native detail')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Extract per-shot viewing strips from a finished draft.')
    parser.add_argument('project', type=Path, help='Working project.json with zero-based shot intervals')
    parser.add_argument('video', type=Path, help='Video path relative to that project')
    parser.add_argument('--out', type=Path, default=Path('qa/shot-views'))
    args = parser.parse_args()
    state = json.loads(args.project.read_text(encoding='utf-8-sig'))
    print(json.dumps(capture_shot_views(args.project.resolve().parent,args.video,state['shots'],args.out)))
