"""Explicit SDR encoding for sRGB PNGs from Blender and browser screenshots.

Matrix conversion and stream tags must agree. Tagging BT.709 without converting
RGB with that matrix would shift colors. This does not grade or tone-map images.
Do not use for arbitrary decoded video/HDR without checking its transfer curve.
"""
import json
import math
import os
import shutil
import subprocess

SRGB_VIDEO_ARGS = (
    '-vf', ('scale=in_range=pc:out_range=tv:out_color_matrix=bt709,'
            'setparams=range=limited:color_primaries=bt709:'
            'color_trc=iec61966-2-1:colorspace=bt709'),
    '-color_range', 'tv', '-colorspace', 'bt709',
    '-color_primaries', 'bt709', '-color_trc', 'iec61966-2-1',
)


def display_rgb_filter(stream, *, untagged_matrix=None):
    """Normalize an SDR reference or rendered shot to full-range display sRGB.

    Untagged display assets use an explicit or size-based matrix and an sRGB
    transfer assumption. Return the actual choices for the comparison record.
    """
    pixel_format = stream.get('pix_fmt', '')
    rgb = pixel_format.startswith(('rgb', 'bgr', 'gbr', 'pal', 'gray', 'ya'))
    untagged = []

    def field(key, fallback):
        value = stream.get(key)
        if value in (None, 'unknown', 'unspecified', 'reserved'):
            untagged.append(key)
            return fallback
        return value

    matrix = field('color_space', 'gbr' if rgb else untagged_matrix or
                   ('bt709' if max(stream['width'], stream['height']) >= 720 else 'smpte170m'))
    transfer = field('color_transfer', 'iec61966-2-1')
    primaries = field('color_primaries', 'bt709')
    levels = field('color_range', 'pc' if rgb or pixel_format.startswith('yuvj') else 'tv')
    choices = dict(matrix=matrix, primaries=primaries, transfer=transfer, range=levels,
                   assumed=untagged)
    if transfer not in ('iec61966-2-1', 'bt709', 'smpte170m', 'gamma22', 'gamma28', 'linear'):
        raise ValueError(f'Unsupported transfer {transfer!r} for SDR grading; supply a display-referred master')
    if primaries not in ('bt709', 'smpte170m', 'bt470bg', 'bt2020') or levels not in ('tv', 'pc'):
        raise ValueError(f'Unsupported SDR color description: {choices}')
    if matrix not in ('bt709', 'smpte170m', 'bt470bg', 'bt2020nc', 'gbr', 'rgb'):
        raise ValueError(f'Unsupported matrix for SDR grading: {matrix}')
    if primaries == 'bt709' and transfer == 'iec61966-2-1':
        swscale = {'bt709': 'bt709', 'smpte170m': 'bt601', 'bt470bg': 'bt601',
                   'bt2020nc': 'bt2020'}
        matrix_opt = '' if rgb or matrix in ('rgb', 'gbr') else f':in_color_matrix={swscale[matrix]}'
        return f'scale=in_range={levels}:out_range=pc{matrix_opt},format=gbrp', choices
    # zscale performs the transfer and primaries conversion at higher precision.
    mi = {'gbr': 0, 'rgb': 0, 'bt709': 1, 'bt470bg': 5, 'smpte170m': 6, 'bt2020nc': 9}[matrix]
    tr = {'bt709': 1, 'smpte170m': 6, 'gamma22': 4, 'gamma28': 5,
          'linear': 8, 'iec61966-2-1': 13}[transfer]
    pr = {'bt709': 1, 'smpte170m': 6, 'bt470bg': 5, 'bt2020': 9}[primaries]
    ri = 'full' if levels == 'pc' else 'limited'
    return (f'zscale=matrixin={mi}:primariesin={pr}:transferin={tr}:rangein={ri}:'
            'matrix=gbr:primaries=709:transfer=iec61966-2-1:range=full,format=gbrp16le'), choices


def picture_stream(path):
    probe = os.environ.get('FFPROBE') or shutil.which('ffprobe')
    if not probe:
        raise RuntimeError('ffprobe is required to read the picture colour description')
    cmd = [probe, '-v', 'error', '-select_streams', 'v:0', '-show_entries',
           'stream=width,height,pix_fmt,color_space,color_primaries,color_transfer,color_range',
           '-of', 'json', str(path)]
    streams = json.loads(subprocess.check_output(cmd))['streams']
    if not streams:
        raise ValueError(f'No picture in {path}')
    return streams[0]


def relight_baked_surface(surface_input, albedo, light_weight, *, normal=None):
    """Blend actual scene lighting into an artist-selected opaque emission branch.

    Blender sockets are passed by the scene builder. Place this *inside* any alpha
    mix. Supply an albedo colour in Blender's linear working space. A zero weight
    leaves the baked appearance intact. Sky, lamps and unrelated materials remain
    under the caller's control. Reuse the returned mix to animate its factor.
    """
    if not math.isfinite(light_weight) or not 0 <= light_weight <= 1:
        raise ValueError('light_weight must be between zero and one')
    tree = surface_input.id_data
    if (surface_input.is_output or not surface_input.is_linked or not albedo.is_output
            or albedo.id_data != tree or (normal and (not normal.is_output or normal.id_data != tree))):
        raise ValueError('Provide connected Blender sockets from the same material tree')
    prior = surface_input.links[0].from_node
    if prior.type == 'MIX_SHADER' and prior.get('admiral8_baked_relight'):
        diffuse = prior.inputs[2].links[0].from_node
        mix = prior
    else:
        if prior.type != 'EMISSION':
            raise ValueError('Choose the opaque baked emission branch before transparency')
        diffuse = tree.nodes.new('ShaderNodeBsdfDiffuse')
        diffuse.label = 'Direct and bounced set light'
        mix = tree.nodes.new('ShaderNodeMixShader')
        mix.label = 'Baked surface / lit surface'
        mix['admiral8_baked_relight'] = True
        diffuse.location = (prior.location.x, prior.location.y - 140)
        mix.location = (prior.location.x + 220, prior.location.y)
        tree.links.new(prior.outputs[0], mix.inputs[1])
        tree.links.new(diffuse.outputs[0], mix.inputs[2])
        tree.links.new(mix.outputs[0], surface_input)
    tree.links.new(albedo, diffuse.inputs['Color'])
    for link in list(diffuse.inputs['Normal'].links):
        tree.links.remove(link)
    if normal is not None:
        tree.links.new(normal, diffuse.inputs['Normal'])
    mix.inputs[0].default_value = light_weight
    return mix
