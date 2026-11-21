"""Stage a two-second signal-button beat with an unmodified library clip and a directed take.

blender -b --factory-startup --python-exit-code 2 -P tools/blender/study_acting_proof.py --
  --model RobotExpressive.glb --out NEW_DIRECTORY

RobotExpressive by Tomás Laulhé, modifications by Don McCurdy, CC0 1.0.
Source and license: github.com/mrdoob/three.js/tree/r180/examples/models/gltf/RobotExpressive
Builds two self-contained scenes without rendering or downloading anything.
"""
import argparse
import hashlib
import json
import math
from pathlib import Path
import sys

import bpy
from mathutils import Vector

sys.path.insert(0, str(Path(__file__).resolve().parent))
from study_lift import cube, material, smooth

MODEL_SHA = '047f5e5fb3bb6d378bd1df16ca6137f2a596c99b3a1b5690b4020c05aaf6f319'
FPS, LAST = 24, 48
BUTTON_X, BUTTON_Y, BUTTON_Z = -.64, -2.73, 2.18
BUTTON_WIDTH, BUTTON_HEIGHT = 1.56, 1.22


def stage(scene):
    graphite = material('Petrol enamel', (.043, .108, .12), .20)
    silver = material('Brushed aluminium', (.34, .39, .38), .58)
    ochre = material('Safety yellow', (.92, .54, .07))
    rubber = material('Rubber gasket', (.022, .031, .032))
    red = material('Emergency stop', (.78, .043, .022), .16)
    cube('Inspection deck', (0, 0, -.13), (90, 90, .26), material('Deck', (.082, .12, .133)))
    existing = set(scene.objects)
    cube('Relay footing', (BUTTON_X, -3.63, .09), (1.34, .85, .18), graphite, .055)
    cube('Relay pedestal', (BUTTON_X, -3.63, 1.14), (.64, .48, 2.14), graphite, .07)
    cube('Switch mechanism', (BUTTON_X, -3.58, BUTTON_Z), (1.78, .84, 1.57), graphite, .095)
    cube('Button socket', (BUTTON_X, -3.145, BUTTON_Z), (1.66, .08, 1.34), rubber, .04)
    plunger = cube('Pressure plate', (BUTTON_X, BUTTON_Y-.045, BUTTON_Z),
                   (BUTTON_WIDTH, .09, BUTTON_HEIGHT), red, .04)
    guide = cube('Spring guide', (0, 0, 0), (1.12, .42, .82), silver, .055)
    guide.parent = plunger
    guide.location = (0, -.25, 0)
    cube('Indicator housing', (BUTTON_X, -3.58, 3.13), (.98, .49, .38), rubber, .06)
    lens = material('Pilot light', (.35, .04, .015))
    cube('Pilot light', (BUTTON_X, -3.58, 3.40), (.86, .41, .23), lens, .075)
    switch = bpy.data.objects.new('Switch assembly', None)
    scene.collection.objects.link(switch)
    pivot = Vector((BUTTON_X, BUTTON_Y, BUTTON_Z))
    for part in set(scene.objects) - existing - {switch}:
        if part.parent is None:
            part.parent = switch
            part.location -= pivot
    switch.rotation_euler.z = math.radians(42)
    switch.location = pivot + switch.rotation_euler.to_matrix() @ Vector((0,-.20,0))
    for y in (-2.53, 2.40):
        cube('Safety boundary', (0, y, .002), (5.7, .062, .004), ochre)

    scene.world = bpy.data.worlds.new('Blue grey studio')
    scene.world.use_nodes = True
    bg = scene.world.node_tree.nodes.get('Background')
    bg.inputs['Color'].default_value = (.29, .37, .43, 1)
    bg.inputs['Strength'].default_value = .36
    for name, pos, color, power, size in [
        ('Warm key', (-4, -7, 8), (1, .84, .69), 1350, 5),
        ('Cool edge', (3, 3, 7), (.68, .88, 1), 1550, 4),
        ('Front bounce', (-6, 2, 4), (.69, .79, 1), 480, 5),
    ]:
        lamp = bpy.data.lights.new(name, 'AREA')
        obj = bpy.data.objects.new(name, lamp)
        scene.collection.objects.link(obj)
        lamp.color, lamp.energy, lamp.size = color, power, size
        obj.location = pos
        obj.rotation_euler = (Vector((0, -.8, 1.75))-obj.location).to_track_quat('-Z','Y').to_euler()
    camera = bpy.data.objects.new('Relay two-shot', bpy.data.cameras.new('Relay two-shot'))
    scene.collection.objects.link(camera)
    camera.location = (-9.30, -5.10, 3.50)
    camera.rotation_euler = (Vector((-.05, -1.10, 2.23))-camera.location).to_track_quat('-Z','Y').to_euler()
    camera.data.type, camera.data.ortho_scale = 'ORTHO', 9.85
    scene.camera = camera
    return plunger, lens


def clips(entity, slot_name, directed):
    entity.animation_data_clear()
    anim = entity.animation_data_create()
    for name, start in [('Idle', 1), ('Punch', 12)]:
        clip = bpy.data.actions[name]
        track = anim.nla_tracks.new()
        track.name = name
        strip = track.strips.new(name, start, clip)
        strip.action_slot = clip.slots[slot_name]
        strip.extrapolation = 'NOTHING'
        if name == 'Punch':
            strip.blend_in, strip.blend_out = 2, 3
            if directed:
                strip.frame_end = 39
                strip.use_animated_time = True
                for frame, source in [(12, 0), (18, 3.25), (21, 4.8), (23, 6.7),
                                      (25, 7.1), (30, 10.6), (39, 20)]:
                    strip.strip_time = source
                    strip.keyframe_insert('strip_time', frame=frame)


def direct_head(scene, rig, keys):
    scene.frame_set(1)
    head = rig.pose.bones['Head']
    neutral = (rig.matrix_world @ head.matrix).to_quaternion()
    pivot = rig.matrix_world @ head.head
    target = bpy.data.objects.new('Look from signal to switch', None)
    scene.collection.objects.link(target)
    target.rotation_mode = 'QUATERNION'
    look = head.constraints.new('COPY_ROTATION')
    look.target = target
    for frame, point, weight, surprised, angry in [
        (1, (-4, -1.7, 4.05), .65, .02, 0), (5, (-4, -1.7, 4.05), .65, .02, 0),
        (9, (-.64, -3.58, 3.4), .92, .85, 0), (13, (-.64, -3.58, 3.4), .92, .72, 0),
        (18, (-.64, -2.73, 2.18), .85, .03, .60), (24, (-.64, -2.73, 2.18), .28, .0, .86),
        (30, (-.64, -2.73, 2.18), .69, .14, .30), (37, (-.64, -3.58, 3.4), .85, .36, 0),
        (44, (-.64, -3.58, 3.4), .78, .05, 0), (48, (-.64, -3.58, 3.4), .78, .05, 0),
    ]:
        target.rotation_quaternion = Vector((0,-1,0)).rotation_difference((Vector(point)-pivot).normalized()) @ neutral
        target.keyframe_insert('rotation_quaternion', frame=frame)
        look.influence = weight
        look.keyframe_insert('influence', frame=frame)
        for name, value in [('Surprised', surprised), ('Angry', angry)]:
            keys.key_blocks[name].value = value
            keys.key_blocks[name].keyframe_insert('value', frame=frame)


def fit_control(scene, button, lens):
    graph = bpy.context.evaluated_depsgraph_get()
    scene.frame_set(1)
    panel_space = button.parent.matrix_world.inverted()
    pressed = []
    deepest = 0
    for index in range((LAST-1)*16+1):
        frame = 1 + index/16
        scene.frame_set(int(frame), subframe=frame%1)
        fist = bpy.data.objects['Hand.R'].evaluated_get(graph)
        local = panel_space @ fist.matrix_world
        points = [local @ v.co for v in fist.data.vertices]
        # Intersect the flat part of this oversized plate with the front of the fist.
        contact = [v.y for v in points if abs(v.x) < BUTTON_WIDTH/2-.04 and abs(v.z) < BUTTON_HEIGHT/2-.04]
        depth = max(0., -min(contact, default=0.))
        if depth:
            pressed.append(frame)
        deepest = max(deepest, depth)
        button.location.y = -.045-depth
        button.keyframe_insert('location', index=1, frame=frame)
    if not pressed or not .1 < deepest < .36:
        raise ValueError(f'Hand failed the stroke of the pressure plate: {deepest}')
    switch = math.ceil(pressed[0])
    shader = lens.node_tree.nodes.get('Principled BSDF')
    for frame, col, strength in [(1,(.14,.018,.006),.1), (5,(1,.045,.005),2.7),
                                  (switch-1,(1,.045,.005),2.7),(switch,(.012,.85,.31),1.8)]:
        for name,value in [('Base Color',(*col,1)),('Emission Color',(*col,1)),('Emission Strength',strength)]:
            socket=shader.inputs[name]
            socket.default_value=value
            socket.keyframe_insert('default_value',frame=frame)
    return dict(first_contact=pressed[0], last_contact=pressed[-1], switch=switch, stroke=round(deepest,4))


def fit_swing_shoe(scene, rig):
    """Keep the free shoe on its shin during the strike; the loaded leg stays authored."""
    shoe = bpy.data.objects['Foot.R']
    shin = bpy.data.objects['LowerLeg.R']
    heel = rig.pose.bones['Foot.R']
    scene.frame_set(1)
    shin_vertices = sorted(shin.data.vertices, key=lambda v:(shin.matrix_world @ v.co).z)
    rim = shin_vertices[:max(1,len(shin_vertices)//10)]
    socket = sum((v.co for v in rim),Vector()) / len(rim)
    shoe_socket = shoe.matrix_world.inverted() @ (shin.matrix_world @ socket)
    strike = rig.animation_data.nla_tracks['Punch'].strips[0]
    corrections = []
    for index in range((LAST-1)*8+1):
        frame = 1 + index/8
        scene.frame_set(int(frame), subframe=frame%1)
        lowest = min((shoe.matrix_world @ v.co).z for v in shoe.data.vertices)
        weight = smooth((frame-strike.frame_start)/4) * smooth((strike.frame_end-frame)/5)
        drift = ((shin.matrix_world @ socket) - (shoe.matrix_world @ shoe_socket)) * weight
        drift.z = max(drift.z, -lowest)
        corrections.append((frame, drift))
    target = bpy.data.objects.new('Swing shoe articulation', None)
    scene.collection.objects.link(target)
    for frame, drift in corrections:
        target.location = drift
        target.keyframe_insert('location',frame=frame)
    offset = heel.constraints.new('COPY_LOCATION')
    offset.target = target
    offset.use_offset = True


def build(model, out, directed):
    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene
    scene.render.engine = 'BLENDER_EEVEE'
    scene.eevee.taa_render_samples = 32
    scene.render.fps, scene.frame_start, scene.frame_end = FPS, 1, LAST
    scene.render.resolution_x, scene.render.resolution_y = 384, 216
    scene.render.resolution_percentage = 100
    # This asset has both skin and rigid meshes parented to joints. The default
    # Blender bone heuristic displaces its shins and torso from the source glTF.
    bpy.ops.import_scene.gltf(filepath=str(model), bone_heuristic='TEMPERANCE')
    rig = bpy.data.objects['RobotArmature']
    face = bpy.data.objects['Head'].data.shape_keys
    clips(rig,'OBRobotArmature',directed)
    if directed:
        face.animation_data_clear()
        direct_head(scene,rig,face)
    else:
        clips(face,'KEHead',False)
    scene.frame_set(1)
    foot = bpy.data.objects['Foot.L']
    sole = [(foot.matrix_world @ v.co).z for v in foot.data.vertices]
    shin = bpy.data.objects['LowerLeg.L']
    shin_bottom = min((shin.matrix_world @ v.co).z for v in shin.data.vertices)
    if shin_bottom > max(sole) + .03:
        raise ValueError('Rigid lower leg separated from boot during glTF import')
    bpy.data.objects['RootNode'].location.z -= min(sole)
    if directed:
        fit_swing_shoe(scene, rig)
    button,lens=stage(scene)
    timing = fit_control(scene,button,lens)
    scene.frame_set(1)
    bpy.ops.wm.save_as_mainfile(filepath=str(out))
    return timing


if __name__ == '__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model',type=Path,required=True)
    parser.add_argument('--out',type=Path,required=True)
    args=parser.parse_args(sys.argv[sys.argv.index('--')+1:])
    if hashlib.sha256(args.model.read_bytes()).hexdigest()!=MODEL_SHA:
        raise ValueError('Expected the pinned three.js r180 RobotExpressive.glb')
    args.out.mkdir(parents=True)
    checks={}
    for name in ('library','directed'):
        checks[name]=build(args.model.resolve(),args.out/(name+'.blend'),name=='directed')
    (args.out/'timing.json').write_text(json.dumps(checks,indent=2)+'\n',encoding='utf8')
