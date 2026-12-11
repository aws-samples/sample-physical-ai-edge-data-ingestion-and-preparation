"""Re-render recorded episodes: replay their joint commands and record the camera again.

Runs headless inside the Isaac Sim container (the teleop app must be stopped):
    /isaac-sim/python.sh /pai-sim/sim/replay_episodes.py IN.mcap [IN2.mcap ...] --out DIR
    /isaac-sim/python.sh /pai-sim/sim/replay_episodes.py IN.mcap --out DIR --camera-check   # one test frame

Used to fix episodes whose camera images were wrong. For each input episode:
  1. Pass 1 (dry): replay the commanded joint targets with the brick out of the
     way, and find where the gripper tip was when it closed near the table.
     That is where the brick was (its start pose was not recorded).
  2. Pass 2: put the brick there, replay again, and write a new episode with the
     replayed joint positions/velocities, the original commands, and new camera
     frames. Metadata is kept, plus "replayed_from", "brick_start" and
     "replay_grasp_found".
A preview PNG (middle frame) is saved next to each output for checking.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
USD_DIR = Path(os.environ.get("PAI_USD_DIR", "/pai-sim/usd"))
ROBOT_DIR = Path(os.environ.get("PAI_ROBOT_DIR", "/pai-sim/robot"))
sys.path.insert(0, str(HERE))
sys.path.append(str(USD_DIR / "pydeps"))

parser = argparse.ArgumentParser()
parser.add_argument("episodes", nargs="+", type=Path)
parser.add_argument("--out", type=Path, required=True)
parser.add_argument("--camera-check", action="store_true", help="only render one frame of the home pose and exit")
parser.add_argument("--settle-frames", type=int, default=30)
parser.add_argument("--reconstruct", action="store_true",
                    help="replay the recorded actual joint positions exactly and carry the brick with the "
                         "gripper between the recorded grasp and release (no grasp physics)")
parser.add_argument("--grip-offset", type=float, nargs=3, default=[0.0, 0.0, 0.0],
                    help="brick centre relative to gripper_frame_link, in that link's frame (m)")
args, _ = parser.parse_known_args()

from isaacsim import SimulationApp  # noqa: E402

app = SimulationApp({"headless": True, "renderer": "RaytracedLighting", "width": 640, "height": 480})

import numpy as np  # noqa: E402
import omni.timeline  # noqa: E402
import omni.usd  # noqa: E402
from isaacsim.core.experimental.utils.app import enable_extension  # noqa: E402

enable_extension("isaacsim.asset.importer.urdf")
enable_extension("isaacsim.sensors.experimental.rtx")
app.update()

from mcap.reader import make_reader  # noqa: E402
from PIL import Image  # noqa: E402

import scene as scene_mod  # noqa: E402
import teleop as teleop_mod  # noqa: E402
from isaacsim.core.experimental.prims import Articulation, RigidPrim  # noqa: E402
from mcap_episode_writer import EpisodeWriter  # noqa: E402

FPS = 30
UPDATES_PER_SAMPLE = 2          # 60 Hz rendering/physics, 30 Hz samples
PARKED = (0.0, 0.6, scene_mod.BRICK_SIZE / 2 + 0.001)  # far outside the reach and camera view


def log(msg: str) -> None:
    print(f"[replay] {msg}", flush=True)


def read_episode(path: Path) -> tuple[np.ndarray, dict]:
    return read_episode_full(path)[2], read_episode_full(path)[3]


def read_episode_full(path: Path):
    """(actual positions, velocities, commands, metadata) as recorded."""
    pos, vel, cmd, meta = [], [], [], {}
    topics = ["/observations/joint_positions", "/observations/joint_velocities",
              "/actions/joint_commands", "/episode/metadata"]
    with open(path, "rb") as f:
        for _s, ch, msg in make_reader(f).iter_messages(topics=topics):
            d = json.loads(msg.data)
            if ch.topic.endswith("joint_positions"):
                pos.append(d["positions"])
            elif ch.topic.endswith("joint_velocities"):
                vel.append(d["velocities"])
            elif ch.topic.endswith("joint_commands"):
                cmd.append(d["commanded_positions"])
            else:
                meta.update(d)
    for k in ("status", "num_frames", "duration_s"):
        meta.pop(k, None)
    n = min(len(pos), len(vel), len(cmd))
    return (np.asarray(pos[:n], float), np.asarray(vel[:n], float), np.asarray(cmd[:n], float), meta)


def quat_to_mat(q):
    w, x, y, z = q
    return np.array([[1 - 2 * (y * y + z * z), 2 * (x * y - w * z), 2 * (x * z + w * y)],
                     [2 * (x * y + w * z), 1 - 2 * (x * x + z * z), 2 * (y * z - w * x)],
                     [2 * (x * z - w * y), 2 * (y * z + w * x), 1 - 2 * (x * x + y * y)]])


def grasp_intervals(grip: np.ndarray) -> list[tuple[int, int]]:
    """Frames where the gripper is held closed: from the end of a closing move to
    the start of the next opening move (recorded actual gripper angle)."""
    smooth = np.convolve(grip, np.ones(5) / 5, mode="same")
    d = np.diff(smooth, prepend=smooth[0])
    moving = np.where(d < -0.003, -1, np.where(d > 0.003, 1, 0))
    out, start, last = [], None, 0
    for i, m in enumerate(moving):
        if m == -1:
            last = -1
        elif m == 1:
            if start is not None:
                out.append((start, i)); start = None
            last = 1
        elif last == -1 and start is None:
            start = i
    if start is not None:
        out.append((start, len(grip) - 1))
    return [(a, b) for a, b in out if b - a >= 15]  # held at least 0.5 s


scn = scene_mod.build(ROBOT_DIR, USD_DIR, 20.0, 1.0)
stage = omni.usd.get_context().get_stage()
log(f"camera at {scene_mod.camera_world_pose(stage)}")
timeline = omni.timeline.get_timeline_interface()
timeline.play()
app.update()

robot = Articulation(scn.robot_root)
dof_names = list(robot.dof_names)
dof_idx = [dof_names.index(n) for n in teleop_mod.JOINT_NAMES]
tip_path = next(str(p.GetPath()) for p in stage.Traverse()
                if str(p.GetPath()).startswith(scene_mod.ROBOT_PATH) and p.GetName() == "gripper_frame_link")
tip = RigidPrim(tip_path)
args.out.mkdir(parents=True, exist_ok=True)


def jpeg() -> bytes | None:
    data, _ = scn.camera_sensor.get_data("rgb")
    if data is None:
        return None
    rgb = data.numpy()
    if rgb.ndim != 3 or rgb.shape[0] == 0:
        return None
    buf = io.BytesIO()
    Image.fromarray(rgb[:, :, :3].astype(np.uint8)).save(buf, "JPEG", quality=90)
    return buf.getvalue()


def reset(brick_at) -> None:
    robot.set_dof_positions(np.zeros((1, len(dof_names))))
    robot.set_dof_position_targets(np.zeros((1, len(dof_names))))
    scene_mod.move_brick(scn.brick, brick_at)
    for _ in range(args.settle_frames):
        app.update()


def step(cmd) -> None:
    robot.set_dof_position_targets(np.asarray([cmd]), dof_indices=dof_idx)
    for _ in range(UPDATES_PER_SAMPLE):
        app.update()


if args.camera_check:
    reset(scene_mod.random_brick_position(__import__("random").Random(1)))
    frame = None
    for _ in range(30):
        app.update()
        frame = jpeg() or frame
    out = args.out / "camera_check.png"
    Image.open(io.BytesIO(frame)).save(out)
    log(f"wrote {out}")
    app.close()
    sys.exit(0)

def mat_to_quat(m):
    w = np.sqrt(max(1e-12, 1 + m[0, 0] + m[1, 1] + m[2, 2])) / 2
    return np.array([w, (m[2, 1] - m[1, 2]) / (4 * w), (m[0, 2] - m[2, 0]) / (4 * w), (m[1, 0] - m[0, 1]) / (4 * w)])


def place_brick_usd(position, quat_wxyz) -> None:
    """Move the (kinematic) brick by writing its USD transform: the physics wrapper's
    set_world_poses is ignored for kinematic bodies, so the rendered brick never moved."""
    from pxr import Gf, UsdGeom
    ops = {op.GetOpType(): op for op in UsdGeom.Xformable(stage.GetPrimAtPath(scene_mod.BRICK_PATH)).GetOrderedXformOps()}
    ops[UsdGeom.XformOp.TypeTranslate].Set(Gf.Vec3d(*[float(v) for v in position]))
    w, x, y, z = [float(v) for v in quat_wxyz]
    ops[UsdGeom.XformOp.TypeOrient].Set(Gf.Quatf(w, x, y, z))


def set_pose_kinematic(q) -> None:
    robot.set_dof_positions(np.asarray([q]), dof_indices=dof_idx)
    robot.set_dof_position_targets(np.asarray([q]), dof_indices=dof_idx)


def reconstruct(path: Path) -> dict:
    from pxr import UsdPhysics
    pos, vel, cmd, meta = read_episode_full(path)
    log(f"{path.name}: {len(pos)} samples (reconstruct)")
    UsdPhysics.RigidBodyAPI(stage.GetPrimAtPath(scene_mod.BRICK_PATH)).GetKinematicEnabledAttr().Set(True)
    reset(PARKED)

    # Pass 1: arm only, collect the gripper tip pose for every frame.
    tips = []
    for q in pos:
        set_pose_kinematic(q)
        for _ in range(UPDATES_PER_SAMPLE):
            app.update()
        p, o = tip.get_world_poses()
        tips.append((p.numpy()[0].copy(), quat_to_mat(o.numpy()[0])))

    grip = pos[:, teleop_mod.JOINT_NAMES.index("gripper")]
    candidates = [(a, b) for a, b in grasp_intervals(grip) if tips[a][0][2] < 0.08]
    off = np.asarray(args.grip_offset)
    brick_half = scene_mod.BRICK_SIZE / 2
    if candidates:
        # The carry is the grasp whose release point is closest to the bowl.
        bowl = np.asarray(scene_mod.BOWL_CENTER)
        a, b = min(candidates, key=lambda ab: np.linalg.norm(tips[ab[1]][0][:2] - bowl))
        p_g, r_g = tips[a]
        start = p_g + r_g @ off
        start[2] = brick_half + 0.001
        rel = r_g.T @ (start - p_g)  # brick centre in the tip frame at grasp time
    else:
        a = b = None
        start = np.array(PARKED)
    # Brick trajectory: rest -> carried with the tip -> drop to the surface below.
    traj, last = [], (start, np.eye(3))
    for i in range(len(pos)):
        if a is not None and a <= i <= b:
            p, r = tips[i]
            last = (p + r @ rel, r @ r_g.T)
        elif a is not None and i > b:
            x, y = last[0][0], last[0][1]
            # Released over the bowl including its rim: a real brick falls inside.
            outer = scene_mod.BOWL_INNER / 2 + scene_mod.BOWL_WALL[0] + 0.01
            inner = scene_mod.BOWL_INNER / 2 - brick_half - 0.002
            bx, by = scene_mod.BOWL_CENTER
            over_bowl = abs(x - bx) < outer and abs(y - by) < outer
            if over_bowl:
                x = float(np.clip(x, bx - inner, bx + inner)); y = float(np.clip(y, by - inner, by + inner))
            floor = brick_half + (0.004 if over_bowl else 0.0) + 0.001
            z = max(floor, last[0][2] - 0.03)  # ~0.9 m/s fall
            last = (np.array([x, y, z]), np.eye(3) if z <= floor + 1e-6 else last[1])
        traj.append(last)

    # Pass 2: render.
    reset(start.tolist())
    place_brick_usd(start, [1.0, 0.0, 0.0, 0.0])
    out_path = args.out / path.name
    meta.update({"replayed_from": path.name, "brick_reconstructed": True,
                 "brick_start": [round(float(v), 4) for v in start],
                 "grasp_frames": [a, b] if a is not None else None})
    with EpisodeWriter(out_path, fps=FPS, metadata=meta) as w:
        for i, q in enumerate(pos):
            set_pose_kinematic(q)
            bp, br = traj[i]
            place_brick_usd(bp, mat_to_quat(br))
            for _ in range(UPDATES_PER_SAMPLE):
                app.update()
            frame = jpeg()
            if frame is None:
                continue
            w.add_sample(q.tolist(), vel[i].tolist(), cmd[i].tolist(), frame)
            if a is not None and i in (a + (b - a) // 2, b + 20):
                Image.open(io.BytesIO(frame)).save(out_path.with_suffix(".carry.png" if i < b else ".after.png"))
    from pxr import UsdGeom as _G
    end = np.asarray(_G.Xformable(stage.GetPrimAtPath(scene_mod.BRICK_PATH)).ComputeLocalToWorldTransform(0).ExtractTranslation())  # as rendered
    in_bowl = (abs(end[0] - scene_mod.BOWL_CENTER[0]) < scene_mod.BOWL_INNER / 2
               and abs(end[1] - scene_mod.BOWL_CENTER[1]) < scene_mod.BOWL_INNER / 2)
    log(f"  grasp frames {a}-{b}; brick ends at {np.round(end, 3)} ({'IN BOWL' if in_bowl else 'not in bowl'})")
    return {"episode": path.name, "samples": w.num_samples, "grasp_frames": [a, b],
            "brick_start": [round(float(v), 4) for v in start], "brick_end": [round(float(v), 4) for v in end],
            "brick_in_bowl": bool(in_bowl)}


summary = []
for path in (args.episodes if not args.reconstruct else []):
    commands, meta = read_episode(path)
    log(f"{path.name}: {len(commands)} samples")
    grip = commands[:, teleop_mod.JOINT_NAMES.index("gripper")]

    # Pass 1: where was the tip when the gripper started closing near the table?
    reset(PARKED)
    open_level = grip.max()
    grasp_xy, best = None, None
    for i, cmd in enumerate(commands):
        step(cmd)
        if i == 0:
            continue
        closing = grip[i] < grip[i - 1] and grip[i - 1] > 0.5 * open_level
        if closing:
            p = tip.get_world_poses()[0].numpy()[0]
            if p[2] < 0.08 and (best is None or p[2] < best):
                best, grasp_xy = p[2], (float(p[0]), float(p[1]))
    found = grasp_xy is not None
    brick_start = (*grasp_xy, scene_mod.BRICK_SIZE / 2 + 0.001) if found else PARKED
    log(f"  grasp {'at ' + str(np.round(brick_start, 3)) if found else 'not found; brick parked'}")

    # Pass 2: replay with the brick in place and record.
    reset(brick_start)
    out_path = args.out / path.name
    meta.update({"replayed_from": path.name, "brick_start": [round(v, 4) for v in brick_start],
                 "replay_grasp_found": found})
    with EpisodeWriter(out_path, fps=FPS, metadata=meta) as w:
        for i, cmd in enumerate(commands):
            step(cmd)
            frame = jpeg()
            if frame is None:
                continue
            pos = robot.get_dof_positions().numpy()[0, dof_idx]
            vel = robot.get_dof_velocities().numpy()[0, dof_idx]
            w.add_sample(pos.tolist(), vel.tolist(), list(cmd), frame)
            if i == len(commands) // 2:
                Image.open(io.BytesIO(frame)).save(out_path.with_suffix(".mid.png"))
    final = scene_mod.brick_position(scn.brick)
    in_bowl = (abs(final[0] - scene_mod.BOWL_CENTER[0]) < scene_mod.BOWL_INNER / 2
               and abs(final[1] - scene_mod.BOWL_CENTER[1]) < scene_mod.BOWL_INNER / 2)
    summary.append({"episode": path.name, "samples": w.num_samples, "grasp_found": found,
                    "brick_start": brick_start, "brick_end": final, "brick_in_bowl": in_bowl})
    log(f"  wrote {out_path.name}; brick ends at {final} ({'IN BOWL' if in_bowl else 'not in bowl'})")

if args.reconstruct:
    summary = [reconstruct(p) for p in args.episodes]
(args.out / "replay_summary.json").write_text(json.dumps(summary, indent=2))
log("done")
app.close()
