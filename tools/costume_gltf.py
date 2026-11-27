"""Package a solved Y-up performance as a standalone, editable glTF 2.0 scene.

Mesh motion is baked in metres as relative shapes, at the supplied sampling rate.
No skeleton or light rig is inferred. UVs are already in glTF convention.
"""
import hashlib
import io
import json
import math
from pathlib import Path
import struct
from tempfile import NamedTemporaryFile

import numpy as np
from PIL import Image


class _Writer:
    def __init__(self):
        self.doc = {'asset': {'version': '2.0', 'generator': 'Admiral8 Renders'}, 'scene': 0,
                    'scenes': [{'nodes': []}], 'nodes': [], 'meshes': [], 'materials': [],
                    'bufferViews': [], 'accessors': []}
        self.data = bytearray()
        self.textures = {}
        self.animation = {'name': 'Performance', 'channels': [], 'samplers': []}

    def add(self, key, value):
        items = self.doc.setdefault(key, [])
        items.append(value)
        return len(items) - 1

    def node(self, name, **values):
        index = self.add('nodes', {'name': name, **values})
        self.doc['scenes'][0]['nodes'].append(index)
        return index

    def view(self, data, target=None):
        self.data.extend(b'\0' * (-len(self.data) % 4))
        view = {'buffer': 0, 'byteOffset': len(self.data), 'byteLength': len(data)}
        if target is not None:
            view['target'] = target
        self.data.extend(data)
        return self.add('bufferViews', view)

    def accessor(self, array, *, bounds=False, target=None, delta=False):
        # Only the component and element types used by this exporter are accepted.
        kind = {'float32': 5126, 'uint16': 5123, 'uint32': 5125}[array.dtype.name]
        width = array.shape[1] if array.ndim == 2 else 1
        acc = {'componentType': kind, 'type': {1: 'SCALAR', 2: 'VEC2', 3: 'VEC3', 4: 'VEC4'}[width],
               'count': len(array)}
        if bounds:
            acc.update(min=np.atleast_1d(array.min(axis=0)).tolist(),
                       max=np.atleast_1d(array.max(axis=0)).tolist())
        if delta:
            changed = np.flatnonzero(np.any(array != 0, axis=1))
            index_dtype = '<u2' if len(array) <= 65536 else '<u4'
            if 0 < len(changed) * (width * 4 + np.dtype(index_dtype).itemsize) < array.nbytes * .8:
                acc['sparse'] = {'count': len(changed),
                                 'indices': {'bufferView': self.view(changed.astype(index_dtype).tobytes()),
                                             'componentType': 5123 if index_dtype == '<u2' else 5125},
                                 'values': {'bufferView': self.view(array[changed].tobytes())}}
        if 'sparse' not in acc:
            acc['bufferView'] = self.view(array.tobytes(), target)
        return self.add('accessors', acc)

    def texture(self, source):
        image = source if isinstance(source, Image.Image) else Image.fromarray(source)
        image = image.convert('RGB')  # Source 2 colour; its alpha may be a material mask.
        key = (image.size, hashlib.sha256(image.tobytes()).digest())
        if key not in self.textures:
            stream = io.BytesIO()
            image.save(stream, format='PNG', compress_level=3)
            source = self.add('images', {'bufferView': self.view(stream.getvalue()), 'mimeType': 'image/png'})
            self.textures[key] = self.add('textures', {'source': source})
        return self.textures[key]

    def channel(self, node, path, times, values):
        animation = self.animation
        index = len(animation['samplers'])
        animation['samplers'].append({'input': times, 'output': self.accessor(values), 'interpolation': 'LINEAR'})
        animation['channels'].append({'sampler': index, 'target': {'node': node, 'path': path}})

    def serialize(self, file):
        if self.animation['channels']:
            self.doc['animations'] = [self.animation]
        self.doc['buffers'] = [{'byteLength': len(self.data)}]
        desc = json.dumps(self.doc, separators=(',', ':'), allow_nan=False).encode()
        desc += b' ' * (-len(desc) % 4)
        self.data.extend(b'\0' * (-len(self.data) % 4))
        file.write(struct.pack('<4s4I', b'glTF', 2, 28 + len(desc) + len(self.data), len(desc), 0x4E4F534A))
        file.write(desc)
        file.write(struct.pack('<II', len(self.data), 0x004E4942))
        file.write(self.data)


def _rows(values, width):
    values = np.asarray(values, dtype='<f4')
    if values.ndim != 2 or values.shape[1] != width or not len(values) or not np.isfinite(values).all():
        raise ValueError(f'Expected finite vectors of width {width}')
    return values


def _triangles(values, vertex_count):
    faces = np.asarray(values)
    if (faces.ndim != 2 or faces.shape[1] != 3 or not len(faces) or faces.dtype.kind not in 'iu'
            or faces.min() < 0 or faces.max() >= vertex_count):
        raise ValueError('Invalid triangle indices')
    # Largest component value is a reserved primitive-restart index in glTF.
    return faces.astype('<u2' if faces.max() < 65535 else '<u4')


def _linear(rgb):
    color = np.asarray(rgb, dtype=float) / 255
    if not np.isfinite(color).all() or color.min() < 0 or color.max() > 1:
        raise ValueError('Expected RGB in 0..255')
    return np.where(color <= .04045, color / 12.92, ((color + .055) / 1.055) ** 2.4).astype('<f4')


def _stage_parts(stage, time):
    items = stage(time) if callable(stage) else stage
    for i, part in enumerate(items or []):
        if not isinstance(part, dict):
            pos, tri, color = part
            part = {'positions': pos, 'triangles': tri, 'color': color}
        yield part.get('name', f'Cabin {i+1}'), part


class _ShapeTrack:
    def __init__(self, writer, name, part, actor):
        self.writer = writer
        self.faces = _triangles(part['faces'] if 'faces' in part else part['triangles'], len(part['positions']))
        self.corner = None
        attrs = {}
        packed_surface = 'metallic_roughness_texture' in part
        pbr = {
            'metallicFactor': float(part.get('metallic', 1 if packed_surface else 0)),
            'roughnessFactor': float(part.get('roughness', 1 if packed_surface else .73)),
        }
        mat = {'name': name, 'pbrMetallicRoughness': pbr, 'doubleSided': True}
        indices = self.faces
        if not actor:
            colors = _linear(part['color'])
            if colors.shape == (3,):
                pbr['baseColorFactor'] = [*colors.tolist(), 1]
            elif colors.shape == self.faces.shape:
                self.corner = self.faces.flatten()
                indices = _triangles(np.arange(len(self.corner)).reshape(-1, 3), len(self.corner))
                attrs['COLOR_0'] = writer.accessor(colors.repeat(3, axis=0), target=34962)
            else:
                raise ValueError(f'{name}: expected one RGB colour or one per face')
            if part.get('emission', 0):
                # glTF does not multiply emissiveFactor by vertex colours.
                emission = colors if colors.ndim == 1 else colors.mean(axis=0)
                mat['emissiveFactor'] = (emission * float(part['emission'])).tolist()
        if 'metallic_roughness_texture' in part:
            pbr['metallicRoughnessTexture'] = {'index': writer.texture(part['metallic_roughness_texture'])}
        if 'normal_map' in part:
            mat['normalTexture'] = {'index': writer.texture(part['normal_map']),
                                    'scale': float(part.get('normal_scale', 1.))}
        if actor or 'texture' in part:
            pbr['baseColorTexture'] = {'index': writer.texture(part['texture'])}
            if 'emissiveFactor' in mat:
                mat['emissiveTexture'] = pbr['baseColorTexture']
        if actor or 'texture' in part or 'metallicRoughnessTexture' in pbr or 'normalTexture' in mat:
            uv = _rows(part['uv'], 2)
            if len(uv) != len(part['positions']):
                raise ValueError(f'{name}: UV and vertex counts differ')
            attrs['TEXCOORD_0'] = writer.accessor(uv if self.corner is None else uv[self.corner], target=34962)
        self.base = self._geometry(part)
        for attr, data in self.base.items():
            attrs[attr] = writer.accessor(data, target=34962, bounds=attr == 'POSITION')
        self.prim = {'attributes': attrs, 'indices': writer.accessor(indices.flatten(), target=34963),
                     'material': writer.add('materials', mat)}
        self.mesh = {'name': name, 'primitives': [self.prim]}
        self.node = writer.node(name, mesh=writer.add('meshes', self.mesh))
        self.previous = self.base
        self.frames = [-1]

    def _geometry(self, part):
        positions = _rows(part['positions'], 3)
        # The input iterable may reuse a working array for the next sampled pose.
        geom = {'POSITION': positions.copy() if self.corner is None else positions[self.corner]}
        if 'normals' in part:
            normals = _rows(part['normals'], 3)
            lengths = np.linalg.norm(normals, axis=1, keepdims=True)
            if len(normals) != len(positions) or np.any(lengths < 1e-7):
                raise ValueError('Expected one nonzero normal per vertex')
            normals = normals / lengths
            geom['NORMAL'] = normals if self.corner is None else normals[self.corner]
        return geom

    def sample(self, part, frame):
        indices = part['faces'] if 'faces' in part else part['triangles']
        if not np.array_equal(self.faces, indices):
            raise ValueError('Mesh topology changed between frames')
        current = self._geometry(part)
        if self.base.keys() != current.keys() or any(self.base[k].shape != v.shape for k, v in current.items()):
            raise ValueError('Mesh attribute layout changed between frames')
        if all(np.array_equal(v, self.previous[k]) for k, v in current.items()):
            self.frames.append(self.frames[-1])
            return
        self.previous = current
        target = {}
        for key, data in current.items():
            if not np.array_equal(data, self.base[key]):
                target[key] = self.writer.accessor(data - self.base[key], target=34962,
                                                   bounds=key == 'POSITION', delta=True)
        if not target:
            self.frames.append(-1)
            return
        targets = self.prim.setdefault('targets', [])
        self.frames.append(len(targets))
        targets.append(target)
        self.mesh.setdefault('extras', {}).setdefault('targetNames', []).append(f'Pose {frame+1:03d}')

    def finish(self, times):
        target_count = len(self.prim.get('targets', []))
        if target_count:
            weights = np.zeros((len(self.frames), target_count), dtype='<f4')
            frames = np.asarray(self.frames)
            rows = np.flatnonzero(frames >= 0)
            weights[rows, frames[rows]] = 1
            self.writer.channel(self.node, 'weights', times, weights.ravel())


def _orientation(eye, target):
    # Camera looks down its local -Z axis with +Y up. Largest diagonal
    # quaternion component avoids the singularity at a half turn.
    z = np.asarray(eye, dtype=float) - target
    x = np.cross([0, 1, 0], z)
    if np.linalg.norm(x) < 1e-8:
        raise ValueError('Camera needs a non-vertical line of sight')
    x, z = x / np.linalg.norm(x), z / np.linalg.norm(z)
    m = np.column_stack((x, np.cross(z, x), z))
    # Davenport's symmetric matrix, with quaternion components in glTF xyzw order.
    a = m + m.T - np.eye(3) * np.trace(m)
    skew = [m[2, 1]-m[1, 2], m[0, 2]-m[2, 0], m[1, 0]-m[0, 1]]
    k = np.block([[a, np.array(skew)[:, None]], [np.array(skew)[None, :], np.array([[np.trace(m)]])]])
    return np.linalg.eigh(k)[1][:, -1]


def _camera(writer, cameras, times, count):
    if len(cameras) not in (1, count):
        raise ValueError('Supply one camera sample or one per performance frame')
    positions = _rows([eye for eye, _, _ in cameras], 3)
    targets = _rows([target for _, target, _ in cameras], 3)
    fov = np.array([fov for _, _, fov in cameras], dtype=float)
    if not np.isfinite(fov).all() or not np.allclose(fov, fov[0]) or not 0 < fov[0] < 180:
        raise ValueError('Core glTF cameras require a fixed field of view between 0 and 180 degrees')
    rotations = np.asarray([_orientation(p, t) for p, t in zip(positions, targets)], dtype='<f4')
    for i in range(1, len(rotations)):
        if np.dot(rotations[i-1], rotations[i]) < 0:
            rotations[i] *= -1
    index = writer.add('cameras', {'name': 'Shot', 'type': 'perspective',
                                  'perspective': {'yfov': math.radians(fov[0]), 'znear': .01}})
    node = writer.node('Shot Camera', camera=index, translation=positions[0].tolist(), rotation=rotations[0].tolist())
    for key, values in [('translation', positions), ('rotation', rotations)]:
        if np.any(values != values[0]):
            writer.channel(node, key, times, values)


def _verify(path):
    # Read the written container independently, not the in-memory document.
    with path.open('rb') as file:
        magic, version, total, size, kind = struct.unpack('<4s4I', file.read(20))
        if (magic, version, total, kind) != (b'glTF', 2, path.stat().st_size, 0x4E4F534A):
            raise ValueError('Invalid output GLB header')
        doc = json.loads(file.read(size))
        bin_size, kind = struct.unpack('<II', file.read(8))
        start = file.tell()
        used = doc['buffers'][0]['byteLength']
        if kind != 0x004E4942 or total != start + bin_size or not 0 <= bin_size - used < 4:
            raise ValueError('Invalid output GLB buffer')
        for view in doc['bufferViews']:
            if view['byteOffset'] % 4 or view['byteOffset'] + view['byteLength'] > used:
                raise ValueError('Output view is misaligned or outside the BIN chunk')
        def view_bytes(index):
            view = doc['bufferViews'][index]
            file.seek(start + view['byteOffset'])
            return file.read(view['byteLength'])

        for acc in doc['accessors']:
            components = {'SCALAR': 1, 'VEC2': 2, 'VEC3': 3, 'VEC4': 4}[acc['type']]
            stride = components * {5123: 2, 5125: 4, 5126: 4}[acc['componentType']]
            if 'sparse' in acc:
                sparse = acc['sparse']
                indices = sparse['indices']
                dtype = {5123: '<u2', 5125: '<u4'}[indices['componentType']]
                changed = np.frombuffer(view_bytes(indices['bufferView']), dtype=dtype)
                if (len(changed) != sparse['count'] or changed[-1] >= acc['count']
                        or np.any(changed[1:] <= changed[:-1])):
                    raise ValueError('Invalid sparse morph indices')
                count, view_index = len(changed), sparse['values']['bufferView']
            else:
                count, view_index = acc['count'], acc['bufferView']
            if count * stride != doc['bufferViews'][view_index]['byteLength']:
                raise ValueError('Accessor element count disagrees with buffer length')
        for anim in doc.get('animations', []):
            for channel in anim['channels']:
                sampler = anim['samplers'][channel['sampler']]
                input_acc = doc['accessors'][sampler['input']]
                times = np.frombuffer(view_bytes(input_acc['bufferView']), dtype='<f4')
                node = doc['nodes'][channel['target']['node']]
                width = 1
                if channel['target']['path'] == 'weights':
                    width = len(doc['meshes'][node['mesh']]['primitives'][0]['targets'])
                if (np.any(np.diff(times) <= 0) or not np.isfinite(times).all()
                        or len(times) * width != doc['accessors'][sampler['output']]['count']):
                    raise ValueError('Invalid sampled animation channel')
        for image in doc.get('images', []):
            with Image.open(io.BytesIO(view_bytes(image['bufferView']))) as source:
                source.verify()
        return {'meshes': len(doc['meshes']), 'images': len(doc.get('images', [])), 'bytes': total,
                'animation_channels': sum(len(anim['channels']) for anim in doc.get('animations', []))}


def _lights(writer, lights):
    """Author optional glTF light nodes; directions point from the lamp into the set."""
    extension = 'KHR_lights_punctual'
    definitions = []
    for light in lights:
        name = light['name']
        color = np.asarray(light['color'], dtype=float)
        intensity = float(light['intensity'])
        if (color.shape != (3,) or not np.isfinite(color).all() or np.any((color < 0) | (color > 1))
                or not math.isfinite(intensity) or intensity < 0):
            raise ValueError(f'Invalid light colour or intensity: {name}')
        transform = {}
        if light['type'] == 'directional':
            direction = np.asarray(light['direction'], dtype=float)
            if direction.shape != (3,) or not np.isfinite(direction).all() or np.linalg.norm(direction) < 1.e-8:
                raise ValueError(f'Invalid light direction: {name}')
            direction /= np.linalg.norm(direction)
            # A light emits along local -Z. Roll does not affect a directional lamp.
            quat = np.array([direction[1], -direction[0], 0., 1.-direction[2]])
            if np.linalg.norm(quat) < 1.e-8:
                quat = np.array([1., 0., 0., 0.])
            transform['rotation'] = (quat / np.linalg.norm(quat)).tolist()
        elif light['type'] == 'point':
            transform['translation'] = _rows([light['position']], 3)[0].tolist()
        else:
            raise ValueError(f'Unknown light type: {light["type"]}')
        writer.node(name, **transform, extensions={extension: {'light': len(definitions)}})
        definitions.append(dict(name=name, type=light['type'], color=color.tolist(), intensity=intensity))
    if definitions:
        writer.doc.setdefault('extensionsUsed', []).append(extension)
        writer.doc.setdefault('extensions', {})[extension] = {'lights': definitions}


def write_scene(path, frames, cameras, *, fps=24, stage=None, lights=()):
    """Write one moving-camera take. Stage may be a static list or callable(t in 0..1).

    A constant field of view is required. Vertex correspondence and materials must
    remain stable for each mesh. Dynamic topology and lighting are outside this bake.
    """
    path = Path(path)
    if path.suffix.lower() != '.glb' or not math.isfinite(fps) or fps <= 0:
        raise ValueError('Expected a .glb path and positive frame rate')
    writer = _Writer()
    actors = {}
    count = 0
    for frame, result in enumerate(frames):
        meshes = result['meshes']
        if not frame:
            actors = {name: _ShapeTrack(writer, name, part, True) for name, part in meshes.items()}
        elif actors.keys() != meshes.keys():
            raise ValueError('Cast changed during performance')
        else:
            for name, part in meshes.items():
                actors[name].sample(part, frame)
        count += 1
    if not actors:
        raise ValueError('Performance needs a sampled mesh')
    times = writer.accessor(np.arange(count, dtype='<f4') / np.float32(fps), bounds=True)
    for actor in actors.values():
        actor.finish(times)
    scenery = [(name, _ShapeTrack(writer, name, part, False)) for name, part in _stage_parts(stage, 0)]
    if callable(stage):
        for frame in range(1, count):
            parts = list(_stage_parts(stage, frame / (count - 1)))
            if [name for name, _ in scenery] != [name for name, _ in parts]:
                raise ValueError('Stage membership or ordering changed during the shot')
            for (_, track), (_, part) in zip(scenery, parts):
                track.sample(part, frame)
        for _, track in scenery:
            track.finish(times)
    _camera(writer, list(cameras), times, count)
    _lights(writer, lights)
    writer.doc['scenes'][0]['extras'] = {'fps': float(fps), 'frames': count}
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, prefix='.costume-', suffix='.glb', delete=False) as file:
        temp = Path(file.name)
    try:
        with temp.open('wb') as file:
            writer.serialize(file)
        report = _verify(temp)
        temp.replace(path)
        return dict(report, frames=count, fps=float(fps))
    finally:
        temp.unlink(missing_ok=True)
