"""Stage a Kunkka collar adjustment from locally extracted Dota assets.

Run with Python 3.11, NumPy, Pillow and FFmpeg. 'contact' compares identical
cameras/acting; 'cabin' stages the gesture in a moving, textured environment.
"""
import argparse
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

import numpy as np
from PIL import Image

from costume_contact_pose import CostumeContact
from costume_gltf import write_scene
from costume_preview_raster import render_frame
from costume_shot_stage import cabin_geometry, camera_for_shot
from creator_brand import signature, title
from media_color import SRGB_VIDEO_ARGS

FPS = 24
CAMERAS = (
    ((.54, 1.76, 2.34), (-.06, 1.61, 0), 21),
    ((1.97, 1.94, 1.38), (-.06, 1.61, 0), 20),
)


def picture(result, camera, size, *, stage=(), lighting='studio', antialias=1):
    hero = [dict(mesh, cast_shadow=True) for mesh in result['meshes'].values()]
    sample_size = tuple(round(side * antialias) for side in size)
    image = render_frame([*stage, *hero], *camera, size=sample_size, lighting=lighting)
    return image.resize(size, Image.Resampling.LANCZOS) if sample_size != size else image


def comparison(columns, labels):
    width, height = columns[0].size
    bar = 22
    canvas = Image.new('RGB', (width * len(columns), height + bar), (19, 26, 32))
    for i, (im, label) in enumerate(zip(columns, labels, strict=True)):
        canvas.paste(im, (width*i, bar))
        caption = title(width, bar, [(label, 14 / width, 'paper')])
        canvas.paste(caption, (width*i, 0), caption)
    return canvas


def encode(frames, name):
    executable = shutil.which('ffmpeg')
    if not executable:
        raise FileNotFoundError('FFmpeg must be on PATH')
    subprocess.run([executable, '-hide_banner', '-loglevel', 'error', '-xerror',
                    '-framerate', str(FPS), '-start_number', '1', '-i', str(frames/'%03d.png'),
                    *SRGB_VIDEO_ARGS, '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '17',
                    '-pix_fmt', 'yuv420p', '-movflags', '+faststart', '-n', str(name)], check=True)


def save_metrics(path, rows):
    path.write_text(json.dumps(rows, ensure_ascii=False, indent=2, allow_nan=False) + '\n', encoding='utf8')


def contact(shot, out):
    rows = []
    with TemporaryDirectory(dir=out) as folder:
        frames = Path(folder)
        for i in range(1, 37):
            takes = [shot.frame(i, variant) for variant in ('base', 'follow')]
            rows.extend(take['metrics'] for take in takes)
            views = []
            for angle, camera in zip(('13°', '55°'), CAMERAS, strict=True):
                views.append(comparison([picture(take, camera, (352, 216), antialias=1.25)
                                         for take in takes],
                                        [f'{angle} · А   Базовая привязка', f'{angle} · Б   Отклик ткани']))
            joined = Image.new('RGB', (views[0].width, 2*views[0].height))
            joined.paste(views[0], (0, 0))
            joined.paste(views[1], (0, views[0].height))
            joined.save(frames/f'{i:03d}.png')
            if i == 22:
                joined.save(out/'contact-at-pull.png')
        encode(frames, out/'collar-two-views.mp4')
    save_metrics(out/'contact.json', rows)


def acting_time(fraction):
    # Allow the signal to appear before the reach and the collar to settle after it.
    return float(np.interp(fraction, [0., .19, .48, .61, .74, 1.], [1, 4, 17, 23, 26, 36]))


def cabin(shot, out):
    size = (640, 360)
    nframes = 60
    phases = np.linspace(0, 1, nframes)
    cameras = [camera_for_shot(t) for t in phases]
    probe = Image.new('RGB', (384*3, 216))
    for i, index in enumerate((0, nframes//2, nframes-1)):
        probe.paste(render_frame(cabin_geometry(phases[index]), *cameras[index],
                                 size=(384, 216)), (i*384, 0))
    probe.save(out/'environment.png')
    mark = signature(*size, samples=[probe.crop((i*384, 0, (i+1)*384, 216)) for i in range(3)])
    rows = []
    with TemporaryDirectory(dir=out) as folder:
        final = Path(folder)/'take'
        comparison_dir = Path(folder)/'comparison'
        final.mkdir()
        comparison_dir.mkdir()
        for i, (t, camera) in enumerate(zip(phases, cameras, strict=True), 1):
            take = shot.frame(acting_time(t), look_to_port=True)
            stage = cabin_geometry(t)
            image = picture(take, camera, size, stage=stage, antialias=1.3)
            signed = Image.alpha_composite(image.convert('RGBA'), mark).convert('RGB')
            signed.save(final/f'{i:03d}.png')
            thumb = (384, 216)
            flat = picture(take, camera, thumb, lighting='flat')
            compare = comparison([flat, image.resize(thumb, Image.Resampling.LANCZOS)],
                                 ['А   Ровный свет и фон', 'Б   Свет и окружение каюты'])
            compare.save(comparison_dir/f'{i:03d}.png')
            rows.append(take['metrics'])
            if i == 36:
                signed.save(out/'watch-detail.png')
        encode(final, out/'admiral-on-watch.mp4')
        encode(comparison_dir, out/'cabin-comparison.mp4')
    save_metrics(out/'performance.json', rows)
    write_scene(out/'admiral-on-watch.glb', (shot.frame(acting_time(t), look_to_port=True) for t in phases),
                cameras, fps=FPS, stage=cabin_geometry)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('take', choices=('contact', 'cabin'))
    parser.add_argument('--models', type=Path, default=Path('_game/models/render'))
    parser.add_argument('--out', type=Path, required=True, help='New local take directory')
    args = parser.parse_args()
    shot = CostumeContact(args.models)
    args.out.mkdir(exist_ok=False, parents=True)
    (contact if args.take == 'contact' else cabin)(shot, args.out)


if __name__ == '__main__':
    main()
