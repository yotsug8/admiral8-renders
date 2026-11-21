"""Build paired forest and cast-metal inspection scenes; render separately."""

import argparse
from functools import partial
import json
import math
import random
from pathlib import Path
import sys

import bpy
from mathutils import Vector

sys.path.insert(0, str(Path(__file__).resolve().parent))
from beacon_preview import aim, area, box, material

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "examples/engine_proofs"))
from fetch_assets import MANIFEST, verified


def studio(eye, end_eye, target, lens):
    bpy.ops.wm.read_factory_settings(use_empty=True)
    s = bpy.context.scene
    s.render.engine = "CYCLES"
    s.cycles.samples = 10
    s.cycles.use_denoising = True
    s.render.resolution_x, s.render.resolution_y = 384, 216
    s.render.resolution_percentage = 100
    s.render.fps, s.frame_end = 24, 12
    s.world = bpy.data.worlds.new("Day exterior")
    s.world.use_nodes = True
    bpy.ops.object.camera_add()
    cam = bpy.context.object
    cam.data.lens = lens
    cam.data.clip_start = 0.1
    cam.data.clip_end = 180
    for frame, position in [(1, eye), (12, end_eye)]:
        cam.location = position
        aim(cam, target)
        cam.keyframe_insert(data_path="location", frame=frame)
        cam.keyframe_insert(data_path="rotation_euler", frame=frame)
    s.camera = cam
    s.frame_set(1)
    return s


def surface_shader(name, a, b, grain, roughness, metal=0):
    mat = material(name, a, metal, roughness)
    tree = mat.node_tree
    shader = tree.nodes.get("Principled BSDF")
    noise = tree.nodes.new("ShaderNodeTexNoise")
    noise.inputs["Scale"].default_value = grain
    coords = tree.nodes.new("ShaderNodeTexCoord")
    tree.links.new(coords.outputs["Object"], noise.inputs["Vector"])
    ramp = tree.nodes.new("ShaderNodeValToRGB")
    for el, t, rgb in zip(ramp.color_ramp.elements, (0.25, 0.75), (a, b)):
        el.position, el.color = t, (*rgb, 1)
    tree.links.new(noise.outputs["Fac"], ramp.inputs["Fac"])
    tree.links.new(ramp.outputs["Color"], shader.inputs["Base Color"])
    bump = tree.nodes.new("ShaderNodeBump")
    bump.inputs["Strength"].default_value = 0.15
    bump.inputs["Distance"].default_value = 0.015
    tree.links.new(noise.outputs["Fac"], bump.inputs["Height"])
    tree.links.new(bump.outputs["Normal"], shader.inputs["Normal"])
    return mat


def height(x, y, layered=True):
    if not layered:
        return 0.12 * math.sin(0.48 * x + 0.12 * y) + 0.06 * math.sin(0.72 * y) + max(y - 9, 0) * 0.043
    ridge = max(y - 10, 0)
    return (
        0.12 * math.sin(0.48 * x + 0.12 * y)
        + 0.06 * math.sin(0.72 * y)
        + ridge * (0.064 + 0.030 * math.sin(0.37 * x))
    )


def cutout(mat, image):
    # Both study glTFs use RGB JPEGs for colour; transparency is separate.
    nt = mat.node_tree
    alpha = nt.nodes.new("ShaderNodeTexImage")
    alpha.image = bpy.data.images.load(str(image))
    alpha.image.colorspace_settings.name = "Non-Color"
    clip = nt.nodes.new("ShaderNodeMath")
    clip.operation = "GREATER_THAN"
    clip.inputs[1].default_value = 0.5
    nt.links.new(alpha.outputs["Color"], clip.inputs[0])
    nt.links.new(clip.outputs[0], nt.nodes.get("Principled BSDF").inputs["Alpha"])


def trail_surface(mesh, assets, soil):
    # Distance to the centreline is interpolated on the only ground surface.
    distance = mesh.attributes.new("Distance to path", "FLOAT", "POINT")
    for item, vertex in zip(distance.data, mesh.vertices):
        x, y, _ = vertex.co
        item.value = abs(x - 1.65 * math.sin(0.15 * y) - 0.075 * y)
    tree = soil.node_tree
    shader = tree.nodes["Principled BSDF"]
    coords = tree.nodes.new("ShaderNodeTexCoord")
    uv = tree.nodes.new("ShaderNodeVectorMath")
    uv.operation = "SCALE"
    uv.inputs["Scale"].default_value = 0.55
    tree.links.new(coords.outputs["Object"], uv.inputs[0])
    maps = {}
    for channel in ("diff", "rough", "nor_gl"):
        tex = tree.nodes.new("ShaderNodeTexImage")
        tex.image = bpy.data.images.load(str(assets / f"forest_floor/forest_floor_{channel}_2k.jpg"))
        if channel != "diff":
            tex.image.colorspace_settings.name = "Non-Color"
        tree.links.new(uv.outputs[0], tex.inputs[0])
        maps[channel] = tex
    normal = tree.nodes.new("ShaderNodeNormalMap")
    normal.inputs["Strength"].default_value = 0.27
    # The planar ground uses a world-aligned texture. Use its explicit UV tangent.
    uvs = mesh.uv_layers.new(name="Trail UV")
    for loop in mesh.loops:
        co = mesh.vertices[loop.vertex_index].co
        uvs.data[loop.index].uv = (co.x * 0.55, co.y * 0.55)
    tree.links.new(maps["nor_gl"].outputs[0], normal.inputs["Color"])
    tree.links.new(normal.outputs[0], shader.inputs["Normal"])
    tree.links.new(maps["rough"].outputs[0], shader.inputs["Roughness"])
    attr = tree.nodes.new("ShaderNodeAttribute")
    attr.attribute_name = "Distance to path"
    noise = tree.nodes.new("ShaderNodeTexNoise")
    noise.inputs["Scale"].default_value = 2.5
    noise.inputs["Detail"].default_value = 4
    tree.links.new(coords.outputs["Object"], noise.inputs[0])
    edge = tree.nodes.new("ShaderNodeMath")
    edge.operation = "ADD"
    tree.links.new(attr.outputs["Fac"], edge.inputs[0])
    tree.links.new(noise.outputs["Fac"], edge.inputs[1])
    fade = tree.nodes.new("ShaderNodeMapRange")
    fade.interpolation_type = "SMOOTHERSTEP"
    fade.inputs["From Min"].default_value = 1.32
    fade.inputs["From Max"].default_value = 2.06
    tree.links.new(edge.outputs[0], fade.inputs["Value"])
    mix = tree.nodes.new("ShaderNodeMixRGB")
    tree.links.new(shader.inputs["Base Color"].links[0].from_socket, mix.inputs[1])
    tree.links.new(maps["diff"].outputs[0], mix.inputs[2])
    tree.links.new(fade.outputs["Result"], mix.inputs[0])
    tree.links.new(mix.outputs[0], shader.inputs["Base Color"])
    for poly in mesh.polygons:
        poly.material_index = 1


def plant(models, points, surface):
    for i, (x, y, h) in enumerate(points):
        model = models[i % len(models)]
        if i < len(models):
            tree = model
        else:
            tree = model.copy()
            bpy.context.scene.collection.objects.link(tree)
        low, high = min(v[2] for v in tree.bound_box), max(v[2] for v in tree.bound_box)
        scale = h / (high - low)
        tree.location = (x, y, surface(x, y) - low * scale)
        tree.rotation_euler.z = (i * 2.4) % math.tau
        tree.scale = (scale,) * 3


def forest(assets, mode):
    improved = mode != "before"
    layered = mode in ("after", "control")
    surface = partial(height, layered=layered)
    s = studio((4.2, -7.4, 1.62), (3.68, -7.21, 1.59), (0.0, 3.6, 1.29), 40)
    soil = surface_shader("Packed earth", (0.105, 0.064, 0.035), (0.31, 0.206, 0.119), 6, 0.88)
    verge = surface_shader("Pine heath", (0.076, 0.088, 0.034), (0.199, 0.194, 0.075), 4.8, 0.91)
    verts, faces, path = [], [], []
    count = 81
    for j in range(count):
        y = -9 + j * 0.55
        for i in range(count):
            x = (i - 40) * 0.55
            # Place grid edges at the dirt/verge boundary to keep materials flush.
            x += 1.65 * math.sin(0.15 * y) + 0.075 * y
            verts.append((x, y, surface(x, y)))
            if i and j:
                k = len(verts) - 1
                faces.append((k - count - 1, k - count, k, k - 1))
                path.append(1 if 38 < i <= 42 else 0)
    mesh = bpy.data.meshes.new("Continuous verge and trail")
    mesh.from_pydata(verts, [], faces)
    mesh.update()
    ground = bpy.data.objects.new("Trail", mesh)
    s.collection.objects.link(ground)
    mesh.materials.append(verge)
    mesh.materials.append(soil)
    for poly, idx in zip(mesh.polygons, path):
        poly.material_index = idx
        poly.use_smooth = True
    timber = material("Trail marker oak", (0.12, 0.055, 0.020), roughness=0.77)
    enamel = material("Ochre distance blaze", (0.66, 0.26, 0.044), roughness=0.50)
    white = material("Pale white blaze", (0.82, 0.77, 0.60), roughness=0.53)
    for x, y in [(-1.42, -0.32), (2.17, 7.12)]:
        z = surface(x, y)
        box("Path marker", (x, y, z + 0.62), (0.21, 0.24, 1.29), timber, 0.025)
        box("Route blaze", (x, y - 0.122, z + 1.07), (0.16, 0.012, 0.15), enamel, 0.003)
        box("Route stripe", (x, y - 0.123, z + 0.96), (0.16, 0.013, 0.035), white, 0.002)

    points = [
        (-3.7, 0.4, 2.9),
        (2.95, 3.1, 3.2),
        (-3.2, 5.5, 2.8),
        (5.4, 7.1, 4),
        (-5.1, 8.2, 4.2),
        (-1.5, 10.1, 3.4),
        (5.3, 13, 3.7),
        (2.9, 16, 2.7),
        (-5.4, 15.3, 3.7),
        (7.5, 20.3, 4.1),
        (-6, 22.2, 4.2),
    ]
    if improved:
        if layered:
            trail_surface(mesh, assets, soil)
        bpy.ops.import_scene.gltf(filepath=str(assets / "pine_sapling_small_1k.gltf"))
        trees = sorted(bpy.context.selected_objects, key=lambda o: o.name)
        trees = [o for o in trees if o.type == "MESH"]
        if len(trees) != 3:
            raise ValueError("Expected the three authored pine variants")
        if mode in ("after", "open"):
            cutout(
                bpy.data.materials["pine_sapling_small_twig"],
                assets / "textures/pine_sapling_small_twig_alpha_1k.jpg",
            )
        rng = random.Random(1098)
        # Cluster the middle stands unevenly around the open turn. Variants
        # share their meshes even when the entire back ridge appears in frame.
        for x, y, n, ht in [
            (-5, 2, 5, 3.6),
            (6, 5, 6, 4.4),
            (-3, 11, 6, 3.0),
            (6, 15, 7, 5.0),
            (-10, 17, 9, 6.2),
            (-6, 24, 10, 5.3),
            (3, 28, 10, 6.8),
            (10, 25, 6, 5.8),
            (-15, 31, 8, 6.0),
            (-1, 34, 8, 5.8),
        ]:
            for _ in range(n if layered else 0):
                points.append((x + rng.uniform(-2, 2), y + rng.uniform(-2, 2), ht * rng.uniform(0.69, 1.24)))
        plant(trees, points, surface)
        if layered:
            bpy.ops.import_scene.gltf(filepath=str(assets / "grass_medium_02/grass_medium_02_2k.gltf"))
            grasses = sorted(
                (o for o in bpy.context.selected_objects if o.type == "MESH"), key=lambda o: o.name
            )
            cutout(
                bpy.data.materials["grass_medium_02"],
                assets / "grass_medium_02/textures/grass_medium_02_alpha_1k.jpg",
            )
            tufts = []
            for _ in range(135):
                y = rng.uniform(-4, 12)
                line = 1.65 * math.sin(0.15 * y) + 0.075 * y
                x = line + rng.choice((-1, 1)) * rng.uniform(1.15, 5)
                tufts.append((x, y, rng.uniform(0.12, 0.39)))
            plant(grasses, tufts, surface)
        nt = s.world.node_tree
        tex = nt.nodes.new("ShaderNodeTexEnvironment")
        tex.image = bpy.data.images.load(str(assets / "kloofendal_48d_partly_cloudy_1k.hdr"))
        nt.links.new(tex.outputs["Color"], nt.nodes["Background"].inputs["Color"])
        nt.nodes["Background"].inputs["Strength"].default_value = 0.7
    else:
        s.world.node_tree.nodes["Background"].inputs["Color"].default_value = (0.32, 0.44, 0.60, 1)
        s.world.node_tree.nodes["Background"].inputs["Strength"].default_value = 0.62
        area("Open frontal daylight", (2, -4, 8), (0, 4, 0), 1800, 10, (1, 0.95, 0.84))
        crown = material("Coarse pine stand-in", (0.045, 0.165, 0.062), roughness=0.85)
        for x, y, h in points:
            bpy.ops.mesh.primitive_cone_add(
                vertices=9, radius1=h * 0.27, depth=h * 0.89, location=(x, y, surface(x, y) + h * 0.55)
            )
            bpy.context.object.data.materials.append(crown)
    return s


def panel(improved):
    s = studio((-1.48, -4.12, 1.63), (-0.73, -4.09, 1.56), (0.0, 0, 1.16), 45)
    s.render.engine = "BLENDER_EEVEE"
    s.eevee.taa_render_samples = 8
    s.world.node_tree.nodes["Background"].inputs["Color"].default_value = (0.24, 0.29, 0.36, 1)
    s.world.node_tree.nodes["Background"].inputs["Strength"].default_value = 0.65
    copper = surface_shader(
        "Weathered copper edge", (0.13, 0.063, 0.026), (0.39, 0.226, 0.092), 21, 0.43, 0.65
    )
    paint = surface_shader("Petrol enamel", (0.019, 0.068, 0.077), (0.029, 0.116, 0.129), 17, 0.39, 0.32)
    seal = material("Rubber seal", (0.023, 0.026, 0.024), roughness=0.78)
    chalk = material("Enamel route marking", (0.67, 0.56, 0.36), roughness=0.46)
    box("Floor", (0, 0, -0.12), (20, 20, 0.24), seal)
    box("Access casing", (0, 0.26, 1.1), (3.55, 0.76, 2.19), paint, 0.09)
    box("Recessed gasket", (0, -0.133, 1.12), (2.69, 0.04, 1.55), seal, 0.02)
    lid = box("Service door", (0, -0.192, 1.12), (2.60, 0.104, 1.46), paint, 0.032)
    # A stripe modelled flush on a face causes depth competition as the eye moves.
    # Painting it into the original surface leaves a single depth at every sample.
    if improved:
        front = paint.copy()
        front.name = "Service door with a single painted stripe"
        lid.data.materials[0] = front
        tree = front.node_tree
        bsdf = tree.nodes["Principled BSDF"]
        base = bsdf.inputs["Base Color"].links[0].from_socket
        tex = tree.nodes.new("ShaderNodeTexCoord")
        split = tree.nodes.new("ShaderNodeSeparateXYZ")
        tree.links.new(tex.outputs["Generated"], split.inputs[0])
        lower = tree.nodes.new("ShaderNodeMath")
        lower.operation = "GREATER_THAN"
        lower.inputs[1].default_value = 0.20
        upper = tree.nodes.new("ShaderNodeMath")
        upper.operation = "LESS_THAN"
        upper.inputs[1].default_value = 0.30
        tree.links.new(split.outputs["Z"], lower.inputs[0])
        tree.links.new(split.outputs["Z"], upper.inputs[0])
        both = tree.nodes.new("ShaderNodeMath")
        both.operation = "MULTIPLY"
        tree.links.new(lower.outputs[0], both.inputs[0])
        tree.links.new(upper.outputs[0], both.inputs[1])
        mix = tree.nodes.new("ShaderNodeMixRGB")
        mix.inputs[2].default_value = (*chalk.diffuse_color[:3], 1)
        tree.links.new(both.outputs[0], mix.inputs[0])
        tree.links.new(base, mix.inputs[1])
        tree.links.new(mix.outputs[0], bsdf.inputs["Base Color"])
    else:
        bpy.ops.mesh.primitive_grid_add(
            x_subdivisions=31,
            y_subdivisions=3,
            size=1,
            location=(0, -0.244, 0.755),
            rotation=(math.pi / 2, 0, 0),
        )
        strip = bpy.context.object
        strip.name = "Coincident paint geometry"
        strip.scale = (2.54, 0.146, 1)
        strip.data.materials.append(chalk)
    # Same three-dimensional wheel and hardware in both tests.
    bpy.ops.mesh.primitive_torus_add(
        location=(0.60, -0.35, 1.32),
        rotation=(math.pi / 2, 0, 0),
        major_radius=0.32,
        minor_radius=0.045,
        major_segments=40,
    )
    bpy.context.object.data.materials.append(copper)
    for tilt in (0, 60, 120):
        cross = box("Wheel spoke", (0.60, -0.35, 1.32), (0.61, 0.046, 0.044), copper, 0.018)
        cross.rotation_euler.y = math.radians(tilt)
    for x in (-1.15, 1.15):
        for z in (0.54, 1.7):
            bpy.ops.mesh.primitive_cylinder_add(
                vertices=6, radius=0.055, depth=0.035, location=(x, -0.255, z), rotation=(math.pi / 2, 0, 0)
            )
            bpy.context.object.data.materials.append(copper)
    if improved:
        area("Window grazing the door", (-2.6, -2.3, 3.4), (0, 0, 1), 410, 1.7, (1, 0.83, 0.64))
        area("Cool return", (2.8, -0.62, 2.1), (0, 0, 1), 130, 1.45, (0.65, 0.82, 1))
    else:
        area("Broad frontal fill", (0.2, -3, 2.1), (0, 0, 1), 450, 4, (1, 0.97, 0.94))
    return s


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--assets", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--case", choices=("forest", "panel", "both"), default="both")
    args = parser.parse_args(sys.argv[sys.argv.index("--") + 1 :])
    assets = args.assets.resolve()
    out = args.out.resolve()
    out.mkdir(exist_ok=True, parents=True)
    cases = ("panel", "forest") if args.case == "both" else (args.case,)
    if "forest" in cases:
        for name, data in json.loads(MANIFEST.read_text(encoding="utf-8"))["files"].items():
            if not verified(assets / name, data):
                raise ValueError(f"Missing or changed resource: {name}")
    jobs = [
        (subject, mode, out / f"{subject}-{mode}.blend")
        for subject in cases
        for mode in (("before", "open", "control", "after") if subject == "forest" else ("before", "after"))
    ]
    if any(path.exists() for _, _, path in jobs):
        raise FileExistsError("Choose a new output directory; an existing scene would be overwritten.")
    for subject, mode, path in jobs:
        s = panel(mode == "after") if subject == "panel" else forest(assets, mode)
        s.frame_set(1)
        bpy.ops.file.pack_all()
        bpy.context.preferences.filepaths.save_version = 0
        bpy.ops.wm.save_as_mainfile(filepath=str(path), compress=True)


if __name__ == "__main__":
    main()
