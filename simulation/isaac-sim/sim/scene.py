"""Build the B.2 scene in Isaac Sim 6.2: SO-101 on a table, a red brick, a bowl and a top camera.

Import this only after ``SimulationApp`` has started (Isaac Sim modules are
loaded by the app). Geometry is authored with plain USD/PhysX schemas so it does
not depend on higher-level helpers that change between releases.

Coordinates (metres, Z up): the robot base is at the origin and the arm points
along +X at its home pose. From the URDF, the gripper reaches table height
between about 0.10 and 0.40 m from the base, within +-90 deg of +X.
"""

from __future__ import annotations

import json
import random
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from pxr import Gf, UsdGeom, UsdPhysics, UsdShade

ROBOT_PATH = "/World/so101"
BRICK_PATH = "/World/brick"
BOWL_PATH = "/World/bowl"
CAMERA_PATH = "/World/top_camera"

TABLE_SIZE = (0.9, 0.8, 0.04)        # x, y, thickness; top surface at z = 0
TABLE_CENTER_XY = (0.18, 0.0)
BRICK_SIZE = 0.025                   # 2.5 cm cube; the SO-101 jaw opens ~4 cm
BRICK_MASS = 0.015
BRICK_X_RANGE = (0.17, 0.27)         # randomized start area, in front of the arm
BRICK_Y_RANGE = (-0.02, 0.12)
BOWL_CENTER = (0.22, -0.14)
BOWL_INNER = 0.09                    # square bowl/bin: inner width
BOWL_WALL = (0.006, 0.03)            # wall thickness, height
CAMERA_POS = (0.22, -0.03, 0.62)     # straight down over the work area; sees about x -0.08..0.52, y -0.43..0.37
CAMERA_RES = (480, 640)              # (height, width), what the converter expects
CAMERA_FOCAL_MM = 16.0


@dataclass
class Scene:
    robot_root: str        # prim path that carries ArticulationRootAPI
    camera_sensor: object  # isaacsim.sensors.experimental.rtx.CameraSensor
    brick: object          # isaacsim.core.experimental.prims.RigidPrim


# --------------------------------------------------------------- robot import
def import_robot_usd(urdf_path: Path, usd_dir: Path, stiffness: float, damping: float) -> str:
    """Convert the URDF to USD once and cache the result under ``usd_dir``."""
    usd_dir.mkdir(parents=True, exist_ok=True)
    marker = usd_dir / "so101_import.json"
    settings = {"urdf": str(urdf_path), "stiffness": stiffness, "damping": damping, "version": 2}
    if marker.exists():
        cached = json.loads(marker.read_text())
        if cached.get("settings") == settings and Path(cached["usd"]).exists():
            print(f"[pai-sim] using cached robot USD {cached['usd']}", flush=True)
            return cached["usd"]

    from isaacsim.asset.importer.urdf import URDFImporter, URDFImporterConfig

    print(f"[pai-sim] importing {urdf_path} (first start only)", flush=True)
    config = URDFImporterConfig(
        urdf_path=str(urdf_path),
        usd_path=str(usd_dir),
        fix_base=True,                         # bolted to the table
        merge_fixed_joints=False,
        collision_from_visuals=False,          # the URDF has its own collision meshes
        collision_type="Convex Decomposition", # keeps the gap between the jaws open
        allow_self_collision=False,
        joint_drive_type="force",
        joint_target_type="position",
        override_joint_stiffness=stiffness,
        override_joint_damping=damping,
    )
    usd_path = URDFImporter(config).import_urdf()
    marker.write_text(json.dumps({"settings": settings, "usd": usd_path}))
    return usd_path


GRIPPER_STIFFNESS_FACTOR = 4.0  # the jaws must squeeze the brick, not just reach a position


def _stiffen_gripper(stage, stiffness: float, damping: float) -> None:
    for prim in stage.Traverse():
        if prim.GetName() == "gripper" and prim.IsA(UsdPhysics.RevoluteJoint):
            drive = UsdPhysics.DriveAPI.Apply(prim, "angular")
            drive.CreateStiffnessAttr().Set(stiffness)
            drive.CreateDampingAttr().Set(damping)
            drive.CreateMaxForceAttr().Set(10.0)
            print(f"[pai-sim] gripper drive stiffness {stiffness}", flush=True)
            return
    print("[pai-sim] gripper joint not found; grasp not stiffened", flush=True)


def _find_articulation_root(stage, under: str) -> str:
    for prim in stage.Traverse():
        path = str(prim.GetPath())
        if path.startswith(under) and prim.HasAPI(UsdPhysics.ArticulationRootAPI):
            return path
    raise RuntimeError(f"No ArticulationRootAPI found under {under}")


# --------------------------------------------------------------- geometry helpers
def _physics_material(stage, path: str, static: float, dynamic: float) -> UsdShade.Material:
    material = UsdShade.Material.Define(stage, path)
    api = UsdPhysics.MaterialAPI.Apply(material.GetPrim())
    api.CreateStaticFrictionAttr(static)
    api.CreateDynamicFrictionAttr(dynamic)
    api.CreateRestitutionAttr(0.0)
    return material


def _box(stage, path: str, center, size, color, material=None, rigid_mass: float | None = None):
    cube = UsdGeom.Cube.Define(stage, path)
    cube.CreateSizeAttr(1.0)
    cube.CreateDisplayColorAttr([Gf.Vec3f(*color)])
    xf = UsdGeom.Xformable(cube)
    xf.ClearXformOpOrder()
    xf.AddTranslateOp().Set(Gf.Vec3d(*center))
    xf.AddOrientOp().Set(Gf.Quatf(1.0, 0.0, 0.0, 0.0))
    xf.AddScaleOp().Set(Gf.Vec3f(*size))
    prim = cube.GetPrim()
    UsdPhysics.CollisionAPI.Apply(prim)
    if rigid_mass is not None:
        UsdPhysics.RigidBodyAPI.Apply(prim)
        UsdPhysics.MassAPI.Apply(prim).CreateMassAttr(rigid_mass)
    if material is not None:
        UsdShade.MaterialBindingAPI.Apply(prim).Bind(
            material, UsdShade.Tokens.weakerThanDescendants, "physics")
    return prim


def random_brick_position(rng: random.Random) -> tuple[float, float, float]:
    return (rng.uniform(*BRICK_X_RANGE), rng.uniform(*BRICK_Y_RANGE), BRICK_SIZE / 2 + 0.001)


# --------------------------------------------------------------- build
def camera_world_pose(stage) -> tuple[list[float], list[float]]:
    """(position, viewing direction) of the top camera in world coordinates."""
    m = UsdGeom.Xformable(stage.GetPrimAtPath(CAMERA_PATH)).ComputeLocalToWorldTransform(0)
    pos = m.ExtractTranslation()
    look = m.TransformDir(Gf.Vec3d(0, 0, -1))
    return [round(v, 3) for v in pos], [round(v, 3) for v in look]


def brick_position(brick) -> list[float]:
    pos, _ = brick.get_world_poses()
    return [round(float(v), 4) for v in pos.numpy()[0]]


def build(robot_dir: Path, usd_dir: Path, stiffness: float, damping: float, seed: int | None = None) -> Scene:
    import isaacsim.core.experimental.utils.stage as stage_utils
    import omni.usd
    from isaacsim.core.experimental.prims import RigidPrim
    from isaacsim.sensors.experimental.rtx import CameraSensor, RtxCamera

    robot_usd = import_robot_usd(robot_dir / "so101_new_calib.urdf", usd_dir, stiffness, damping)

    stage_utils.create_new_stage(template="sunlight")
    stage = omni.usd.get_context().get_stage()
    UsdGeom.SetStageUpAxis(stage, UsdGeom.Tokens.z)
    UsdGeom.SetStageMetersPerUnit(stage, 1.0)
    UsdGeom.Xform.Define(stage, "/World")

    if not any(p.IsA(UsdPhysics.Scene) for p in stage.Traverse()):
        physics = UsdPhysics.Scene.Define(stage, "/World/physicsScene")
        physics.CreateGravityDirectionAttr(Gf.Vec3f(0.0, 0.0, -1.0))
        physics.CreateGravityMagnitudeAttr(9.81)

    grippy = _physics_material(stage, "/World/Looks/grippy", 1.6, 1.4)
    table_mat = _physics_material(stage, "/World/Looks/table", 0.6, 0.5)

    # Table: top surface at z = 0, which is where the robot base sits.
    tx, ty = TABLE_CENTER_XY
    _box(stage, "/World/table", (tx, ty, -TABLE_SIZE[2] / 2), TABLE_SIZE, (0.55, 0.42, 0.30), table_mat)

    # Bowl: a shallow square bin made of a base and four walls (static).
    bx, by = BOWL_CENTER
    t, h = BOWL_WALL
    w = BOWL_INNER
    UsdGeom.Xform.Define(stage, BOWL_PATH)
    blue = (0.15, 0.35, 0.80)
    _box(stage, f"{BOWL_PATH}/base", (bx, by, 0.002), (w + 2 * t, w + 2 * t, 0.004), blue, table_mat)
    for name, c, s in [
        ("wall_px", (bx + (w + t) / 2, by, h / 2), (t, w + 2 * t, h)),
        ("wall_nx", (bx - (w + t) / 2, by, h / 2), (t, w + 2 * t, h)),
        ("wall_py", (bx, by + (w + t) / 2, h / 2), (w, t, h)),
        ("wall_ny", (bx, by - (w + t) / 2, h / 2), (w, t, h)),
    ]:
        _box(stage, f"{BOWL_PATH}/{name}", c, s, blue, table_mat)

    # Brick: small dynamic cube.
    rng = random.Random(seed)  # nosec B311  (brick placement, not security related)
    _box(stage, BRICK_PATH, random_brick_position(rng), (BRICK_SIZE,) * 3, (0.85, 0.10, 0.10),
         grippy, rigid_mass=BRICK_MASS)

    # Robot.
    # The importer puts physics in a "Physics" variant set with no default
    # selection; pick the PhysX variant or the robot has no joints/drives.
    stage_utils.add_reference_to_stage(usd_path=robot_usd, path=ROBOT_PATH, variants=[("Physics", "physx")])
    while stage_utils.is_stage_loading():
        import omni.kit.app
        omni.kit.app.get_app().update()
    robot_root = _find_articulation_root(stage, ROBOT_PATH)
    _stiffen_gripper(stage, stiffness * GRIPPER_STIFFNESS_FACTOR, damping * 2)

    # Top camera, looking straight down. The pose is authored in plain USD (a USD
    # camera looks along its local -Z with +Y up), then wrapped by RtxCamera
    # without pose arguments: RtxCamera's own pose arguments use different
    # frame conventions and put the camera in the wrong place.
    # Rotation -90 deg about Z makes image "up" = world +X, so the robot base is
    # at the bottom of the image and the arm reaches up into the frame.
    usd_cam = UsdGeom.Camera.Define(stage, CAMERA_PATH)
    cam_xf = UsdGeom.Xformable(usd_cam)
    cam_xf.ClearXformOpOrder()
    cam_xf.AddTranslateOp().Set(Gf.Vec3d(*CAMERA_POS))
    cam_xf.AddRotateXYZOp().Set(Gf.Vec3f(0.0, 0.0, -90.0))
    cam = RtxCamera(CAMERA_PATH, tick_rate=30.0, reset_xform_op_properties=False)
    # Lens set directly in USD (the wrapper's setters use other units). Only the
    # focal/aperture ratio matters for the field of view: 16 / 20.955 -> ~66 deg.
    usd_cam.GetFocalLengthAttr().Set(CAMERA_FOCAL_MM)
    usd_cam.GetHorizontalApertureAttr().Set(20.955)
    usd_cam.GetVerticalApertureAttr().Set(20.955 * CAMERA_RES[0] / CAMERA_RES[1])
    usd_cam.GetClippingRangeAttr().Set(Gf.Vec2f(0.01, 10.0))
    print(f"[pai-sim] camera lens: focal {usd_cam.GetFocalLengthAttr().Get()}, "
          f"aperture {usd_cam.GetHorizontalApertureAttr().Get()} x {usd_cam.GetVerticalApertureAttr().Get()}", flush=True)
    sensor = CameraSensor(cam, resolution=CAMERA_RES, annotators=["rgb"])

    # Clicking the viewport (to give it keyboard focus) would otherwise select
    # objects, and Isaac Sim's W/E/R/F shortcuts would then move them.
    try:
        omni.usd.get_context().set_pickable("/World", False)
    except Exception as exc:
        print(f"[pai-sim] could not make the scene unselectable ({exc})", flush=True)

    _set_viewport_view()
    return Scene(robot_root=robot_root, camera_sensor=sensor, brick=RigidPrim(BRICK_PATH))


def _set_viewport_view() -> None:
    """Point the streamed viewport at the arm from the front-left (best effort)."""
    try:
        from isaacsim.core.utils.viewports import set_camera_view
        set_camera_view(eye=[0.75, 0.55, 0.45], target=[0.18, -0.02, 0.05], camera_prim_path="/OmniverseKit_Persp")
    except Exception as exc:  # helper moved between releases; not essential
        print(f"[pai-sim] could not set the viewport camera ({exc}); use the mouse to orbit", flush=True)


def move_brick(brick, position) -> None:
    brick.set_world_poses(positions=np.array([position]), orientations=np.array([[1.0, 0.0, 0.0, 0.0]]))
    try:
        brick.set_velocities(linear_velocities=np.zeros((1, 3)), angular_velocities=np.zeros((1, 3)))
    except Exception:  # nosec B110  (older Isaac Sim builds lack set_velocities)
        pass


__all__ = ["Scene", "build", "move_brick", "random_brick_position", "ROBOT_PATH"]
