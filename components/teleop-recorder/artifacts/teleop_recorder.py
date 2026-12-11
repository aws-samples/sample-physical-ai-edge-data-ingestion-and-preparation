"""
teleop-recorder — AWS IoT Greengrass V2 component (Part B.3).

A long-running service that keeps the LeRobot SO-101 follower arm mirroring the
SO-101 leader arm (teleop is always live), and records episodes ON DEMAND. The
participant drives it from a terminal with record.py, which talks to this
service over a local Unix socket:

    python3 /tmp/teleop-episodes/record.py

    start {task, notes}  -> begin a new episode (one .mcap file)
    stop                 -> finish and save the episode (episode-uploader ships it)
    discard              -> drop the current episode
    status               -> current state

Each episode is written in the MCAP topic/schema contract read by the SageMaker
converter (processing/convert_mcap_to_lerobot.py):

    /observations/joint_positions   {"positions": [6 floats]}           JSON
    /observations/gripper_state     {"position":  float}                JSON
    /actions/joint_commands         {"commanded_positions": [6 floats]} JSON
    /observations/images/top        JPEG bytes                          jpeg
    /episode/metadata               {"episode_id", "task", "notes", ...} JSON
                                    (written at start, and again at stop with
                                    duration_s / num_frames / measured_fps)

Joint order (SO-101, 6 motors including the gripper):
    shoulder_pan, shoulder_lift, elbow_flex, wrist_flex, wrist_roll, gripper

Targets lerobot==0.6.1 (Python >= 3.12).

Until the arm ports are set, the service waits: it checks <OUTPUT_DIR>/recorder.json every
few seconds. You write that file on the device in B.3, for example:
    {"RobotPort": "/dev/tty.usbmodemXXXX", "TeleopPort": "/dev/tty.usbmodemYYYY", "CameraIndex": 0}
Its values override the component configuration below. An uncalibrated arm is logged and the
process exits cleanly, so the Greengrass deployment stays healthy.
Configuration (environment variables, set by recipe.yaml from component config):
    OUTPUT_DIR           where .mcap files are written (shared with episode-uploader)
    SOCKET_PATH          control socket (default: <OUTPUT_DIR>/.recorder.sock)
    ROBOT_PORT           follower serial port, e.g. /dev/tty.usbmodemXXXX
    ROBOT_ID             follower calibration id (same as lerobot-calibrate in B.2)
    TELEOP_PORT          leader serial port
    TELEOP_ID            leader calibration id
    CALIBRATION_DIR      optional root of LeRobot calibration files
    CAMERA_INDEX         OpenCV index of the "top" camera (default 0)
    FPS                  target control/record loop rate (default 30)
    DEFAULT_TASK         task label offered by record.py (default "pick and place")
    MAX_EPISODE_SECONDS  safety auto-stop for a forgotten recording (default 300)
    SETTINGS_FILE        file with the ports and camera (default: <OUTPUT_DIR>/recorder.json)
"""

from __future__ import annotations

import json
import logging
import os
import queue
import re
import signal
import socketserver
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - teleop-recorder - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

# --- MCAP topic contract (must match convert_mcap_to_lerobot.py) ------------
TOPIC_JOINT_STATE = "/observations/joint_positions"
TOPIC_GRIPPER = "/observations/gripper_state"
TOPIC_ACTION = "/actions/joint_commands"
TOPIC_CAMERA = "/observations/images/top"
TOPIC_METADATA = "/episode/metadata"

# SO-101 motor order. Keys in LeRobot observations/actions are f"{motor}.pos".
MOTORS = ["shoulder_pan", "shoulder_lift", "elbow_flex", "wrist_flex", "wrist_roll", "gripper"]
CAMERA_NAME = "top"
IMAGE_WIDTH = 640
IMAGE_HEIGHT = 480
MAX_TEXT_LEN = 500


class Config:
    def __init__(self) -> None:
        env = os.environ.get
        self.output_dir = Path(env("OUTPUT_DIR", "/tmp/teleop-episodes"))  # nosec B108
        self.socket_path = Path(env("SOCKET_PATH", "") or self.output_dir / ".recorder.sock")
        self.robot_port = env("ROBOT_PORT", "")
        self.robot_id = env("ROBOT_ID", "my_follower_arm")
        self.teleop_port = env("TELEOP_PORT", "")
        self.teleop_id = env("TELEOP_ID", "my_leader_arm")
        self.calibration_dir = env("CALIBRATION_DIR", "")
        self.camera_index = int(env("CAMERA_INDEX", "0"))
        self.fps = int(env("FPS", "30"))
        self.default_task = env("DEFAULT_TASK", "pick and place")
        self.max_episode_seconds = float(env("MAX_EPISODE_SECONDS", "300"))
        self.settings_file = Path(env("SETTINGS_FILE", "") or self.output_dir / "recorder.json")
        self.load_settings()

    def load_settings(self) -> bool:
        """Read the ports and camera from settings_file, if it exists. Returns True when both ports are set."""
        try:
            data = json.loads(self.settings_file.read_text())
        except FileNotFoundError:
            data = {}
        except (OSError, ValueError) as e:
            logger.warning("Can't read %s: %s", self.settings_file, e)
            data = {}
        if not isinstance(data, dict):
            logger.warning("%s must contain a JSON object", self.settings_file)
            data = {}
        for key, attr in (("RobotPort", "robot_port"), ("TeleopPort", "teleop_port"),
                          ("RobotId", "robot_id"), ("TeleopId", "teleop_id")):
            value = clean_text(data.get(key, ""))
            if value:
                setattr(self, attr, value)
        if str(data.get("CameraIndex", "")).strip():
            try:
                self.camera_index = int(data["CameraIndex"])
            except (TypeError, ValueError):
                logger.warning("CameraIndex in %s must be a number", self.settings_file)
        return bool(self.robot_port and self.teleop_port)
def clean_text(value, default: str = "") -> str:
    """User-typed text -> single line, printable, bounded length."""
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", str(value or "")).strip()
    return text[:MAX_TEXT_LEN] or default


# =============================================================================
# MCAP writing
# =============================================================================
class EpisodeWriter:
    """Writes one episode to a single .mcap file."""

    def __init__(self, path: Path) -> None:
        from mcap.writer import Writer  # lazy: keeps module importable without mcap

        self._fh = open(path, "wb")  # nosemgrep: open-never-closed  (closed in close())
        self._writer = Writer(self._fh)
        self._writer.start()
        self._json_schema = self._writer.register_schema(
            name="json", encoding="jsonschema", data=b"{}"
        )
        self._channels: dict[str, int] = {}

    def _channel(self, topic: str, message_encoding: str, schema_id: int) -> int:
        if topic not in self._channels:
            self._channels[topic] = self._writer.register_channel(
                topic=topic, message_encoding=message_encoding, schema_id=schema_id
            )
        return self._channels[topic]

    def write_json(self, topic: str, obj: dict, log_time_ns: int) -> None:
        chan = self._channel(topic, "json", self._json_schema)
        self._writer.add_message(
            channel_id=chan,
            log_time=log_time_ns,
            publish_time=log_time_ns,
            data=json.dumps(obj).encode("utf-8"),
        )

    def write_image(self, jpeg_bytes: bytes, log_time_ns: int) -> None:
        chan = self._channel(TOPIC_CAMERA, "jpeg", 0)  # schemaless
        self._writer.add_message(
            channel_id=chan, log_time=log_time_ns, publish_time=log_time_ns, data=jpeg_bytes
        )

    def close(self) -> None:
        self._writer.finish()
        self._fh.close()


# =============================================================================
# LeRobot integration (lerobot==0.6.1)
# =============================================================================
def make_robot_and_teleop(cfg: Config):
    """Build (not connect) the SO-101 follower + leader from configuration."""
    if cfg.calibration_dir:
        # Read by lerobot.utils.constants at import time, so set it first.
        os.environ["HF_LEROBOT_CALIBRATION"] = cfg.calibration_dir

    from lerobot.cameras.opencv.configuration_opencv import OpenCVCameraConfig
    from lerobot.robots.so_follower import SO101Follower, SO101FollowerConfig
    from lerobot.teleoperators.so_leader import SO101Leader, SO101LeaderConfig

    robot = SO101Follower(
        SO101FollowerConfig(
            port=cfg.robot_port,
            id=cfg.robot_id,
            cameras={
                CAMERA_NAME: OpenCVCameraConfig(
                    index_or_path=cfg.camera_index,
                    fps=cfg.fps,
                    width=IMAGE_WIDTH,
                    height=IMAGE_HEIGHT,
                )
            },
        )
    )
    teleop = SO101Leader(SO101LeaderConfig(port=cfg.teleop_port, id=cfg.teleop_id))
    return robot, teleop


def missing_calibration(robot, teleop) -> list[str]:
    """Calibration files B.2 (lerobot-calibrate) should have written."""
    return [str(dev.calibration_fpath) for dev in (robot, teleop)
            if not Path(dev.calibration_fpath).is_file()]


def motors_vector(values: dict) -> list[float]:
    """Order a {"<motor>.pos": value} dict into the 6-value SO-101 vector."""
    return [float(values[f"{m}.pos"]) for m in MOTORS]


def encode_jpeg(rgb_frame) -> bytes:
    """RGB ndarray (LeRobot default color mode) -> JPEG bytes."""
    import cv2

    ok, buf = cv2.imencode(".jpg", cv2.cvtColor(rgb_frame, cv2.COLOR_RGB2BGR))
    return buf.tobytes() if ok else b""


def step(robot, teleop, with_image: bool = True) -> dict:
    """One control step: leader -> follower, then read the follower state."""
    action = teleop.get_action()
    robot.send_action(action)
    obs = robot.get_observation()

    positions = motors_vector(obs)
    frame = obs.get(CAMERA_NAME) if with_image else None
    return {
        "positions": positions,
        "gripper": positions[-1],
        "action": motors_vector(action),
        "jpeg": encode_jpeg(frame) if frame is not None else b"",
    }


def write_step(writer: EpisodeWriter, data: dict, ts_ns: int) -> None:
    writer.write_json(TOPIC_JOINT_STATE, {"positions": data["positions"]}, ts_ns)
    writer.write_json(TOPIC_GRIPPER, {"position": data["gripper"]}, ts_ns)
    writer.write_json(TOPIC_ACTION, {"commanded_positions": data["action"]}, ts_ns)
    if data["jpeg"]:
        writer.write_image(data["jpeg"], ts_ns)


# =============================================================================
# Recorder state machine (runs on the control-loop thread)
# =============================================================================
class Recorder:
    """
    Owns the control loop and the current episode. All state changes happen on
    the control-loop thread via handle(); the socket server only queues
    commands, so the MCAP writer is never touched from two threads.
    """

    def __init__(self, cfg: Config, robot, teleop) -> None:
        self.cfg = cfg
        self.robot = robot
        self.teleop = teleop
        self.commands: queue.Queue = queue.Queue()
        self.writer: EpisodeWriter | None = None
        self.episode: dict | None = None
        self.last_episode: dict | None = None
        self.episodes_saved = 0

    # --- commands ----------------------------------------------------------
    def handle(self, cmd: dict) -> dict:
        name = cmd.get("cmd")
        if name == "status":
            return self.status()
        if name == "start":
            return self.start(cmd.get("task"), cmd.get("notes"))
        if name == "stop":
            return self.stop()
        if name == "discard":
            return self.discard()
        return {"ok": False, "error": f"unknown command: {name!r}"}

    def status(self) -> dict:
        state = {
            "ok": True,
            "state": "recording" if self.episode else "idle",
            "episodes_saved": self.episodes_saved,
            "default_task": self.cfg.default_task,
            "max_episode_seconds": self.cfg.max_episode_seconds,
            "follower": self.cfg.robot_port,
            "leader": self.cfg.teleop_port,
            "output_dir": str(self.cfg.output_dir),
            "last_episode": self.last_episode,
        }
        if self.episode:
            state["episode"] = self._summary()
        return state

    def start(self, task, notes) -> dict:
        if self.episode:
            return {"ok": False, "error": "already recording", "episode": self._summary()}
        episode_id = f"episode-{datetime.now(timezone.utc):%Y%m%dT%H%M%S}-{uuid.uuid4().hex[:6]}"
        tmp_path = self.cfg.output_dir / f".{episode_id}.mcap.part"
        self.episode = {
            "episode_id": episode_id,
            "task": clean_text(task, self.cfg.default_task),
            "notes": clean_text(notes),
            "tmp_path": tmp_path,
            "final_path": self.cfg.output_dir / f"{episode_id}.mcap",
            "frames": 0,
            "start": time.monotonic(),
            "first_ts": None,
            "last_ts": None,
        }
        # Write to a temp name and rename on stop, so episode-uploader never
        # picks up a half-written file.
        self.writer = EpisodeWriter(tmp_path)
        self.writer.write_json(
            TOPIC_METADATA,
            {
                "episode_id": episode_id,
                "task": self.episode["task"],
                "notes": self.episode["notes"],
                "robot_type": "so101_follower",
                "target_fps": self.cfg.fps,
                "recorded_at": datetime.now(timezone.utc).isoformat(),
            },
            time.time_ns(),
        )
        logger.info("Recording %s — task: %r", episode_id, self.episode["task"])
        return {"ok": True, "episode": self._summary()}

    def stop(self, auto: bool = False) -> dict:
        if not self.episode:
            return {"ok": False, "error": "not recording", "last_episode": self.last_episode}
        ep = self.episode
        summary = self._summary()
        self.writer.write_json(
            TOPIC_METADATA,
            {
                "duration_s": summary["duration_s"],
                "num_frames": ep["frames"],
                "measured_fps": summary["measured_fps"],
                "auto_stopped": auto,
            },
            time.time_ns(),
        )
        self.writer.close()
        ep["tmp_path"].rename(ep["final_path"])
        self.writer, self.episode = None, None
        self.episodes_saved += 1
        summary.update(saved=True, auto_stopped=auto, path=str(ep["final_path"]))
        self.last_episode = summary
        logger.info("Saved %s: %d frames, %.1fs%s", ep["episode_id"], ep["frames"],
                    summary["duration_s"], " (auto-stopped)" if auto else "")
        return {"ok": True, "episode": summary}

    def discard(self) -> dict:
        if not self.episode:
            return {"ok": False, "error": "not recording", "last_episode": self.last_episode}
        ep = self.episode
        self.writer.close()
        ep["tmp_path"].unlink(missing_ok=True)
        self.writer, self.episode = None, None
        logger.info("Discarded %s", ep["episode_id"])
        return {"ok": True, "discarded": ep["episode_id"]}

    def _summary(self) -> dict:
        ep = self.episode
        span = (ep["last_ts"] - ep["first_ts"]) / 1e9 if ep["first_ts"] and ep["last_ts"] else 0.0
        return {
            "episode_id": ep["episode_id"],
            "task": ep["task"],
            "notes": ep["notes"],
            "frames": ep["frames"],
            "duration_s": round(time.monotonic() - ep["start"], 2),
            "measured_fps": round((ep["frames"] - 1) / span, 1) if span > 0 else 0.0,
        }

    # --- control loop -------------------------------------------------------
    def tick(self) -> None:
        """One loop iteration: process queued commands, then one control step."""
        while True:
            try:
                cmd, reply = self.commands.get_nowait()
            except queue.Empty:
                break
            try:
                reply.put(self.handle(cmd))
            except Exception as e:  # noqa: BLE001
                logger.exception("Command failed: %s", cmd)
                reply.put({"ok": False, "error": str(e)})

        # Teleop stays live while idle; only grab + encode the image when needed.
        data = step(self.robot, self.teleop, with_image=self.episode is not None)
        if self.episode:
            ts = time.time_ns()
            write_step(self.writer, data, ts)
            self.episode["frames"] += 1
            self.episode["first_ts"] = self.episode["first_ts"] or ts
            self.episode["last_ts"] = ts
            if time.monotonic() - self.episode["start"] >= self.cfg.max_episode_seconds:
                logger.warning("Episode reached MaxEpisodeSeconds (%.0fs) — auto-stopping",
                               self.cfg.max_episode_seconds)
                self.stop(auto=True)

    def run(self, stop_event: threading.Event) -> None:
        period = 1.0 / self.cfg.fps
        while not stop_event.is_set():
            loop_start = time.monotonic()
            self.tick()
            sleep_for = period - (time.monotonic() - loop_start)
            if sleep_for > 0:
                time.sleep(sleep_for)

    def submit(self, cmd: dict, timeout: float = 10.0) -> dict:
        """Called from the socket thread: queue a command, wait for the reply."""
        reply: queue.Queue = queue.Queue(maxsize=1)
        self.commands.put((cmd, reply))
        try:
            return reply.get(timeout=timeout)
        except queue.Empty:
            return {"ok": False, "error": "recorder did not respond in time"}


# =============================================================================
# Local control socket
# =============================================================================
class _Handler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        line = self.rfile.readline(64 * 1024)
        try:
            cmd = json.loads(line)
            if not isinstance(cmd, dict):
                raise ValueError("command must be a JSON object")
            reply = self.server.recorder.submit(cmd)
        except Exception as e:  # noqa: BLE001
            reply = {"ok": False, "error": f"bad request: {e}"}
        self.wfile.write((json.dumps(reply) + "\n").encode("utf-8"))


class ControlServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def __init__(self, path: Path, recorder: Recorder) -> None:
        path.unlink(missing_ok=True)  # stale socket from a previous run
        self.recorder = recorder
        super().__init__(str(path), _Handler)
        # Owner + group only. On macOS the component runs as the participant's
        # user; on Linux add the participant to the component's group.
        os.chmod(path, 0o660)  # nosec B103  # nosemgrep: insecure-file-permissions  (owner + group only, see above)


def start_control_server(path: Path, recorder: Recorder) -> ControlServer:
    server = ControlServer(path, recorder)
    threading.Thread(target=server.serve_forever, name="control-socket", daemon=True).start()
    return server


# =============================================================================
# Entry point
# =============================================================================
def remove_stale_parts(output_dir: Path) -> int:
    """
    Delete half-written episodes left by a recorder that was killed mid-episode
    (e.g. an older version replaced by a new deployment). They were never
    finished or uploaded, and may contain camera frames. Only called at
    startup, before any episode of this process exists.
    """
    stale = list(output_dir.glob(".*.mcap.part"))
    for part in stale:
        logger.warning("Removing unfinished episode left by a previous run: %s", part.name)
        part.unlink(missing_ok=True)
    return len(stale)


def wait_for_ports(cfg: Config, poll_seconds: float = 5.0, stop_event: threading.Event | None = None) -> bool:
    """Wait until the settings file gives both arm ports. Returns False if stopped first."""
    if cfg.robot_port and cfg.teleop_port:
        return True
    stop_event = stop_event or threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop_event.set())
    logger.info("Waiting for the arm ports: write them to %s (B.3). Checking every %.0f s.",
                cfg.settings_file, poll_seconds)
    while not stop_event.wait(poll_seconds):
        if cfg.load_settings():
            logger.info("Read the arm ports from %s", cfg.settings_file)
            return True
    return False


def main() -> None:
    cfg = Config()
    cfg.output_dir.mkdir(parents=True, exist_ok=True)

    if not wait_for_ports(cfg):
        return
    robot, teleop = make_robot_and_teleop(cfg)

    missing = missing_calibration(robot, teleop)
    if missing:
        # connect() would start interactive calibration, which can't run under
        # Greengrass (no terminal). Calibrate in B.2 with lerobot-calibrate.
        logger.error("Arm not calibrated — missing calibration file(s): %s. Run "
                     "lerobot-calibrate (B.2) with the same ids, or set "
                     "CalibrationDir to where the files are.", ", ".join(missing))
        return

    remove_stale_parts(cfg.output_dir)

    logger.info("Connecting follower %s (id=%s) and leader %s (id=%s)",
                cfg.robot_port, cfg.robot_id, cfg.teleop_port, cfg.teleop_id)
    robot.connect(calibrate=False)
    teleop.connect(calibrate=False)

    recorder = Recorder(cfg, robot, teleop)
    stop_event = threading.Event()
    # Greengrass stops components with SIGTERM.
    signal.signal(signal.SIGTERM, lambda *_: stop_event.set())
    signal.signal(signal.SIGINT, lambda *_: stop_event.set())

    server = start_control_server(cfg.socket_path, recorder)
    logger.info("Ready — teleop is live. Record from a terminal with: "
                "python3 %s/record.py", cfg.output_dir)
    try:
        recorder.run(stop_event)
    finally:
        if recorder.episode:
            logger.info("Stopping — saving the episode in progress")
            recorder.stop()
        server.shutdown()
        server.server_close()
        cfg.socket_path.unlink(missing_ok=True)
        for dev in (robot, teleop):
            try:
                dev.disconnect()
            except Exception as e:  # noqa: BLE001
                logger.warning("Error during disconnect: %s", e)
        logger.info("Stopped — %d episode(s) saved this session", recorder.episodes_saved)


if __name__ == "__main__":
    main()
