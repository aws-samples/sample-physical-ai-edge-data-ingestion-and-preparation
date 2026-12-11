

**This is the edge device path for this workshop**, on macOS (Apple Silicon) or Ubuntu. **Windows isn't supported yet (coming soon).** Raspberry Pi 5 and NVIDIA Jetson Thor paths are also coming soon.

Your computer becomes an **AWS IoT Greengrass core device**: the same kind of device a robot fleet runs, connected to AWS IoT Core with its own certificate. Everything on the cloud side was already created by your Part A stack. You just connect your computer to it. This takes about 15 minutes.

---

## Before you start

You need, on your workstation:

- **AWS CLI** set up for your workshop account and Region: `aws sts get-caller-identity` should work.
- **Java 17** or newer: `java -version`
- **Python 3.12** or newer: `python3.12 --version`

:::expand{header="Install Java or Python"}
**macOS (Homebrew):**

```bash
brew install --cask temurin@17
brew install python@3.12
```

**Ubuntu:**

```bash
sudo apt-get update && sudo apt-get install -y openjdk-17-jdk
```

For Python 3.12 on Ubuntu 22.04, use the `deadsnakes` PPA (Ubuntu 24.04 already ships Python 3.12).
:::

:::alert{type="warning"}
**macOS: use the built-in Terminal app** for everything on this page. Greengrass runs inside it, and in B.3 the recorder uses Terminal's camera permission.
:::

---

## 1. Get your device identity

Your Part A stack already created your device (an IoT thing), its certificate, and its permissions. Read them from the stack and save the certificate on disk.

In the first two lines, set `AWS_REGION` to the Region you used in Part A, and `STACK` to your stack name from A.2:

:::code{language=bash showCopyAction=true showLineNumbers=false}
export AWS_REGION=us-east-1
STACK=pai-edge-workshop
out() { aws cloudformation describe-stacks --stack-name "$STACK" \
  --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text; }

THING_NAME=$(out IoTThingName)
ROLE_ALIAS=$(out RoleAliasName)
IOT_DATA_ENDPOINT=$(out IoTDataEndpoint)
IOT_CRED_ENDPOINT=$(aws iot describe-endpoint --endpoint-type iot:CredentialProvider \
  --query endpointAddress --output text)

mkdir -p ~/.greengrass/certs
aws secretsmanager get-secret-value --secret-id "$(out CertificateSecretName)" \
  --query SecretString --output text | python3 -c "
import json, os, sys
d = json.load(sys.stdin); c = os.path.expanduser('~/.greengrass/certs')
open(c + '/device.pem.crt', 'w').write(d['certificatePem'])
open(c + '/private.pem.key', 'w').write(d['privateKey'])"
chmod 600 ~/.greengrass/certs/private.pem.key
curl -sS https://www.amazontrust.com/repository/AmazonRootCA1.pem -o ~/.greengrass/certs/AmazonRootCA1.pem

echo "Device: $THING_NAME"
:::

The last line prints your device name, for example `pai-edge-workshop-edge-participant01`.

![Terminal: the commands read the stack outputs, save the device certificate, and print Device: pai-edge-workshop-edge-participant01](images/b1-device-identity.png)

::alert[The private key is your device's password to AWS. Keep it in `~/.greengrass/certs/` and don't share it.]{type=info}

---

## 2. Install and start Greengrass

In the **same terminal**, download Greengrass, write its configuration, and start it:

:::code{language=bash showCopyAction=true showLineNumbers=false}
curl -sS https://d2s8p88vqu9w66.cloudfront.net/releases/greengrass-nucleus-latest.zip -o /tmp/greengrass.zip
rm -rf /tmp/GreengrassInstaller && unzip -q /tmp/greengrass.zip -d /tmp/GreengrassInstaller

mkdir -p ~/.greengrass/config ~/greengrass/v2
cat > ~/.greengrass/config/config.yaml <<EOF
---
system:
  certificateFilePath: "$HOME/.greengrass/certs/device.pem.crt"
  privateKeyPath: "$HOME/.greengrass/certs/private.pem.key"
  rootCaPath: "$HOME/.greengrass/certs/AmazonRootCA1.pem"
  rootpath: "$HOME/greengrass/v2"
  thingName: "$THING_NAME"
services:
  aws.greengrass.Nucleus:
    componentType: "NUCLEUS"
    configuration:
      awsRegion: "$AWS_REGION"
      iotRoleAlias: "$ROLE_ALIAS"
      iotDataEndpoint: "$IOT_DATA_ENDPOINT"
      iotCredEndpoint: "$IOT_CRED_ENDPOINT"
EOF

env -u AWS_PROFILE -u AWS_ACCESS_KEY_ID -u AWS_SECRET_ACCESS_KEY -u AWS_SESSION_TOKEN \
  java -Droot="$HOME/greengrass/v2" -Dlog.store=FILE \
  -jar /tmp/GreengrassInstaller/lib/Greengrass.jar \
  --init-config ~/.greengrass/config/config.yaml \
  --provision false --setup-system-service false
:::

When it prints **`Launched Nucleus successfully.`**, Greengrass is running.

![Terminal output showing Launching Nucleus and Launched Nucleus successfully](images/install-start-gg.png)

**Leave this terminal open**: closing it stops your device. Open a new terminal tab (`Cmd+T` on macOS) for the next steps.

:::expand{header="Why these options?"}
- `--provision false`: your device already exists in AWS (from Part A), so the installer doesn't create anything.
- `rootpath` in your home folder: the root of the disk is read-only on macOS.
- `env -u …`: Greengrass gets its own short-lived credentials from AWS through its certificate. This removes your personal AWS credentials from its environment, so the components can't use them by mistake.
:::

---

## 3. Check your device is connected

Your workstation now shows up in AWS IoT as a **Greengrass core device**, and the workshop components start installing on it.

:::::tabs

::::tab{label="Console"}
1. Open the [AWS IoT console](https://console.aws.amazon.com/iot/home), in the same Region as Part A.
1. In the left menu, choose **Manage** → **Greengrass devices** → **Core devices**.
1. Find your device, **`pai-edge-workshop-edge-<your-participant-id>`**. Its status should be **Healthy**.

   ![AWS IoT Greengrass Core devices list, showing pai-edge-workshop-edge-participant01 with the status Healthy](images/b1-core-device-healthy.png)

1. Choose the device name, then the **Components** tab. You should see **`com.workshop.EpisodeUploader`** and **`com.workshop.TeleopRecorder`**, both running. The recorder waits for your arm settings, which you add in B.3.
::::

::::tab{label="CLI"}
In the **new terminal tab**. New tabs start empty, so first set up your **AWS credentials** again, the same way as in the first tab, and check them with `aws sts get-caller-identity`. Then run this, setting `STACK` to your stack name:

:::code{language=bash showCopyAction=true showLineNumbers=false}
STACK=pai-edge-workshop
THING_NAME=$(aws cloudformation describe-stacks --stack-name "$STACK" \
  --query "Stacks[0].Outputs[?OutputKey=='IoTThingName'].OutputValue" --output text)
aws greengrassv2 get-core-device --core-device-thing-name "$THING_NAME" --query status --output text
aws greengrassv2 list-installed-components --core-device-thing-name "$THING_NAME" \
  --query "installedComponents[].[componentName,lifecycleState]" --output table
:::

You should see **`HEALTHY`**, then **`com.workshop.EpisodeUploader`** and **`com.workshop.TeleopRecorder`**, both `RUNNING`. The recorder waits for your arm settings, which you add in B.3.

::::

:::::

The components install automatically, which can take **5–10 minutes** the first time, because the recorder downloads PyTorch. If they're not listed yet, wait a minute and refresh the page (or run the last command again).

:::alert{type="info"}
**Stopping and restarting Greengrass.** Press `Ctrl+C` in the Greengrass terminal to stop it. To start it again later (no reinstall needed):

```bash
env -u AWS_PROFILE -u AWS_ACCESS_KEY_ID -u AWS_SECRET_ACCESS_KEY -u AWS_SESSION_TOKEN \
  ~/greengrass/v2/alts/current/distro/bin/loader
```
:::

:::expand{header="Troubleshooting"}
- **`/greengrass: Read-only file system`**: `rootpath` must be in your home folder, as in step 2.
- **`unzip` fails ("End-of-central-directory signature not found")**: the download didn't complete. Run the `curl` line again; use the `-latest` URL exactly as shown.
- **Status isn't `HEALTHY`, or the device isn't found**: check that the Greengrass terminal is still running, and that `thingName` in `~/.greengrass/config/config.yaml` matches your device name from step 1. Logs: `~/greengrass/v2/logs/greengrass.log`.
- **A component is `ERRORED` or `BROKEN`**: read its log in `~/greengrass/v2/logs/`, for example `com.workshop.TeleopRecorder.log`. A common cause is that no Python 3.12 is installed.
- **Linux: the recorder can't open the arm's serial port**: add your user to the `dialout` group (`sudo usermod -aG dialout $USER`), then log out and back in.
:::

---

:::alert{type="success"}
**Your workstation is now a connected Greengrass core device.**
:::

## Next: set up your robot

Pick the page that matches your hardware:

| You have | Continue with |
| --- | --- |
| A LeRobot **SO-101** arm (leader + follower) | [**SO-101 Physical Arm**](https://huggingface.co/docs/lerobot/so101) |
| No robot hardware | [**Simulated Digital Twin**](B2-simulated-isaac-sim.md) |
