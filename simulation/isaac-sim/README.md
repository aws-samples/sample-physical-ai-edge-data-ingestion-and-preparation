# B.2 Simulated Digital Twin: Isaac Sim on EC2

SO-101 keyboard teleoperation in NVIDIA Isaac Sim 6.2.0, seen through an Amazon DCV remote desktop,
recording MCAP episodes that `processing/convert_mcap_to_lerobot.py` reads
unchanged. Participant guide: `docs/B2-simulated-isaac-sim.md`.

| Path | What it is |
|---|---|
| `infra/isaac-sim-stack.yaml` | CloudFormation: VPC with private subnets and a NAT gateway, GPU Auto Scaling group of 1 (type/zone fallback), security group with no inbound rules, desktop password secret, instance role |
| `sim/so101_teleop.py` | Isaac Sim app: livestream, keyboard, status panel, recording loop |
| `sim/scene.py` | URDF import (cached), table, brick, bowl, top camera |
| `sim/teleop.py` | Key map and joint-target logic (no Isaac Sim dependency) |
| `sim/mcap_episode_writer.py` | MCAP writer matching the Part C converter's topics |
| `scripts/bootstrap.sh` | First-boot setup on the instance |
| `scripts/start-sim.sh` | up / down / restart / wait / status / logs (`SIM_MODE=stock` for plain Isaac Sim) |
| `scripts/idle-stop.sh` | Stops the instance after `IdleStopMinutes` without a desktop or Session Manager connection |
| `scripts/desktop.sh`, `scripts/desktop-session.sh` | The DCV remote desktop session: desktop, and the web viewer in a Chrome window on the instance |
| `scripts/upload-episodes.sh` | Check, upload to `raw-episodes/`, announce on IoT |
| `scripts/greengrass-setup.sh` | Make the instance the Part A Greengrass core device and let `com.workshop.EpisodeUploader` upload episodes (the B.2 default) |
| `scripts/check-episode.py` | Validates `.mcap` files; `--convert` runs the Part C converter |
| `scripts/build-assets.sh` | Builds (and uploads) `dist/isaac-sim-assets.zip` |
| `scripts/deploy-stack.sh` | Authoring/test deploy with Region fallback |

## Deploy

```bash
# Use credentials for an AWS account you own (for example AWS_PROFILE=<your-profile>).
B=<S3BucketName of the pai-edge-workshop stack>
# Helper files: the Part A stack already stored them in the bucket (assets/isaac-sim-assets.zip).
./scripts/deploy-stack.sh "$B"
# To test local changes instead: build, upload, and pass the link (its SHA-256 is computed for you).
./scripts/build-assets.sh "s3://$B/sim-assets/"
./scripts/deploy-stack.sh "$B" "s3://$B/sim-assets/isaac-sim-assets.zip"
```

Participants create the stack from the `SimulatorTemplateUrl` output of the Part A stack, with the
`SimulatorDeployRoleName` role as the CloudFormation service role, and keep
`HelperBundleUrl` empty. Their `ParticipantId` parameter must match the Part A stack (default `participant01`). With the default, the instance checks the helper files against the `SimulatorBundleSha256` output of the Part A stack. They open the simulator with the `TunnelCommand` output (Session Manager
port forwarding to port 8080, a loopback-only nginx proxy in front of DCV on 8443), then sign in at
`http://localhost:8080` as `ubuntu` with the password in the `DesktopPasswordSecret` secret.

## NVIDIA software and licenses

This sample does not include or redistribute any NVIDIA software. The instance pulls the
`nvcr.io/nvidia/isaac-sim` container from NVIDIA NGC when it first starts, and you must accept
NVIDIA's terms to use it: the Isaac Sim source code is Apache-2.0, but the container also holds
Omniverse Kit and other NVIDIA components under the
[NVIDIA Isaac Sim Additional Software and Materials License](https://www.nvidia.com/en-us/agreements/enterprise-software/isaac-sim-additional-software-and-materials-license/).
Read it before you deploy. The SO-101 robot model is fetched at first start from
[TheRobotStudio/SO-ARM100](https://github.com/TheRobotStudio/SO-ARM100) (Apache-2.0).
The remote desktop software is also downloaded at first start, not redistributed:
[Amazon DCV](https://aws.amazon.com/hpc/dcv/) from AWS (no extra charge on Amazon EC2), and
[Google Chrome](https://www.google.com/chrome/) from Google, under the
[Google Chrome Terms of Service](https://www.google.com/chrome/terms/).
