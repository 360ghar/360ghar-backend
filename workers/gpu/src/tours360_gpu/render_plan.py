"""Run only inside a separate headless Blender process. Procedural furniture."""

import json
import math
import sys
from pathlib import Path

import _cycles
import bpy

root = Path(sys.argv[sys.argv.index("--") + 1])
params = json.loads((root / "render.json").read_text())
plan = params["plan"]
cameras = params["cameras"]
preview = "--preview" in sys.argv
day = params["daylight"]
ceiling = plan["ceiling_height_m"]
wall, floor, wood, accent = {
    "modern": ("eee7d9", "c49266", "613e2c", "267e82"),
    "minimal": ("fffaf0", "e3c6a5", "a3785a", "678e7d"),
    "premium": ("e9dbcb", "997654", "522f27", "234562"),
}[params["style"]]
bpy.ops.wm.read_factory_settings(use_empty=True)
scene = bpy.context.scene
scene.render.engine = "CYCLES"
scene.cycles.samples = 2 if preview else 24
scene.cycles.max_bounces = 3
# Distro builds can omit OIDN. Requesting it makes Cycles fail after rendering.
scene.cycles.use_denoising = not preview and bool(getattr(_cycles, "with_openimagedenoise", False))
scene.render.use_persistent_data = True
scene.render.resolution_percentage = 100
scene.render.resolution_x = 512 if preview else 8192
scene.render.resolution_y = scene.render.resolution_x // 2
scene.render.image_settings.file_format = "JPEG"
scene.render.image_settings.quality = 95
scene.world = bpy.data.worlds.new("Sky")
scene.world.color = (0.65, 0.8, 1) if day else (0.018, 0.025, 0.08)
if not preview:
    prefs = bpy.context.preferences.addons["cycles"].preferences
    for backend in ["OPTIX", "CUDA", "HIP"]:
        try:
            prefs.compute_device_type = backend
        except TypeError:
            continue
        prefs.refresh_devices()
        if any(d.type == backend for d in prefs.devices):
            for d in prefs.devices:
                d.use = d.type == backend
            scene.cycles.device = "GPU"
            break
materials = {}


def material(color):
    if color not in materials:
        m = bpy.data.materials.new(color)
        m.use_nodes = True
        vals = [(v / 255) ** 2.2 for v in bytes.fromhex(color)] + [1.0]
        m.diffuse_color = vals
        bs = m.node_tree.nodes.get("Principled BSDF")
        bs.inputs["Base Color"].default_value = vals
        bs.inputs["Emission Color"].default_value = vals
        bs.inputs["Emission Strength"].default_value = 0.12 if day else 0.03
        materials[color] = m
    return materials[color]


# The plan looks forward along +Z. Blender uses +Y and exports that as glTF -Z.
def box(x, z, y, length, width, height, color, angle=0):
    if min(length, width, height) < 0.001:
        return
    bpy.ops.mesh.primitive_cube_add(size=1, location=(x, z, y), rotation=(0, 0, angle))
    obj = bpy.context.object
    obj.scale = (length, width, height)
    obj.data.materials.append(material(color))


def surface(room, h, color):
    poly = room["polygon"]
    if poly[0] == poly[-1]:
        poly = poly[:-1]
    mesh = bpy.data.meshes.new("slab")
    mesh.from_pydata([(x, z, h) for x, z in poly], [], [list(range(len(poly)))])
    obj = bpy.data.objects.new("slab", mesh)
    scene.collection.objects.link(obj)
    obj.data.materials.append(material(color))


def partition(item):
    x, z = item["a"]
    dx, dz = item["b"][0] - x, item["b"][1] - z
    length = math.hypot(dx, dz)
    angle = math.atan2(dz, dx)

    def piece(a, b, low, high, color=wall, trim=0.0):
        mid = (a + b) * 0.5 / length
        box(
            x + dx * mid,
            z + dz * mid,
            (low + high) * 0.5,
            b - a,
            item["thickness_m"] + trim,
            high - low,
            color,
            angle,
        )

    start = 0.0
    ops = (o for o in plan["openings"] if o["wall_id"] == item["id"])
    for op in sorted(ops, key=lambda o: o["offset_m"]):
        left = op["offset_m"]
        right = left + op["width_m"]
        low = op.get("sill_m") or 0.0
        top = min(ceiling, low + (op.get("height_m") or 2.1))
        piece(start, left, 0, ceiling)
        piece(start, left, 0, 0.1, wood, 0.02)
        piece(left, right, 0, low)
        piece(left, right, top, ceiling)
        for edge in [left, right]:
            piece(edge - 0.035, edge + 0.035, low, top, wood, 0.03)
        piece(left - 0.035, right + 0.035, top, top + 0.05, wood, 0.03)
        if op["kind"] == "window":
            piece(left, right, low - 0.04, low + 0.04, wood, 0.07)
        start = right
    piece(start, length, 0, ceiling)
    piece(start, length, 0, 0.1, wood, 0.02)


def furnish(room, cam):
    x, z = cam["x"], cam["z"]
    kind = (room.get("room_type") or "").lower()

    def fits(cx, cz, w, d):
        poly = room["polygon"]
        for xx in (cx - w / 2, cx + w / 2):
            for zz in (cz - d / 2, cz + d / 2):
                if (
                    not sum(
                        1
                        for (a, b), (c, e) in zip(poly, poly[1:] + poly[:1], strict=True)
                        if (b > zz) != (e > zz) and xx < a + (zz - b) * (c - a) / (e - b)
                    )
                    % 2
                ):
                    return False
        return True

    if fits(x, z, 2.2, 1.4):
        box(x, z, 0.006, 2.2, 1.4, 0.012, accent)
    side = x - 1.04
    white = "fff6e4"
    if "bed" in kind and fits(side, z, 1.45, 2.3):
        box(side, z, 0.2, 1.45, 2.25, 0.38, wood)
        box(side, z, 0.52, 1.42, 2.2, 0.26, white)
        box(side, z + 0.3, 0.68, 1.43, 1.55, 0.07, accent)
        box(side, z - 0.76, 0.73, 1.12, 0.42, 0.14, white)
    elif "kitchen" in kind and fits(x, z - 1.4, 2.6, 0.7):
        for i in range(4):
            box(x + (i - 1.5) * 0.65, z - 1.4, 0.45, 0.63, 0.65, 0.89, wood)
        box(x, z - 1.4, 0.91, 2.6, 0.7, 0.05, white)
    elif any(k in kind for k in ["living", "hall", "lounge"]) and fits(x, z - 1.35, 2.4, 0.88):
        box(x, z - 1.35, 0.24, 2.4, 0.88, 0.45, wood)
        box(x, z - 1.65, 0.66, 2.4, 0.24, 0.65, accent)
        for i in range(3):
            box(x + (i - 1) * 0.79, z - 1.28, 0.53, 0.78, 0.71, 0.18, accent)


def placed(item):
    # All dimensions below are fractions of the saved oriented footprint.
    angle = -math.radians(item["yaw_deg"])
    c, s = math.cos(angle), math.sin(angle)
    w, d, h = item["width_m"], item["depth_m"], item["height_m"]
    white = "fff6e4"

    def block(x, z, y, width, depth, height, color):
        box(
            item["x"] + c * x * w - s * z * d,
            item["z"] + s * x * w + c * z * d,
            y * h,
            width * w,
            depth * d,
            height * h,
            color,
            angle,
        )

    kind = item["kind"]
    if kind == "bed":
        block(0, 0, 0.23, 1, 1, 0.46, wood)
        block(0, 0, 0.62, 0.98, 0.98, 0.32, white)
        block(0, 0.13, 0.81, 0.99, 0.72, 0.06, accent)
        block(0, -0.35, 0.89, 0.8, 0.2, 0.22, white)
    elif kind in {"sofa", "chair"}:
        block(0, 0, 0.18, 1, 1, 0.36, wood)
        block(0, 0.1, 0.43, 1, 0.8, 0.14, accent)
        block(0, -0.4, 0.68, 1, 0.2, 0.64, accent)
        if kind == "sofa":
            for sign in (-1, 1):
                block(sign * 0.45, 0.1, 0.58, 0.1, 0.8, 0.16, accent)
    elif kind == "table":
        block(0, 0, 0.94, 1, 1, 0.12, wood)
        for x in (-0.4, 0.4):
            for z in (-0.4, 0.4):
                block(x, z, 0.44, 0.1, 0.1, 0.88, wood)
    else:
        block(0, 0, 0.47, 0.98, 0.98, 0.94, wood)
        block(0, 0, 0.97, 1, 1, 0.06, white if kind == "counter" else wood)
        for x in (-0.05, 0.05):
            block(x, 0.495, 0.55, 0.02, 0.01, 0.18, accent)


for item in plan.get("furniture") or []:
    placed(item)
for part in plan["walls"]:
    partition(part)
for room, cam in zip(plan["rooms"], cameras, strict=True):
    surface(room, 0, floor)
    if plan.get("furniture") is None:
        furnish(room, cam)
    bpy.ops.object.light_add(type="AREA", location=(cam["x"], cam["z"], ceiling - 0.08))
    light = bpy.context.object.data
    light.energy = 210 if day else 140
    light.size = 1.6
    light.color = (1, 0.95, 0.88) if day else (1, 0.61, 0.29)
if day:
    bpy.ops.object.light_add(
        type="SUN", rotation=(0.6, 0, math.radians(plan.get("north_deg") or 0))
    )
    bpy.context.object.data.energy = 2
# Omit ceilings in the cutaway model. Render panoramas with ceilings in place.
bpy.ops.export_scene.gltf(
    filepath=str(root / "geometry.glb"),
    export_format="GLB",
    export_draco_mesh_compression_enable=False,
)
for room in plan["rooms"]:
    surface(room, ceiling, wall)
bpy.ops.object.camera_add()
cam = scene.camera = bpy.context.object
cam.rotation_euler = (math.pi / 2, 0, 0)
cam.data.type = "PANO"
if hasattr(cam.data, "panorama_type"):
    cam.data.panorama_type = "EQUIRECTANGULAR"
else:
    cam.data.cycles.panorama_type = "EQUIRECTANGULAR"
scene.use_nodes = True
scene.view_layers[0].use_pass_z = True
tree = scene.node_tree
scale = tree.nodes.new("CompositorNodeMath")
scale.operation = "DIVIDE"
scale.inputs[1].default_value = 65.535
depth = tree.nodes.new("CompositorNodeOutputFile")
depth.base_path = str(root)
depth.format.file_format = "PNG"
depth.format.color_mode = "BW"
depth.format.color_depth = "16"
depth.save_as_render = False
tree.links.new(tree.nodes.get("Render Layers").outputs["Depth"], scale.inputs[0])
valid = tree.nodes.new("CompositorNodeMath")
valid.operation = "LESS_THAN"
valid.inputs[1].default_value = 1
mask = tree.nodes.new("CompositorNodeMath")
mask.operation = "MULTIPLY"
tree.links.new(scale.outputs[0], valid.inputs[0])
tree.links.new(valid.outputs[0], mask.inputs[0])
tree.links.new(scale.outputs[0], mask.inputs[1])
tree.links.new(mask.outputs[0], depth.inputs[0])
for i, c in enumerate(cameras):
    cam.location = (c["x"], c["z"], 1.5)
    depth.file_slots[0].path = f"range-{i}-"
    scene.render.filepath = str(root / f"room-{i}.jpg")
    bpy.ops.render.render(write_still=True)
    (root / f"range-{i}-0001.png").rename(root / f"depth-{i}.png")
