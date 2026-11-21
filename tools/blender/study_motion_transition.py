"""Deterministic discontinuity regression, run inside Blender without rendering.

Creates an abrupt and a smooth transform on matching inputs, saves the editable
scene and asserts that motion_metrics distinguishes them at quarter frames.
"""
import argparse
import json
import math
from pathlib import Path
import sys

import bpy
from mathutils import Quaternion

sys.path.insert(0, str(Path(__file__).resolve().parent))
from motion_metrics import measure


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args(sys.argv[sys.argv.index('--') + 1:])
    folder = args.out.resolve()
    folder.mkdir(parents=True, exist_ok=False)
    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene
    scene.frame_start, scene.frame_end = 1, 60
    scene.render.fps = 30
    actors = []
    for name, x in [('Abrupt', -2.), ('Smooth', 2.)]:
        bpy.ops.object.armature_add(location=(x, 0, 0))
        obj = bpy.context.object
        obj.name = name
        bone = obj.pose.bones[0]
        bone.rotation_mode = 'QUATERNION'
        for frame in range(1, 61):
            if name == 'Abrupt':
                progress = float(frame >= 31)
            else:
                progress = max(0., min(1., (frame - 10) / 40))
                progress = progress * progress * (3. - 2. * progress)
            bone.rotation_quaternion = Quaternion((0, 1, 0), math.radians(150) * progress)
            bone.keyframe_insert('rotation_quaternion', frame=frame)
        actors.append(obj)
    frame_before = scene.frame_current
    reports = [measure(scene, obj, obj.pose.bones[0].name, 1, 60, 4, .04, 8) for obj in actors]
    scene.frame_set(frame_before)
    assert reports[0]['violations'], 'The injected pose jump escaped detection'
    assert not reports[1]['violations'], 'The smooth transition failed the same thresholds'
    assert reports[0]['maximum_angle_step'] > reports[1]['maximum_angle_step'] * 10
    report = {'scope': 'Transform regression only; no artistic approval or foot/mesh-contact claim.',
              'passed': True, 'cases': reports}
    (folder / 'report.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    bpy.ops.wm.save_as_mainfile(filepath=str(folder / 'scene.blend'))
    print('Abrupt transition rejected; smooth transition passed at matching thresholds.')


if __name__ == '__main__':
    main()
