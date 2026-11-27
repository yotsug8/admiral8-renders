"""Small CPU preview renderer for textured skinned surfaces and the cabin set.

World space is right-handed, Y up. UV (0, 0) is the top left of the texture.
Coordinates, normals and vertex UVs share the mesh's index buffer. Input RGB is
sRGB; light accumulation uses linear RGB. The rasterizer keeps both sides of
cloth and sorts fragments in depth before resolving the image.
"""
import numpy as np
from PIL import Image, ImageFilter


def _unit(v):
    return v / np.maximum(np.linalg.norm(v, axis=-1, keepdims=True), 1.e-10)


def _lin(rgb):
    x = np.asarray(rgb, dtype=np.float32) / 255
    return np.where(x <= .04045, x / 12.92, ((x + .055) / 1.055) ** 2.4)


def _display(linear):
    x = np.maximum(linear, 0)
    srgb = np.where(x <= .0031308, x * 12.92, 1.055 * x ** (1 / 2.4) - .055)
    return np.uint8(np.clip(srgb * 255 + .5, 0, 255))


def _sample(texture, uv):
    h, w = texture.shape[:2]
    xy = (uv % 1) * [w, h] - .5
    lo = np.floor(xy).astype(int)
    fx, fy = (xy - lo).T[:, :, None]
    x, y = lo.T
    a = texture[y % h, x % w] * (1 - fx) + texture[y % h, (x + 1) % w] * fx
    b = texture[(y + 1) % h, x % w] * (1 - fx) + texture[(y + 1) % h, (x + 1) % w] * fx
    return a * (1 - fy) + b * fy


def _clip_near(triangles, near):
    """Clip camera-space triangles; carry UVs/normals through each new edge."""
    points = triangles[:, :, 2] >= near
    inside = points.all(axis=1)
    indices = list(np.flatnonzero(inside))
    clipped = []
    for index in np.flatnonzero(points.any(axis=1) & ~inside):
        corners = triangles[index]
        polygon = []
        previous = corners[-1]
        for current in corners:
            if (current[2] >= near) != (previous[2] >= near):
                t = (near - previous[2]) / (current[2] - previous[2])
                polygon.append(previous + t * (current - previous))
            if current[2] >= near:
                polygon.append(current)
            previous = current
        for j in range(1, len(polygon) - 1):
            clipped.append([polygon[0], polygon[j], polygon[j + 1]])
            indices.append(index)
    result = triangles[inside]
    if clipped:
        result = np.concatenate((result, np.asarray(clipped)))
    return result, np.asarray(indices, dtype=int)


def _project(mesh, eye, basis, focal, size):
    if isinstance(mesh, tuple):
        xyz, faces, rgb = mesh
        mesh = dict(positions=xyz, triangles=faces, color=rgb)
    world = np.asarray(mesh['positions'], dtype=np.float32)
    faces = np.asarray(mesh['triangles'], dtype=int)
    cam = (world - eye) @ basis
    uv = np.asarray(mesh.get('uv', np.zeros((len(world), 2))), dtype=np.float32)
    normals = mesh.get('normals')
    if normals is None:
        corners = world[faces]
        normal = _unit(np.cross(corners[:, 1] - corners[:, 0], corners[:, 2] - corners[:, 0]))
        triangle = np.concatenate((cam[faces], uv[faces], np.repeat(normal[:, None], 3, axis=1)), axis=2)
    else:
        triangle = np.column_stack((cam, uv, normals))[faces]
    tri, source = _clip_near(triangle, near=.025)
    width, height = size
    screen = tri[:, :, :2] / tri[:, :, 2:3] * [focal, -focal] + [width / 2, height / 2]
    bounds_lo = np.maximum(np.ceil(screen.min(axis=1) - .5), [0, 0]).astype(int)
    bounds_hi = np.minimum(np.floor(screen.max(axis=1) - .5), [width - 1, height - 1]).astype(int)
    wh = np.maximum(bounds_hi - bounds_lo + 1, 0)
    valid = (wh > 0).all(axis=1)
    return mesh, tri[valid], source[valid], screen[valid], bounds_lo[valid], wh[valid]


def _cover(screen, lo, wh):
    """Yield covered samples in bounded vectorized batches of triangle boxes."""
    end_offsets = np.cumsum(wh[:, 0] * wh[:, 1])
    start = 0
    while start < len(wh):
        prior = end_offsets[start - 1] if start else 0
        stop = max(start + 1, np.searchsorted(end_offsets, prior + 175000, side='right'))
        counts = np.prod(wh[start:stop], axis=1)
        idx = np.repeat(np.arange(start, stop), counts)
        offset = np.arange(counts.sum()) - np.repeat(np.cumsum(counts) - counts, counts)
        x = lo[idx, 0] + offset % wh[idx, 0]
        y = lo[idx, 1] + offset // wh[idx, 0]
        p, q, r = screen[start:stop].transpose(1, 0, 2)
        a, b = q - p, r - p
        det = a[:, 0] * b[:, 1] - b[:, 0] * a[:, 1]
        inv = np.divide(1, det, out=np.zeros_like(det), where=np.abs(det) > 1.e-9)
        j = idx - start
        dx, dy = x + .5 - p[j, 0], y + .5 - p[j, 1]
        u = (dx * b[j, 1] - dy * b[j, 0]) * inv[j]
        v = (dy * a[j, 0] - dx * a[j, 1]) * inv[j]
        w = 1 - u - v
        keep = (u >= -1.e-8) & (v >= -1.e-8) & (w >= -1.e-8) & (inv[j] != 0)
        yield idx[keep], x[keep], y[keep], np.column_stack((w[keep], u[keep], v[keep]))
        start = stop


KEY = _unit(np.array((-.61, .78, 1.05)))


def _shadow_tile(light, receivers, receiver_normals, origin, pitch, resolution):
    """Rasterize every caster overlapping a light-space tile, including off-camera casters."""
    screen = (light[:, :, :2] - origin) / pitch
    low = np.maximum(np.ceil(screen.min(axis=1) - .5), 0).astype(int)
    high = np.minimum(np.floor(screen.max(axis=1) - .5), resolution - 1).astype(int)
    wh = np.maximum(high - low + 1, 0)
    depths = np.full(resolution**2, -np.inf, dtype=np.float32)
    for idx, x, y, weights in _cover(screen, low, wh):
        z = np.einsum('ij,ij->i', weights, light[idx, :, 2])
        np.maximum.at(depths, y * resolution + x, z)
    # A normal offset prevents a tilted polygon from shadowing itself.
    receiver = receivers + receiver_normals * .95 * pitch
    xy = np.floor((receiver[:, :2] - origin) / pitch).astype(int)
    shade = np.zeros(len(xy), dtype=np.float32)
    for dx, dy, weight in [(0, 0, 4), (-1, 0, 2), (1, 0, 2), (0, -1, 2), (0, 1, 2),
                           (-2, -2, 1), (-2, 2, 1), (2, -2, 1), (2, 2, 1)]:
        x, y = xy[:, 0] + dx, xy[:, 1] + dy
        inside = (x >= 0) & (x < resolution) & (y >= 0) & (y < resolution)
        shade[inside] += weight * (depths[y[inside] * resolution + x[inside]]
                                   > receiver[inside, 2] + 1.1 * pitch)
    return (1 - .66 * shade / 16)[:, None]


def _key_visibility(casters, world, normals, focus=None):
    """Keep the full-world shadow and refine contact within the camera's area of interest."""
    across = _unit(np.cross(KEY, [0, 1, 0]))
    basis = np.stack((across, np.cross(across, KEY), KEY), axis=1)
    triangles = np.concatenate([np.asarray(mesh['positions'])[mesh['triangles']] for mesh in casters])
    light = triangles @ basis
    bounds_lo = light[:, :, :2].min(axis=1)
    bounds_hi = light[:, :, :2].max(axis=1)
    lo, hi = bounds_lo.min(axis=0), bounds_hi.max(axis=0)
    resolution = 256
    pitch = max(float((hi - lo).max()) / (resolution - 6), 1.e-6)
    origin = (lo + hi) * .5 - resolution * .5 * pitch
    receivers = world @ basis
    n = np.where((normals @ KEY)[:, None] < 0, -normals, normals)
    receiver_normals = _unit(n) @ basis
    broad = _shadow_tile(light, receivers, receiver_normals, origin, pitch, resolution)
    if focus is None:
        return broad
    target, diameter = focus
    fine_pitch = max(float(diameter) / (resolution - 6), 1.e-6)
    if pitch < 2 * fine_pitch:
        return broad
    # Anchor the refinement to whole light texels as the camera moves.
    centre = np.rint((target @ basis)[:2] / fine_pitch) * fine_pitch
    radius = resolution * .5 * fine_pitch
    low, high = centre - radius, centre + radius
    margin = radius - np.max(np.abs(receivers[:, :2] - centre), axis=1)
    inside = margin > 0
    relevant = ((bounds_hi >= low) & (bounds_lo <= high)).all(axis=1)
    if inside.any() and relevant.any():
        fine = _shadow_tile(light[relevant], receivers[inside], receiver_normals[inside],
                            low, fine_pitch, resolution)
        blend = np.clip(margin[inside] / (12 * fine_pitch), 0, 1)[:, None]
        broad[inside] += blend * (fine - broad[inside])
    return broad


def _specular(cosine, roughness, default_power):
    if roughness is None:
        return cosine ** default_power
    # A normalized, width-varying Blinn lobe for the preview lighting model.
    # Unspecified materials preserve the previous lobe for each light.
    power = np.clip(2 / np.maximum(roughness**2, .005) - 2, 2, 256)
    power = np.where(roughness < 0, default_power, power)
    return cosine ** power * ((power + 2) / (default_power + 2))


def _shade(albedo, normals, view, world, metal, emission, mode, exposure, casters,
           point_lights=(), roughness=None, shadow_focus=None):
    n = _unit(normals)
    n = np.where((n * view).sum(axis=1, keepdims=True) < 0, -n, n)
    if mode == 'flat':
        lit = albedo * (.82 + .18 * (n * view).sum(axis=1, keepdims=True))
    else:
        sky = np.clip(n[:, 1:2] * .5 + .5, 0, 1)
        lit = albedo * ([.23, .28, .34] + sky * [.16, .19, .22])
        # Broad camera-side bounce opens the face while the wall stays subdued.
        bounce = np.asarray((-.35, 1.88, 1.05)) - world
        distance2 = np.einsum('ij,ij->i', bounce, bounce)[:, None]
        wrap = np.maximum(.25, .68 + .32 * (_unit(bounce) * n).sum(axis=1, keepdims=True))
        lit += albedo * wrap / (.65 + .58 * distance2) * [.54, .63, .70]
        lights = [
            (KEY, (1.04, .98, .89), 25, _key_visibility(casters, world, n, shadow_focus) if casters else 1.),
            ((.85, .22, -.58), (.33, .55, .78), 18, 1.),
        ]
        for direction, color, power, visibility in lights:
            light = _unit(np.asarray(direction))
            incidence = np.maximum((n @ light)[:, None], 0) * visibility
            lit += albedo * incidence * color
            halfway = _unit(view + light)
            gloss = _specular(np.maximum((n * halfway).sum(axis=1, keepdims=True), 0), roughness, power)
            lit += gloss * incidence * color * (.012 + metal * (.14 + .22 * albedo))
        for position, color, radius in point_lights:
            delta = np.asarray(position) - world
            light = _unit(delta)
            attenuation = 1 / (radius**2 + np.einsum('ij,ij->i', delta, delta)[:, None])
            incidence = np.maximum((n * light).sum(axis=1, keepdims=True), 0)
            cosine = np.maximum((n * _unit(view+light)).sum(axis=1, keepdims=True), 0)
            specular = _specular(cosine, roughness, 32)
            lit += (albedo + specular*(.015 + .44*metal)) * incidence * attenuation * color
    return _display(exposure * (lit * (1 - emission) + albedo * emission))


def _far_focus(rgb, inverse_z, focus_distance, aperture_px):
    """Interpolate masked blur levels behind the focus plane in screen space."""
    amount = np.clip(1 - focus_distance * inverse_z, 0, 1)
    original = rgb.astype(np.float32)
    result = np.zeros_like(original)
    levels = (0., .125, .30, .58, 1.)
    for i, level in enumerate(levels):
        if level == 0:
            result += original * np.clip(1 - amount / levels[1], 0, 1)[..., None]
            continue
        # Exclude nearer in-focus geometry from the blur kernel. Divide by
        # its filtered coverage so pale sky never darkens around a silhouette.
        mask = amount >= levels[i-1] + (level - levels[i-1]) * .25
        masked = np.empty((*mask.shape, 4), dtype=np.uint8)
        masked[..., :3] = rgb * mask[..., None]
        masked[..., 3] = 255 * mask
        blurred = np.asarray(Image.fromarray(masked).filter(
            ImageFilter.GaussianBlur(level * aperture_px)), dtype=np.float32)
        color = np.divide(blurred[..., :3] * 255, np.maximum(blurred[..., 3:], 1))
        weight = np.clip((amount - levels[i-1]) / (level - levels[i-1]), 0, 1)
        if i+1 < len(levels):
            weight *= np.clip((levels[i+1] - amount) / (levels[i+1] - level), 0, 1)
        result += np.where(blurred[..., 3:] > 8, color, original) * weight[..., None]
    return np.uint8(np.clip(result + .5, 0, 255))


def render_frame(meshes, position, target, vertical_fov, *, size=(480, 320),
                 lighting='studio', background=(46, 60, 76), exposure=1.,
                 focus_distance=None, aperture_px=0., point_lights=()):
    """Render an RGB PIL image. Use 'flat' for the comparison lighting setup.

    A mesh is a (positions, triangles, RGB) tuple or a dict. Dicts also accept
    'normals', 'uv', 'texture' (uint8 RGB/RGBA), 'color' (RGB or per-face RGB),
    'alpha_cutoff', 'metallic' and 'emission'. The last two are scalar factors.
    Set 'cast_shadow' on opaque hero geometry to cast a soft key-light shadow.
    Set focus_distance (camera-axis depth) and aperture_px (maximum far blur
    radius in rendered pixels) to soften the background behind that plane.
    Optional studio point lights are (world position, linear RGB intensity,
    positive softening radius). They add local diffuse and specular light.
    Optional 'roughness' ranges from 0 to 1 and controls specular width.
    'metallic_roughness_texture' is linear RGB8. Green scales roughness, blue
    scales metallic. With a map their default factors are both 1 (glTF).
    'normal_map' is tangent-space RGB8 (+Y convention), sampled as linear data.
    'normal_scale' multiplies the tangent-space XY components (default 1).
    Author matching UVs and per-vertex normals for seams/smooth shading.
    """
    if lighting not in ('flat', 'studio'):
        raise ValueError('lighting must be flat or studio')
    point_lights = tuple(point_lights)
    for lamp_position, color, radius in point_lights:
        if (np.shape(lamp_position) != (3,) or np.shape(color) != (3,) or
                not np.isfinite([*lamp_position, *color, radius]).all() or
                np.min(color) < 0 or radius <= 0):
            raise ValueError('Expected a finite position, nonnegative RGB and a positive light radius')
    if not np.isfinite(aperture_px) or aperture_px < 0:
        raise ValueError('aperture_px must be finite and nonnegative')
    if aperture_px and (focus_distance is None or not np.isfinite(focus_distance) or focus_distance <= 0):
        raise ValueError('A positive focus_distance is required for far blur')
    width, height = size
    eye = np.asarray(position)
    forward = _unit(np.asarray(target) - eye)
    right = _unit(np.cross(forward, [0, 1, 0]))
    if not np.any(right):
        raise ValueError('The camera requires a horizontal component')
    up = np.cross(right, forward)
    basis = np.stack((right, up, forward), axis=1)
    focal = height * .5 / np.tan(np.deg2rad(vertical_fov) * .5)
    pixels = width * height
    depth = np.zeros(pixels)
    normals = np.zeros((pixels, 3), dtype=np.float32)
    albedo = np.zeros_like(normals)
    factors = np.zeros((pixels, 3), dtype=np.float32)
    factors[:, 2] = -1
    has_roughness = False
    casters = []
    for geometry in meshes:
        mesh, tri, src, screen, lo, wh = _project(geometry, eye, basis, focal, size)
        if mesh.get('cast_shadow') and not mesh.get('alpha_cutoff'):
            casters.append(mesh)
        color = np.asarray(mesh.get('color', (255, 255, 255)))
        texture = mesh.get('texture')
        if texture is not None:
            texture = np.asarray(texture)
        material_map = mesh.get('metallic_roughness_texture')
        if material_map is not None:
            material_map = np.asarray(material_map)
            if (material_map.ndim != 3 or min(material_map.shape[:2]) < 1 or
                    material_map.shape[2] < 3 or material_map.dtype != np.uint8 or 'uv' not in mesh):
                raise ValueError('metallic_roughness_texture requires RGB8 image data and mesh UVs')
        metallic = mesh.get('metallic', 0. if material_map is None else 1.)
        roughness = mesh.get('roughness', None if material_map is None else 1.)
        if roughness is not None:
            if not np.isscalar(roughness) or not np.isfinite(roughness) or not 0 <= roughness <= 1:
                raise ValueError('roughness must be a finite scalar in [0, 1]')
            has_roughness = True
        normal_map = mesh.get('normal_map')
        if normal_map is not None:
            normal_map = np.asarray(normal_map)
            if (normal_map.ndim != 3 or min(normal_map.shape[:2]) < 1 or
                    normal_map.shape[2] < 3 or normal_map.dtype != np.uint8 or 'uv' not in mesh):
                raise ValueError('normal_map requires RGB8 image data and mesh UVs')
            normal_scale = mesh.get('normal_scale', 1.)
            if not np.isscalar(normal_scale) or not np.isfinite(normal_scale):
                raise ValueError('normal_scale must be finite')
            # Clipped triangles still carry affine world positions and UVs.
            edges = (tri[:, 1:, :3] - tri[:, :1, :3]) @ basis.T
            duv = tri[:, 1:, 3:5] - tri[:, :1, 3:5]
            det = duv[:, 0, 0]*duv[:, 1, 1] - duv[:, 1, 0]*duv[:, 0, 1]
            valid_uv = np.abs(det) > 1.e-10
            inverse = np.divide(1., det, out=np.zeros_like(det), where=valid_uv)[:, None]
            du = (edges[:, 0]*duv[:, 1, 1:2] - edges[:, 1]*duv[:, 0, 1:2])*inverse
            dv = (edges[:, 1]*duv[:, 0, :1] - edges[:, 0]*duv[:, 1, :1])*inverse
        for ids, x, y, weights in _cover(screen, lo, wh):
            weights /= tri[ids, :, 2]
            inverse_z = weights.sum(axis=1)
            pixel = y * width + x
            near = inverse_z > depth[pixel]
            ids, pixel, inverse_z = ids[near], pixel[near], inverse_z[near]
            weights = weights[near] / inverse_z[:, None]
            if texture is not None:
                uv = np.einsum('ij,ijk->ik', weights, tri[ids, :, 3:5])
                texel = _sample(texture, uv)
                threshold = mesh.get('alpha_cutoff', 0.)
                if threshold and texel.shape[1] == 4:
                    solid = texel[:, 3] >= threshold * 255
                    ids, pixel, inverse_z = ids[solid], pixel[solid], inverse_z[solid]
                    weights, texel = weights[solid], texel[solid]
            np.maximum.at(depth, pixel, inverse_z)
            front = inverse_z == depth[pixel]
            ids, pixel, weights = ids[front], pixel[front], weights[front]
            tint = color if color.ndim == 1 else color[src[ids]]
            albedo[pixel] = _lin(tint)
            if texture is not None:
                albedo[pixel] *= _lin(texel[front, :3])
            surface = np.einsum('ij,ijk->ik', weights, tri[ids, :, 5:8])
            if normal_map is not None or material_map is not None:
                uv = np.einsum('ij,ijk->ik', weights, tri[ids, :, 3:5])
            if normal_map is not None:
                mapped = _sample(normal_map, uv)[:, :3] / 127.5 - 1
                mapped[:, :2] *= normal_scale
                n = _unit(surface)
                tangent = _unit(du[ids] - n * (du[ids] * n).sum(axis=1, keepdims=True))
                bitangent = np.cross(n, tangent)
                sign = np.sign((bitangent*dv[ids]).sum(axis=1, keepdims=True))
                perturbed = tangent*mapped[:, :1] + bitangent*sign*mapped[:, 1:2] + n*mapped[:, 2:3]
                surface = np.where(valid_uv[ids, None] & (sign != 0), _unit(perturbed), surface)
            normals[pixel] = surface
            factors[pixel] = metallic, mesh.get('emission', 0.), (-1 if roughness is None else roughness)
            if material_map is not None:
                channels = _sample(material_map, uv) / 255.
                factors[pixel, 0] = metallic * channels[:, 2]
                factors[pixel, 2] = roughness * channels[:, 1]
    visible = np.flatnonzero(depth)
    x, y = visible % width + .5 - width / 2, height / 2 - (visible // width + .5)
    rays = forward + x[:, None] / focal * right + y[:, None] / focal * up
    world = eye + rays / depth[visible, None]
    image = np.empty((pixels, 3), dtype=np.uint8)
    image[:] = background
    # The target plane supplies a useful working scale without requiring every
    # future scene to tag its foreground actors or truncate the game map.
    aim = np.asarray(target)
    diameter = max(width, height) * np.linalg.norm(aim - eye) / focal
    image[visible] = _shade(albedo[visible], normals[visible], -_unit(rays), world,
                            factors[visible, :1], factors[visible, 1:2], lighting, exposure, casters,
                            point_lights, factors[visible, 2:3] if has_roughness else None, (aim, diameter))
    rgb = image.reshape(height, width, 3)
    if aperture_px:
        rgb = _far_focus(rgb, depth.reshape(height, width), focus_distance, aperture_px)
    return Image.fromarray(rgb)
