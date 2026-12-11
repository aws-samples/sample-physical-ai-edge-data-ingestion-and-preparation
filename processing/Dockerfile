# checkov:skip=CKV_DOCKER_3: SageMaker Processing mounts /opt/ml/processing/* as root-owned folders; a non-root user cannot write the output.
# checkov:skip=CKV_DOCKER_2: one-shot batch job (runs to completion), not a long-running service, so a health check does not apply.
# Official python image via its Amazon ECR Public mirror (avoids Docker Hub pull limits in CodeBuild).
# Pinned by digest so every build starts from the same image. Refresh the digest when you update the base image:
#   docker pull public.ecr.aws/docker/library/python:3.11-slim
FROM public.ecr.aws/docker/library/python:3.11-slim@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34

# Install system dependencies for MCAP processing and video encoding
RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    ffmpeg \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# Install Python dependencies
COPY requirements.txt /opt/ml/code/requirements.txt
RUN pip install --no-cache-dir -r /opt/ml/code/requirements.txt

# Copy processing script
COPY convert_mcap_to_lerobot.py /opt/ml/code/convert_mcap_to_lerobot.py

WORKDIR /opt/ml/code

ENTRYPOINT ["python3", "convert_mcap_to_lerobot.py"]
