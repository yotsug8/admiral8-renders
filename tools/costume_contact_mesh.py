"""Evaluate the extracted Kunkka costume in native glTF space (Y up, +Z front).

The local GLB files are single-primitive, externally textured Source 2 exports.
The body supplies the animated skeleton. Each wearable supplies its own inverse
bind matrices, skin weights and UVs. No application import transforms are used.
"""
from dataclasses import dataclass, field
from io import BytesIO
import json
from pathlib import Path
import struct
from urllib.parse import unquote

import numpy as np
from PIL import Image


class _GLB:
    def __init__(self, path):
        self.path = path
        blob = path.read_bytes()
        magic, version, size, json_size, chunk_type = struct.unpack_from('<4s4I', blob)
        if (magic, version, size, chunk_type) != (b'glTF', 2, len(blob), 0x4E4F534A):
            raise ValueError(f'Invalid GLB 2 header in {path}')
        end = 20 + json_size
        self.doc = json.loads(blob[20:end])
        length, kind = struct.unpack_from('<II', blob, end)
        if kind != 0x004E4942 or end + 8 + length != len(blob):
            raise ValueError(f'Expected one GLB binary chunk in {path}')
        self.data = memoryview(blob)[end + 8:]

    def array(self, index):
        acc = self.doc['accessors'][index]
        view = self.doc['bufferViews'][acc['bufferView']]
        if 'sparse' in acc or acc.get('normalized') or view['buffer'] != 0:
            raise ValueError(f'Unsupported packed accessor in {self.path}: {index}')
        dtype = np.dtype({5121: 'u1', 5123: '<u2', 5125: '<u4',
                          5126: '<f4'}[acc['componentType']])
        width = {'SCALAR': 1, 'VEC2': 2, 'VEC3': 3, 'VEC4': 4, 'MAT4': 16}[acc['type']]
        offset = view.get('byteOffset', 0) + acc.get('byteOffset', 0)
        row = view.get('byteStride', width * dtype.itemsize)
        data = np.ndarray((acc['count'], width), dtype, self.data, offset,
                          strides=(row, dtype.itemsize))
        if acc['type'] == 'MAT4':
            return data.reshape(-1, 4, 4).transpose(0, 2, 1)
        return data[:, 0] if width == 1 else data


@dataclass
class Part:
    name: str
    positions: np.ndarray
    normals: np.ndarray
    uv: np.ndarray
    faces: np.ndarray
    texture: np.ndarray
    joints: np.ndarray
    weights: np.ndarray
    inverse_bind: np.ndarray
    bone_index: dict
    surface: dict = field(default_factory=dict)

    def weight(self, bone):
        """Total influence of the named master-rig joint at each vertex."""
        return (self.weights * (self.joints == self.bone_index[bone])).sum(axis=1)


def material_image(glb, binding, *, mode='RGB'):
    """Read a TEXCOORD_0 image without applying a transfer curve to its bytes."""
    if binding.get('texCoord', 0) != 0 or 'KHR_texture_transform' in binding.get('extensions', {}):
        raise ValueError(f'Unsupported texture coordinates in {glb.path}')
    texture = glb.doc['textures'][binding['index']]
    image = glb.doc['images'][texture['source']]
    if 'bufferView' in image:
        view = glb.doc['bufferViews'][image['bufferView']]
        start = view.get('byteOffset', 0)
        source = BytesIO(glb.data[start:start + view['byteLength']])
    else:
        source = glb.path.parent / unquote(image['uri'])
    with Image.open(source) as picture:
        return np.asarray(picture.convert(mode))


def material_surface(glb, material):
    pbr = material.get('pbrMetallicRoughness', {})
    surface = {'roughness': float(pbr.get('roughnessFactor', 1.)),
               'metallic': float(pbr.get('metallicFactor', 1.))}
    if any(not 0 <= value <= 1 for value in surface.values()):
        raise ValueError(f'Invalid metallic/roughness factor in {glb.path}')
    if 'metallicRoughnessTexture' in pbr:
        surface['metallic_roughness_texture'] = material_image(glb, pbr['metallicRoughnessTexture'])
    if 'normalTexture' in material:
        binding = material['normalTexture']
        surface['normal_map'] = material_image(glb, binding)
        surface['normal_scale'] = float(binding.get('scale', 1.))
        if not np.isfinite(surface['normal_scale']):
            raise ValueError(f'Invalid normal-map scale in {glb.path}')
    return surface


def _part(name, glb, master_index, primitive_index=None):
    doc = glb.doc
    node, = [n for n in doc['nodes'] if 'mesh' in n]
    skin = doc['skins'][node['skin']]
    primitives = doc['meshes'][node['mesh']]['primitives']
    if primitive_index is None:
        primitive, = primitives
    else:
        primitive = primitives[primitive_index]
    if primitive.get('mode', 4) != 4:
        raise ValueError('Expected indexed triangles')
    attrs = {k: glb.array(v) for k, v in primitive['attributes'].items()}
    master_joints = [master_index[doc['nodes'][j]['name']] for j in skin['joints']]
    inverse_bind = np.repeat(np.eye(4)[None], len(master_index), axis=0)
    inverse_bind[master_joints] = glb.array(skin['inverseBindMatrices'])
    joints = np.asarray(master_joints)[attrs['JOINTS_0']]
    weights = attrs['WEIGHTS_0'].astype(float)
    totals = weights.sum(axis=1, keepdims=True)
    if np.any(totals <= 0):
        raise ValueError(f'{name} has unbound vertices')
    material = doc['materials'][primitive['material']]
    pbr = material.get('pbrMetallicRoughness', {})
    color = (material_image(glb, pbr['baseColorTexture']) if 'baseColorTexture' in pbr
             else np.full((1, 1, 3), 255, np.uint8))
    return Part(name, attrs['POSITION'], attrs['NORMAL'], attrs['TEXCOORD_0'],
                glb.array(primitive['indices']).reshape(-1, 3), color, joints,
                weights / totals, inverse_bind, master_index, material_surface(glb, material))


def _compose(translation, rotation, scale):
    quats = rotation / np.linalg.norm(rotation, axis=1, keepdims=True)
    x, y, z, w = quats.T
    matrices = np.zeros((len(x), 4, 4))
    matrices[:, :3, :3] = np.stack((
        1 - 2*(y*y + z*z), 2*(x*y - z*w), 2*(x*z + y*w),
        2*(x*y + z*w), 1 - 2*(x*x + z*z), 2*(y*z - x*w),
        2*(x*z - y*w), 2*(y*z + x*w), 1 - 2*(x*x + y*y)), axis=1
    ).reshape(-1, 3, 3) * scale[:, None, :]
    matrices[:, :3, 3] = translation
    matrices[:, 3, 3] = 1
    return matrices


def _sample(times, values, seconds, kind, interpolation):
    after = int(np.searchsorted(times, seconds, side='right'))
    if after == 0:
        return values[0]
    if after == len(times) or interpolation == 'STEP':
        return values[after - 1]
    start, stop = values[after - 1], values[after]
    fraction = (seconds - times[after - 1]) / (times[after] - times[after - 1])
    if kind == 'rotation':
        cosine = np.dot(start, stop)
        if cosine < 0:
            stop, cosine = -stop, -cosine
        if cosine < .9995:
            angle = np.arccos(np.clip(cosine, 0, 1))
            return (np.sin((1 - fraction)*angle)*start + np.sin(fraction*angle)*stop) / np.sin(angle)
    return start + fraction*(stop - start)


class Rig:
    """Local skinning of one actor. Asset directory defaults to the repo's local exports."""

    def __init__(self, asset_dir=None):
        root = (Path(asset_dir) if asset_dir is not None else
                Path(__file__).resolve().parents[1] / '_game' / 'models' / 'render')
        prefix = 'models_heroes_kunkka_kunkka'
        self._load(_GLB(root / (prefix + '.glb')))
        for name in ('hair', 'shoulders', 'hands', 'feet'):
            self.parts[name] = _part(name, _GLB(root / f'{prefix}_{name}.glb'), self.index)

    @classmethod
    def from_gltf(cls, path):
        """Load one skinned Source 2 mesh with its original material primitives."""
        rig = cls.__new__(cls)
        rig._load(_GLB(Path(path)), material_parts=True)
        return rig

    def _load(self, body, *, material_parts=False):
        nodes = body.doc['nodes']
        self.names = [node['name'] for node in nodes]
        self.index = {name: i for i, name in enumerate(self.names)}
        self.parents = np.full(len(nodes), -1, dtype=int)
        for i, node in enumerate(nodes):
            self.parents[node.get('children', [])] = i
        self._order = []
        queue = np.flatnonzero(self.parents < 0).tolist()
        while queue:
            i = queue.pop()
            self._order.append(i)
            queue.extend(nodes[i].get('children', []))
        self._trs = {kind: np.array([n.get(kind, default) for n in nodes], dtype=float)
                     for kind, default in [('translation', (0, 0, 0)), ('rotation', (0, 0, 0, 1)),
                                           ('scale', (1, 1, 1))]}
        self._fixed = {i: np.array(n['matrix']).reshape(4, 4).T
                       for i, n in enumerate(nodes) if 'matrix' in n}
        self.clips = {}
        for clip in body.doc.get('animations', []):
            channels = []
            for channel in clip['channels']:
                key = channel['target']['path']
                sampler = clip['samplers'][channel['sampler']]
                interp = sampler.get('interpolation', 'LINEAR')
                if key not in self._trs or interp not in ('LINEAR', 'STEP'):
                    raise ValueError(f'Unsupported {key}/{interp} in {clip["name"]}')
                channels.append((key, channel['target']['node'], body.array(sampler['input']),
                                 body.array(sampler['output']), interp))
            self.clips[clip['name']] = channels
        if material_parts:
            node, = [n for n in nodes if 'mesh' in n]
            self.parts = {}
            for i, _ in enumerate(body.doc['meshes'][node['mesh']]['primitives']):
                name = 'body' if i == 0 else f'body.{i}'
                self.parts[name] = _part(name, body, self.index, i)
        else:
            self.parts = {'body': _part('body', body, self.index)}

    def duration(self, clip):
        return max(float(times[-1]) for _, _, times, _, _ in self.clips[clip])

    def local(self, clip=None, seconds=0.0):
        """Local matrices at rest or a clamped glTF animation time in seconds."""
        trs = {key: values.copy() for key, values in self._trs.items()}
        if clip is not None:
            for key, i, times, values, interp in self.clips[clip]:
                trs[key][i] = _sample(times, values, seconds, key, interp)
        local = _compose(trs['translation'], trs['rotation'], trs['scale'])
        for i, matrix in self._fixed.items():
            local[i] = matrix
        return local

    def world(self, local):
        world = local.copy()
        for child in self._order:
            parent = self.parents[child]
            if parent >= 0:
                world[child] = world[parent] @ local[child]
        return world

    def skin(self, part, world):
        if isinstance(part, str):
            part = self.parts[part]
        palette = world @ part.inverse_bind
        matrix = np.einsum('vi,vijk->vjk', part.weights, palette[part.joints, :3])
        linear = matrix[:, :, :3]
        positions = np.einsum('vij,vj->vi', linear, part.positions) + matrix[:, :, 3]
        # Cofactor columns give the inverse transpose up to the determinant.
        a, b, c = linear.transpose(2, 0, 1)
        cofactor = np.stack((np.cross(b, c), np.cross(c, a), np.cross(a, b)), axis=-1)
        normals = np.einsum('vij,vj->vi', cofactor, part.normals)
        normals[np.einsum('vi,vi->v', a, cofactor[:, :, 0]) < 0] *= -1
        normals /= np.maximum(np.linalg.norm(normals, axis=1, keepdims=True), 1e-12)
        return positions, normals
