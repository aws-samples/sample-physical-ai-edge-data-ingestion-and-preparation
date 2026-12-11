"""SO-101 keyboard teleoperation and episode recording in Isaac Sim 6.2.

Runs inside the Isaac Sim container (started by start-sim.sh):
    /isaac-sim/python.sh /pai-sim/sim/so101_teleop.py

Streams the UI over WebRTC to the web viewer. Keys pressed in the browser move
the arm (see teleop.py). Enter starts/stops recording; each episode is written
to $PAI_EPISODE_DIR as an .mcap file the Part C converter can read.

Environment:
    PAI_ROBOT_DIR    folder with so101_new_calib.urdf and assets/ (read-only)
    PAI_USD_DIR      writable cache for the converted robot USD and Python deps
    PAI_EPISODE_DIR  where episodes are written
    PAI_TASK         task description stored with each episode
    PAI_STIFFNESS / PAI_DAMPING   joint drive gains (default 20 / 1)
    ISAACSIM_HOST, ISAACSIM_SIGNAL_PORT, ISAACSIM_STREAM_PORT   livestream settings
"""

from __future__ import annotations

import io
import os
import subprocess  # nosec B404  # used once, with a fixed argument list
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROBOT_DIR = Path(os.environ.get("PAI_ROBOT_DIR", "/pai-sim/robot"))
USD_DIR = Path(os.environ.get("PAI_USD_DIR", "/pai-sim/usd"))
EPISODE_DIR = Path(os.environ.get("PAI_EPISODE_DIR", "/pai-sim/episodes"))
TASK = os.environ.get("PAI_TASK", "put the red brick in the bowl")
STIFFNESS = float(os.environ.get("PAI_STIFFNESS", "20"))
DAMPING = float(os.environ.get("PAI_DAMPING", "1"))
FPS = 30
MAX_EPISODE_S = 60
READY_FLAG = Path("/tmp/pai-sim-ready")  # nosec B108


def log(msg: str) -> None:
    print(f"[pai-sim] {msg}", flush=True)


# ------------------------------------------------------------------ Python deps
# mcap (and its lz4 / zstandard dependencies) is not part of Isaac Sim's Python.
# Install it once into the writable cache, and put that folder LAST on the path
# so Isaac Sim's own bundled packages (Pillow, numpy, ...) always win.
DEPS_DIR = USD_DIR / "pydeps"
sys.path.insert(0, str(HERE))
sys.path.append(str(DEPS_DIR))
try:
    import mcap.writer  # noqa: F401
    import defusedxml  # noqa: F401
except ImportError:
    log(f"installing mcap and defusedxml into {DEPS_DIR}")
    DEPS_DIR.mkdir(parents=True, exist_ok=True)
    python = sys.executable if "python" in Path(sys.executable).name else "/isaac-sim/python.sh"
    # Fixed argument list, no shell; `python` is this interpreter or Isaac Sim's own python.sh.
    subprocess.check_call([python, "-m", "pip", "install", "--quiet", "--no-warn-conflicts",  # nosec B603  # nosemgrep: dangerous-subprocess-use-audit
                           "--target", str(DEPS_DIR), "mcap==1.1.1", "defusedxml==0.7.1"])
    import importlib
    importlib.invalidate_caches()
    import mcap.writer  # noqa: F401
    import defusedxml  # noqa: F401

# ------------------------------------------------------------------ start Isaac Sim
READY_FLAG.unlink(missing_ok=True)
from isaacsim import SimulationApp  # noqa: E402

simulation_app = SimulationApp({
    "width": 1280,
    "height": 720,
    "window_width": 1600,
    "window_height": 900,
    "headless": True,
    "hide_ui": False,        # stream the full UI so the status panel is visible
    "renderer": "RaytracedLighting",
})

import carb  # noqa: E402
import carb.input  # noqa: E402
import numpy as np  # noqa: E402
import omni.appwindow  # noqa: E402
import omni.timeline  # noqa: E402
import omni.ui as ui  # noqa: E402
import omni.usd  # noqa: E402
from isaacsim.core.experimental.utils.app import enable_extension  # noqa: E402
from PIL import Image  # noqa: E402

settings = carb.settings.get_settings()
host = os.environ.get("ISAACSIM_HOST", "127.0.0.1")
settings.set("/exts/omni.kit.livestream.app/primaryStream/publicIp", host)
settings.set("/exts/omni.kit.livestream.app/primaryStream/signalPort", int(os.environ.get("ISAACSIM_SIGNAL_PORT", "49100")))
settings.set("/exts/omni.kit.livestream.app/primaryStream/streamPort", int(os.environ.get("ISAACSIM_STREAM_PORT", "47998")))
settings.set("/app/window/drawMouse", True)
settings.set("/app/runLoops/main/rateLimitEnabled", True)
settings.set("/app/runLoops/main/rateLimitFrequency", 60)
enable_extension("omni.kit.livestream.app")
enable_extension("isaacsim.asset.importer.urdf")
enable_extension("isaacsim.sensors.experimental.rtx")
simulation_app.update()
log(f"livestream enabled for {host}")

import scene as scene_mod  # noqa: E402
import teleop as teleop_mod  # noqa: E402
from isaacsim.core.experimental.prims import Articulation  # noqa: E402
from mcap_episode_writer import EpisodeWriter  # noqa: E402

limits = teleop_mod.read_joint_limits(ROBOT_DIR / "so101_new_calib.urdf")
scn = scene_mod.build(ROBOT_DIR, USD_DIR, STIFFNESS, DAMPING)
log(f"scene ready; articulation root {scn.robot_root}")

timeline = omni.timeline.get_timeline_interface()
timeline.play()
simulation_app.update()

robot = Articulation(scn.robot_root)
dof_names = list(robot.dof_names)
missing = [n for n in teleop_mod.JOINT_NAMES if n not in dof_names]
if missing:
    raise RuntimeError(f"robot DOFs {dof_names} are missing {missing}")
dof_idx = [dof_names.index(n) for n in teleop_mod.JOINT_NAMES]
home = np.zeros(len(dof_names))
robot.set_default_state(dof_positions=home)
robot.reset_to_default_state()

teleop = teleop_mod.JointTeleop(limits=limits)


# ------------------------------------------------------------------ keyboard
def _key_name(code) -> str:
    name = str(code).split(".")[-1].upper()
    return {"LEFT_SHIFT": "SHIFT", "RIGHT_SHIFT": "SHIFT", "NUMPAD_ENTER": "ENTER"}.get(name, name)


actions: list[str] = []


def on_keyboard(event, *_args) -> bool:
    key = _key_name(event.input)
    if event.type == carb.input.KeyboardEventType.KEY_PRESS:
        if key in (teleop_mod.KEY_RECORD, teleop_mod.KEY_DISCARD, teleop_mod.KEY_RESET):
            actions.append(key)
        else:
            teleop.press(key)
    elif event.type == carb.input.KeyboardEventType.KEY_RELEASE:
        teleop.release(key)
    return True


input_iface = carb.input.acquire_input_interface()
keyboard = omni.appwindow.get_default_app_window().get_keyboard()
keyboard_sub = input_iface.subscribe_to_keyboard_events(keyboard, on_keyboard)


# ------------------------------------------------------------------ status panel
class Panel:
    def __init__(self) -> None:
        self.window = ui.Window("SO-101 teleop", width=330, height=380)
        with self.window.frame:
            with ui.VStack(spacing=4):
                self.status = ui.Label("", height=24, style={"font_size": 20})
                self.count = ui.Label("", height=20)
                self.last = ui.Label("", height=20, word_wrap=True)
                ui.Spacer(height=6)
                for line in teleop_mod.help_lines():
                    ui.Label(line, height=18)
                ui.Spacer(height=6)
                ui.Label("Click the viewport first so it gets your keys.", height=18, word_wrap=True)

    def update(self, recording: bool, seconds: float, saved: int, last: str) -> None:
        if recording:
            self.status.text = f"REC  {seconds:4.1f}s / {MAX_EPISODE_S}s"
            self.status.style = {"font_size": 20, "color": 0xFF3333FF}
        else:
            self.status.text = "Ready - press Enter to record"
            self.status.style = {"font_size": 20, "color": 0xFF66DD66}
        self.count.text = f"Episodes saved: {saved}   Task: {TASK}"
        self.last.text = last


panel = Panel()

# ------------------------------------------------------------------ recording
EPISODE_DIR.mkdir(parents=True, exist_ok=True)
saved = len(list(EPISODE_DIR.glob("*.mcap"))) + len(list(EPISODE_DIR.glob("uploaded/*.mcap")))
writer: EpisodeWriter | None = None
last_message = ""
rng = np.random.default_rng()


def jpeg_from_camera() -> bytes | None:
    data, _info = scn.camera_sensor.get_data("rgb")
    if data is None:
        return None
    rgb = data.numpy()
    if rgb.ndim != 3 or rgb.shape[0] == 0:
        return None
    buf = io.BytesIO()
    Image.fromarray(rgb[:, :, :3].astype(np.uint8)).save(buf, "JPEG", quality=90)
    return buf.getvalue()


def start_episode() -> None:
    global writer, last_message
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    episode_id = f"sim-{stamp}"
    writer = EpisodeWriter(
        EPISODE_DIR / f"episode_{stamp}.mcap",
        fps=FPS,
        metadata={"episode_id": episode_id, "task": TASK, "robot_type": "so101_sim",
                  "source": "isaac-sim-6.2.0", "joint_names": teleop_mod.JOINT_NAMES,
                  "brick_start": scene_mod.brick_position(scn.brick),
                  "camera": scene_mod.camera_world_pose(omni.usd.get_context().get_stage())},
    )
    last_message = f"Recording {episode_id}"
    log(last_message)


def stop_episode(keep: bool) -> None:
    global writer, saved, last_message
    if writer is None:
        return
    if keep and writer.num_samples >= FPS:  # at least 1 s
        end = scene_mod.brick_position(scn.brick)
        bx, by = scene_mod.BOWL_CENTER
        writer.metadata["brick_end"] = end
        writer.metadata["brick_in_bowl"] = (abs(end[0] - bx) < scene_mod.BOWL_INNER / 2
                                            and abs(end[1] - by) < scene_mod.BOWL_INNER / 2)
        path = writer.close()
        saved += 1
        last_message = f"Saved {path.name} ({writer.duration_s:.1f}s)"
    else:
        writer.abort()
        last_message = "Episode discarded" if keep is False else "Too short (<1 s), discarded"
    log(last_message)
    writer = None


def reset_scene() -> None:
    global last_message
    teleop.reset()
    robot.reset_to_default_state()
    scene_mod.move_brick(scn.brick, (rng.uniform(*scene_mod.BRICK_X_RANGE),
                                     rng.uniform(*scene_mod.BRICK_Y_RANGE),
                                     scene_mod.BRICK_SIZE / 2 + 0.001))
    last_message = "Scene reset"


# ------------------------------------------------------------------ main loop
READY_FLAG.write_text(str(time.time()))
log("ready: open the web viewer, click the viewport and use the keys in the panel")

def disable_kit_hotkeys() -> None:
    """Remove Isaac Sim's own keyboard shortcuts (move/rotate gizmos, render and
    display modes, ...). They share keys with teleop and would otherwise change
    the scene or the view while participants drive the arm."""
    try:
        from omni.kit.hotkeys.core import get_hotkey_registry
        registry = get_hotkey_registry()
        hotkeys = list(registry.get_all_hotkeys())
        for hk in hotkeys:
            registry.deregister_hotkey(hk)
        if hotkeys:
            log(f"disabled {len(hotkeys)} built-in Isaac Sim keyboard shortcuts")
    except Exception as exc:
        log(f"could not disable built-in shortcuts ({exc})")


disable_kit_hotkeys()
selection = omni.usd.get_context().get_selection()
frame_count = 0
last_t = time.monotonic()
next_sample = 0.0
sim_time = 0.0
while simulation_app.is_running() and not simulation_app.is_exiting():
    now = time.monotonic()
    dt = min(now - last_t, 0.1)
    last_t = now

    while actions:
        a = actions.pop(0)
        if a == teleop_mod.KEY_RECORD:
            stop_episode(keep=True) if writer else start_episode()
            next_sample = sim_time
        elif a == teleop_mod.KEY_DISCARD:
            stop_episode(keep=False)
        elif a == teleop_mod.KEY_RESET:
            stop_episode(keep=False)
            reset_scene()

    # Never keep anything selected: selected objects react to the viewport's
    # own W/E/R/F move/rotate/scale shortcuts, which share keys with teleop.
    if selection.get_selected_prim_paths():
        selection.clear_selected_prim_paths()

    targets = teleop.step(dt)
    robot.set_dof_position_targets(np.array([[targets[n] for n in teleop_mod.JOINT_NAMES]]), dof_indices=dof_idx)

    simulation_app.update()
    frame_count += 1
    if frame_count in (60, 600):  # extensions that load late register shortcuts too
        disable_kit_hotkeys()
    if timeline.is_playing():
        sim_time += dt

    if writer is not None and sim_time >= next_sample:
        frame = jpeg_from_camera()
        if frame is not None:
            pos = robot.get_dof_positions().numpy()[0, dof_idx]
            vel = robot.get_dof_velocities().numpy()[0, dof_idx]
            writer.add_sample(pos.tolist(), vel.tolist(), teleop.target_vector(), frame)
            # If rendering is slower than 30 fps, skip ahead instead of
            # bunching samples (the file always declares 30 fps).
            next_sample = max(next_sample + 1.0 / FPS, sim_time - 0.5 / FPS)
        if writer.duration_s >= MAX_EPISODE_S:
            stop_episode(keep=True)

    panel.update(writer is not None, writer.duration_s if writer else 0.0, saved, last_message)

stop_episode(keep=True)
input_iface.unsubscribe_to_keyboard_events(keyboard, keyboard_sub)
READY_FLAG.unlink(missing_ok=True)
simulation_app.close()
