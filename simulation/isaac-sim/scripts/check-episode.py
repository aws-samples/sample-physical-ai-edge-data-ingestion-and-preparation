#!/usr/bin/env python3
"""Check that recorded .mcap episodes are ready for the Part C converter.

Usage:
    python3 check-episode.py episodes/*.mcap
    python3 check-episode.py episodes/*.mcap --convert /tmp/out \
        --converter ../../../processing/convert_mcap_to_lerobot.py

Checks per file:
  - joint positions, velocities, actions and top-camera frames are all present
  - the four streams have the same number of samples
  - position/action vectors have the expected number of values
  - camera frames are JPEG and have the expected resolution
  - sample spacing matches the expected fps
  - the final metadata record says the episode is complete

With --convert, the files are also run through the converter's own
read/convert functions, so a pass here means Part C will accept them.

Exits non-zero if any check fails.
"""

from __future__ import annotations

import argparse
import importlib.util
import io
import json
import sys
from pathlib import Path

from mcap.reader import make_reader

TOPICS = {
    "positions": "/observations/joint_positions",
    "velocities": "/observations/joint_velocities",
    "actions": "/actions/joint_commands",
    "frames": "/observations/images/top",
}
TOPIC_METADATA = "/episode/metadata"


def _jpeg_size(data: bytes) -> tuple[int, int] | None:
    """Return (width, height) of a baseline/progressive JPEG without decoding it."""
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            return None
        marker = data[i + 1]
        length = int.from_bytes(data[i + 2 : i + 4], "big")
        if marker in (0xC0, 0xC1, 0xC2):
            height = int.from_bytes(data[i + 5 : i + 7], "big")
            width = int.from_bytes(data[i + 7 : i + 9], "big")
            return width, height
        i += 2 + length
    return None


def save_frame(path: Path, out_dir: Path) -> Path | None:
    """Save the middle camera frame of an episode as <name>.jpg in out_dir."""
    frames = []
    with open(path, "rb") as f:
        for _s, _ch, m in make_reader(f).iter_messages(topics=[TOPICS["frames"]]):
            frames.append(m.data)
    if not frames:
        return None
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / (path.stem + ".jpg")
    out.write_bytes(frames[len(frames) // 2])
    return out


def check_file(path: Path, num_values: int, width: int, height: int, fps: int) -> list[str]:
    counts = {k: 0 for k in TOPICS}
    times: list[int] = []
    lengths: set[tuple[str, int]] = set()
    bad_frames = 0
    sizes: set[tuple[int, int] | None] = set()
    last_meta: dict = {}
    by_topic = {v: k for k, v in TOPICS.items()}

    with open(path, "rb") as f:
        for _schema, channel, message in make_reader(f).iter_messages():
            kind = by_topic.get(channel.topic)
            if kind == "frames":
                counts[kind] += 1
                if not message.data.startswith(b"\xff\xd8"):
                    bad_frames += 1
                elif len(sizes) < 3:
                    sizes.add(_jpeg_size(message.data))
            elif kind is not None:
                counts[kind] += 1
                payload = json.loads(message.data)
                field = {"positions": "positions", "velocities": "velocities", "actions": "commanded_positions"}[kind]
                lengths.add((kind, len(payload[field])))
                if kind == "positions":
                    times.append(message.log_time)
            elif channel.topic == TOPIC_METADATA:
                last_meta = json.loads(message.data)

    errors = []
    for kind, n in counts.items():
        if n == 0:
            errors.append(f"no messages on {TOPICS[kind]}")
    if len(set(counts.values())) > 1:
        errors.append(f"stream sizes differ: {counts}")
    for kind, n in sorted(lengths):
        if kind != "velocities" and n != num_values:
            errors.append(f"{kind} has {n} values, expected {num_values}")
    if bad_frames:
        errors.append(f"{bad_frames} camera frames are not JPEG")
    if sizes and sizes != {(width, height)}:
        errors.append(f"frame size {sorted(s for s in sizes if s)} != {width}x{height}")
    if len(times) > 1:
        spacing = (times[-1] - times[0]) / (len(times) - 1) / 1e9
        if abs(spacing - 1 / fps) > 0.1 / fps:
            errors.append(f"sample spacing {spacing:.4f}s does not match {fps} fps")
    if last_meta.get("status") != "complete":
        errors.append("episode was not closed cleanly (no 'complete' metadata record)")

    print(f"{'PASS' if not errors else 'FAIL'}  {path.name}: {counts['positions']} samples "
          f"({counts['positions'] / fps:.1f}s), task={last_meta.get('task', '?')!r}")
    for e in errors:
        print(f"      - {e}")
    return errors


def run_converter(files: list[Path], converter: Path, out_dir: Path) -> list[str]:
    spec = importlib.util.spec_from_file_location("convert_mcap_to_lerobot", converter)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    episodes = [module.read_mcap_episode(p) for p in files]
    dataset_dir = module.convert_to_lerobot_v3(episodes, out_dir)

    errors = []
    info = json.loads((dataset_dir / "meta" / "info.json").read_text())
    if info["total_episodes"] != len(files):
        errors.append(f"converter kept {info['total_episodes']} of {len(files)} episodes")
    videos = sorted((dataset_dir / "videos").rglob("*.mp4"))
    if len(videos) != len(files) or any(v.stat().st_size == 0 for v in videos):
        errors.append(f"expected {len(files)} non-empty videos, found {len(videos)}")
    print(f"{'PASS' if not errors else 'FAIL'}  converter: {info['total_episodes']} episodes, "
          f"{info['total_frames']} frames, {len(videos)} videos -> {dataset_dir}")
    for e in errors:
        print(f"      - {e}")
    return errors


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("files", nargs="+", type=Path)
    p.add_argument("--num-values", type=int, default=6, help="values per position/action vector (SO-101: 5 joints + gripper)")
    p.add_argument("--width", type=int, default=640)
    p.add_argument("--height", type=int, default=480)
    p.add_argument("--fps", type=int, default=30)
    p.add_argument("--convert", type=Path, metavar="OUT_DIR", help="also run the Part C converter into OUT_DIR")
    p.add_argument("--frames", type=Path, metavar="DIR",
                   help="save the middle camera frame of each episode to DIR, to check the camera view")
    p.add_argument("--converter", type=Path, help="path to convert_mcap_to_lerobot.py (needed with --convert)")
    args = p.parse_args()

    errors = []
    for f in args.files:
        errors += check_file(f, args.num_values, args.width, args.height, args.fps)
        if args.frames:
            saved = save_frame(f, args.frames)
            print(f"      frame: {saved}" if saved else "      frame: none")
    if args.convert:
        if not args.converter or not args.converter.exists():
            p.error("--convert needs --converter pointing at convert_mcap_to_lerobot.py")
        if not errors:
            errors += run_converter(args.files, args.converter, args.convert)
        else:
            print("SKIP  converter: fix the file errors above first")

    print("All checks passed." if not errors else f"{len(errors)} problem(s) found.")
    return 0 if not errors else 1


if __name__ == "__main__":
    sys.exit(main())
