"""Measure evaluated object/bone motion across frame boundaries in Blender.

This detects threshold violations chosen for the shot. It does not judge acting,
contacts, screen composition or natural motion. No scene changes are saved.
"""
import argparse
import json
import math
from pathlib import Path
import sys

import bpy


def sample(scene, actor, bone, frame):
    scene.frame_set(math.floor(frame), subframe=frame - math.floor(frame))
    evaluated = actor.evaluated_get(bpy.context.evaluated_depsgraph_get())
    if bone:
        return evaluated.matrix_world @ evaluated.pose.bones[bone].matrix
    return evaluated.matrix_world.copy()


def measure(scene, actor, bone, first, last, substeps, max_step, max_angle):
    rows, failures = [], []
    previous = sample(scene, actor, bone, first)
    for index in range(1, (last - first) * substeps + 1):
        frame = first + index / substeps
        current = sample(scene, actor, bone, frame)
        step = (current.translation - previous.translation).length
        angle = math.degrees(previous.to_quaternion().rotation_difference(current.to_quaternion()).angle)
        angle = min(angle, 360. - angle)
        row = {'frame': frame, 'distance': step, 'degrees': angle}
        rows.append(row)
        if step > max_step / substeps or angle > max_angle / substeps:
            failures.append(row)
        previous = current
    return {
        'actor': actor.name, 'bone': bone, 'frames': [first, last],
        'substeps': substeps, 'max_distance_per_frame': max_step,
        'max_degrees_per_frame': max_angle, 'violations': failures,
        'maximum_distance_step': max(row['distance'] for row in rows),
        'maximum_angle_step': max(row['degrees'] for row in rows),
        'scope': 'Evaluated world-space transforms only. Thresholds are shot-specific.',
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--actor', required=True)
    parser.add_argument('--bone')
    parser.add_argument('--frames', required=True, help='First:last, inclusive')
    parser.add_argument('--substeps', type=int, default=4)
    parser.add_argument('--max-step', type=float, required=True, help='World units per frame')
    parser.add_argument('--max-angle', type=float, required=True, help='Degrees per frame')
    parser.add_argument('--json', type=Path, required=True)
    args = parser.parse_args(sys.argv[sys.argv.index('--') + 1:])
    first, last = map(int, args.frames.split(':'))
    if first >= last or args.substeps < 1 or not all(
            math.isfinite(value) and value > 0 for value in (args.max_step, args.max_angle)):
        parser.error('Need increasing frame range, positive substeps and finite positive thresholds')
    actor = bpy.data.objects.get(args.actor)
    if actor is None or (args.bone and (actor.type != 'ARMATURE' or args.bone not in actor.pose.bones)):
        parser.error('Object or pose bone not found')
    scene = bpy.context.scene
    frame, subframe = scene.frame_current, scene.frame_subframe
    try:
        report = measure(scene, actor, args.bone, first, last, args.substeps, args.max_step, args.max_angle)
    finally:
        scene.frame_set(frame, subframe=subframe)
    args.json.parent.mkdir(parents=True, exist_ok=True)
    args.json.write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(report))
    if report['violations']:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
