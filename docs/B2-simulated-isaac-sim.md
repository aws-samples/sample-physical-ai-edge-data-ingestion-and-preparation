
**Choose this path if you don't have the SO-101 arm.** You'll drive a digital twin of the SO-101, built from its official URDF model, in **NVIDIA Isaac Sim** running on a GPU instance in your AWS account. You see and control it through a **remote desktop** in your browser. In **B.3** you record demonstration episodes as **MCAP** and upload them to the same S3 location the physical arm uses, so Part C works exactly the same.

![The simulator's remote desktop in a browser: Isaac Sim shows the SO-101 arm on a table with a blue bowl and a red brick, and the SO-101 teleop panel reads Ready - press Enter to record](images/b2-isaac-sim-desktop.png)

:::alert{type="info"}
**How this differs from the physical path.** Isaac Sim needs a GPU, so it runs on an Amazon EC2 GPU instance, and that instance is your **edge device**. You connect it to AWS IoT Greengrass in step 3, with the same device identity from Part A that B.1 sets up on a workstation, so **you skip B.1**. In B.3, the `episode-uploader` component on the instance sends your episodes to `s3://<bucket>/raw-episodes/` and announces each one on the IoT topic you tested in Part A.
:::

:::alert{type="warning"}
**GPU capacity.** Amazon EC2 GPU instances are often in short supply. Usually the stack gets one within a few minutes, but if none is free, it can take much longer (see **Troubleshooting**).
:::

:::alert{type="info" header="NVIDIA software license"}
The simulator downloads the **NVIDIA Isaac Sim** container from NVIDIA when the instance first starts. It isn't part of this workshop or of AWS. Isaac Sim's code is open source (Apache 2.0), but the container also holds NVIDIA software, 3D models and textures under the [NVIDIA Isaac Sim Additional Software and Materials License](https://www.nvidia.com/en-us/agreements/enterprise-software/isaac-sim-additional-software-and-materials-license/). By creating the simulator stack, you accept those terms: read them first. The SO-101 robot model comes from the open-source [TheRobotStudio/SO-ARM100](https://github.com/TheRobotStudio/SO-ARM100) project (Apache 2.0).
:::
:::alert{type="warning"}
**Cost.** The GPU instance is billed while it runs: about $1.00–1.30 per hour for the types it normally gets (`g6.2xlarge`, `g5.2xlarge`), up to about $2.25 if only the largest fallback is free. It stops itself after **60 minutes** with nobody connected. The stack's NAT gateway costs about $0.05 per hour for as long as the stack exists, even while the instance is stopped. Delete the stack when you finish the workshop (C.3).
:::

---

## What you'll do

1. Get three values from your Part A stack
2. Launch the simulator stack (about 20 minutes once a GPU instance is free, mostly automatic)
3. Connect the simulator to AWS IoT Greengrass, your edge device (about 5 minutes)
4. Open the simulator's remote desktop in your browser
5. Learn the controls, and practice the task "put the red brick in the bowl", so you're ready to record in B.3

---

## 1. Get your values

You need these values. Open the [CloudFormation console](https://console.aws.amazon.com/cloudformation/home), choose your Part A stack (the name from A.2), and choose the **Outputs** tab.

| Value | Where to find it |
| --- | --- |
| **Part A stack name** | The name of your stack from A.2 |
| **S3BucketName** | The output with that name: your workshop bucket |
| **SimulatorTemplateUrl** | The output with that name: the address of the simulator's CloudFormation template |
| **SimulatorDeployRoleName** | The output with that name: the IAM role CloudFormation uses to create the simulator |
| **ParticipantId** | The `ParticipantId` of your Part A stack: `participant01`, unless you changed it in A.2 |

Copy these values into a text file: you'll paste them in step 2.

:::alert{type="info" header="Workshop simplifications"}
To keep the simulator cheap, the stack runs **one** GPU instance (an Auto Scaling group of exactly one, so it can pick a zone with free capacity), and **one** NAT gateway in a single Availability Zone. If that zone has an outage, the simulator loses its internet access until it recovers. The instance stops itself when nobody is connected. For a production simulation fleet, use a NAT gateway in each Availability Zone, several instances, and Savings Plans or Spot capacity for the GPU instances.
:::

:::alert{type="info"}
**No public IP address, no open ports.** The simulator instance runs in a private network and only connects out to the internet, through a NAT gateway. You reach it through an encrypted **AWS Systems Manager Session Manager** tunnel from your computer, which only works with your AWS credentials.
:::

![Diagram of the simulator stack pai-isaac-sim. On your computer, a terminal runs aws ssm start-session to forward local port 8080 through AWS Systems Manager Session Manager to an Amazon EC2 GPU instance, and a web browser opens http://localhost:8080 to show the Amazon DCV remote desktop. The instance runs the NVIDIA Isaac Sim container, Amazon DCV, and an AWS IoT Greengrass core device with the Episode Uploader. It runs in an Auto Scaling group of one instance, in a private subnet of a VPC, with no public IP address and no inbound rules. A NAT gateway and an internet gateway carry its outbound connections to the internet and to Amazon S3, AWS IoT Core, AWS Secrets Manager and Systems Manager. A box lists the security controls: no way in from the internet, access only through Session Manager, a generated desktop password, and an automatic stop after 60 minutes with nobody connected](images/b2-simulator-access.png)

---

## 2. Launch the simulator stack

The simulator is a second CloudFormation stack, **`pai-isaac-sim`**. Its template and helper files were stored in your workshop bucket by the Part A stack, so there's nothing to download.

:::alert{type="info"}
**Which Region?** Create it in the **same Region as Part A**, your workshop Region. At an AWS event, this is the only Region you can use. In your own AWS account, if the stack can't get a GPU instance (see **Troubleshooting**), you can create it in another Region that offers GPU instances. The simulator still uses your Part A bucket and IoT Core. From then on, use the Region where you created `pai-isaac-sim` for everything about the simulator: its stack, its instance, Session Manager and its desktop password.
:::

:::::tabs

::::tab{label="Console"}
1. Open the [CloudFormation console](https://console.aws.amazon.com/cloudformation/home). Check the Region at the top right (see **Which Region?** above), and choose **Create stack**, then **With new resources (standard)**.
1. Under **Template source**, choose **Amazon S3 URL**. For **Amazon S3 URL**, paste your **SimulatorTemplateUrl**. Choose **Next**.
1. For **Stack name**, enter `pai-isaac-sim`.
1. Fill in these parameters, and keep the default values of the others:

   | Parameter | Value |
   | --- | --- |
   | **Part A stack name** | The name of your stack from A.2 |
   | **ParticipantId of the Part A stack** | Your **ParticipantId** (`participant01` unless you changed it) |
   | **Workshop bucket** | Your **S3BucketName** |
   | **Region of the Part A stack** | Leave it empty. Only if you create this stack in another Region than Part A (own account), enter the Region of your Part A stack |

   Choose **Next**.
1. On the **Configure stack options** page, under **Permissions**, for **IAM role - optional**, choose your **SimulatorDeployRoleName** (`pai-edge-workshop-simulator-deploy-participant01`). CloudFormation uses this role to create the simulator's network, instance and instance role, so you don't need those permissions yourself. Choose **Next**.
1. On the **Review** page, select **I acknowledge that AWS CloudFormation might create IAM resources**, then choose **Submit**.
::::

::::tab{label="CLI"}
Set `STACK` in the first line to your stack name from A.2, and `SIM_REGION` in the second line to the Region for the simulator if it isn't your workshop Region (see **Which Region?** above), then run. The command reads the **S3BucketName**, **SimulatorTemplateUrl**, **SimulatorDeployRoleArn** and **ParticipantId** values from your Part A stack:

:::code{language=bash showCopyAction=true showLineNumbers=false}
STACK=pai-edge-workshop
SIM_REGION=$AWS_REGION
out() { aws cloudformation describe-stacks --region "$AWS_REGION" --stack-name "$STACK" \
  --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text; }
aws cloudformation create-stack --region "$SIM_REGION" --stack-name pai-isaac-sim \
  --template-url "$(out SimulatorTemplateUrl)" --role-arn "$(out SimulatorDeployRoleArn)" \
  --capabilities CAPABILITY_IAM \
  --parameters ParameterKey=WorkshopStackName,ParameterValue="$STACK" \
    ParameterKey=EpisodeBucketName,ParameterValue="$(out S3BucketName)" \
    ParameterKey=WorkshopRegion,ParameterValue="$AWS_REGION" \
    ParameterKey=ParticipantId,ParameterValue="$(aws cloudformation describe-stacks --region "$AWS_REGION" --stack-name "$STACK" \
      --query "Stacks[0].Parameters[?ParameterKey=='ParticipantId'].ParameterValue" --output text)"
:::

The command prints the new stack's ID.
::::

:::::

The stack takes about **20 minutes** once it gets a GPU instance, mostly automatically. Choose the refresh button of the **Stacks** list to follow its status.

While the stack is in `CREATE_IN_PROGRESS`, the instance:

- picks the cheapest GPU instance type that has free capacity in one of three zones (`g6.2xlarge`, `g5.2xlarge`, `g6.4xlarge`, `g5.4xlarge` or `g6e.2xlarge`, where the Region offers them)
- installs the NVIDIA container runtime and downloads Isaac Sim 6.2 and the SO-101 model
- installs the remote desktop you'll use in step 4
- starts Isaac Sim and compiles its shaders (the slowest part, only on the first start)

**Check that the stack got an instance.** Open the [Auto Scaling groups](https://console.aws.amazon.com/ec2/home#AutoScalingGroups:) in the EC2 console, in the Region of `pai-isaac-sim`. The group `pai-isaac-sim-isaac-sim` shows **At desired capacity**, and its **Activity** tab shows **Successful** for **Launching a new EC2 instance**:

![EC2 Auto Scaling groups: pai-isaac-sim-isaac-sim is at desired capacity](images/b2-asg-list.png)

![Activity history of the group: launching a new EC2 instance, status Successful](images/b2-asg-activity.png)

The instance then appears in the EC2 **Instances** list as **Running**, with the GPU instance type it got (here `g6.2xlarge`):

![EC2 Instances list: pai-isaac-sim-isaac-sim, running, instance type g6.2xlarge, 3/3 checks passed](images/b2-instance-running.png)

**Optional: follow the setup on the instance.**

1. In the EC2 **Instances** list, select the instance, choose **Connect**, then the **Session Manager** tab, then **Connect**. A terminal opens in your browser.
1. Run:

   :::code{language=bash showCopyAction=true showLineNumbers=false}
   sudo tail -f /var/log/pai-sim-bootstrap.log
   :::

   The log shows six steps, from `== 1/6` to `== 6/6`. At first, the instance checks its GPU and Docker, fetches the SO-101 model, and pulls the Isaac Sim image:

   ![Setup log: the GPU (NVIDIA L4) and Docker are checked, then step 2/6 fetches the SO-101 model and step 3/6 pulls the Isaac Sim image](images/b2-bootstrap-log-start.png)

   A few minutes later, it installs the remote desktop and its proxy, installs the services (5/6), and starts Isaac Sim (6/6):

   ![Setup log later: nginx is set up for the remote desktop, step 5/6 installs the pai-sim services, and step 6/6 starts Isaac Sim](images/b2-bootstrap-log-steps.png)

1. Press `Ctrl+C` to stop following the log. The setup continues.

When the stack status is **CREATE_COMPLETE**, the simulator is ready:

![CloudFormation Stacks list: pai-isaac-sim, CREATE_COMPLETE](images/b2-stack-complete.png)

---

## 3. Connect the simulator to AWS IoT Greengrass

The simulator instance is your **edge device**. In this step you register it as an AWS IoT Greengrass core device, with the device certificate your Part A stack created. This lets the **`episode-uploader`** component send your episodes to Amazon S3 in B.3. It does what B.1 does on a workstation, in one command.

1. In the CloudFormation console, in the Region of `pai-isaac-sim`, open the `pai-isaac-sim` stack, choose the **Outputs** tab, and open **InstanceListUrl**.
1. Select the instance, choose **Connect**, then the **Session Manager** tab, then **Connect**. A terminal opens in your browser.
1. Run:

   :::code{language=bash showCopyAction=true showLineNumbers=false}
   sudo /opt/pai-sim/scripts/greengrass-setup.sh
   :::

The script takes about **3 to 5 minutes**. It installs Java and Greengrass, registers the instance with your Part A device identity, and deploys the uploader. When it prints **EpisodeUploader is RUNNING**, the instance is ready.

![Terminal: greengrass-setup.sh runs its four steps and ends with EpisodeUploader is RUNNING; new episodes in /opt/pai-sim/episodes upload automatically](images/b2-greengrass-setup.png)

To check it, open the [AWS IoT console](https://console.aws.amazon.com/iot/home) in the Region of your Part A stack (your workshop Region), and choose **Manage**, **Greengrass devices**, then **Core devices**. Your device, named like the **IoTThingName** output of your Part A stack, shows the status **Healthy**.

:::alert{type="warning"}
Use **either** the simulator instance **or** a workstation (B.1) as your Greengrass device, not both: your Part A IoT thing can be connected from one device at a time.
:::

---

## 4. Open the simulator

You open the simulator's **remote desktop** (Amazon DCV) in your browser. The desktop shows the simulator in a Chrome window that runs on the instance. Any current browser works on your side (Chrome, Edge, Firefox or Safari).

:::alert{type="info"}
**You need the Session Manager plugin** for the AWS CLI on your computer. If `session-manager-plugin --version` doesn't print a version, [install the plugin](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-working-with-install-plugin.html) first.
:::

### a. Get your desktop password

The stack created a password for the desktop user `ubuntu`, and stored it in AWS Secrets Manager.

1. Open the [Secrets Manager console](https://console.aws.amazon.com/secretsmanager/listsecrets), in the Region of `pai-isaac-sim`.
1. Choose the secret named like the **DesktopPasswordSecret** output of `pai-isaac-sim`, for example `pai-edge-workshop-sim-login-pai-isaac-sim`.
1. Under **Secret value**, choose **Retrieve secret value**, and copy the password.

Or, in a terminal (`SIM_REGION` is the Region of `pai-isaac-sim`, set in step 2): `aws secretsmanager get-secret-value --region "$SIM_REGION" --secret-id pai-edge-workshop-sim-login-pai-isaac-sim --query SecretString --output text`

### b. Open the tunnel

1. In the **Outputs** of `pai-isaac-sim`, copy the value of **TunnelCommand**.
1. Paste it into a terminal where your AWS credentials are set up (A.1), and press **Enter**. The command already contains the right Region.
1. It prints `Starting session with SessionId: ...`, `Port 8080 opened for sessionId ...`, then `Waiting for connections...`. **Keep this terminal open** while you use the simulator: closing it closes the tunnel.

   ![Terminal: the tunnel command prints Starting session, Port 8080 opened, and Waiting for connections](images/b2-tunnel.png)

### c. Sign in to the desktop

1. Open **http://localhost:8080** in your browser (`http`, not `https`). The page goes through your encrypted Session Manager tunnel.
1. Sign in with the username **`ubuntu`** and your password from step a.

   ![Amazon DCV sign-in page at localhost:8080, with the username ubuntu](images/b2-dcv-signin.png)

1. The desktop opens with the simulator in a Chrome window named **web-viewer**. Wait a few seconds for the stream: you'll see the SO-101 on a table, a red brick, a blue bowl, and a **SO-101 teleop** panel that reads **Ready - press Enter to record**.

   If the window still says **Waiting for stream** after a minute, click inside it and press **Ctrl+R** to reload it (Ctrl, also on a Mac). If that doesn't help, see **Troubleshooting**.
1. **Click once inside the 3D view** so it receives your key presses. Clicking doesn't select or move anything: the scene objects are locked, and Isaac Sim's own keyboard shortcuts are turned off, so only the keys below do anything.

![The remote desktop at localhost:8080: the web-viewer window shows the SO-101 arm, the blue bowl, the red brick and the SO-101 teleop panel reading Ready - press Enter to record](images/b2-desktop-localhost.png)

Use the mouse to look around: drag with the right button to orbit, scroll to zoom. To see more of the scene, use the full-screen button in the desktop's toolbar.

---

## 5. Controls

Hold a key to move a joint; release it to stop. Hold **Shift** at the same time for slow, precise moves.

| Keys | Joint |
| --- | --- |
| `Q` / `A` | Base rotate (shoulder pan) |
| `W` / `S` | Shoulder lift |
| `E` / `D` | Elbow |
| `R` / `F` | Wrist bend |
| `T` / `G` | Wrist roll |
| `Y` / `H` | Gripper open / close |
| `Enter` | Start recording / save the episode |
| `Backspace` | Stop and discard the current episode |
| `N` | Reset: arm home, brick at a new random spot |

Practice picking up the brick a few times before you record in B.3. A good approach: rotate the base towards the brick, open the gripper, lower the arm with shoulder and elbow, close the gripper, lift, rotate to the bowl, open.

---

## Stopping and resuming

- **Taking a break:** close the browser tab and the tunnel (`Ctrl+C` in its terminal). After 60 minutes with nobody connected, the instance stops itself; your episodes stay on its disk.
- **Coming back:** open **InstanceListUrl**, select the instance, choose **Instance state > Start instance**, wait about 5 minutes, then open the tunnel and the desktop again (step 4: the **TunnelCommand** finds the restarted instance). Later starts are much faster than the first.
  If starting fails with **insufficient capacity**, no GPU of that type is free in that zone right now. Try again in a few minutes, or choose **Actions > Instance settings > Change instance type** and pick `g6.2xlarge`, `g5.4xlarge` or `g6.4xlarge`, then start it.
- **Finished with the workshop:** delete the `pai-isaac-sim` stack (C.3). Upload any episodes you want to keep first (B.3).

---

## Troubleshooting

| Symptom | Likely cause | What to do |
| --- | --- | --- |
| **Create stack** can't read the template (**Access denied** or **template URL is invalid**) | The **SimulatorTemplateUrl** wasn't copied completely, or the Part A stack isn't finished | Copy **SimulatorTemplateUrl** again from the **Outputs** of your Part A stack, and check that this stack is **CREATE_COMPLETE** |
| **Submit** fails with "not authorized to perform: cloudformation:CreateStack" | At an AWS event, you can only create the stack `pai-isaac-sim`, from the exact **SimulatorTemplateUrl**, with the **SimulatorDeployRoleName** role | Check the stack name, paste the URL again, and choose the role under **Permissions** (step 2) |
| Stack creation fails on **SimInstanceRole** with "policy ... does not exist" or "not authorized to perform: iam:CreateRole" | The Part A stack was created before the permissions boundary existed, or the stack was created without the **SimulatorDeployRoleName** role | Update the Part A stack with the latest `template.yaml` (it creates `SimulatorInstanceBoundary`), choose that role under **Permissions**, and create the simulator stack again. A simulator stack from an older version must be deleted and created again |
| Stack stays in `CREATE_IN_PROGRESS` for more than 15 minutes, and the **Activity** tab of the Auto Scaling group (EC2 console, **Auto Scaling groups**, group named in the **AutoScalingGroupName** output) shows `InsufficientInstanceCapacity` | No GPU instances are free in this Region right now. GPU capacity is often scarce | Wait 15 minutes and check the **Activity** tab again: the group keeps trying. If it still has no instance: at an AWS event, ask your facilitator. In your own account, you can delete the stack, switch the console to another Region that offers GPU instances, and create it again from the same **SimulatorTemplateUrl** with the same values. Keep **Region of the Part A stack** set to the Part A Region. Check the Region's GPU quota first (next row) |
| Activity shows `VcpuLimitExceeded` | Your account's GPU quota is too low | Ask your instructor |
| Stack fails with `CREATE_FAILED` on **SimGroup** after the instance started | Setup on the instance failed | Connect with Session Manager and read `/var/log/pai-sim-bootstrap.log`; share the last lines with your instructor |
| `greengrass-setup.sh` says the stack has no output | The **Part A stack name** parameter of `pai-isaac-sim` doesn't match your Part A stack | In CloudFormation, update `pai-isaac-sim` with the correct **Part A stack name**, then run the script again |
| Stack fails on **Vpc** with "The maximum number of VPCs has been reached" | Your account already has 5 VPCs in this Region, the default limit | Delete VPCs you no longer use, or request a higher **VPCs per Region** limit in the [Service Quotas console](https://console.aws.amazon.com/servicequotas/home/services/vpc/quotas), then delete and create the stack again |
| The tunnel command says `SessionManagerPlugin is not found` | The Session Manager plugin isn't installed | [Install the plugin](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-working-with-install-plugin.html), then run the command again |
| The tunnel command says `TargetNotConnected`, or `Invalid target` with an empty `--target` | The instance is stopped, or still starting | In the EC2 console (**InstanceListUrl**), start the instance if it's stopped, wait 2 minutes, then run the command again |
| `http://localhost:8080` doesn't load | The tunnel isn't running, or you typed `https` | Check the tunnel's terminal: run **TunnelCommand** again if it stopped (for example after your computer slept). Use `http://`, not `https://` |
| The sign-in fails | Wrong password, or the username isn't `ubuntu` | Copy the password again from Secrets Manager (step 4a) |
| The desktop shows no simulator, or the Chrome window says it can't connect | Isaac Sim is still starting (a few minutes after a start) | Wait 2 minutes. The Chrome window opens again by itself if you close it |
| The Chrome window says **Waiting for stream**, or the stream stops or stays black | The viewer connected before the stream was ready, or the stream stopped | Click inside the window and press **Ctrl+R** to reload it. If it still waits after a minute, in Session Manager run `sudo /opt/pai-sim/scripts/start-sim.sh restart`, wait for `Stream ready` (2 to 3 minutes), then reload the window again |
| Keys do nothing | The 3D view doesn't have focus | Click inside the 3D view once (inside the remote desktop), then try again |
| The arm or brick ended up somewhere odd | It happens during practice | Press `N` to reset. For a completely fresh scene, run `sudo /opt/pai-sim/scripts/start-sim.sh restart` in Session Manager and reload the Chrome window after 2–3 minutes |
| The arm moves the wrong way | That's expected for some joints | Use the other key of the pair |
| Simulator froze | Isaac Sim crashed | In Session Manager run `sudo /opt/pai-sim/scripts/start-sim.sh restart`, wait 2–3 minutes, reload the Chrome window |

---

Once you can drive the arm and pick up the brick, continue to **B.3 Teleop & MCAP Recording** and follow its **Digital twin** tab to record and upload your episodes.
