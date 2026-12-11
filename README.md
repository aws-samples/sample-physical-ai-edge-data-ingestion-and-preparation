# Edge Data Ingestion and Preparation for Physical AI

An end-to-end sample for physical AI data pipelines on AWS: record robot teleoperation at the edge,
ingest it to the cloud with AWS IoT Greengrass, convert it to the LeRobot dataset format with Amazon SageMaker,
and publish it to the Hugging Face Hub.

> **This is a workshop companion and a sample, not production software.** It creates AWS resources that
> cost money while they run (a SageMaker Studio domain, and optionally a GPU instance), and some choices
> favor simplicity over hardening. Read [Security considerations](#security-considerations) and [Cost and cleanup](#cost-and-cleanup)
> before you deploy. Keep hands and people clear of the robot arm while it is powered. You are responsible for reviewing the code and the licenses of everything it installs.

![End-to-end workshop architecture in three parts. Part B, edge and teleoperation: the robot is an SO-101 arm, or an NVIDIA Isaac Sim digital twin on an Amazon EC2 GPU instance. The edge device is a workstation (macOS or Ubuntu) running an AWS IoT Greengrass core device; Raspberry Pi 5 and NVIDIA Jetson Thor are coming soon. Its teleoperation recorder writes .mcap episodes, and its episode uploader sends the .mcap files to Amazon S3 over HTTPS and the episode metadata to AWS IoT Core over MQTT. Part A, cloud stack: AWS CloudFormation provisions AWS IoT Core, the Amazon S3 bucket for raw .mcap files, AWS Secrets Manager for the device certificate and the HuggingFace token, and Amazon SageMaker AI. Part C, data prep and visualization: Amazon SageMaker AI reads the .mcap files, converts them to a LeRobot v3 dataset in Amazon S3 and pushes it to the HuggingFace Hub, where the workshop participant can view and share it](docs/images/workshop-architecture.png)

## What it does

| Part | What you build |
| --- | --- |
| **A. Cloud stack** | One CloudFormation stack (`template.yaml`): an S3 bucket for raw episodes, AWS IoT Core thing, policy and certificate, Greengrass token exchange role, a SageMaker conversion pipeline and Studio domain, and the CodeBuild project that builds the processing image. |
| **B. Edge teleoperation** | Install AWS IoT Greengrass on your workstation (macOS or Ubuntu), get the two components the stack deployed (`teleop-recorder` and `episode-uploader`), and record episodes from an SO-101 arm, or from the simulated arm in NVIDIA Isaac Sim, as MCAP files uploaded to S3. |
| **C. Data preparation** | Convert the MCAP episodes to a LeRobot v3 dataset (Parquet and MP4) with a SageMaker processing job, and push it to the Hugging Face Hub. |

## Repository layout

| Path | Contents |
| --- | --- |
| `template.yaml` | The Part A CloudFormation stack |
| `components/` | Greengrass components: `teleop-recorder` and `episode-uploader` |
| `processing/` | The MCAP to LeRobot converter and its Dockerfile (SageMaker processing image) |
| `simulation/isaac-sim/` | Optional Part B path: SO-101 in NVIDIA Isaac Sim on EC2, with its own CloudFormation template |
| `scripts/` | `build-assets.sh`, which builds `dist/workshop-assets.zip` |
| `dist/` | `workshop-assets.zip`, the bundle the stack downloads (its SHA-256 is pinned in `template.yaml`) |
| `docs/` | The [user guide](docs/USER_GUIDE.md), the workstation (B.1) and simulator (B.2) pages of the workshop (without their screenshots), and the architecture diagrams |
| `tests/` | Tests that run without hardware or AWS |

## Prerequisites

* An AWS account you own, and credentials for it with permission to create IAM roles, IoT, S3, SageMaker, ECR, CodeBuild, Lambda and CloudFormation resources.
* A Hugging Face account and a token with write access (Part C).
* For the physical path: an SO-101 leader and follower arm and a camera. For the simulated path: a Region with GPU capacity (`g5`-class instances) and quota for them.
* A workstation (macOS on Apple Silicon, or Ubuntu) with Python 3.12 or later, Java 17 and the AWS CLI. The simulated path also needs the Session Manager plugin for the AWS CLI.

## Deploy the cloud stack (Part A)

The stack downloads `workshop-assets.zip` (Greengrass component files and the processing image source) from
the `AssetsUrl` parameter and refuses any file whose SHA-256 differs from the one pinned in `template.yaml` (`Mappings.Assets.Bundle.Sha256`).
The default `AssetsUrl` points at this repository's `v1.0.6` release. The same file is in this repository as `dist/workshop-assets.zip`: attach it to that release.

```bash
aws cloudformation deploy \
  --template-file template.yaml \
  --s3-bucket <a-bucket-you-own> \
  --stack-name pai-edge-workshop \
  --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides ParticipantId=participant01
```

The template is larger than the 51,200 characters the CLI accepts inline, so `--s3-bucket` is required.
Tested in `us-east-1` and `us-west-2`. The bucket for `--s3-bucket` must be in the Region you deploy to.
The deploy takes about five minutes. Resources are named after the `ProjectPrefix` (lowercase only) and
`ParticipantId` parameters, and only one stack per account is supported, because Greengrass component names are account-wide.

### Publishing your own assets bundle

If you change anything in `components/`, `processing/` or `simulation/isaac-sim/`, rebuild the bundle:

```bash
scripts/build-assets.sh      # writes dist/workshop-assets.zip and updates Mappings.Assets.Bundle.Sha256 in template.yaml
```

Then upload `dist/workshop-assets.zip` to an HTTPS location (for example a GitHub release) and set `AssetsUrl`, or put it in an S3
bucket you own and set `AssetsBucketName` and `AssetsBucketPrefix`. Bump `WorkshopVersion` whenever the bundle changes,
because the processing image tag is immutable.

### Smoke test

Open **AWS IoT Core > MQTT test client**, subscribe to `physical-ai/#`, and publish to
`physical-ai/telemetry/<IoTThingName>/test`. `<IoTThingName>` is a stack output (`pai-edge-workshop-edge-<ParticipantId>`).
Topics are scoped to the device. Publish to `physical-ai/episodes/<IoTThingName>/test-episode` to check that a JSON file lands in `s3://<bucket>/metadata/test-episode/`.

The IoT certificate and private key are stored in AWS Secrets Manager (the secret name is a stack output):

```bash
aws secretsmanager get-secret-value --secret-id <SecretName> --query SecretString --output text | jq .
```

## Next steps

Follow the [user guide](docs/USER_GUIDE.md) from the deployed stack to a dataset on the Hugging Face Hub. For more detail:

* [`docs/B1-workstation-setup.md`](docs/B1-workstation-setup.md): install Greengrass on your workstation and check the edge device.
* [`docs/B2-simulated-isaac-sim.md`](docs/B2-simulated-isaac-sim.md): the simulated arm in NVIDIA Isaac Sim.
* These two pages are copies of the workshop's pages. Lines such as `:::alert` and `:::tabs` are formatting for the workshop site.
* [LeRobot SO-101 guide](https://huggingface.co/docs/lerobot/so101): ports and calibration for the physical arm.

## Cost and cleanup

The stack creates a SageMaker Studio domain (with an EFS file system) and a conversion pipeline, and the simulator stack
creates a GPU instance and a NAT gateway. These are billed while they exist. The simulator instance stops itself after `IdleStopMinutes` without a viewer.
When you finish, delete the simulator stack first, then the Part A stack (see [Clean up](docs/USER_GUIDE.md#6-clean-up)).
Then delete the IoT device certificate (the stack detaches it but doesn't delete it), and the Hugging Face token you created.

## Tests

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt -r tests/requirements-components.txt
pytest
```

The video checks need `ffmpeg` on your `PATH`. The tests do not touch AWS or hardware.

## Security considerations

See [CONTRIBUTING](CONTRIBUTING.md#security-issue-notifications) to report an issue. Static scans (checkov, cfn_nag, Semgrep, Bandit) report the following items, which this sample accepts on purpose.
Review them against your own requirements before you reuse the code:

* **Lambda functions** that back the CloudFormation custom resources run outside a VPC, without a dead-letter queue and without reserved concurrency. They run once per stack operation and only call AWS APIs.
* **Encryption with your own key.** CloudWatch log groups, the S3 bucket, the Secrets Manager secret, the SageMaker domain and the CodeBuild project use AWS-managed keys, not customer-managed KMS keys. S3 server access logging and VPC flow logs are not enabled.
* **Custom IAM policies.** Every role uses a custom inline policy limited to this workshop's resources. AWS managed policies for these services (for example `AmazonSageMakerFullAccess`) cover every resource of the service in the account. The only managed policy is `AmazonSSMManagedInstanceCore` on the simulator instance, for Session Manager.
* **IAM `Resource: '*'`** appears only where the action has no resource-level permissions (for example `ecr:GetAuthorizationToken`, `iot:CreateKeysAndCertificate`, `iot:DescribeEndpoint`, Greengrass data-plane calls and SageMaker `List*`/`Describe*`) or is limited by a condition.
* **Processing image runs as root.** SageMaker Processing mounts its input and output folders as root. The image is a one-shot batch job.
* **Isaac Sim viewer.** The simulator stream has no login, so it never leaves the instance. The instance has no public IP address and no inbound rules: it runs in private subnets, and its outbound traffic (container, robot model, packages, AWS APIs) goes through a NAT gateway. This also works in accounts with VPC Block Public Access. You see the simulator through an Amazon DCV remote desktop, reached through an AWS Systems Manager Session Manager tunnel that requires your IAM credentials: the tunnel goes to port 8080 on the instance, where an nginx proxy listening on loopback only forwards to DCV (HTTPS, port 8443). The browser opens `http://localhost:8080`: the traffic between the browser and the Session Manager plugin, and between the proxy and DCV, stays on each machine's loopback interface, and the tunnel in between is encrypted. The desktop user's password is generated by the stack and stored in AWS Secrets Manager.
* **Pinned dependencies.** The processing image installs exact package versions from `processing/requirements.txt`, and its Dockerfile pins the base image by digest. The simulator's first boot fetches the SO-101 model (`TheRobotStudio/SO-ARM100`) and the Isaac Sim web viewer files (`isaac-sim/IsaacSim`) at fixed commits, and the Isaac Sim container by the tag `6.2.0` (not a digest, which needs an NVIDIA NGC login to look up). The packages that LeRobot pulls in on the edge device, and the other downloads the simulator makes at first boot (Docker, DCV, Chrome, the NVIDIA toolkit), are not pinned or checksummed.
* **Hugging Face token** is stored in AWS Secrets Manager. The stack creates it with the placeholder `REPLACE_WITH_YOUR_HF_TOKEN`, and you set the real value yourself. Use a fine-grained token limited to one dataset repository.
* **People in camera frames.** Recorded video can show the operator or bystanders. The converter creates the Hugging Face repository as private. Check the videos before you make a dataset public.
* **Device private key.** The guide saves it under `~/.greengrass/certs` with mode 0600. Keep it out of synced and backed-up folders.
* **Simulator helper files.** They run as root at first boot. The Part A stack copies them from the verified `workshop-assets.zip` into `assets/` of the participant's bucket and publishes their SHA-256 as the `SimulatorBundleSha256` output. The instance checks that value before it unzips them. A bucket policy statement stops every principal except the stack's own Lambda roles from changing `assets/`, so the device role and SageMaker can't replace the files or the template. A bundle from a link (`HelperBundleUrl`) must match `HelperBundleSha256`, or the instance stops.
* **Simulator stack service role.** CloudFormation creates the simulator stack with the `SimulatorDeployRoleName` role of the Part A stack, so participants don't need EC2, Auto Scaling or IAM write permissions. Its EC2 and Auto Scaling actions are limited to this account's resources, by resource type, because the Region and resource IDs aren't known in advance. Its IAM actions are limited to `pai-isaac-sim-*` roles and instance profiles, and it can only attach `AmazonSSMManagedInstanceCore`. It can create a role only with the permissions boundary `SimulatorInstanceBoundary` (created by the Part A stack), and it has no permission to change or remove a boundary. So whatever template runs through it, the roles it creates can do no more than the simulator needs: read and write episodes in the bucket, read the desktop password and the device certificate, publish episode metadata and deploy to the one Greengrass device. The boundary allows no IAM, EC2 or other management actions, and a test checks that it covers the instance role. A role it creates can still be given a trust policy for another principal, within the boundary's limits. The workshop's participant policy also only lets participants pass this role with the template stored in `assets/` of their own bucket, which only the stack's Lambda roles can write.
* **IoT device certificate.** On stack delete, the stack detaches the certificate from the thing and the policy and deletes its private key, but doesn't delete the certificate: certificate IDs aren't known in advance and certificates can't be tagged, so a delete permission would apply to every certificate in the account. Delete it yourself (see the user guide).
* **Simulator instance role.** It reads the device certificate secret and creates Greengrass deployments so the instance can act as the core device. These permissions are limited to the thing and secret of one `ParticipantId`. Greengrass names its deployments and IoT jobs itself, so `deployments:*` and `job/*` stay wildcards.

## Third-party software

This repository does not include third-party code. It installs open-source packages, container images and, optionally, NVIDIA Isaac Sim at run time
under their own licenses. See [THIRD-PARTY-LICENSES.md](THIRD-PARTY-LICENSES.md). The Isaac Sim container is covered by NVIDIA's terms, which you accept when you deploy the simulator.

## Contributing

See [CONTRIBUTING](CONTRIBUTING.md) and the [Code of Conduct](CODE_OF_CONDUCT.md).

## License

This library is licensed under the MIT-0 License. See the [LICENSE](LICENSE) file.
