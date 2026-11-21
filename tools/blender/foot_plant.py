"""Author footfall trajectories between fixed world-space contact points in Blender."""
import math
from mathutils import Vector


def footfall(frame, planted, next_plant, release_frame, landing_frame, lift_height):
    """Hold the loaded foot stationary, then transfer it to the next authored print.

    planted and next_plant are world-space Vectors. Query the actual floor at the
    returned horizontal position and add lift to its height before solving the leg.
    """
    if landing_frame <= release_frame or lift_height < 0:
        raise ValueError('A footfall needs a positive transfer interval and nonnegative lift')
    if frame <= release_frame:
        return planted.copy(), 0.0, 0.0
    if frame >= landing_frame:
        return next_plant.copy(), 0.0, 1.0
    phase = (frame-release_frame)/(landing_frame-release_frame)
    distance = phase*phase*(3-2*phase)
    lift = math.sin(math.pi*phase)**1.7*lift_height
    return planted.lerp(next_plant, distance), lift, phase


def support_height(surfaces, point, cast_from):
    """Find the topmost hit below a world-space height on actual support meshes.

    Each entry is an object and its current inverse world matrix. Callers using
    animated platforms must supply newly evaluated objects and matrices per pose.
    """
    origin = Vector((point.x,point.y,cast_from))
    down = Vector((0,0,-1))
    heights = []
    for obj, inverse in surfaces:
        hit, local, _, _ = obj.ray_cast(inverse @ origin, inverse.to_3x3() @ down)
        if hit:
            heights.append((obj.matrix_world @ local).z)
    if not heights:
        raise ValueError(f'No support beneath {tuple(origin)}')
    return max(heights)
