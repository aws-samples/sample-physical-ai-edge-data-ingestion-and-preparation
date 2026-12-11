"""Keyboard teleoperation for the SO-101: held keys move joint position targets.

No Isaac Sim dependency, so this logic can be checked on any machine.

Each joint has a "+" key and a "-" key. While a key is held, that joint's
target moves at ``speed`` rad/s (``fine_factor`` times slower while Shift is
held), clamped to the joint limits read from the URDF.
"""

from __future__ import annotations

from defusedxml import ElementTree as ET  # URDFs come from a downloaded repo: parse them safely
from dataclasses import dataclass, field
from pathlib import Path

# Joint order used everywhere (recording, dataset): 5 arm joints, then gripper.
JOINT_NAMES = ["shoulder_pan", "shoulder_lift", "elbow_flex", "wrist_flex", "wrist_roll", "gripper"]

# joint -> (key that increases the angle, key that decreases it)
KEY_BINDINGS = {
    "shoulder_pan": ("Q", "A"),
    "shoulder_lift": ("W", "S"),
    "elbow_flex": ("E", "D"),
    "wrist_flex": ("R", "F"),
    "wrist_roll": ("T", "G"),
    "gripper": ("Y", "H"),
}

# Action keys (handled by the app, not by JointTeleop)
KEY_RECORD = "ENTER"        # start / stop-and-save an episode
KEY_DISCARD = "BACKSPACE"   # stop and throw away the current episode
KEY_RESET = "N"             # put the arm home and the brick at a new random spot
KEY_FINE = "SHIFT"          # hold for slow, precise moves

# Starting pose (rad). All zeros is the URDF's calibration pose: the arm points
# straight out over the table, which keeps the gripper in the camera view.
HOME = {name: 0.0 for name in JOINT_NAMES}


def read_joint_limits(urdf_path: str | Path) -> dict[str, tuple[float, float]]:
    """Return {joint_name: (lower, upper)} for every revolute joint in the URDF."""
    root = ET.parse(urdf_path).getroot()
    limits = {}
    for joint in root.findall("joint"):
        limit = joint.find("limit")
        if joint.get("type") == "revolute" and limit is not None:
            limits[joint.get("name")] = (float(limit.get("lower")), float(limit.get("upper")))
    missing = [n for n in JOINT_NAMES if n not in limits]
    if missing:
        raise ValueError(f"URDF is missing joints {missing}")
    return limits


@dataclass
class JointTeleop:
    limits: dict[str, tuple[float, float]]
    speed: float = 0.8            # rad/s while a key is held
    gripper_speed: float = 1.5    # rad/s for the gripper
    fine_factor: float = 0.25
    targets: dict[str, float] = field(default_factory=lambda: dict(HOME))
    held: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        self.targets = {n: self._clamp(n, self.targets.get(n, 0.0)) for n in JOINT_NAMES}
        self._key_to_joint = {}
        for joint, (plus, minus) in KEY_BINDINGS.items():
            self._key_to_joint[plus] = (joint, +1.0)
            self._key_to_joint[minus] = (joint, -1.0)

    # ------------------------------------------------------------ key events
    def press(self, key: str) -> None:
        self.held.add(key.upper())

    def release(self, key: str) -> None:
        self.held.discard(key.upper())

    def release_all(self) -> None:
        self.held.clear()

    def is_moving(self) -> bool:
        return any(k in self._key_to_joint for k in self.held)

    # ------------------------------------------------------------ stepping
    def step(self, dt: float) -> dict[str, float]:
        """Advance targets by ``dt`` seconds of held keys; return the targets."""
        if dt <= 0:
            return dict(self.targets)
        scale = self.fine_factor if KEY_FINE in self.held else 1.0
        direction = {n: 0.0 for n in JOINT_NAMES}
        for key in self.held:
            if key in self._key_to_joint:
                joint, sign = self._key_to_joint[key]
                direction[joint] += sign
        for joint, d in direction.items():
            if d:
                rate = self.gripper_speed if joint == "gripper" else self.speed
                self.targets[joint] = self._clamp(joint, self.targets[joint] + d * rate * scale * dt)
        return dict(self.targets)

    def reset(self) -> None:
        self.targets = {n: self._clamp(n, HOME[n]) for n in JOINT_NAMES}
        self.held.clear()

    def target_vector(self) -> list[float]:
        return [self.targets[n] for n in JOINT_NAMES]

    def _clamp(self, joint: str, value: float) -> float:
        lo, hi = self.limits[joint]
        return min(max(value, lo), hi)


def help_lines() -> list[str]:
    """Key map as short lines for the on-screen panel."""
    labels = {
        "shoulder_pan": "base rotate",
        "shoulder_lift": "shoulder",
        "elbow_flex": "elbow",
        "wrist_flex": "wrist bend",
        "wrist_roll": "wrist roll",
        "gripper": "gripper",
    }
    lines = [f"{plus} / {minus}   {labels[j]}" for j, (plus, minus) in KEY_BINDINGS.items()]
    lines += ["Shift  hold for fine control", "Enter  start / save episode",
              "Backspace  discard episode", "N  reset scene"]
    return lines
