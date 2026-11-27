"""Prepare the approved creator artwork as a transparent, shot-aware film overlay."""
import json
import math
from itertools import groupby
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT = Path(__file__).resolve().parents[1]
BRAND = json.loads((ROOT / 'assets/creator/brand.json').read_text(encoding='utf-8'))
SS = 3


def title(width, height, lines):
    """Lines are (text, font-size/width, palette-key); no wording is imposed."""
    image = Image.new('RGBA', (width * SS, height * SS))
    draw = ImageDraw.Draw(image)
    y = height * .085
    for text, fraction, color in lines:
        size = width * fraction
        fonts = {key: ImageFont.truetype(str(ROOT / 'fonts' /
                 f"{BRAND['title_font']}-{script}-{BRAND['title_weight']}-normal.woff2"), round(size * SS))
                 for key, script in [(True, 'cyrillic'), (False, 'latin')]}
        runs = [(key, ''.join(chars)) for key, chars in
                groupby(text, key=lambda c: 0x400 <= ord(c) <= 0x52f)]
        advance = sum(fonts[key].getlength(chunk) for key, chunk in runs)
        if advance > width * SS * .9:
            raise ValueError('Title is too wide: shorten or reduce its font size')
        x = (width * SS - advance) / 2
        for key, chunk in runs:
            font = fonts[key]
            top = font.getbbox(chunk)[1]
            draw.text((x + SS, y * SS - top + 2 * SS), chunk, font=font,
                      fill=(10, 15, 20, 130))
            draw.text((x, y * SS - top), chunk, font=font,
                      fill=tuple(BRAND['colors'][color]))
            x += font.getlength(chunk)
        y += size * .92 + height * .009
    return image.resize((width, height), Image.Resampling.LANCZOS)


def sample_indices(count, limit=9):
    """Stratified over the full edit, independent of worker and cut boundaries."""
    return [int((i + .5) * count / min(count, limit)) for i in range(min(count, limit))]


def signature(width, height, options=True, *, samples=()):
    """Return one straight-alpha layer for the whole edit, including its final opacity."""
    if width <= 0 or height <= 0:
        raise ValueError('Canvas dimensions must be positive')
    layer = Image.new('RGBA', (width, height))
    if options is False:
        return layer
    if options is True:
        options = {}
    if not isinstance(options, dict) or options.keys() - {'center', 'width', 'opacity'}:
        raise ValueError('signature expects true, false or center, width and opacity settings')
    style = BRAND['signature'] | options
    def fraction(v):
        return type(v) in (int, float) and math.isfinite(v) and 0 < v <= 1
    if not fraction(style['width']) or not fraction(style['opacity']):
        raise ValueError('Signature width and opacity must be fractions in (0, 1]')
    center = style['center']
    if (not isinstance(center, (list, tuple)) or len(center) != 2 or
            not all(type(v) in (int, float) and 0 <= v <= 1 for v in center)):
        raise ValueError('Signature center must contain two normalized coordinates')
    with Image.open(ROOT / BRAND['logo']) as source:
        rgb = source.convert('RGB')
        # The approved master is ivory and brass on baked black; remove its matte/padding.
        mask = rgb.convert('L').point(lambda v: min(255, max(0, (v - 8) * 5)))
        box = mask.getbbox()
        art = rgb.crop(box)
        art.putalpha(mask.crop(box))
    scale = min(width * style['width'] / art.width, height * .85 / art.height)
    w, h = max(1, round(art.width * scale)), max(1, round(art.height * scale))
    art = art.resize((w, h), Image.Resampling.LANCZOS)
    frames = [np.asarray(im.convert('L').resize((160, 96), Image.Resampling.BOX), dtype=float)
              for im in samples]
    candidates = [center]
    if frames and 'center' not in options:
        candidates += [(x, y) for y in (.46, .54, .61) for x in (.43, .50, .57)]
    def bounds(point):
        x = min(max(0, round(width * point[0] - w / 2)), width - w)
        y = min(max(0, round(height * point[1] - h / 2)), height - h)
        return x, y
    def region(point):
        x, y = bounds(point)
        left, top = int(160*x/width), int(96*y/height)
        return np.stack([f[top:max(top+1, math.ceil(96*(y+h)/height)),
                           left:max(left+1, math.ceil(160*(x+w)/width))] for f in frames])
    def score(point):
        patch = region(point)
        dx = np.abs(np.diff(patch, axis=2)).sum() / patch.size
        dy = np.abs(np.diff(patch, axis=1)).sum() / patch.size
        return dx + dy + .18 * patch.std(axis=0).mean() + 25 * math.dist(point, center)
    chosen = min(candidates, key=score) if len(candidates) > 1 else center
    opacity = style['opacity']
    x, y = bounds(chosen)
    # A contrasting edge protects the lettering across cuts where the background reverses.
    patch = region(chosen) if frames else np.zeros((1, 1, 1))
    mixed = np.mean(np.ptp(patch, axis=0)) > 65
    edge = max(1, round(w / (100 if mixed else 210)))
    matte = Image.new('L', (w+2*edge, h+2*edge))
    matte.paste(art.getchannel('A'), (edge, edge))
    # Smooth local luminance over the edit once. Both inks and placement then stay fixed.
    light = Image.fromarray(np.median(patch, axis=0).astype('uint8')).resize(matte.size, Image.Resampling.BILINEAR)
    light = np.asarray(light.filter(ImageFilter.GaussianBlur(max(2, w*.043))), dtype=float)
    t = np.clip((light-105)/47, 0, 1)
    t = (t*t*(3-2*t))[...,None]
    rgb = Image.new('RGB', matte.size)
    rgb.paste(art.convert('RGB'), (edge,edge))
    rgb = np.asarray(rgb, dtype=float)
    brass = np.clip((rgb[:,:,0]-rgb[:,:,2]-15)/65, 0, 1)[...,None]
    pale = np.array((248,242,225)) + brass*np.array((7,-43,-137))
    deep = np.array((16,23,33)) + brass*np.array((60,16,-29))
    face = pale + (deep-pale)*t
    rim = np.array((16,20,25)) + t*np.array((230,218,191))
    core = np.asarray(matte, dtype=float)[...,None]/255
    under = Image.fromarray(np.uint8(np.clip(rim+(face-rim)*core,0,255))).convert('RGBA')
    under.putalpha(matte.filter(ImageFilter.MaxFilter(2*edge+1)).point(lambda v: round(v*opacity)))
    layer.paste(under, (x-edge, y-edge))
    return layer


def main():
    """Export the reusable layer without silently replacing another asset."""
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--width', type=int, required=True)
    parser.add_argument('--height', type=int, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--sample', type=Path, action='append', default=[], help='Representative frame (repeatable)')
    parser.add_argument('--center', type=float, nargs=2)
    parser.add_argument('--width-fraction', type=float)
    parser.add_argument('--opacity', type=float)
    args = parser.parse_args()
    settings = {k: v for k, v in dict(center=args.center, width=args.width_fraction,
                                       opacity=args.opacity).items() if v is not None}
    samples = []
    for path in args.sample:
        with Image.open(path) as picture:
            samples.append(picture.convert('RGB'))
    layer = signature(args.width, args.height, settings, samples=samples)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open('xb') as target:
        layer.save(target, format='PNG')
    print(args.out.resolve())
    print('Composite as a normal RGBA overlay at 100%. The PNG includes the selected opacity.')


if __name__ == '__main__':
    main()
