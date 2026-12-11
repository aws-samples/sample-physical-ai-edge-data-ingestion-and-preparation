#!/usr/bin/env bash
# Make the simulator instance an AWS IoT Greengrass V2 core device, so recorded
# episodes are uploaded by the workshop's com.workshop.EpisodeUploader component
# (the same component the physical edge devices use) instead of by
# upload-episodes.sh.
#
#   sudo /opt/pai-sim/scripts/greengrass-setup.sh
#
# Uses the Part A stack (WORKSHOP_STACK in /opt/pai-sim/sim.env, default
# pai-edge-workshop) for the IoT Thing, role alias and device certificate,
# exactly like B.1. Then deploys EpisodeUploader to this Thing with WatchDir set
# to /opt/pai-sim/episodes. The teleop-recorder component is not deployed: in
# the simulator, Isaac Sim does the recording.
#
# Note: this uses the Part A Thing, so don't also run B.1 against the same Thing.
# The Part A stack deploys the recorder and the uploader to the Thing's group. This instance
# has no robot, so the script first takes the Thing out of that group and deploys only the uploader.
set -euo pipefail

ROOT=/opt/pai-sim
# shellcheck disable=SC1091
source "$ROOT/sim.env"
REGION=${WORKSHOP_REGION:-$AWS_REGION}
STACK=${WORKSHOP_STACK:-pai-edge-workshop}
GG_ROOT=/greengrass/v2
EP=$ROOT/episodes
log() { printf '[%(%H:%M:%S)T] %s\n' -1 "$*"; }

out() { aws cloudformation describe-stacks --region "$REGION" --stack-name "$STACK" \
          --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue | [0]" --output text; }
THING=$(out IoTThingName); ALIAS=$(out RoleAliasName); SECRET=$(out CertificateSecretName)
GROUP=$(out IoTThingGroupName)
# The Part A stack publishes the workshop components at its WorkshopVersion.
UPLOADER_VERSION=${UPLOADER_VERSION:-$(out WorkshopVersion)}
for v in THING ALIAS SECRET UPLOADER_VERSION; do [ "${!v}" != None ] && [ -n "${!v}" ] || { echo "Stack $STACK has no $v output" >&2; exit 1; }; done
log "Thing $THING, role alias $ALIAS (stack $STACK in $REGION)"

log "== 1/4 Keep the teleop recorder off this instance, then Java and the device certificate"
if [ -n "$GROUP" ] && [ "$GROUP" != None ]; then
  aws iot remove-thing-from-thing-group --region "$REGION" --thing-group-name "$GROUP" --thing-name "$THING" \
    || echo "Could not remove $THING from group $GROUP: the teleop recorder may also be installed here (harmless)." >&2
fi
apt-get -o DPkg::Lock::Timeout=900 install -y --no-install-recommends default-jre-headless >/dev/null
mkdir -p "$GG_ROOT/certs"; chmod 700 "$GG_ROOT/certs"
SECRET_JSON=$(aws secretsmanager get-secret-value --region "$REGION" --secret-id "$SECRET" --query SecretString --output text)
SECRET_JSON=$SECRET_JSON python3 - "$GG_ROOT/certs" <<'PY'
import json, os, sys
d = json.loads(os.environ["SECRET_JSON"]); out = sys.argv[1]
for name, key in (("device.pem.crt", "certificatePem"), ("private.pem.key", "privateKey")):
    path = os.path.join(out, name)
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(d[key])
PY
unset SECRET_JSON
curl -fsS https://www.amazontrust.com/repository/AmazonRootCA1.pem -o "$GG_ROOT/certs/AmazonRootCA1.pem"

log "== 2/4 Greengrass nucleus (manual provisioning, like B.1)"
DATA_EP=$(aws iot describe-endpoint --region "$REGION" --endpoint-type iot:Data-ATS --query endpointAddress --output text)
CRED_EP=$(aws iot describe-endpoint --region "$REGION" --endpoint-type iot:CredentialProvider --query endpointAddress --output text)
cat > /tmp/gg-config.yaml <<EOF
---
system:
  certificateFilePath: "$GG_ROOT/certs/device.pem.crt"
  privateKeyPath: "$GG_ROOT/certs/private.pem.key"
  rootCaPath: "$GG_ROOT/certs/AmazonRootCA1.pem"
  rootpath: "$GG_ROOT"
  thingName: "$THING"
services:
  aws.greengrass.Nucleus:
    componentType: "NUCLEUS"
    configuration:
      awsRegion: "$REGION"
      iotRoleAlias: "$ALIAS"
      iotDataEndpoint: "$DATA_EP"
      iotCredEndpoint: "$CRED_EP"
EOF
if ! systemctl is-active -q greengrass; then
  curl -fsS https://d2s8p88vqu9w66.cloudfront.net/releases/greengrass-nucleus-latest.zip -o /tmp/gg.zip
  rm -rf /tmp/GreengrassInstaller && python3 -m zipfile -e /tmp/gg.zip /tmp/GreengrassInstaller
  java -Droot="$GG_ROOT" -Dlog.store=FILE -jar /tmp/GreengrassInstaller/lib/Greengrass.jar \
    --init-config /tmp/gg-config.yaml --provision false \
    --component-default-user ggc_user:ggc_group --setup-system-service true
fi
systemctl is-active greengrass

log "== 3/4 Let the uploader read and move episodes"
# ggc_user runs the component; it moves uploaded files into episodes/uploaded/.
setfacl -m u:ggc_user:rwx "$EP"; setfacl -d -m u:ggc_user:rwx "$EP"
mkdir -p "$EP/uploaded"; setfacl -R -m u:ggc_user:rwX "$EP"

log "== 4/4 Deploy com.workshop.EpisodeUploader $UPLOADER_VERSION to $THING"
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
MERGE=$(printf '{"WatchDir":"%s","BucketName":"%s","Region":"%s"}' "$EP" "$EPISODE_BUCKET" "$REGION")
COMPONENTS=$(python3 -c 'import json,sys; print(json.dumps({"com.workshop.EpisodeUploader": {"componentVersion": sys.argv[1], "configurationUpdate": {"merge": sys.argv[2]}}}))' "$UPLOADER_VERSION" "$MERGE")
if ! aws greengrassv2 create-deployment --region "$REGION" \
  --target-arn "arn:aws:iot:$REGION:$ACCOUNT:thing/$THING" \
  --deployment-name "pai-sim-episode-uploader" --components "$COMPONENTS" \
  --query deploymentId --output text; then
  echo "Could not create the deployment from this instance. Run this with your own credentials:" >&2
  printf "aws greengrassv2 create-deployment --region %s --target-arn arn:aws:iot:%s:%s:thing/%s --deployment-name pai-sim-episode-uploader --components '%s'\n" \
    "$REGION" "$REGION" "$ACCOUNT" "$THING" "$COMPONENTS" >&2
  exit 1
fi

for _ in $(seq 1 40); do
  state=$(aws greengrassv2 list-installed-components --region "$REGION" --core-device-thing-name "$THING" \
    --query "installedComponents[?componentName=='com.workshop.EpisodeUploader'].lifecycleState | [0]" --output text 2>/dev/null || true)
  [ "$state" = RUNNING ] && { log "EpisodeUploader is RUNNING; new episodes in $EP upload automatically"; exit 0; }
  sleep 15
done
echo "EpisodeUploader did not reach RUNNING (last state: ${state:-none}). See $GG_ROOT/logs/com.workshop.EpisodeUploader.log" >&2
exit 1
