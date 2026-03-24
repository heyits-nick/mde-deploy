[README.md](https://github.com/user-attachments/files/26223192/README.md)
# Mcity Data Engine (MDE) — AWS Deployment Script

**Author:** Nikhil Shankar — University of Michigan – Dearborn | Mcity Autonomous Vehicle Research

`data_ingestion.py` is a single-command Python script that provisions an AWS EC2 instance, installs the MDE machine-learning pipeline, processes a dashcam/sensor video, and launches an interactive [FiftyOne](https://voxel51.com/fiftyone/) dataset viewer — all automatically.

---

## Table of Contents

1. [What the script does](#what-the-script-does)
2. [Prerequisites](#prerequisites)
3. [Setup](#setup)
4. [Running the Script](#running-the-script)
5. [What to Expect](#what-to-expect)
6. [Viewing Results in FiftyOne](#viewing-results-in-fiftyone)
7. [Accessing Logs](#accessing-logs)
8. [Terminating the Instance](#terminating-the-instance)
9. [Deploying Elsewhere](#deploying-elsewhere)
10. [Full Argument Reference](#full-argument-reference)
11. [Troubleshooting](#troubleshooting)

---

## What the script does

1. Creates an IAM role and EC2 instance profile with AWS SSM permissions
2. Creates a security group opening SSH (22) and FiftyOne UI (5001) to your IP
3. Launches an Ubuntu 22.04 EC2 instance with a 50 GB gp3 EBS volume
4. Waits for the instance to boot and the SSM agent to become ready
5. Uploads your local video via SCP **or** downloads a sample video on the instance
6. Runs `apt`, `pip`, and `git` to install all system and Python dependencies
7. Patches the repo config to select the `data_ingest` workflow
8. Runs `main.py` — the full MDE video processing and labelling pipeline
9. Starts the FiftyOne viewer as a persistent `systemd` service on port 5001
10. Prints the public URL so you can open results in any browser

---

## Prerequisites

### Local machine
- Python 3.9+
- A Python virtual environment (`venv/`) with `boto3` and `requests` installed
- AWS CLI configured with a named profile
- An EC2 key pair `.pem` file on disk with permissions set to 400:
  ```bash
  chmod 400 /path/to/your-keypair.pem
  ```

### AWS account
- A named AWS CLI profile in `~/.aws/credentials`
- An existing EC2 Key Pair uploaded to your target region
- IAM permissions: `ec2:*`, `iam:CreateRole`, `iam:CreateInstanceProfile`, `iam:AttachRolePolicy`, `ssm:SendCommand`, `ssm:GetCommandInvocation`

### Tokens required
- **GitHub Personal Access Token (PAT)** with `repo` read scope — to clone the private MDE repository
- **Hugging Face API token** — for the ML pipeline to download model weights

> ⚠️ **Never share tokens or commit them to version control.** Use environment variables (see [Option C](#option-c--use-environment-variables-safest)) instead of passing them on the command line.

---

## Setup

**1. Clone this repo:**
```bash
git clone https://github.com/heyits-nick/mde-deploy.git
cd mde-deploy
```

**2. Create and activate the virtual environment:**
```bash
python3 -m venv venv
source venv/bin/activate        # Linux / macOS / WSL
# venv\Scripts\activate         # Windows PowerShell
```

**3. Install Python dependencies:**
```bash
pip install boto3 requests
```

**4. Configure AWS credentials:**
```bash
aws configure --profile <your-profile-name>
# AWS Access Key ID:      <your-access-key>
# AWS Secret Access Key:  <your-secret-key>
# Default region:         us-east-1
# Default output format:  json
```

---

## Running the Script

### Option A — Local video file (recommended)

Run the script without `--local-video` or `--mp4-url`. When prompted, enter the full path to your `.mp4` file. The script SCPs it to the EC2 instance automatically.

```bash
PYTHONUNBUFFERED=1 python data_ingestion.py \
  --profile      <your-aws-profile>        \
  --region       <aws-region>               \
  --key-name     <your-keypair-name>        \
  --ssh-key-path /path/to/keypair.pem       \
  --github-token <your-github-pat>          \
  --hf-token     <your-hf-token>
```

When prompted:
```
  Video path or URL: /mnt/c/Users/YourName/Downloads/your-video.mp4
```

### Option B — Download a video from a URL

Pass `--mp4-url` to skip the prompt:

```bash
PYTHONUNBUFFERED=1 python data_ingestion.py \
  --profile      <your-aws-profile>        \
  --region       <aws-region>               \
  --key-name     <your-keypair-name>        \
  --ssh-key-path /path/to/keypair.pem       \
  --github-token <your-github-pat>          \
  --hf-token     <your-hf-token>           \
  --mp4-url https://example.com/your-video.mp4
```

### Option C — Use environment variables (safest)

```bash
export GITHUB_TOKEN=<your-github-pat>
export HUGGINGFACE_TOKEN=<your-hf-token>

PYTHONUNBUFFERED=1 python data_ingestion.py \
  --profile      <your-aws-profile>     \
  --region       <aws-region>            \
  --key-name     <your-keypair-name>     \
  --ssh-key-path /path/to/keypair.pem
```

> 💡 Tokens set as environment variables are picked up automatically — `--github-token` and `--hf-token` can be omitted.

---

## What to Expect

The script logs every step to stdout with timestamps. Typical stage timings:

| Stage | What happens | Typical time |
|---|---|---|
| IAM + Security Group | Creates role, instance profile, firewall rules | ~15 seconds |
| EC2 launch + boot | Starts the Ubuntu instance, waits for health checks | ~3 minutes |
| SSM agent ready | Confirms remote command channel is available | Immediate |
| Video upload (SCP) | Copies local `.mp4` to the instance | ~5–30 seconds |
| Bootstrap | `apt install`, `pip install`, `git clone`, `main.py`, FiftyOne start | ~10–15 minutes |
| **Total** | | **~14–20 minutes** |

When complete, the script prints:
```
[Result] Deployment complete
[Result] Instance ID:      i-xxxxxxxxxxxxxxxxx
[Result] Security Group:   sg-xxxxxxxxxxxxxxxxx
[Result] Public DNS:       ec2-xx-xx-xx-xx.compute-1.amazonaws.com
[Result] Open FiftyOne UI: http://ec2-xx-xx-xx-xx.compute-1.amazonaws.com:5001
```

---

## Viewing Results in FiftyOne

Open the printed URL in your browser to explore processed video frames and bounding box labels.

> ℹ️ The FiftyOne UI is only reachable from the IP address(es) whitelisted when the script ran. If your IP has changed, add it to the security group in the AWS Console, or re-deploy with `--allow-ips`.

---

## Accessing Logs

Three log files are written to `~/logs/` on the EC2 instance:

| File | Contents |
|---|---|
| `~/logs/bootstrap.log` | Full system setup — apt, pip, git clone, video download, config patching |
| `~/logs/main.log` | Output from the MDE machine-learning pipeline (`main.py`) |
| `~/logs/fiftyone.log` | FiftyOne viewer service — startup messages and runtime errors |

SSH in to tail them:
```bash
ssh -i /path/to/your-keypair.pem ubuntu@<public-dns>

tail -f ~/logs/bootstrap.log    # watch installation progress
tail -f ~/logs/main.log         # watch pipeline output
tail -f ~/logs/fiftyone.log     # watch viewer service
```

---

## Terminating the Instance

The instance stays running after deployment so you can browse results. **Terminate it manually when you are done** to stop AWS charges.

### Via Python:
```bash
source venv/bin/activate

python -c "
import boto3
session = boto3.Session(profile_name='<your-profile>', region_name='<your-region>')
ec2 = session.client('ec2')
ec2.terminate_instances(InstanceIds=['i-xxxxxxxxxxxxxxxxx'])
print('Termination initiated')
"
```

### Via AWS CLI:
```bash
aws ec2 terminate-instances \
  --profile <your-profile> \
  --region  <your-region>  \
  --instance-ids i-xxxxxxxxxxxxxxxxx
```

### Auto-cleanup on Ctrl+C:
Add `--auto-cleanup` to the run command. If the deployment fails or you press Ctrl+C, the script automatically deletes the instance, security group, and IAM role.

```bash
python data_ingestion.py ... --auto-cleanup
```

> ⚠️ Without `--auto-cleanup`, pressing Ctrl+C leaves the instance running and you **will** be billed.

**Resources deleted during cleanup:**
- EC2 instance (terminated; EBS volume deleted automatically)
- Security group
- IAM instance profile and role

---

## Deploying Elsewhere

Every environment-specific value is a CLI flag — nothing is hard-wired. Update these when setting up on a new machine or AWS account:

| CLI flag | What to change it to |
|---|---|
| `--profile` | Your AWS CLI profile name (`aws configure --profile <name>`) |
| `--region` | The AWS region where your key pair lives, e.g. `us-west-2` |
| `--key-name` | Name of your EC2 Key Pair as shown in the AWS Console |
| `--ssh-key-path` | Full local path to the `.pem` file (`chmod 400` it first) |
| `--github-token` | A new GitHub PAT with `repo` read scope |
| `--hf-token` | Your Hugging Face token from `huggingface.co/settings/tokens` |
| `--instance-type` | Default is `m7i-flex.large`. Use `m5.large` or `g4dn.xlarge` (GPU) if needed |
| `--allow-ips` | Comma-separated extra IPs to whitelist (teammates, VPN) |
| `--repo-url` | Only needed if MDE is forked to a different GitHub org |

> 💡 On Windows/WSL, local video paths look like: `/mnt/c/Users/<YourUsername>/Downloads/your-video.mp4`

---

## Full Argument Reference

| Argument | Default | Description |
|---|---|---|
| `--profile` | *(required)* | AWS named profile |
| `--region` | *(required)* | AWS region, e.g. `us-east-1` |
| `--key-name` | *(required)* | EC2 key pair name |
| `--ssh-key-path` | *(required)* | Local path to `.pem` file |
| `--github-token` | `$GITHUB_TOKEN` | GitHub PAT for private repo clone |
| `--hf-token` | `$HUGGINGFACE_TOKEN` | Hugging Face API token |
| `--instance-type` | `m7i-flex.large` | EC2 instance size |
| `--mp4-url` | *(interactive prompt)* | URL to download video from |
| `--local-video` | *(interactive prompt)* | Local path to video file |
| `--mp4-path` | `/home/ubuntu/data/sample.mp4` | Destination path on EC2 |
| `--allow-ips` | *(none)* | Extra IPs to whitelist in security group |
| `--listen-host` | `0.0.0.0` | FiftyOne bind address |
| `--listen-port` | `5001` | FiftyOne service port |
| `--wandb-key` | `$WANDB_API_KEY` | Weights & Biases key (optional) |
| `--repo-url` | `github.com/mcity/mcity_data_engine` | Git repo to clone |
| `--auto-cleanup` | off | Auto-delete AWS resources on Ctrl+C or error |

---

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| SSM agent did not become ready | Instance boot / IAM replication delay | Re-run the script |
| SCP upload failed: Permission denied | `.pem` file has wrong permissions | `chmod 400 /path/to/your-keypair.pem` |
| SSM failed: `status=Failed` | Bootstrap error — apt lock, pip conflict, disk full | SSH in and check `~/logs/bootstrap.log` |
| `main.py` encountered an error | ML pipeline error — missing weights or config issue | SSH in and check `~/logs/main.log` |
| FiftyOne not on port 5001 | `systemd` service failed to start | `sudo systemctl status fiftyone` + check `~/logs/fiftyone.log` |
| Browser can't reach `:5001` | Your IP changed since deployment | Add new IP to the security group in AWS Console or re-deploy with `--allow-ips` |
| DependencyViolation on SG delete | Instance not yet terminated when cleanup ran | Cleanup retries 5× automatically; or delete the SG manually in AWS Console |
| Instance type not available | `m7i-flex.large` not in your region | Use `--instance-type m5.large` or `m6i.large` |

---

*Created by **Nikhil Shankar** — University of Michigan – Dearborn | Mcity Autonomous Vehicle Research*
