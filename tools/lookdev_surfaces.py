"""Find positive-area, nearly coplanar overlaps in world-space triangle meshes.

Accepts opaque rendering surfaces as positions/triangles, including triangles
inside a single mesh. Shared vertices or edges alone have no overlapping area.
The tolerances are scene-unit measurements, independent of image resolution.
"""
import argparse
import json
import math
from pathlib import Path

import numpy as np


def _signed_area(poly):
    p = np.asarray(poly)
    x, y = (p - p[0]).T
    return .5*float(x @ np.roll(y, -1) - y @ np.roll(x, -1))


def _intersection_area(a, b, normal):
    axis = int(np.argmax(np.abs(normal)))
    polygon = list(np.delete(a-a[0], axis, axis=1))
    clip = np.delete(b-a[0], axis, axis=1)
    if _signed_area(clip) < 0:
        clip = clip[::-1]
    for start, end in zip(clip, np.roll(clip, -1, axis=0)):
        dx, dy = end - start
        result = []
        previous = polygon[-1]
        last = dx*(previous[1]-start[1])-dy*(previous[0]-start[0])
        for point in polygon:
            side = dx*(point[1]-start[1])-dy*(point[0]-start[0])
            if (last >= 0) != (side >= 0):
                result.append(previous + (point-previous)*(last/(last-side)))
            if side >= 0:
                result.append(point)
            previous, last = point, side
        if len(result) < 3:
            return 0.
        polygon = result
    return abs(_signed_area(polygon))/abs(normal[axis])


def coplanar_overlaps(meshes, *, plane_tolerance=1.e-5, angular_tolerance=1.e-4,
                      min_area=1.e-8):
    """Return near-coplanar triangle pairs with positive overlapping world area.

    The angle is in radians. Submit evaluated exterior surfaces. Hidden mating
    faces or deliberately layered decals need separate visibility interpretation.
    """
    if (not np.isfinite([plane_tolerance, angular_tolerance, min_area]).all() or
            plane_tolerance < 0 or not 0 <= angular_tolerance < math.pi/2 or min_area < 0):
        raise ValueError('Expected finite nonnegative tolerances and angle below pi/2')
    batches, names, face_ids = [], [], []
    for index, mesh in enumerate(meshes):
        v = np.asarray(mesh['positions'], dtype=float)
        f = np.asarray(mesh['triangles'])
        if not f.size:
            continue
        if (v.ndim != 2 or v.shape[1] != 3 or not np.isfinite(v).all() or
                f.ndim != 2 or f.shape[1] != 3 or not np.issubdtype(f.dtype, np.integer) or
                f.min() < 0 or f.max() >= len(v)):
            raise ValueError(f'Invalid world-space triangle mesh {index}')
        batches.append(v[f])
        names.extend([(index, str(mesh.get('name', index)))] * len(f))
        face_ids.extend(range(len(f)))
    if not batches:
        return []
    tri = np.concatenate(batches)
    cross = np.cross(tri[:, 1]-tri[:, 0], tri[:, 2]-tri[:, 0])
    area2 = np.linalg.norm(cross, axis=1)
    normal = np.divide(cross, area2[:, None], out=np.zeros_like(cross), where=area2[:, None] > 0)
    lo, hi = tri.min(axis=1), tri.max(axis=1)
    # Sweep along the largest spatial span; check parallelism and both planes
    # before running the more expensive 2D intersection on plausible pairs.
    sweep = int(np.argmax(hi.max(axis=0)-lo.min(axis=0)))
    order = np.argsort(lo[:, sweep], kind='stable')
    starts = lo[order, sweep]
    ends = np.searchsorted(starts, hi[order, sweep]+plane_tolerance, side='right')
    incidents = []
    cos_angle = math.cos(angular_tolerance)
    for rank, i in enumerate(order):
        if area2[i] <= 2*min_area:
            continue
        js = order[rank+1:ends[rank]]
        js = js[((lo[js] <= hi[i]+plane_tolerance) &
                 (hi[js] >= lo[i]-plane_tolerance)).all(axis=1) &
                (area2[js] > 2*min_area) &
                (np.abs(normal[js] @ normal[i]) >= cos_angle-2.e-15)]
        for j in js:
            gap = max(np.abs((tri[j]-tri[i, 0]) @ normal[i]).max(),
                      np.abs((tri[i]-tri[j, 0]) @ normal[j]).max())
            if gap > plane_tolerance:
                continue
            area = _intersection_area(tri[i], tri[j], normal[i])
            if area > min_area:
                def location(k):
                    return dict(mesh_index=names[k][0], mesh=names[k][1], triangle=face_ids[k])
                incidents.append(dict(first=location(i), second=location(j),
                                      overlap_area=float(area), max_plane_gap=float(gap)))
    return incidents


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('scene', type=Path, help='JSON list of evaluated triangle meshes')
    parser.add_argument('--plane-tolerance', type=float, default=1.e-5)
    parser.add_argument('--min-area', type=float, default=1.e-8)
    args = parser.parse_args()
    issues = coplanar_overlaps(json.loads(args.scene.read_text(encoding='utf-8')),
                              plane_tolerance=args.plane_tolerance, min_area=args.min_area)
    print(json.dumps({'coplanar_overlaps': issues}, indent=2))
    return int(bool(issues))


if __name__ == '__main__':
    raise SystemExit(main())
