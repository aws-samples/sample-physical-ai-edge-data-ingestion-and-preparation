#!/usr/bin/env python3
"""
record.py — record SO-101 teleoperation episodes from your terminal (Part B.3).

Talks to the teleop-recorder Greengrass component over its local control
socket. You choose how many episodes to record and type one task (and optional
notes) for the whole batch, then press Enter to start and stop every episode.
Run the script again to record a batch with a different task.

    python3 /tmp/teleop-episodes/record.py

Saved episodes are uploaded to Amazon S3 automatically by episode-uploader.
Standard library only (Python >= 3.9): no virtualenv needed.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys

DEFAULT_SOCKET = os.environ.get("TELEOP_RECORDER_SOCKET", "/tmp/teleop-episodes/.recorder.sock")  # nosec B108
RECORDER_LOG = "~/greengrass/v2/logs/com.workshop.TeleopRecorder.log"


class RecorderUnavailable(Exception):
    pass


def send(socket_path: str, payload: dict, timeout: float = 15.0) -> dict:
    """Send one command to the recorder and return its JSON reply."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(socket_path)
            s.sendall((json.dumps(payload) + "\n").encode("utf-8"))
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
    except (FileNotFoundError, ConnectionRefusedError) as e:
        raise RecorderUnavailable(str(e)) from e
    except PermissionError as e:
        raise RecorderUnavailable(f"permission denied on {socket_path}") from e
    return json.loads(buf or b"{}")


def ask(prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    value = input(f"{prompt}{suffix}: ").strip()
    return value or default


def ask_count(default: int = 5) -> int:
    while True:
        value = ask("How many episodes do you want to record?", str(default))
        if value.isdigit() and int(value) >= 1:
            return int(value)
        print("  Please enter a whole number of 1 or more.")


def describe(ep: dict) -> str:
    return f"{ep.get('duration_s', 0):.1f} s, {ep.get('frames', 0)} frames (~{ep.get('measured_fps', 0)} fps)"


def record_one(sock: str, index: int, total: int, task: str, notes: str) -> str:
    """Record one episode. Returns 'saved', 'discarded', or 'quit'."""
    answer = input(f"\nPress Enter to START episode {index}/{total} (or q + Enter to quit) ").strip().lower()
    if answer == "q":
        return "quit"

    reply = send(sock, {"cmd": "start", "task": task, "notes": notes})
    if not reply.get("ok"):
        print(f"  Could not start: {reply.get('error')}")
        return "discarded"

    print("● Recording — press Enter to STOP (or d + Enter to discard)")
    try:
        answer = input().strip().lower()
    except KeyboardInterrupt:
        send(sock, {"cmd": "discard"})
        print("\n  Interrupted — episode discarded.")
        raise

    if answer == "d":
        send(sock, {"cmd": "discard"})
        print("  Discarded. Let's redo this one.")
        return "discarded"

    reply = send(sock, {"cmd": "stop"})
    ep = reply.get("episode") if reply.get("ok") else reply.get("last_episode")
    if ep and ep.get("auto_stopped"):
        print(f"  The recorder auto-stopped this episode at its time limit: {describe(ep)}")
    elif reply.get("ok"):
        print(f"✓ Episode {index} saved: {describe(ep)} — it will upload to S3 automatically")
    else:
        print(f"  Could not stop: {reply.get('error')}")
        return "discarded"
    return "saved"


def run(sock: str) -> int:
    try:
        status = send(sock, {"cmd": "status"})
    except RecorderUnavailable:
        print(
            "The teleop-recorder component isn't running (no control socket at "
            f"{sock}).\nCheck that Greengrass is running and the recorder ports are set "
            f"(B.3), then look at its log:\n  tail -n 30 {RECORDER_LOG}",
            file=sys.stderr,
        )
        return 1

    print(f"Connected to teleop-recorder — follower {status.get('follower')}, "
          f"leader {status.get('leader')}. Teleop is live.")
    if status.get("state") == "recording":
        ep = status.get("episode", {})
        if ask(f"An episode is already recording ({ep.get('episode_id')}). Save it? (y/n)", "y").lower() == "y":
            send(sock, {"cmd": "stop"})
        else:
            send(sock, {"cmd": "discard"})

    total = ask_count()
    # One task (and optional notes) for the whole batch: every episode in this
    # run gets the same label. Run the script again for a different task.
    task = ask("Task for this batch (applies to all episodes)",
               status.get("default_task") or "pick and place")
    notes = ask("Notes for this batch (optional)")
    print(f"\nRecording {total} episode(s) of: {task!r}")
    saved = 0
    try:
        while saved < total:
            print(f"\n— Episode {saved + 1}/{total} —")
            result = record_one(sock, saved + 1, total, task, notes)
            if result == "quit":
                break
            if result == "saved":
                saved += 1
    except KeyboardInterrupt:
        print()
    except RecorderUnavailable:
        print(f"\nLost connection to the recorder. Check its log:\n  tail -n 30 {RECORDER_LOG}",
              file=sys.stderr)
        return 1

    print(f"\nDone: {saved} episode(s) of {task!r} saved. "
          "Run this script again any time to record more (or a different task).")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Record SO-101 teleoperation episodes.")
    parser.add_argument("--socket", default=DEFAULT_SOCKET, help=f"control socket (default {DEFAULT_SOCKET})")
    return run(parser.parse_args().socket)


if __name__ == "__main__":
    sys.exit(main())
