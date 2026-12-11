"""Write one teleoperation episode to an MCAP file.

This module has no Isaac Sim dependency so it can be used (and checked) on any
machine with the ``mcap`` package installed.

The topics and JSON field names match what the Part C converter
(``processing/convert_mcap_to_lerobot.py``) reads:

==============================  ===============================================
Topic                           Payload
==============================  ===============================================
``/observations/joint_positions``   JSON ``{"positions": [float, ...]}``
``/observations/joint_velocities``  JSON ``{"velocities": [float, ...]}``
``/actions/joint_commands``         JSON ``{"commanded_positions": [float, ...]}``
``/observations/images/top``        Raw JPEG bytes (one frame per message)
``/episode/metadata``               JSON object, merged by the converter
==============================  ===============================================

Every sample writes one message on each of the first four topics with the same
``log_time``, so the converter sees equal numbers of observations, actions and
camera frames.

The gripper is included as the last entry of ``positions`` and
``commanded_positions``. The converter's separate ``/observations/gripper_state``
topic is intentionally not written: the converter appends it to ``positions``
when ``positions`` has 6 entries, which would duplicate the gripper value.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Sequence

from mcap.writer import Writer

TOPIC_JOINT_POSITIONS = "/observations/joint_positions"
TOPIC_JOINT_VELOCITIES = "/observations/joint_velocities"
TOPIC_ACTIONS = "/actions/joint_commands"
TOPIC_CAMERA_TOP = "/observations/images/top"
TOPIC_METADATA = "/episode/metadata"

_FLOAT_ARRAY = {"type": "array", "items": {"type": "number"}}

_SCHEMAS = {
    "JointPositions": {
        "type": "object",
        "properties": {"positions": _FLOAT_ARRAY},
        "required": ["positions"],
    },
    "JointVelocities": {
        "type": "object",
        "properties": {"velocities": _FLOAT_ARRAY},
        "required": ["velocities"],
    },
    "JointCommands": {
        "type": "object",
        "properties": {"commanded_positions": _FLOAT_ARRAY},
        "required": ["commanded_positions"],
    },
    "EpisodeMetadata": {"type": "object"},
}


def _json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, separators=(",", ":")).encode("utf-8")


class EpisodeWriter:
    """Stream one episode into an MCAP file.

    Usage::

        with EpisodeWriter(path, fps=30, metadata={...}) as ep:
            ep.add_sample(positions, velocities, commands, jpeg_bytes)
        # file is finalized on exit; call ep.abort() to delete it instead
    """

    def __init__(self, path: Path | str, fps: int, metadata: dict[str, Any] | None = None) -> None:
        if fps <= 0:
            raise ValueError("fps must be positive")
        self.path = Path(path)
        self.fps = fps
        self.metadata = dict(metadata or {})
        self.num_samples = 0
        self._period_ns = round(1e9 / fps)
        # Episode-relative time: the converter copies log_time into the
        # dataset's `timestamp` column, and LeRobot expects each episode to
        # start at 0. The wall-clock start is kept in the metadata instead.
        self._start_ns = 0
        self.metadata.setdefault("recorded_at_unix_ns", time.time_ns())
        self._closed = False

        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Write to "<name>.part" and rename on close, so uploaders that pick
        # up "*.mcap" never see an episode that is still being recorded.
        self._part_path = self.path.with_name(self.path.name + ".part")
        self._file = open(self._part_path, "wb")  # nosemgrep: open-never-closed  (closed in close())
        self._writer = Writer(self._file)
        self._writer.start(profile="", library="pai-edge-workshop-isaac-sim")

        def channel(topic: str, schema: str | None, encoding: str) -> int:
            schema_id = 0
            if schema is not None:
                schema_id = self._writer.register_schema(
                    name=schema, encoding="jsonschema", data=_json_bytes(_SCHEMAS[schema])
                )
            return self._writer.register_channel(topic=topic, message_encoding=encoding, schema_id=schema_id)

        self._ch_pos = channel(TOPIC_JOINT_POSITIONS, "JointPositions", "json")
        self._ch_vel = channel(TOPIC_JOINT_VELOCITIES, "JointVelocities", "json")
        self._ch_act = channel(TOPIC_ACTIONS, "JointCommands", "json")
        self._ch_img = channel(TOPIC_CAMERA_TOP, None, "jpeg")
        self._ch_meta = channel(TOPIC_METADATA, "EpisodeMetadata", "json")

        self._write(self._ch_meta, self._start_ns, _json_bytes({**self.metadata, "status": "recording"}))

    # ------------------------------------------------------------------ API

    @property
    def duration_s(self) -> float:
        return self.num_samples / self.fps

    def add_sample(
        self,
        positions: Sequence[float],
        velocities: Sequence[float],
        commanded_positions: Sequence[float],
        jpeg: bytes,
    ) -> None:
        """Write one time-aligned sample.

        Timestamps start at 0 and advance by exactly ``1 / fps`` per sample (simulation time),
        so the recorded rate always matches the declared fps even if the
        simulator runs slower than real time.
        """
        if self._closed:
            raise RuntimeError("episode already closed")
        if not jpeg.startswith(b"\xff\xd8"):
            raise ValueError("camera frame is not JPEG-encoded")
        t = self._start_ns + self.num_samples * self._period_ns
        self._write(self._ch_pos, t, _json_bytes({"positions": [float(v) for v in positions]}))
        self._write(self._ch_vel, t, _json_bytes({"velocities": [float(v) for v in velocities]}))
        self._write(self._ch_act, t, _json_bytes({"commanded_positions": [float(v) for v in commanded_positions]}))
        self._write(self._ch_img, t, bytes(jpeg))
        self.num_samples += 1

    def close(self) -> Path:
        """Write the final metadata record and finalize the file."""
        if self._closed:
            return self.path
        end_ns = self._start_ns + self.num_samples * self._period_ns
        self._write(
            self._ch_meta,
            end_ns,
            _json_bytes(
                {
                    **self.metadata,
                    "status": "complete",
                    "num_frames": self.num_samples,
                    "duration_s": round(self.duration_s, 3),
                }
            ),
        )
        self._writer.finish()
        self._file.close()
        self._part_path.replace(self.path)
        self._closed = True
        return self.path

    def abort(self) -> None:
        """Discard the episode and delete the partial file."""
        if not self._closed:
            try:
                self._writer.finish()
            finally:
                self._file.close()
                self._closed = True
        self._part_path.unlink(missing_ok=True)

    # ------------------------------------------------------------- helpers

    def _write(self, channel_id: int, log_time: int, data: bytes) -> None:
        self._writer.add_message(channel_id=channel_id, log_time=log_time, publish_time=log_time, data=data)

    def __enter__(self) -> "EpisodeWriter":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if exc_type is None:
            self.close()
        else:
            self.abort()
