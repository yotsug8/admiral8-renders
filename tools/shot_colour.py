"""Compile display-referred, shot-specific colour decisions into a portable recipe."""
import argparse
from contextlib import contextmanager
import hashlib
import io
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import numpy as np
from PIL import Image

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.media_color import display_rgb_filter, picture_stream
from tools.skit.grade import FF, Grade, data_hash, measure


def sample_picture(item, base):
    """One visual comparison window. Cropping happens before statistical sampling."""
    path = (base / item['path']).resolve(strict=True)
    when = float(item.get('time', 0))
    box = tuple(map(float, item.get('crop', [0, 0, 1, 1])))
    if not math.isfinite(when) or when < 0:
        raise ValueError('Sample time must be a finite nonnegative number')
    if len(box) != 4 or not (0 <= box[0] < box[2] <= 1 and 0 <= box[1] < box[3] <= 1):
        raise ValueError('crop must be normalized [left, top, right, bottom]')
    decode, color = display_rgb_filter(picture_stream(path), untagged_matrix=item.get('untagged_matrix'))
    # FFmpeg honours range, matrix and transfer before comparison. Bound the
    # decode size independently of the source resolution and aspect ratio.
    vf = decode + ',scale=640:640:force_original_aspect_ratio=decrease,format=rgb24'
    seek = ['-ss', str(when)] if when else []
    cmd = [FF, '-nostdin', '-v', 'error', *seek, '-i', str(path), '-frames:v', '1',
           '-vf', vf, '-c:v', 'png', '-f', 'image2pipe', '-']
    raw = subprocess.check_output(cmd)
    if not raw:
        raise ValueError(f'No picture at {when:g} s in {path.name}')
    with Image.open(io.BytesIO(raw)) as image:
        bounds = tuple(round(v*s) for v, s in zip(box, (image.width, image.height)*2))
        if bounds[0] == bounds[2] or bounds[1] == bounds[3]:
            raise ValueError('Comparison crop contains no pixels')
        selected = image.crop(bounds).resize((160, 160), Image.Resampling.BOX)
        pixels = np.asarray(selected.convert('RGB'))
    with path.open('rb') as source:
        checksum = hashlib.file_digest(source, 'sha256').hexdigest()
    evidence = dict(file=path.name, sha256=checksum, time=when, crop=box, decode=color,
                    sample_sha256=hashlib.sha256(pixels.tobytes()).hexdigest())
    return pixels, evidence


def shot_ranges(data):
    total = data['frame_count']
    if type(total) is not int or total <= 0 or not isinstance(data['shots'], list):
        raise ValueError('A positive frame_count and a shot list are required')
    cursor = 0
    for shot in data['shots']:
        a, b = shot['start'], shot['stop']
        if type(a) is not int or type(b) is not int or a != cursor or not a < b <= total:
            raise ValueError(f'Shot intervals must cover the edit once, in order, from frame {cursor}')
        if not isinstance(shot.get('intent'), str) or not shot['intent'].strip():
            raise ValueError('Describe the intended visual result of each shot')
        cursor = b
    if cursor != total:
        raise ValueError(f'Colour decisions end at {cursor}; edit has {total} frames')


def compile_recipe(plan, base):
    shot_ranges(plan)
    result = dict(schema=1, frame_count=plan['frame_count'], shots=[])
    for shot in plan['shots']:
        decision = {k:shot[k] for k in ('start', 'stop', 'intent')}
        if shot.get('preserve') is True:
            if any(k in shot for k in ('reference', 'source', 'parameters')):
                raise ValueError('A preserved shot cannot also specify a correction')
            decision['preserve'] = True
        else:
            samples = {}
            for role in ('source', 'reference'):
                items = shot.get(role)
                if not isinstance(items, list) or not items:
                    raise ValueError(f'Select at least one {role} comparison window')
                readings = [sample_picture(item, base) for item in items]
                samples[role] = np.stack([frame for frame, _ in readings])
                decision[role] = [record for _, record in readings]
            controls = dict(strength=.45, color=.5, contrast=.35, warm_hue=0., protect_chroma=45.)
            for key, val in shot.get('parameters', {}).items():
                limits = {'warm_hue': (-45, 45), 'protect_chroma': (1, 160)}.get(key, (0, 1))
                if key not in controls or type(val) not in (float,int) or not limits[0] <= val <= limits[1]:
                    raise ValueError(f'Invalid colour control {key}: {val}')
                controls[key] = val
            target = measure(samples['reference'])
            look = Grade(samples['source'], target_data=target, **controls)
            decision['snapshot'] = look.snapshot()
        result['shots'].append(decision)
    result['sha256'] = data_hash(result)
    return result


def filter_path(path):
    # There are two levels of parsing: filter option (colon and quotes) then
    # the filtergraph (comma, semicolon, brackets and quotes). No shell parsing.
    def escape(text, special):
        return ''.join(('\\' if ch in special else '') + ch for ch in text)
    option = escape(path.resolve().as_posix(), "\\':")
    return escape(option, "\\'[],;")


@contextmanager
def colour_filter(recipe_path, frame_count, work_dir):
    """Yield an FFmpeg RGB filter. Frame numbers are zero-based in the input edit."""
    data = json.loads(Path(recipe_path).read_text(encoding='utf-8-sig'))
    checksum = data.pop('sha256', None)
    if checksum != data_hash(data) or data.get('schema') != 1:
        raise ValueError('Colour recipe is corrupt or unsupported; recompile its decisions')
    shot_ranges(data)
    if frame_count != data['frame_count']:
        raise ValueError('Colour recipe belongs to an edit with a different frame count')
    with tempfile.TemporaryDirectory(prefix='colour-', dir=work_dir) as folder:
        filters = ['format=gbrp16le']
        axis = np.linspace(0, 255, 33, dtype=np.float32)
        blue, green, red = np.meshgrid(axis, axis, axis, indexing='ij')
        grid = np.stack((red, green, blue), -1)
        for i, shot in enumerate(data['shots']):
            if shot.get('preserve') is True:
                continue
            look = Grade.from_snapshot(shot['snapshot'])
            lut = look(grid, floating=True).reshape(-1, 3) / 255.
            cube = Path(folder)/f'shot-{i}.cube'
            np.savetxt(cube, lut, fmt='%.7f', header='LUT_3D_SIZE 33', comments='')
            filters.append(f"lut3d=file={filter_path(cube)}:interp=tetrahedral:"
                           f"enable='between(n,{shot['start']},{shot['stop']-1})'")
        yield ','.join(filters)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='''Paths in the plan resolve next to its JSON. Crop coordinates are fractions of the image.
Intervals are zero-based [start, stop). Example of two different choices:
{"frame_count":96,"shots":[
  {"start":0,"stop":48,"intent":"Hold detail in the warm doorway; keep the hall cool",
   "source":[{"path":"frames/f0014.png"}],
   "reference":[{"path":"hall.mp4","time":3.5,"crop":[0.05,0.20,0.95,0.9]}],
   "parameters":{"strength":0.65,"color":0.35,"contrast":0.25}},
  {"start":48,"stop":96,"intent":"Keep the existing low-contrast mist","preserve":true}]}
Compile: python tools/shot_colour.py plan.json source/colour.json''')
    parser.add_argument('plan', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    recipe = compile_recipe(json.loads(args.plan.read_text(encoding='utf-8-sig')), args.plan.resolve().parent)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    # Simultaneous compiles never expose a partially written JSON to an encoder.
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf8', dir=args.output.parent,
                                     suffix='.json', delete=False) as temp:
        json.dump(recipe, temp, ensure_ascii=False, indent=2, allow_nan=False)
    try:
        os.replace(temp.name, args.output)
    finally:
        Path(temp.name).unlink(missing_ok=True)


if __name__ == '__main__':
    main()
