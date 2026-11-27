"""Temporal diagnostics for fixed mesh vertices and this project's GLB morph bakes."""
import numpy as np

from tools.costume_contact_mesh import _GLB


def morph_positions(path, node_name, seconds):
    """Read back a single untransformed primitive with LINEAR position morphs."""
    glb = _GLB(path)
    doc = glb.doc
    node_id, = [i for i, n in enumerate(doc['nodes']) if n.get('name') == node_name]
    node = doc['nodes'][node_id]
    if node_id not in doc['scenes'][doc.get('scene', 0)]['nodes'] or any(
            name in node for name in ('matrix', 'translation', 'rotation', 'scale', 'skin')):
        raise ValueError('Expected an untransformed scene-root mesh')
    primitive, = doc['meshes'][node['mesh']]['primitives']
    base = glb.array(primitive['attributes']['POSITION'])
    target_list = primitive['targets']
    deltas = np.zeros((len(target_list), *base.shape), dtype=np.float32)
    for j, target in enumerate(target_list):
        if 'POSITION' not in target:
            continue
        acc = doc['accessors'][target['POSITION']]
        if 'sparse' not in acc:
            deltas[j] = glb.array(target['POSITION'])
            continue
        if 'bufferView' in acc or (acc['componentType'], acc['type'], acc['count']) != (5126, 'VEC3', len(base)):
            raise ValueError('Unexpected sparse position format')
        sparse = acc['sparse']
        def sparse_part(part, dtype, width):
            item = sparse[part]
            view = doc['bufferViews'][item['bufferView']]
            offset = view.get('byteOffset', 0) + item.get('byteOffset', 0)
            return np.frombuffer(glb.data, dtype, sparse['count'] * width, offset)
        index_type = {5121:'u1', 5123:'<u2', 5125:'<u4'}[sparse['indices']['componentType']]
        indices = sparse_part('indices', index_type, 1)
        deltas[j, indices] = sparse_part('values', '<f4', 3).reshape(-1, 3)
    anim, = doc['animations']
    channel, = [ch for ch in anim['channels'] if ch['target'] == {'node': node_id, 'path': 'weights'}]
    sampler = anim['samplers'][channel['sampler']]
    if sampler.get('interpolation', 'LINEAR') != 'LINEAR':
        raise ValueError('Expected LINEAR morph sampler')
    times = glb.array(sampler['input']).astype(float)
    if np.any(np.diff(times) <= 0):
        raise ValueError('Expected strictly increasing key times')
    weights = glb.array(sampler['output']).reshape(len(times), len(target_list))
    baked = base + (weights @ deltas.reshape(len(target_list), -1)).reshape(len(times), *base.shape)
    seconds = np.asarray(seconds, dtype=float)
    left = np.clip(np.searchsorted(times, seconds, side='right')-1, 0, len(times)-2)
    mix = np.clip((seconds-times[left])/(times[left+1]-times[left]), 0, 1)[:, None, None]
    return baked[left]*(1-mix) + baked[left+1]*mix, times


def surface_peaks(frames, positions, indices, fps):
    """Peak same-vertex step and acceleration, with the responsible frame and ID."""
    frames = np.asarray(frames)
    if len(frames) < 3 or not np.allclose(np.diff(frames), frames[1]-frames[0]) or frames[1] <= frames[0]:
        raise ValueError('Expected at least three regularly spaced frames')
    indices = np.asarray(indices)
    dt = (frames[1]-frames[0])/fps
    points = positions[:,indices]
    moves = np.diff(points, axis=0)
    lengths = np.linalg.norm(moves, axis=2)
    i, j = np.unravel_index(lengths.argmax(), lengths.shape)
    accel = np.linalg.norm(np.diff(moves, axis=0), axis=2)/dt**2
    a, b = np.unravel_index(accel.argmax(), accel.shape)
    return {'vertex_count':len(indices), 'step_m':float(lengths[i,j]),
            'speed_m_s':float(lengths[i,j]/dt), 'from_frame':float(frames[i]), 'to_frame':float(frames[i+1]),
            'vertex':int(indices[j]), 'peak_accel_m_s2':float(accel[a,b]),
            'accel_frame':float(frames[a+1]), 'accel_vertex':int(indices[b])}
