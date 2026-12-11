# Third-party licenses

This repository contains no third-party source code, images, datasets or models. Everything below is
downloaded and installed at run time (on your computer, in the Greengrass components, in the
SageMaker processing image, or on the Isaac Sim instance) under its own license. By running the
sample you accept those licenses. The license of this repository's own code is in [LICENSE](LICENSE) (MIT-0).

License names come from each project's package metadata or repository at the time of writing. Check the
linked project for the current terms.

## Python packages installed at run time

| Package | Used for | License |
| --- | --- | --- |
| [LeRobot](https://github.com/huggingface/lerobot) `lerobot[feetech]==0.6.1` | Calibrating and teleoperating the SO-101 arm, LeRobot dataset format | Apache-2.0 |
| [MCAP](https://github.com/foxglove/mcap) `mcap==1.1.1` | Writing and reading episode recordings | MIT |
| [Hugging Face Hub client](https://github.com/huggingface/huggingface_hub) `huggingface-hub` | Pushing the dataset to the Hugging Face Hub | Apache-2.0 |
| [AWS IoT Device SDK v2 for Python](https://github.com/aws/aws-iot-device-sdk-python-v2) `awsiotsdk` | Greengrass IPC from the components | Apache-2.0 |
| [AWS SDK for Python (Boto3)](https://github.com/boto/boto3) `boto3` | Amazon S3 and AWS Secrets Manager calls | Apache-2.0 |
| [NumPy](https://numpy.org/) | Data processing | BSD-3-Clause (the wheel also carries MIT, Zlib, 0BSD and CC0 components) |
| [pandas](https://pandas.pydata.org/) | Data processing | BSD-3-Clause |
| [Apache Arrow](https://arrow.apache.org/) `pyarrow` | Writing Parquet files | Apache-2.0 |
| [OpenCV](https://github.com/opencv/opencv-python) `opencv-python-headless` | Image and video handling | Apache-2.0 (the wheel bundles FFmpeg under LGPL-2.1) |
| [Pillow](https://python-pillow.org/) | Image handling | MIT-CMU (HPND) |
| [defusedxml](https://github.com/tiran/defusedxml) | Safe parsing of the robot's URDF file | Python Software Foundation License |

LeRobot also installs its own dependencies, among them PyTorch and torchvision (BSD-style and Apache-2.0),
einops, draccus, gymnasium and termcolor (MIT), safetensors and requests (Apache-2.0), feetech-servo-sdk (Unlicense),
and tqdm (MPL-2.0 and MIT). MPL-2.0 is a file-level license: it applies to tqdm's own files and does not
affect this repository. The full list depends on the platform. Run `pip-licenses` in your environment to list it.

Test-only packages (`requirements-dev.txt`, `tests/requirements*.txt`, not needed to run the workshop):
pytest (MIT), PyYAML (MIT) and cfn-lint (MIT-0).

## Software, images and services used at run time

| Item | Used for | License or terms |
| --- | --- | --- |
| [AWS IoT Greengrass nucleus](https://github.com/aws-greengrass/aws-greengrass-nucleus) | Edge runtime, installed in Part B | Apache-2.0 |
| [`python:3.11-slim`](https://hub.docker.com/_/python) image | Base of the processing image | Python Software Foundation License, plus the licenses of the Debian packages it contains |
| [FFmpeg](https://ffmpeg.org/) (Debian package, installed in the processing image) | Encoding episode video | LGPL-2.1 or later, or GPL-2.0 or later, depending on the build. Installed from Debian, not redistributed here. |
| [Hugging Face Hub](https://huggingface.co/) | Hosts the dataset you push in Part C | [Hugging Face Terms of Service](https://huggingface.co/terms-of-service) apply to your account |

## NVIDIA Isaac Sim (optional simulated path, `simulation/isaac-sim/`)

Isaac Sim is not included in this repository. The simulator instance pulls the `nvcr.io/nvidia/isaac-sim` container
from NVIDIA NGC at first start. The Isaac Sim source code is Apache-2.0, but the container also contains Omniverse Kit,
3D models and textures under the
[NVIDIA Isaac Sim Additional Software and Materials License](https://www.nvidia.com/en-us/agreements/enterprise-software/isaac-sim-additional-software-and-materials-license/).
Read and accept those terms before you deploy the simulator stack. They are separate from this repository's MIT-0 license.

## Robot model

The SO-101 URDF and meshes are fetched at first start from
[TheRobotStudio/SO-ARM100](https://github.com/TheRobotStudio/SO-ARM100) (Apache-2.0). They are not stored in this
repository. The SO-101 arm is an open-hardware design by The Robot Studio.
