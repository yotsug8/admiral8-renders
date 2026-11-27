"""Ship's cabin for a collar gesture. Y up, +Z toward camera, standing height 2."""

from functools import lru_cache
import math

import numpy as np


class _Mesh:
    def __init__(self, name, *, emission=0, metallic=0):
        self.name, self.emission, self.metallic = name, emission, metallic
        self.vertices, self.faces, self.colors = [], [], []

    def face(self, points, color):
        first = len(self.vertices)
        self.vertices.extend(points)
        for i in range(1, len(points) - 1):
            self.faces.append((first, first+i, first+i+1))
            self.colors.append(color)

    def box(self, center, size, color):
        x, y, z = center
        a, b, c = (v/2 for v in size)
        corners = [(x+i*a, y+j*b, z+k*c) for k in (-1, 1)
                   for j in (-1, 1) for i in (-1, 1)]
        for face in ((4, 5, 7, 6), (1, 0, 2, 3), (0, 4, 6, 2),
                     (5, 1, 3, 7), (6, 7, 3, 2), (0, 1, 5, 4)):
            self.face([corners[i] for i in face], color)

    def finish(self):
        return dict(name=self.name, positions=np.asarray(self.vertices, dtype=np.float32),
                    triangles=np.asarray(self.faces, dtype=np.int32),
                    color=np.clip(self.colors, 0, 255).astype(np.uint8),
                    emission=self.emission, metallic=self.metallic)


PORT_X, PORT_Y, WALL_Z, RADIUS = -1.31, 1.72, -1.00, .37


def _noise(u, v, cells_x, cells_y, seed):
    """Smooth tileable value noise, stretched along the timber or the water line."""
    knots = np.random.default_rng(seed).uniform(-1., 1., (cells_y, cells_x))
    x, y = np.mod(u*cells_x, cells_x), np.mod(v*cells_y, cells_y)
    ix, iy = x.astype(int), y.astype(int)
    fx, fy = x-ix, y-iy
    fx, fy = fx*fx*(3-2*fx), fy*fy*(3-2*fy)
    ix1, iy1 = (ix+1) % cells_x, (iy+1) % cells_y
    return ((1-fy)*((1-fx)*knots[iy,ix]+fx*knots[iy,ix1]) +
            fy*((1-fx)*knots[iy1,ix]+fx*knots[iy1,ix1]))


@lru_cache(maxsize=1)
def _oak():
    u, v = np.meshgrid((np.arange(1280)+.5)/1280, (np.arange(512)+.5)/512)
    x, y = (u-.5)*10, 3.7-v*4.5
    grain_path = v + .012*_noise(u,v,6,8,76) + .003*np.sin(2*math.tau*u)
    # Latewood and small pores run parallel to the planks and bend around knots.
    for knot_x, knot_y in ((-.29,1.32),(1.56,1.94),(-1.87,2.42),(.30,.87)):
        radius = ((x-knot_x)/.22)**2 + ((y-knot_y)/.055)**2
        grain_path += .035*np.exp(-radius)
    grain = (8*_noise(u,grain_path,17,91,8) + 3*_noise(u,grain_path,38,248,9)
             + 1.4*np.sin(291*math.tau*grain_path) + 4*_noise(u,grain_path,7,20,13))
    spill = np.exp(-.5*((x-PORT_X)/1.32)**2-.5*((y-PORT_Y)/.86)**2)
    rgb = np.array([83,65,56]) + grain[...,None] + spill[...,None]*[39,27,17]
    return np.clip(rgb, 0, 255).astype(np.uint8)


def _hull():
    hull = _Mesh("Caulked oak planking")
    # Cross sections run exactly to the porthole. The open centre has no backdrop card.
    for row in range(17):
        low = -.55 + row*.235
        high = low + .235
        levels = {low, low+.009, high-.010, high}
        levels.update(y for y in np.linspace(PORT_Y-RADIUS, PORT_Y+RADIUS, 33) if low < y < high)
        levels = sorted(levels)
        for y0, y1 in zip(levels, levels[1:]):
            def hole_edge(y):
                return max(0, RADIUS**2 - (y-PORT_Y)**2)**.5

            w0, w1 = hole_edge(y0), hole_edge(y1)
            bounds = [(-5, PORT_X-w0, -5, PORT_X-w1),
                      (PORT_X+w0, 5, PORT_X+w1, 5)]
            for a0, b0, a1, b1 in bounds:
                edge = -33 if y0 == low else (1 if y1 == high else -3)
                tint = 249 + 4*math.cos(1.7*row) + edge
                hull.face([(a0,y0,WALL_Z),(b0,y0,WALL_Z),(b1,y1,WALL_Z),(a1,y1,WALL_Z)],
                          (tint,tint,tint))
    obj = hull.finish()
    xyz = obj["positions"]
    obj["uv"] = np.column_stack((xyz[:,0]/10+.5, (3.7-xyz[:,1])/4.5))
    obj["texture"] = _oak()
    return obj


def _port():
    port = _Mesh("Porthole casting and studs", metallic=.56)
    # Faceted rounded profile catches an actual changing highlight on the metal lip.
    profile = ((.444, .010), (.433, .031), (.398, .039), (.383, .065),
               (.360, .071), (.343, .053), (.339, -.035), (.354, -.066))
    colors = ((98, 77, 51), (138, 106, 65), (120, 95, 60), (186, 147, 89),
              (162, 127, 79), (103, 85, 58), (80, 74, 59))
    def point(radius, depth, angle):
        return (PORT_X+radius*math.cos(angle), PORT_Y+radius*math.sin(angle), WALL_Z+depth)

    for i in range(80):
        a, b = math.tau*i/80, math.tau*(i+1)/80
        for (r0, z0), (r1, z1), rgb in zip(profile, profile[1:], colors):
            port.face([point(r0, z0, a), point(r0, z0, b),
                       point(r1, z1, b), point(r1, z1, a)], rgb)
    for i in range(10):
        a = math.tau*(i+.5)/10
        x, y, z = point(.413, .040, a)
        for j in range(6):
            start, end = math.tau*j/6, math.tau*(j+1)/6
            port.face([(x+.014*math.cos(start), y+.014*math.sin(start), z),
                       (x+.014*math.cos(end), y+.014*math.sin(end), z),
                       (x, y, z+.012)], (159, 129, 83))
    return port.finish()


@lru_cache(maxsize=1)
def _overcast():
    u, v = np.meshgrid((np.arange(512)+.5)/512, (np.arange(160)+.5)/160)
    mist = np.exp(-abs(5.2-v*6.2-1.48)*.62)
    clouds = 7*_noise(u,v,16,27,45) + 3*_noise(u,v,33,56,47)
    texture = np.array([111,151,164]) + mist[...,None]*[61,43,37] + clouds[...,None]
    return np.uint8(np.clip(texture,0,255))


def _outside(t):
    sky = _Mesh("Sky over the anchorage", emission=.9)
    sky.face([(-10,-1,-7),(10,-1,-7),(10,5.2,-7),(-10,5.2,-7)], (255,255,255))
    sky = sky.finish()
    sky["uv"] = np.array([[0,1],[1,1],[1,0],[0,0]], dtype=np.float32)
    sky["texture"] = _overcast()
    horizon = _Mesh("Coastal headlands", emission=.86)
    for z, base, height, shift, rgb in [(-5.7, 1.22, .46, 2, (134,156,156)),
                                          (-3.9, 1.20, .29, 5, (103,135,138))]:
        def top(x):
            return base + height*(.48+.19*math.cos(3*x+shift)+.22*math.sin(4*x+shift)
                                  +.09*math.sin(6*x)+.032*math.sin(27*x+shift))
        for i in range(96):
            a, b = -9+i*.18, -9+(i+1)*.18
            horizon.face([(a,.5,z),(b,.5,z),(b,top(b),z),(a,top(a),z)], rgb)
    water = _Mesh("Sea beyond the sill", emission=.74)
    for i in range(28):
        z0, z1 = -7+.20*i, -7+.20*(i+1)
        water.face([(-10,1.26,z1),(10,1.26,z1),(10,1.26,z0),(-10,1.26,z0)],
                   (65-i*.4,119-i*.55,128-i*.49))
        for j in range(5):
            x = -4 + 1.12*j + .25*math.sin(i*7+j)
            length = .10+.20*(.5+.5*math.sin(j*9+i))
            water.face([(x,1.261,z0),(x+length,1.261,z0+.008),
                        (x+.40*length,1.261,z0-.012)], (112,152,155))
    rope = _Mesh("Signal halyard")
    rope.box((-1.85,1.65,-1.64),(.015,2.4,.014),(119,102,78))
    flag = _Mesh("Weather pennant", emission=.30)
    gust = math.exp(-((t-.24)/.14)**2)
    def edge(u, v):
        x = -1.844 + (.31+.20*gust)*u
        y = 1.89 - (.20-.17*gust)*u**1.2 + .063*v*(1-u)
        y += u**1.3*.023*math.sin(12*u-16*t)
        z = -1.64 + u*(.037+.038*gust)*math.sin(9*u-19*t)
        return x, y, z
    for i in range(9):
        u, v = i/9, (i+1)/9
        rgb = (198,141,80) if i < 2 else (150,82,52)
        strip = [edge(u, -1), edge(v, -1)]
        if i < 8:
            strip.append(edge(v, 1))
        flag.face([*strip, edge(u, 1)], rgb)
    return [sky, *(mesh.finish() for mesh in (horizon, water, rope, flag))]


def cabin_geometry(t=0.0):
    """Return world-space meshes with stable topology and sRGB 0–255 per face."""
    ribs = _Mesh("Oak frames and chart shelf")
    for x in (-2.61, 1.08, 2.69):
        ribs.box((x,1.65,WALL_Z+.072),(.120,3.85,.15),(82,60,47))
        ribs.box((x-.048,1.65,WALL_Z+.148),(.020,3.85,.023),(105,81,59))
    ribs.box((0,.95,-.87),(8,.075,.35),(100,72,48))
    ribs.box((0,.968,-.685),(8,.037,.032),(142,100,61))
    return [_hull(), _port(), ribs.finish(), *_outside(float(t))]


def camera_for_shot(t, side=1):
    """Keep hand and face framed while sliding 17 cm past the nearer hull frame."""
    if side not in (-1, 1):
        raise ValueError("side must be -1 or +1")
    u = float(np.clip(t, 0, 1))
    slide = .17*(u*u*(3-2*u)-.5)
    eye = (side*(.68+slide), 1.62-.015*u, 3.04-.10*u)
    return eye, (-.042, 1.575, 0), 22.2
