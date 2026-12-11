"""
MCAP → LeRobot Dataset v3 Conversion Script

This script runs as a SageMaker Processing Job. It:
1. Reads MCAP episode files from the input directory
2. Extracts observation/action data:
   - Camera frames (RGB, ~30fps) → MP4 videos
   - Joint positions (SO-101: 5 arm joints + gripper = 6 values)
   - Timestamps + metadata
3. Converts to LeRobot Dataset v3.0 format (many episodes per file):
   dataset/
   ├── data/chunk-000/file-000.parquet
   ├── videos/observation.images.top/chunk-000/file-000.mp4
   ├── meta/
   │   ├── info.json
   │   ├── stats.json
   │   ├── tasks.parquet
   │   └── episodes/chunk-000/file-000.parquet
   └── README.md
4. Optionally pushes to HuggingFace Hub, tagged v3.0 (LeRobot loads datasets by that tag)

Environment Variables:
    HF_SECRET_ARN: ARN of the Secrets Manager secret with HF token
    AWS_DEFAULT_REGION: AWS region for boto3 calls

SageMaker Processing Paths:
    /opt/ml/processing/input   - MCAP episode files from S3
    /opt/ml/processing/output  - LeRobot dataset output → S3
"""

import json
import os
import struct
import shutil
import subprocess  # nosec B404  # ffmpeg is called with a fixed argument list, no shell
import sys
import tempfile
import logging
from pathlib import Path
from typing import Any

import boto3
import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
)
logger = logging.getLogger(__name__)

# Resolve ffmpeg once so subprocess gets an explicit executable path.
FFMPEG = shutil.which('ffmpeg') or 'ffmpeg'
FFPROBE = shutil.which('ffprobe') or 'ffprobe'

# SageMaker Processing paths
INPUT_DIR = Path('/opt/ml/processing/input')
OUTPUT_DIR = Path('/opt/ml/processing/output')

# SO-101: 6 motors (shoulder_pan, shoulder_lift, elbow_flex, wrist_flex,
# wrist_roll, gripper). The gripper is already the last state value.
NUM_JOINTS = 6
JOINT_NAMES = ['shoulder_pan.pos', 'shoulder_lift.pos', 'elbow_flex.pos', 'wrist_flex.pos', 'wrist_roll.pos', 'gripper.pos']
CAMERA_FPS = 30
IMAGE_WIDTH = 640
IMAGE_HEIGHT = 480

# MCAP channel topic conventions (no ROS2 — plain mcap Python lib)
TOPIC_JOINT_STATE = '/observations/joint_positions'
TOPIC_JOINT_VELOCITY = '/observations/joint_velocities'
TOPIC_GRIPPER = '/observations/gripper_state'
TOPIC_ACTION = '/actions/joint_commands'
TOPIC_CAMERA = '/observations/images/top'
TOPIC_METADATA = '/episode/metadata'


def get_hf_credentials() -> dict[str, str] | None:
    """Retrieve HuggingFace credentials from Secrets Manager."""
    secret_arn = os.environ.get('HF_SECRET_ARN')
    if not secret_arn:
        logger.warning('HF_SECRET_ARN not set — skipping HuggingFace Hub push')
        return None

    try:
        sm = boto3.client('secretsmanager')
        response = sm.get_secret_value(SecretId=secret_arn)
        secret = json.loads(response['SecretString'])

        token = secret.get('token', '')
        if token == 'REPLACE_WITH_YOUR_HF_TOKEN' or not token:  # nosec B105
            logger.warning('HuggingFace token not configured — skipping Hub push')
            return None

        return secret
    except Exception as e:
        logger.error(f'Failed to retrieve HF credentials: {e}')
        return None


# =============================================================================
# Step 1: MCAP Parsing + Frame Extraction
# =============================================================================


def read_mcap_episode(mcap_path: Path) -> dict[str, Any]:
    """
    Read a single MCAP file and extract all channels.

    MCAP files are written with the plain mcap Python library (no ROS2).
    Messages use JSON Schema serialization for simplicity.

    Returns a dict with:
        - joint_positions: list of arrays (6 values, gripper last)
        - joint_velocities: list of arrays
        - actions: list of action arrays (commanded positions)
        - camera_frames: list of raw RGB image bytes
        - timestamps: list of float timestamps (seconds)
        - metadata: episode-level metadata dict
    """
    from mcap.reader import make_reader

    logger.info(f'Reading MCAP file: {mcap_path}')

    joint_positions = []
    joint_velocities = []
    actions = []
    camera_frames = []
    timestamps = []
    metadata = {}

    with open(mcap_path, 'rb') as f:
        reader = make_reader(f)

        for schema, channel, message in reader.iter_messages():
            topic = channel.topic
            timestamp_sec = message.log_time / 1e9  # nanoseconds → seconds

            try:
                if topic == TOPIC_JOINT_STATE:
                    data = _decode_json_message(message.data)
                    positions = np.array(data['positions'], dtype=np.float32)
                    joint_positions.append(positions)
                    timestamps.append(timestamp_sec)

                elif topic == TOPIC_JOINT_VELOCITY:
                    data = _decode_json_message(message.data)
                    velocities = np.array(data['velocities'], dtype=np.float32)
                    joint_velocities.append(velocities)

                elif topic == TOPIC_GRIPPER:
                    data = _decode_json_message(message.data)
                    # Append gripper state to the most recent joint position
                    if joint_positions:
                        gripper_val = np.float32(data['position'])
                        # If joint_positions last entry doesn't include gripper yet
                        if len(joint_positions[-1]) == NUM_JOINTS - 1:
                            joint_positions[-1] = np.append(joint_positions[-1], gripper_val)

                elif topic == TOPIC_ACTION:
                    data = _decode_json_message(message.data)
                    action = np.array(data['commanded_positions'], dtype=np.float32)
                    actions.append(action)

                elif topic == TOPIC_CAMERA:
                    # Raw image bytes (RGB, WIDTH x HEIGHT x 3) or JPEG-encoded
                    camera_frames.append(message.data)

                elif topic == TOPIC_METADATA:
                    data = _decode_json_message(message.data)
                    metadata.update(data)

            except Exception as e:
                logger.debug(f'Failed to parse message on {topic}: {e}')
                continue

    # Validate episode completeness
    _validate_episode(mcap_path.name, joint_positions, actions, camera_frames)

    logger.info(
        f'Extracted from {mcap_path.name}: '
        f'{len(joint_positions)} joint states, '
        f'{len(actions)} actions, '
        f'{len(camera_frames)} camera frames'
    )

    return {
        'joint_positions': joint_positions,
        'joint_velocities': joint_velocities,
        'actions': actions,
        'camera_frames': camera_frames,
        'timestamps': timestamps,
        'metadata': {
            'source_file': mcap_path.name,
            'num_frames': len(joint_positions),
            **metadata,
        },
    }


def _decode_json_message(data: bytes) -> dict:
    """Decode a JSON-serialized MCAP message."""
    return json.loads(data.decode('utf-8'))


def _validate_episode(filename: str, joint_positions: list, actions: list, frames: list) -> None:
    """Log warnings for incomplete episodes."""
    if not joint_positions:
        logger.warning(f'{filename}: No joint position data found')
    if not actions:
        logger.warning(f'{filename}: No action data found')
    if not frames:
        logger.warning(f'{filename}: No camera frames found')
    if joint_positions and actions:
        ratio = len(actions) / len(joint_positions)
        if ratio < 0.8 or ratio > 1.2:
            logger.warning(
                f'{filename}: Action/observation mismatch — '
                f'{len(joint_positions)} observations vs {len(actions)} actions'
            )


# =============================================================================
# Step 2: LeRobot Format Packaging (v3.0)
# =============================================================================


DEFAULT_TASK = 'unspecified task'
CODEBASE_VERSION = 'v3.0'
VIDEO_KEY = 'observation.images.top'
DATA_FILE = 'data/chunk-000/file-000.parquet'
VIDEO_FILE = f'videos/{VIDEO_KEY}/chunk-000/file-000.mp4'
EPISODES_FILE = 'meta/episodes/chunk-000/file-000.parquet'
EPISODE_COLUMNS = [
    'episode_index', 'tasks', 'length', 'data/chunk_index', 'data/file_index',
    'dataset_from_index', 'dataset_to_index',
    f'videos/{VIDEO_KEY}/chunk_index', f'videos/{VIDEO_KEY}/file_index',
    f'videos/{VIDEO_KEY}/from_timestamp', f'videos/{VIDEO_KEY}/to_timestamp',
    'meta/episodes/chunk_index', 'meta/episodes/file_index',
    'notes', 'recorded_at', 'source_file',
]


def measure_fps(episodes: list[dict[str, Any]]) -> int:
    """
    Dataset FPS measured from the recorded timestamps.

    The recorder targets a frame rate but on a laptop it typically achieves a
    bit less (camera read + JPEG encode + two serial buses). Labelling the
    dataset with the target instead of the real rate makes videos play too fast
    and drift from the joint data. LeRobot needs one integer FPS per dataset, so
    use the median of the per-episode measured rates, rounded.
    """
    rates = []
    for ep in episodes:
        ts = ep.get('timestamps') or []
        if len(ts) >= 2 and ts[-1] > ts[0]:
            rates.append((len(ts) - 1) / (ts[-1] - ts[0]))
    if not rates:
        logger.warning(f'No usable timestamps — falling back to {CAMERA_FPS} fps')
        return CAMERA_FPS
    fps = max(1, int(round(float(np.median(rates)))))
    logger.info(f'Measured frame rates: {[round(r, 1) for r in rates]} -> dataset fps {fps}')
    return fps


def convert_to_lerobot_v3(episodes: list[dict[str, Any]], output_dir: Path) -> Path:
    """
    Convert extracted episodes to the LeRobot Dataset v3.0 format.

    v3 stores many episodes per file and finds each episode through the metadata:

        dataset/
        ├── data/chunk-000/file-000.parquet            every frame (state, action, indices)
        ├── videos/observation.images.top/chunk-000/file-000.mp4
        │                                              every episode's frames, one after the other
        ├── meta/
        │   ├── info.json                              features, fps, path templates
        │   ├── stats.json                             normalization statistics
        │   ├── tasks.parquet                          task text -> task_index
        │   └── episodes/chunk-000/file-000.parquet    per-episode length, task, row and video offsets
        └── README.md

    A workshop dataset (a few hundred MB at most) fits in one file of each kind.
    """
    logger.info(f'Converting {len(episodes)} episodes to LeRobot Dataset v3.0')

    dataset_dir = output_dir / 'dataset'
    data_path = dataset_dir / DATA_FILE
    video_path = dataset_dir / VIDEO_FILE
    episodes_path = dataset_dir / EPISODES_FILE
    meta_dir = dataset_dir / 'meta'
    for p in (data_path, video_path, episodes_path):
        p.parent.mkdir(parents=True, exist_ok=True)

    fps = measure_fps(episodes)
    tasks: list[str] = []  # task_index -> task text, in first-seen order
    states, actions, frame_rows, video_frames, episode_rows = [], [], [], [], []

    for episode in episodes:
        source = episode['metadata'].get('source_file', 'episode')
        # One row per frame that has a state, an action and a camera image, so the
        # video and the table stay frame-aligned.
        num_frames = min(len(episode['joint_positions']), len(episode['actions']), len(episode['camera_frames']))
        if num_frames == 0:
            logger.warning(f'{source} has no frames with state, action and camera image — skipping')
            continue
        # Index only the episodes we actually keep, so indices stay contiguous.
        ep_idx = len(episode_rows)
        task = str(episode['metadata'].get('task') or DEFAULT_TASK).strip() or DEFAULT_TASK
        if task not in tasks:
            tasks.append(task)
        task_index = tasks.index(task)
        start = len(frame_rows)
        for frame_idx in range(num_frames):
            states.append(_pad_or_truncate(np.asarray(episode['joint_positions'][frame_idx], dtype=np.float32), NUM_JOINTS))
            actions.append(_pad_or_truncate(np.asarray(episode['actions'][frame_idx], dtype=np.float32), NUM_JOINTS))
            # LeRobot convention: seconds since episode start, frame_index / fps,
            # so frames line up with the video (encoded at the same fps).
            frame_rows.append((frame_idx / fps, frame_idx, ep_idx, start + frame_idx, task_index))
        video_frames.extend(episode['camera_frames'][:num_frames])
        meta = episode['metadata']
        episode_rows.append({
            'episode_index': ep_idx,
            'tasks': [task],
            'length': num_frames,
            'data/chunk_index': 0,
            'data/file_index': 0,
            'dataset_from_index': start,
            'dataset_to_index': start + num_frames,
            f'videos/{VIDEO_KEY}/chunk_index': 0,
            f'videos/{VIDEO_KEY}/file_index': 0,
            f'videos/{VIDEO_KEY}/from_timestamp': start / fps,
            f'videos/{VIDEO_KEY}/to_timestamp': (start + num_frames) / fps,
            'meta/episodes/chunk_index': 0,
            'meta/episodes/file_index': 0,
            # Not read by LeRobot; kept so you can trace an episode back to its recording.
            'notes': str(meta.get('notes', '')),
            'recorded_at': str(meta.get('recorded_at', '')),
            'source_file': str(meta.get('source_file', '')),
        })

    total_frames = len(frame_rows)
    state_arr = np.array(states, dtype=np.float32).reshape(-1, NUM_JOINTS)
    action_arr = np.array(actions, dtype=np.float32).reshape(-1, NUM_JOINTS)
    cols = list(zip(*frame_rows)) if frame_rows else [[], [], [], [], []]

    # data/: one row per frame, with the column types LeRobot writes itself.
    vec = pa.list_(pa.float32(), NUM_JOINTS)
    data = pa.table({
        'observation.state': pa.FixedSizeListArray.from_arrays(pa.array(state_arr.ravel(), pa.float32()), NUM_JOINTS),
        'action': pa.FixedSizeListArray.from_arrays(pa.array(action_arr.ravel(), pa.float32()), NUM_JOINTS),
        'timestamp': pa.array(cols[0], pa.float32()),
        'frame_index': pa.array(cols[1], pa.int64()),
        'episode_index': pa.array(cols[2], pa.int64()),
        'index': pa.array(cols[3], pa.int64()),
        'task_index': pa.array(cols[4], pa.int64()),
    }, schema=pa.schema([
        ('observation.state', vec), ('action', vec), ('timestamp', pa.float32()),
        ('frame_index', pa.int64()), ('episode_index', pa.int64()), ('index', pa.int64()), ('task_index', pa.int64()),
    ]))
    pq.write_table(data, data_path)
    logger.info(f'Wrote {total_frames} frames to {data_path}')

    # videos/: every kept frame, episode after episode, at the dataset fps.
    if video_frames:
        _encode_frames_to_mp4(video_frames, video_path, fps)
    height, width = _video_size(video_path) if video_path.is_file() else (IMAGE_HEIGHT, IMAGE_WIDTH)

    # meta/tasks.parquet: the task text is the index, task_index the column.
    pd.DataFrame({'task_index': range(len(tasks))}, index=pd.Index(tasks, name='task')).to_parquet(meta_dir / 'tasks.parquet')
    pd.DataFrame(episode_rows, columns=EPISODE_COLUMNS).to_parquet(episodes_path, index=False)

    # meta/stats.json: what training uses to normalize inputs and outputs.
    stats = {
        'observation.state': _stats(state_arr),
        'action': _stats(action_arr),
        'timestamp': _stats(np.array(cols[0], dtype=np.float64).reshape(-1, 1)),
        'frame_index': _stats(np.array(cols[1], dtype=np.float64).reshape(-1, 1)),
        'episode_index': _stats(np.array(cols[2], dtype=np.float64).reshape(-1, 1)),
        'index': _stats(np.array(cols[3], dtype=np.float64).reshape(-1, 1)),
        'task_index': _stats(np.array(cols[4], dtype=np.float64).reshape(-1, 1)),
    }
    image_stats = _image_stats(video_path, total_frames) if video_path.is_file() else None
    if image_stats:
        stats[VIDEO_KEY] = image_stats
    with open(meta_dir / 'stats.json', 'w', encoding='utf-8') as f:
        json.dump(stats, f, indent=2)

    def scalar(dtype: str) -> dict:
        return {'dtype': dtype, 'shape': [1], 'names': None}

    info = {
        'codebase_version': CODEBASE_VERSION,
        'robot_type': 'so101_follower',
        'total_episodes': len(episode_rows),
        'total_frames': total_frames,
        'total_tasks': len(tasks),
        'chunks_size': 1000,
        'data_files_size_in_mb': 100,
        'video_files_size_in_mb': 200,
        'fps': fps,
        'splits': {'train': f'0:{len(episode_rows)}'},
        'data_path': 'data/chunk-{chunk_index:03d}/file-{file_index:03d}.parquet',
        'video_path': 'videos/{video_key}/chunk-{chunk_index:03d}/file-{file_index:03d}.mp4',
        'features': {
            'observation.state': {'dtype': 'float32', 'shape': [NUM_JOINTS], 'names': JOINT_NAMES},
            'action': {'dtype': 'float32', 'shape': [NUM_JOINTS], 'names': JOINT_NAMES},
            VIDEO_KEY: {
                'dtype': 'video',
                'shape': [height, width, 3],
                'names': ['height', 'width', 'channels'],
                'info': {
                    'video.height': height,
                    'video.width': width,
                    'video.codec': 'h264',
                    'video.pix_fmt': 'yuv420p',
                    'video.is_depth_map': False,
                    'video.fps': fps,
                    'video.channels': 3,
                    'has_audio': False,
                },
            },
            'timestamp': scalar('float32'),
            'frame_index': scalar('int64'),
            'episode_index': scalar('int64'),
            'index': scalar('int64'),
            'task_index': scalar('int64'),
        },
    }
    with open(meta_dir / 'info.json', 'w', encoding='utf-8') as f:
        json.dump(info, f, indent=2)

    readme_content = f"""---
license: apache-2.0
task_categories:
  - robotics
tags:
  - LeRobot
  - physical-ai
  - mcap
  - teleoperation
configs:
  - config_name: default
    data_files: data/*/*.parquet
---
# Physical AI Workshop Dataset

LeRobot dataset (format v3.0) converted from MCAP teleoperation recordings with Amazon SageMaker AI.

## Dataset Info
- **Robot**: SO-101 (5 arm joints + gripper)
- **Episodes**: {len(episode_rows)}
- **Total frames**: {total_frames}
- **FPS**: {fps}
- **Source format**: MCAP

## Tasks
{chr(10).join(f'- {t}' for t in tasks) or '- (none)'}

## Features
- `observation.state`: Joint positions [6] (5 joints + gripper)
- `observation.images.top`: Top camera RGB video
- `action`: Commanded joint positions [6]
"""
    with open(dataset_dir / 'README.md', 'w', encoding='utf-8') as f:
        f.write(readme_content)

    logger.info(f'LeRobot v3 dataset saved to {dataset_dir}')
    return dataset_dir


def _stats(values: np.ndarray) -> dict[str, list]:
    """Per-dimension statistics in the layout of LeRobot's meta/stats.json."""
    if values.size == 0:
        return {}
    v = values.astype(np.float64)
    out = {'min': v.min(axis=0), 'max': v.max(axis=0), 'mean': v.mean(axis=0), 'std': v.std(axis=0)}
    for q in (1, 10, 50, 90, 99):
        out[f'q{q:02d}'] = np.quantile(v, q / 100, axis=0)
    result = {k: a.tolist() for k, a in out.items()}
    result['count'] = [int(len(v))]
    return result


def _image_stats(video_path: Path, total_frames: int, max_samples: int = 300) -> dict[str, list] | None:
    """
    Per-channel image statistics (pixel values scaled to 0-1, shape [3, 1, 1]) from up to
    max_samples frames of the video, downscaled, like LeRobot computes them.
    """
    step = max(1, total_frames // max_samples)
    cmd = [
        FFMPEG, '-v', 'error', '-i', str(video_path),
        '-vf', f'select=not(mod(n\\,{step})),scale=160:120',
        '-fps_mode', 'vfr', '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-',
    ]
    # cmd is a list (no shell); every element is a constant, a number, or a path this script created.
    result = subprocess.run(cmd, capture_output=True, check=False)  # nosec B603  # nosemgrep: dangerous-subprocess-use-audit
    if result.returncode != 0 or not result.stdout:
        logger.error(f'Could not sample video frames for image statistics: {result.stderr.decode()[-500:]}')
        return None
    pixels = np.frombuffer(result.stdout, dtype=np.uint8).reshape(-1, 3).astype(np.float64) / 255.0
    stats = _stats(pixels)
    stats.pop('count', None)
    out = {k: [[[x]] for x in v] for k, v in stats.items()}
    out['count'] = [len(result.stdout) // (160 * 120 * 3)]  # sampled frames
    return out


def _video_size(video_path: Path) -> tuple[int, int]:
    """(height, width) of the encoded video, read with ffprobe."""
    cmd = [FFPROBE, '-v', 'error', '-select_streams', 'v:0', '-show_entries', 'stream=width,height',
           '-of', 'json', str(video_path)]
    # cmd is a list (no shell); every element is a constant or a path this script created.
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)  # nosec B603  # nosemgrep: dangerous-subprocess-use-audit
    try:
        stream = json.loads(result.stdout)['streams'][0]
        return int(stream['height']), int(stream['width'])
    except (ValueError, KeyError, IndexError):
        logger.warning(f'Could not read the video size; assuming {IMAGE_WIDTH}x{IMAGE_HEIGHT}')
        return IMAGE_HEIGHT, IMAGE_WIDTH


def _pad_or_truncate(arr: np.ndarray, target_len: int) -> np.ndarray:
    """Pad with zeros or truncate array to target length."""
    if len(arr) >= target_len:
        return arr[:target_len]
    return np.pad(arr, (0, target_len - len(arr)), constant_values=0.0)


# H.264 with a keyframe every 2 frames, so LeRobot can seek to any timestamp quickly.
X264_ARGS = ['-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-g', '2', '-crf', '23', '-preset', 'fast']


def _encode_frames_to_mp4(frames: list[bytes], output_path: Path, fps: int = CAMERA_FPS) -> None:
    """
    Encode camera frames to one MP4 using ffmpeg, at the dataset fps.

    Frames can be either:
    - Raw RGB bytes (WIDTH * HEIGHT * 3)
    - JPEG-encoded bytes (variable length)
    """
    if not frames:
        return
    try:
        is_jpeg = frames[0][:2] == b'\xff\xd8'
        if is_jpeg:
            _encode_jpeg_frames_to_mp4(frames, output_path, fps)
        else:
            _encode_raw_frames_to_mp4(frames, output_path, fps)
        logger.info(f'Encoded {len(frames)} frames to {output_path}')
    except Exception as e:
        logger.error(f'Failed to encode video: {e}')


def _encode_raw_frames_to_mp4(frames: list[bytes], output_path: Path, fps: int) -> None:
    """Encode raw RGB frames to MP4 via ffmpeg pipe."""
    cmd = [
        FFMPEG, '-y',
        '-f', 'rawvideo',
        '-vcodec', 'rawvideo',
        '-s', f'{IMAGE_WIDTH}x{IMAGE_HEIGHT}',
        '-pix_fmt', 'rgb24',
        '-r', str(int(fps)),
        '-i', '-',
        *X264_ARGS,
        str(output_path),
    ]
    # cmd is a list (no shell); every element is a constant, a number, or a path this script created.
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)  # nosec B603  # nosemgrep: dangerous-subprocess-use-audit
    for frame in frames:
        proc.stdin.write(frame)
    proc.stdin.close()
    proc.wait()
    if proc.returncode != 0:
        stderr = proc.stderr.read().decode()
        logger.error(f'ffmpeg error: {stderr}')


def _encode_jpeg_frames_to_mp4(frames: list[bytes], output_path: Path, fps: int) -> None:
    """Encode JPEG frames to MP4 by writing to temp dir then using ffmpeg."""
    with tempfile.TemporaryDirectory() as tmpdir:
        for i, frame in enumerate(frames):
            frame_path = Path(tmpdir) / f'frame_{i:06d}.jpg'
            with open(frame_path, 'wb') as f:
                f.write(frame)
        cmd = [
            FFMPEG, '-y',
            '-framerate', str(int(fps)),
            '-i', str(Path(tmpdir) / 'frame_%06d.jpg'),
            *X264_ARGS,
            str(output_path),
        ]
        # cmd is a list (no shell); every element is a constant, a number, or a path this script created.
        result = subprocess.run(cmd, capture_output=True, text=True, check=False)  # nosec B603  # nosemgrep: dangerous-subprocess-use-audit
        if result.returncode != 0:
            logger.error(f'ffmpeg error: {result.stderr}')


# =============================================================================
# Step 3: Push to HuggingFace Hub
# =============================================================================


def push_to_huggingface(dataset_dir: Path, credentials: dict[str, str]) -> None:
    """Push the converted dataset to HuggingFace Hub."""
    from huggingface_hub import HfApi
    from huggingface_hub.errors import HfHubHTTPError

    token = credentials['token']
    repo_id = credentials.get('repo_id', '')

    if not repo_id:
        logger.warning('No repo_id configured — skipping HuggingFace push')
        return

    logger.info(f'Pushing dataset to HuggingFace Hub: {repo_id}')

    api = HfApi(token=token)

    # Create the repo if it doesn't exist, as PRIVATE: the dataset contains camera
    # images. An existing repo keeps its visibility (participants make it public
    # themselves once they've checked the videos).
    try:
        api.create_repo(repo_id=repo_id, repo_type='dataset', exist_ok=True, private=True)
    except HfHubHTTPError as e:
        # A fine-grained token limited to one existing repository can't create repos.
        # Carry on: the upload below fails with a clear error if the repo is missing.
        logger.warning(f'Could not create or check the repository ({e}); trying to upload to it anyway')

    # Upload the entire dataset directory
    api.upload_folder(
        folder_path=str(dataset_dir),
        repo_id=repo_id,
        repo_type='dataset',
        commit_message='Update LeRobot dataset from MCAP conversion pipeline',
    )
    # LeRobot loads a Hub dataset at the tag of its codebase version, and refuses untagged datasets.
    api.create_tag(repo_id=repo_id, tag=CODEBASE_VERSION, repo_type='dataset', exist_ok=True)

    logger.info(f'Successfully pushed dataset to https://huggingface.co/datasets/{repo_id}')


# =============================================================================
# Main
# =============================================================================


def main() -> None:
    """Main entry point for the SageMaker Processing Job."""
    logger.info('=' * 60)
    logger.info('MCAP → LeRobot v3 Conversion Pipeline')
    logger.info('=' * 60)
    logger.info(f'Input directory:  {INPUT_DIR}')
    logger.info(f'Output directory: {OUTPUT_DIR}')

    # Find all MCAP files in the input directory
    mcap_files = sorted(INPUT_DIR.glob('**/*.mcap'))

    if not mcap_files:
        logger.warning(f'No MCAP files found in {INPUT_DIR}')
        logger.info('Creating empty dataset placeholder')

    logger.info(f'Found {len(mcap_files)} MCAP file(s)')

    # Step 1: MCAP parsing + frame extraction
    logger.info('-' * 40)
    logger.info('Step 1: MCAP parsing + frame extraction')
    logger.info('-' * 40)

    episodes = []
    for mcap_path in mcap_files:
        try:
            episode = read_mcap_episode(mcap_path)
            episodes.append(episode)
        except Exception as e:
            logger.error(f'Failed to process {mcap_path}: {e}')
            continue

    # Step 2: LeRobot format packaging
    logger.info('-' * 40)
    logger.info('Step 2: LeRobot v3 format packaging')
    logger.info('-' * 40)

    dataset_dir = convert_to_lerobot_v3(episodes, OUTPUT_DIR)

    # Step 3: Push to HuggingFace Hub (if configured)
    logger.info('-' * 40)
    logger.info('Step 3: HuggingFace Hub push')
    logger.info('-' * 40)

    hf_credentials = get_hf_credentials()
    if hf_credentials:
        try:
            push_to_huggingface(dataset_dir, hf_credentials)
        except Exception as e:
            logger.error(f'Failed to push to HuggingFace Hub: {e}')
            logger.info('Dataset is still saved to S3 via SageMaker output')
    else:
        logger.info('HuggingFace Hub push skipped (not configured)')

    logger.info('=' * 60)
    logger.info('MCAP → LeRobot v3 conversion complete')
    logger.info('=' * 60)


if __name__ == '__main__':
    main()
