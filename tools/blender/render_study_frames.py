"""Render individual frames and half-open ranges from an already prepared scene.

blender -b --factory-startup --disable-autoexec --python-exit-code 2 scene.blend
        -P tools/blender/render_study_frames.py -- --out PATH --frame 80
        --range 144:168 --size 240 426 --fps 24 --samples 4 --resume
No scene preparation, animation edits, or implicit frame-rate conversion.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import struct
import sys
from time import perf_counter

import bpy

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from render_storage import cached_file, file_lock


def configure_device(scene):
    """Select available Cycles hardware in this process, without saving preferences."""
    if scene.render.engine != 'CYCLES':
        return scene.render.engine
    requested = os.environ.get('A8_CYCLES_DEVICE', 'AUTO').upper()
    if requested not in {'AUTO', 'CPU', 'OPTIX', 'CUDA', 'HIP', 'ONEAPI', 'METAL'}:
        raise ValueError('Unknown A8_CYCLES_DEVICE: ' + requested)
    if requested == 'CPU' or (requested == 'AUTO' and scene.cycles.device == 'CPU'):
        scene.cycles.device = 'CPU'
        return 'CPU'
    prefs = bpy.context.preferences.addons['cycles'].preferences
    for backend in (['OPTIX', 'CUDA', 'HIP', 'ONEAPI', 'METAL'] if requested == 'AUTO' else [requested]):
        try:
            prefs.compute_device_type = backend
            prefs.get_devices()
        except (TypeError, RuntimeError):
            continue
        devices = [d for d in prefs.devices if d.type == backend]
        if devices:
            for device in prefs.devices:
                device.use = device.type == backend
            scene.cycles.device = 'GPU'
            return backend + ':' + ','.join(sorted(d.name for d in devices))
    if requested != 'AUTO':
        raise ValueError('Requested Cycles device unavailable: ' + requested)
    scene.cycles.device = 'CPU'
    return 'CPU'


def digest(path):
    with path.open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


def write_json(path, data):
    content = json.dumps(data, indent=2, ensure_ascii=False)
    cached_file(path, lambda p: p.write_text(content, encoding='utf-8'),
                lambda p: p.read_text(encoding='utf-8') == content)


def render_frame(scene, number, path):
    scene.frame_set(number)
    scene.render.filepath = str(path)
    if bpy.ops.render.render(write_still=True) != {'FINISHED'}:
        raise RuntimeError(f'Blender не завершил кадр {number}')


def complete_png(path, size):
    with path.open('rb') as source:
        header = source.read(24)
        if len(header) != 24 or header[:16] != b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR':
            return False
        if struct.unpack('>II', header[16:]) != tuple(size):
            return False
        source.seek(-12, 2)
        return source.read() == b'\x00\x00\x00\x00IEND\xaeB`\x82'


def snapshot_textures():
    """Freeze supported relative static image files in this Blender process only."""
    if bpy.data.libraries or bpy.data.cache_files:
        raise ValueError('Linked libraries and disk caches require a fresh output without --resume')
    if any(s.rigidbody_world for s in bpy.data.scenes) or any(
        m.type in {'CLOTH', 'DYNAMIC_PAINT', 'FLUID', 'PARTICLE_SYSTEM', 'SOFT_BODY', 'OCEAN'}
        for o in bpy.data.objects for m in o.modifiers
    ) or any(n.bl_idname in {'GeometryNodeSimulationOutput', 'GeometryNodeBake'}
             for group in bpy.data.node_groups for n in group.nodes):
        raise ValueError('Simulation caches require a fresh output without --resume')
    # Blender's dependency visitor excludes packed files and weak references such
    # as the factory startup brush library. Weak references don't supply pixels.
    external = set()
    unsupported = []
    def visit(owner, path, _meta):
        if not isinstance(owner, bpy.types.Image):
            unsupported.append(owner.name)
        external.add(Path(bpy.path.abspath(path)).resolve())
    if hasattr(bpy.data, 'file_path_foreach'):
        bpy.data.file_path_foreach(visit)
    else:
        external.update(Path(p).resolve() for p in bpy.utils.blend_paths(absolute=True, packed=False))
    if unsupported:
        raise ValueError(f'{unsupported[0]}: external dependency requires a fresh output without --resume')
    paths = {}
    for image in bpy.data.images:
        if image.source not in {'FILE', 'GENERATED', 'VIEWER'}:
            raise ValueError(f'{image.name}: image source {image.source} requires a fresh output without --resume')
        if image.source != 'FILE' or image.packed_file:
            continue
        if not image.filepath.startswith('//') or image.use_multiview:
            raise ValueError(f'{image.name}: --resume needs a single texture relative to the .blend (//...)')
        key = image.filepath[2:].replace('\\', '/')
        path = Path(bpy.path.abspath(image.filepath)).resolve(strict=True)
        if Path(key).anchor or not path.is_file():
            raise ValueError(f'{image.name}: invalid relative texture path')
        external.discard(path)
        paths.setdefault(key, []).append(image)
    if external:
        raise ValueError(f'Untracked dependency {min(external)}: use a fresh output without --resume')
    hashes = {}
    for key, images in paths.items():
        path = Path(bpy.data.filepath).parent / key
        hashes[key] = digest(path)
        for image in images:
            image.pack()
            if not image.packed_file or hashlib.sha256(image.packed_file.data).hexdigest() != hashes[key]:
                raise ValueError(f'Texture changed while loading: {key}')
            image.reload()
    return hashes


def limit_samples(scene, maximum):
    if maximum < 1:
        raise ValueError('--samples must be positive')
    if scene.render.engine == 'CYCLES':
        scene.cycles.samples = min(scene.cycles.samples or maximum, maximum)
        for layer in scene.view_layers:
            if layer.samples > maximum:
                layer.samples = maximum
        return scene.cycles.samples
    if scene.render.engine in {'BLENDER_EEVEE', 'BLENDER_EEVEE_NEXT'}:
        scene.eevee.taa_render_samples = min(scene.eevee.taa_render_samples or maximum, maximum)
        return scene.eevee.taa_render_samples
    raise ValueError('--samples requires Cycles or EEVEE')


def resume(scene, args, frames, report):
    if not bpy.data.filepath:
        raise ValueError('Сначала сохраните сцену в .blend')
    textures = snapshot_textures()
    source = Path(bpy.data.filepath)
    identity = dict(schema=1, source=digest(source), renderer=digest(Path(__file__).resolve()),
                    build=bpy.app.build_hash.decode('ascii'), scene=scene.name,
                    size=args.size, fps=args.fps, camera=args.camera, device=args.device,
                    sample_limit=args.samples, samples=report['samples'], textures=textures)
    args.out.mkdir(parents=True, exist_ok=True)
    manifest = args.out / 'render_job.json'
    with file_lock(args.out / 'render.lock'):
        if manifest.exists():
            if json.loads(manifest.read_text(encoding='utf-8')) != identity:
                raise ValueError('Сцена, Blender или настройки изменились. Укажите новую папку кадров')
        else:
            if any(p.name not in ('render.lock', 'render_job.json.lock')
                   and not (p.name.startswith('.render_job.') and p.suffix == '.json')
                   for p in args.out.iterdir()):
                raise ValueError('В папке есть кадры без сведений об исходной сцене. Укажите новую папку')
            write_json(manifest, identity)

        reused, rendered = [], []
        for number in frames:
            destination = args.out / f'f{number:04d}.png'
            record = destination.with_suffix('.sha256')

            def verified(path):
                try:
                    return (record.is_file() and path.is_file()
                            and record.read_text(encoding='ascii') == digest(path))
                except (OSError, UnicodeError):
                    return False

            if verified(destination):
                reused.append(number)
                continue
            cached_file(destination, lambda path: render_frame(scene, number, path),
                        lambda path: verified(path) if path == destination else complete_png(path, args.size))
            checksum = digest(destination)
            cached_file(record, lambda p: p.write_text(checksum, encoding='ascii'),
                        lambda p: p.read_text(encoding='ascii') == checksum)
            rendered.append(number)
        if digest(source) != identity['source']:
            raise RuntimeError('Исходная сцена изменена во время рендера. Используйте новую папку кадров')
        if any(digest(source.parent / name) != checksum for name, checksum in textures.items()):
            raise RuntimeError('External texture changed during the render; start a new proof')
        write_json(args.out / 'render_report.json', dict(report, reused=reused, rendered=rendered,
                   seconds=round(perf_counter() - args.started, 3)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--range', action='append', default=[], dest='ranges', metavar='FIRST:STOP')
    parser.add_argument('--frame', action='append', default=[], type=int, dest='stills')
    parser.add_argument('--size', nargs=2, type=int, default=[360, 640])
    parser.add_argument('--fps', type=int, default=30)
    parser.add_argument('--samples', type=int, help='Cap samples for a colour proof. Keep the saved scene untouched.')
    parser.add_argument('--camera', help='Named diagnostic camera in the prepared scene')
    parser.add_argument('--resume', action='store_true', help='Reuse verified frames from a packed scene or checked relative static textures')
    args = parser.parse_args(sys.argv[sys.argv.index('--')+1:])
    args.out = args.out.resolve()
    args.started = perf_counter()
    scene = bpy.context.scene
    args.device = configure_device(scene)
    print('Render device: ' + args.device, flush=True)
    if args.camera:
        camera = scene.objects.get(args.camera)
        if camera is None or camera.type != 'CAMERA':
            raise ValueError('Diagnostic camera not found')
        # frame_set restores the camera from timeline markers. Disable those
        # bindings in this loaded copy so every diagnostic frame uses the override.
        for marker in scene.timeline_markers:
            marker.camera = None
        scene.camera = camera
    if abs(scene.render.fps / scene.render.fps_base - args.fps) > 1e-8:
        raise ValueError('Scene cadence differs: rebuild animation instead of retiming it')
    frames = args.stills.copy()
    for item in args.ranges:
        first, stop = map(int, item.split(':'))
        if not scene.frame_start <= first < stop <= scene.frame_end+1:
            raise ValueError('Range outside scene timeline')
        frames.extend(range(first, stop))
    if not frames or not all(scene.frame_start <= f <= scene.frame_end for f in frames):
        raise ValueError('Choose at least one --frame or --range on the scene timeline')
    if len(set(frames)) != len(frames) or min(args.size) <= 0:
        raise ValueError('Overlapping ranges or invalid dimensions')
    if args.out.exists() and not args.resume:
        raise ValueError('Use a new output directory; existing results are preserved')
    scene.render.resolution_x, scene.render.resolution_y = args.size
    scene.render.resolution_percentage = 100
    scene.render.image_settings.file_format = 'PNG'
    scene.render.use_file_extension = True
    samples = limit_samples(scene, args.samples) if args.samples is not None else None
    if args.samples is not None or args.stills or args.resume:
        # File Output nodes can write next to the source even with a different --out.
        for group in bpy.data.node_groups:
            for node in group.nodes:
                if node.bl_idname == 'CompositorNodeOutputFile':
                    node.mute = True
    report = dict(scene=Path(bpy.data.filepath).name, frames=frames, fps=args.fps,
                  size=args.size, blender=bpy.app.version_string, device=args.device,
                  sample_limit=args.samples, samples=samples,
                  limitations='Prepared scene required; rendering is not visual acceptance.')
    if args.resume:
        resume(scene, args, frames, report)
        return
    args.out.mkdir(parents=True)
    for frame in frames:
        render_frame(scene, frame, args.out / f'f{frame:04d}.png')
    report['seconds'] = round(perf_counter() - args.started, 3)
    (args.out/'render_report.json').write_text(json.dumps(report, indent=2), encoding='utf-8')


if __name__ == '__main__':
    main()
