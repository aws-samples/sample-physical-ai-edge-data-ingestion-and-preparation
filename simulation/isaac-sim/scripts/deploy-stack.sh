#!/usr/bin/env bash
# Deploy the Isaac Sim stack from a terminal (authoring and testing; participants
# use the CloudFormation console instead).
#
#   ./deploy-stack.sh <episode-bucket> [helper-bundle-url] [helper-bundle-sha256]
#
# Without a helper bundle link, the instance uses the copy the Part A stack stored in the bucket.
#
# Without a SHA-256 argument it uses the checksum of dist/isaac-sim-assets.zip
# (run scripts/build-assets.sh first).
#
# Inside a Region, the stack's Auto Scaling group already falls back across GPU
# types and zones. This script adds the next level: if no instance has launched
# after WAIT_MIN minutes, it deletes the stack and tries the next Region in
# REGIONS. The workshop bucket and IoT Core stay in WORKSHOP_REGION.
# It returns once an instance is running; bootstrap then continues on its own:
#   aws cloudformation wait stack-create-complete --region <region> --stack-name "$STACK"
set -euo pipefail

BUCKET=${1:?episode bucket}
BUNDLE_URL=${2:-}
HERE0=$(cd "$(dirname "$0")/.." && pwd)
BUNDLE_SHA=${3:-}
if [ -n "$BUNDLE_URL" ] && [ -z "$BUNDLE_SHA" ]; then
  BUNDLE_SHA=$(shasum -a 256 "$HERE0/dist/isaac-sim-assets.zip" | cut -d' ' -f1)
fi
WORKSHOP_STACK=${WORKSHOP_STACK:-pai-edge-workshop}
PARTICIPANT_ID=${PARTICIPANT_ID:-participant01}
STACK=${STACK:-pai-isaac-sim}
WORKSHOP_REGION=${WORKSHOP_REGION:-us-east-1}
REGIONS=${REGIONS:-"us-east-1 us-east-2 us-west-2"}
WAIT_MIN=${WAIT_MIN:-10}
HERE=$(cd "$(dirname "$0")/.." && pwd)
GROUP=$STACK-isaac-sim

for R in $REGIONS; do
  cf() { aws cloudformation --region "$R" "$@"; }
  status() { cf describe-stacks --stack-name "$STACK" --query 'Stacks[0].StackStatus' --output text 2>/dev/null || echo GONE; }
  delete() { cf delete-stack --stack-name "$STACK"; cf wait stack-delete-complete --stack-name "$STACK"; }

  case "$(status)" in
    GONE) ;;
    ROLLBACK_COMPLETE|CREATE_FAILED|DELETE_FAILED) delete ;;
    *) echo "Stack $STACK already exists in $R ($(status)); delete it first." >&2; exit 1 ;;
  esac

  echo "== $R: creating $STACK"
  # DEBUG=1 keeps the instance if bootstrap fails, so the app can be fixed in
  # place (edit /opt/pai-sim/sim/*.py, then start-sim.sh restart).
  extra=()
  [ "${DEBUG:-0}" = 1 ] && extra+=(--disable-rollback)
  cf create-stack --stack-name "$STACK" ${extra[@]+"${extra[@]}"} \
    --template-body "file://$HERE/infra/isaac-sim-stack.yaml" --capabilities CAPABILITY_IAM \
    --tags Key=project,Value=pai-edge-workshop Key=purpose,Value=b2-isaac-sim \
    --parameters \
      "ParameterKey=WorkshopStackName,ParameterValue=$WORKSHOP_STACK" \
      "ParameterKey=ParticipantId,ParameterValue=$PARTICIPANT_ID" \
      "ParameterKey=EpisodeBucketName,ParameterValue=$BUCKET" \
      "ParameterKey=WorkshopRegion,ParameterValue=$WORKSHOP_REGION" \
      "ParameterKey=HelperBundleUrl,ParameterValue=$BUNDLE_URL" \
      "ParameterKey=HelperBundleSha256,ParameterValue=$BUNDLE_SHA"

  now=$(date +%s)
  deadline=$(( now + WAIT_MIN * 60 ))
  last=""
  while [ "$(date +%s)" -lt "$deadline" ]; do
    sleep 20
    st=$(status)
    case "$st" in
      CREATE_IN_PROGRESS) ;;
      *) echo "  stack is $st; not a capacity problem, stopping here (check the EC2 console log)" >&2; exit 1 ;;
    esac
    inst=$(aws autoscaling describe-auto-scaling-groups --region "$R" --auto-scaling-group-names "$GROUP" \
      --query 'AutoScalingGroups[0].Instances[0].[InstanceId,InstanceType,AvailabilityZone]' --output text || true)
    if [[ "$inst" == i-* ]]; then echo "Launched in $R: $inst"; exit 0; fi
    msg=$(aws autoscaling describe-scaling-activities --region "$R" --auto-scaling-group-name "$GROUP" --max-items 1 \
      --query 'Activities[0].StatusMessage' --output text 2>/dev/null | cut -c1-140 || true)
    [ -n "$msg" ] && [ "$msg" != None ] && [ "$msg" != "$last" ] && { echo "  $msg"; last=$msg; }
  done

  echo "  no instance in $R after $WAIT_MIN min; removing the stack and trying the next Region"
  delete
done
echo "No GPU capacity in: $REGIONS. Try again later or add Regions with REGIONS=\"...\"." >&2
exit 1
