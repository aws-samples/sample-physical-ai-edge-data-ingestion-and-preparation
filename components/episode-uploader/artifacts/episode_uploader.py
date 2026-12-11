"""
episode-uploader — AWS IoT Greengrass V2 component.

Watches the directory that teleop-recorder writes .mcap episodes to. For each
new, fully-written episode it:

  1. Uploads the file to s3://<bucket>/raw-episodes/<filename>
  2. Publishes episode metadata to the MQTT topic
     physical-ai/episodes/<thing-name>/<id> (the participant's IoT Topic Rule
     routes this to s3://<bucket>/metadata/<id>/<ts>.json). The thing name keeps
     participants sharing an AWS account isolated from each other.
  3. Moves the local file to an "uploaded" subdir so it isn't processed twice

The S3 upload is the source of truth: if the metadata publish fails, the error
is logged and the episode is still marked uploaded (no endless re-upload).

Credentials: on a Greengrass core device, boto3 obtains AWS credentials through
the Token Exchange Service (TES) automatically — no keys on the device. The
GreengrassTokenExchangeRole grants s3:PutObject on the bucket.

MQTT publish uses the Greengrass IPC "IoT Core MQTT" API (publish to AWS IoT
Core), so the recipe must grant aws.greengrass.ipc.mqttproxy for the
physical-ai/episodes/... topics. The cloud IoT policy then only allows the
device's own thing name in the topic.

Configuration (environment variables, set by the recipe from merged config):
    WATCH_DIR     Directory to watch (shared with teleop-recorder OUTPUT_DIR)
    BUCKET_NAME   Destination S3 bucket
    S3_PREFIX     Key prefix for raw episodes (default: raw-episodes/)
    AWS_REGION    Region for boto3 / IPC
    POLL_SECONDS  How often to scan WATCH_DIR (default: 5)
    STABLE_SECONDS  File must be unchanged this long before upload (default: 3)
    RUN_ONCE      If "true", scan once and exit (default: false → run forever)
    AWS_IOT_THING_NAME  Core device thing name. Set by Greengrass for every
                  component; used to build the device-scoped MQTT topic.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import boto3

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - episode-uploader - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)


def _env(name: str, default: str | None = None, required: bool = False) -> str:
    val = os.environ.get(name, default)
    if required and (val is None or val == ""):
        logger.error("Missing required configuration: %s", name)
        sys.exit(2)
    return val  # type: ignore[return-value]


class Config:
    def __init__(self) -> None:
        self.watch_dir = Path(_env("WATCH_DIR", "/tmp/teleop-episodes"))  # nosec B108
        self.bucket = _env("BUCKET_NAME", required=True)
        self.prefix = _env("S3_PREFIX", "raw-episodes/").lstrip("/")
        self.region = _env("AWS_REGION", _env("AWS_DEFAULT_REGION", "us-east-1"))
        self.poll_seconds = float(_env("POLL_SECONDS", "5"))
        self.stable_seconds = float(_env("STABLE_SECONDS", "3"))
        self.run_once = _env("RUN_ONCE", "false").lower() == "true"
        # Provided by the Greengrass nucleus to every component process.
        self.thing_name = _env("AWS_IOT_THING_NAME", "")


def episode_topic(thing_name: str, episode_id: str) -> str:
    """Device-scoped topic; must match the IoT policy and the IoT Topic Rule."""
    return f"physical-ai/episodes/{thing_name}/{episode_id}"


# =============================================================================
# MQTT publish via Greengrass IPC
# =============================================================================
class MqttPublisher:
    """
    Publishes to AWS IoT Core through the Greengrass IPC mqttproxy.

    Falls back to a no-op (with a warning) if the IPC SDK isn't available, so
    uploads still work even when metadata publishing can't run — the dataset
    in S3 is the source of truth.
    """

    def __init__(self) -> None:
        self._client = None
        try:
            import awsiot.greengrasscoreipc
            from awsiot.greengrasscoreipc.model import (  # noqa: F401
                PublishToIoTCoreRequest,
                QOS,
            )

            self._client = awsiot.greengrasscoreipc.connect()
            self._PublishToIoTCoreRequest = PublishToIoTCoreRequest
            self._QOS = QOS
            logger.info("Connected to Greengrass IPC for MQTT publishing")
        except Exception as e:  # noqa: BLE001
            logger.warning("Greengrass IPC unavailable (%s) — metadata publish disabled", e)

    def publish(self, topic: str, payload: dict) -> None:
        if self._client is None:
            logger.info("[skip publish] %s %s", topic, json.dumps(payload))
            return
        req = self._PublishToIoTCoreRequest()
        req.topic_name = topic
        req.qos = self._QOS.AT_LEAST_ONCE
        req.payload = json.dumps(payload).encode("utf-8")
        op = self._client.new_publish_to_iot_core()
        op.activate(req)
        op.get_response().result(timeout=10.0)
        logger.info("Published metadata to %s", topic)


# =============================================================================
# Upload logic
# =============================================================================
def file_is_stable(path: Path, stable_seconds: float) -> bool:
    """True if the file hasn't been modified in the last `stable_seconds`."""
    try:
        age = time.time() - path.stat().st_mtime
        return age >= stable_seconds
    except FileNotFoundError:
        return False


def episode_id_from_filename(path: Path) -> str:
    return path.stem  # e.g. "episode-20240101T120000-abc123"


def upload_episode(cfg: Config, s3, mqtt: MqttPublisher, path: Path) -> None:
    episode_id = episode_id_from_filename(path)
    key = f"{cfg.prefix}{path.name}"

    logger.info("Uploading %s → s3://%s/%s", path.name, cfg.bucket, key)
    s3.upload_file(str(path), cfg.bucket, key)

    # Announce the episode; the participant's IoT rule routes this to metadata/.
    # A publish failure must not block the episode: it's already safe in S3,
    # and raising here would re-upload the same file on every scan.
    if not cfg.thing_name:
        logger.warning("AWS_IOT_THING_NAME not set — skipping metadata publish for %s", episode_id)
    else:
        try:
            mqtt.publish(
                episode_topic(cfg.thing_name, episode_id),
                {
                    "episode_id": episode_id,
                    "thing_name": cfg.thing_name,
                    "s3_uri": f"s3://{cfg.bucket}/{key}",
                    "uploaded_at": datetime.now(timezone.utc).isoformat(),
                    "size_bytes": path.stat().st_size,
                },
            )
        except Exception as e:  # noqa: BLE001
            logger.error("Metadata publish failed for %s (episode is uploaded): %s", episode_id, e)

    # Move to uploaded/ so we don't re-process
    uploaded_dir = cfg.watch_dir / "uploaded"
    uploaded_dir.mkdir(parents=True, exist_ok=True)
    shutil.move(str(path), str(uploaded_dir / path.name))
    logger.info("Done: %s", path.name)


def scan_once(cfg: Config, s3, mqtt: MqttPublisher) -> int:
    count = 0
    for path in sorted(cfg.watch_dir.glob("*.mcap")):
        if not file_is_stable(path, cfg.stable_seconds):
            logger.debug("Skipping %s — still being written", path.name)
            continue
        try:
            upload_episode(cfg, s3, mqtt, path)
            count += 1
        except Exception as e:  # noqa: BLE001
            logger.error("Failed to upload %s: %s", path.name, e)
    return count


def main() -> None:
    cfg = Config()
    cfg.watch_dir.mkdir(parents=True, exist_ok=True)

    logger.info("=" * 60)
    logger.info("episode-uploader starting")
    logger.info("Watch dir:  %s", cfg.watch_dir)
    logger.info("Bucket:     s3://%s/%s", cfg.bucket, cfg.prefix)
    logger.info("Region:     %s", cfg.region)
    logger.info("Mode:       %s", "run-once" if cfg.run_once else "watch")
    logger.info("=" * 60)

    s3 = boto3.client("s3", region_name=cfg.region)
    mqtt = MqttPublisher()

    if cfg.run_once:
        n = scan_once(cfg, s3, mqtt)
        logger.info("Uploaded %d episode(s), exiting (RUN_ONCE)", n)
        return

    while True:
        try:
            scan_once(cfg, s3, mqtt)
        except Exception as e:  # noqa: BLE001
            logger.error("Scan error: %s", e)
        time.sleep(cfg.poll_seconds)


if __name__ == "__main__":
    main()
