# User guide

This guide takes you from an empty AWS account to a LeRobot dataset on the Hugging Face Hub. It covers
the main steps and commands. For the long versions, see [B1-workstation-setup.md](B1-workstation-setup.md) and
[B2-simulated-isaac-sim.md](B2-simulated-isaac-sim.md).

```text
SO-101 arm or Isaac Sim ──> teleop-recorder (Greengrass) ──> .mcap episodes
                                                                 │ episode-uploader
                                                                 ▼
Hugging Face Hub <── SageMaker conversion pipeline <── s3://<bucket>/raw-episodes/
```

Everything below uses the stack name `pai-edge-workshop` and participant ID `participant01`. If you changed them, change them in the commands.

## Before you start

* An AWS account you own, with the AWS CLI configured for it. Check with `aws sts get-caller-identity`.
* A [Hugging Face](https://huggingface.co/join) account. Create a private dataset repository first, then a **fine-grained token** with write access to that repository only. A classic **Write** token works, but can change all your repositories.
* A workstation (macOS on Apple Silicon, or Ubuntu) with Python 3.12 or later, Java 17 and the AWS CLI. The simulated path also needs the Session Manager plugin.
* **Physical path:** an SO-101 leader and follower arm and a camera. **Simulated path:** quota and capacity for a G-family GPU instance (`g6`, `g5` or `g6e`, 8 to 16 vCPUs) in your Region.
* Costs: the stack creates a SageMaker Studio domain, and the simulator creates a GPU instance. Delete both when you finish ([Clean up](#6-clean-up)).

**Safety:** keep hands, cables and people clear of the arm while it is powered. The follower copies the leader immediately and can pinch.

## 1. Deploy the cloud stack

```bash
aws cloudformation deploy \
  --template-file template.yaml \
  --s3-bucket <a-bucket-you-own> \
  --stack-name pai-edge-workshop \
  --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides ParticipantId=participant01
```

It takes about five minutes. The stack creates the S3 bucket, the IoT thing, policy and certificate, the Greengrass components and their
deployment, the SageMaker pipeline and the processing image. Read the outputs you need later:

```bash
aws cloudformation describe-stacks --stack-name pai-edge-workshop \
  --query "Stacks[0].Outputs[].[OutputKey,OutputValue]" --output table
```

Check it works: in **AWS IoT Core > MQTT test client**, subscribe to `physical-ai/#` and publish this to
`physical-ai/episodes/<IoTThingName>/test-episode`:

```json
{ "episode_id": "test-episode", "task": "smoke-test", "num_frames": 0 }
```

A JSON file should appear within seconds under `s3://<S3BucketName>/metadata/test-episode/`.

## 2. Set up the edge device

Install AWS IoT Greengrass on your workstation so it becomes the core device for the IoT thing the stack created.
Follow [B1-workstation-setup.md](B1-workstation-setup.md). In short:

1. Install Java 17 and Python 3.12.
2. Download the device certificate from Secrets Manager (`CertificateSecretName` output) into `~/.greengrass/certs/`. Create the folder with `chmod 700` and set `chmod 600` on the private key. Don't put it in synced or backed-up folders.
3. Write the nucleus `config.yaml` with your `IoTThingName`, `RoleAliasName` and the two IoT endpoints, then start the nucleus with `--provision false`.
4. Check that the core device is `HEALTHY` (`aws greengrassv2 get-core-device`).

On macOS, run Greengrass in Terminal.app, which needs camera access for the recorder.
The stack has already deployed `com.workshop.TeleopRecorder` and `com.workshop.EpisodeUploader` to the device's thing group, so they start once the nucleus connects.

## 3. Get a robot

**Option A. SO-101 arm.** Install LeRobot (`pip install "lerobot[feetech]"`) and follow the
[LeRobot SO-101 guide](https://huggingface.co/docs/lerobot/so101) to find the ports (`lerobot-find-port`) and calibrate both arms
(`lerobot-calibrate`). Use the IDs `my_follower_arm` and `my_leader_arm`, or set `RobotId` and `TeleopId` on the component.
Then give the recorder your ports and camera. Write them to a small file on the edge device. The recorder checks
for it every few seconds and connects to the arms, so put the follower in a safe position first:

```bash
mkdir -p /tmp/teleop-episodes
cat > /tmp/teleop-episodes/recorder.json <<'JSON'
{"RobotPort": "/dev/tty.usbmodemXXXX", "TeleopPort": "/dev/tty.usbmodemYYYY", "CameraIndex": 0}
JSON
```

`/tmp` is emptied when the computer restarts. Write the file again after a restart.

**Option B. Simulated SO-101 in NVIDIA Isaac Sim.** Deploy `simulation/isaac-sim/infra/isaac-sim-stack.yaml` and drive the arm from the keyboard in your browser.
It records episodes in the same format. See [B2-simulated-isaac-sim.md](B2-simulated-isaac-sim.md) and
[`simulation/isaac-sim/README.md`](../simulation/isaac-sim/README.md). You accept NVIDIA's terms when you deploy it (see [THIRD-PARTY-LICENSES.md](../THIRD-PARTY-LICENSES.md)).

## 4. Record episodes

An episode is one attempt at the task, for example "put the red brick in the bowl". Record at least 10 (30 or more is better).
Make every saved episode complete the task, and vary the start positions a little.

**Physical arm:** with the recorder running, open a terminal on the edge device and run:

```bash
python3 /tmp/teleop-episodes/record.py
```

Choose how many episodes to record and type the task once. Press **Enter** to start and stop each episode.
The recorder keeps the follower mirroring the leader the whole time and saves each episode as one `.mcap` file.
`episode-uploader` then uploads it to `s3://<S3BucketName>/raw-episodes/` and announces it on `physical-ai/episodes/<IoTThingName>/<id>`.

**Simulator:** press **Enter** to start and save an episode, **Backspace** to discard it. After `greengrass-setup.sh` (B.2), `episode-uploader` on the instance uploads each episode by itself. Without Greengrass, run `upload-episodes.sh` on the instance (see the B.2 guide).

Check the upload:

```bash
aws s3 ls s3://<S3BucketName>/raw-episodes/
tail -f ~/greengrass/v2/logs/com.workshop.EpisodeUploader.log
```

## 5. Convert and publish the dataset

**Store your Hugging Face token** in the secret the stack created (`HfTokenSecretName` output). The converter pushes a **private** dataset
repository and creates it if it doesn't exist:

```bash
aws secretsmanager put-secret-value \
  --secret-id <HfTokenSecretName> \
  --secret-string '{"token": "<your-hf-write-token>", "repo_id": "<your-hf-username>/physical-ai-lerobot-dataset"}'
```

**Run the conversion.** The pipeline reads `raw-episodes/` and writes to `lerobot-datasets/` by default:

```bash
aws sagemaker start-pipeline-execution --pipeline-name <PipelineName>
aws sagemaker list-pipeline-executions --pipeline-name <PipelineName> --max-results 1
```

You can also open **SageMaker Studio** (`StudioDomainId` and `StudioUserProfileName` outputs) and watch it there. It takes a few minutes.
The result is a LeRobot v3 dataset (Parquet files, MP4 video and `meta/`) in `s3://<S3BucketName>/lerobot-datasets/`, and, with the secret filled in,
in your Hugging Face repository at `https://huggingface.co/datasets/<your-hf-username>/physical-ai-lerobot-dataset`.
Open it on the Hub to replay the episodes in the dataset viewer. The frames can show people, so check them before you make the repository public. If the token or `repo_id` is missing, the job skips the push and keeps the dataset in S3.

## 6. Clean up

1. Delete the simulator stack, if you created one, and wait until it's gone. CloudFormation deletes it with a role
   from the main stack, so delete it first.
2. Note the device certificate ID, delete the main stack (it empties its bucket itself), then delete the certificate:
   ```bash
   CERT_ID=$(aws cloudformation describe-stacks --stack-name pai-edge-workshop \
     --query "Stacks[0].Outputs[?OutputKey=='CertificateArn'].OutputValue" --output text | cut -d/ -f2)
   aws cloudformation delete-stack --stack-name pai-edge-workshop
   aws cloudformation wait stack-delete-complete --stack-name pai-edge-workshop
   aws iot update-certificate --certificate-id "$CERT_ID" --new-status INACTIVE
   aws iot delete-certificate --certificate-id "$CERT_ID"
   ```
3. Stop the Greengrass nucleus on your device and remove `~/greengrass` and `~/.greengrass`.
4. Revoke the Hugging Face token you created, and delete the dataset on the Hub if you don't want to keep it.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| Stack fails while creating the processing image or components | Open the CodeBuild log group `/pai-edge-workshop/codebuild/...`. Make sure `AssetsUrl` is reachable and the file's SHA-256 matches `Mappings.Assets.Bundle.Sha256` in `template.yaml`. |
| Nucleus can't connect | The certificate is attached to the thing and policy (the stack does this), the IoT endpoints in `config.yaml` are correct, and `AmazonRootCA1.pem` is in place. |
| `teleop-recorder` does nothing | It waits until `/tmp/teleop-episodes/recorder.json` gives `RobotPort` and `TeleopPort`. Check `~/greengrass/v2/logs/com.workshop.TeleopRecorder.log`. It also needs Python 3.12 or later. |
| `record.py` says the recorder isn't running | The component isn't `RUNNING`. Check it with the Greengrass log, and use the native install on macOS. |
| No files in `raw-episodes/` | Look at the `EpisodeUploader` log. The uploader waits a few seconds until a file stops growing before uploading. |
| Conversion job succeeds but nothing reaches the Hub | The secret still holds the placeholder token or `repo_id`, or the token doesn't have write access to that repository. Check the SageMaker processing job logs. |
| Simulator desktop doesn't load | The Session Manager tunnel isn't running: run the `TunnelCommand` output again (it needs the Session Manager plugin), then open `http://localhost:8080`. If the instance stopped for being idle, start it first. |
