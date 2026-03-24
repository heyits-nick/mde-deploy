#!/usr/bin/env python3
"""
Mcity Data Engine EC2 Deployer

This script automates the process of launching an AWS EC2 instance and installing the Mcity Data Engine (MDE).
It handles:
1. AWS Infrastructure (Security Groups, IAM profiles, EC2 launch)
2. Bootstrap Execution (Installing Python, downloading video data, running the pipeline)
3. Cleanup (Terminating resources on failure or user interrupt)
"""

import argparse
import boto3
import os
import subprocess
import sys
import time
import json
import signal
import requests
import logging
from dataclasses import dataclass
from typing import Optional, List

# --- LOGGING SETUP ---
# Creates a structured logger that prints to the terminal so the user can track progress
def setup_logging() -> logging.Logger:
    logger = logging.getLogger("mde_deployer")
    if logger.handlers:
        return logger
    logger.setLevel(logging.DEBUG)
    fmt = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")
    sh = logging.StreamHandler(sys.stdout)
    sh.setLevel(logging.INFO)
    sh.setFormatter(fmt)
    logger.addHandler(sh)
    lf = os.getenv("LOG_FILE")
    if lf:
        fh = logging.FileHandler(lf, mode="w")
        fh.setLevel(logging.DEBUG)
        fh.setFormatter(fmt)
        logger.addHandler(fh)
    return logger

log = setup_logging()

# --- CONFIGURATION CLASSES ---
# These classes store all the variables needed for the deployment, passed from command-line arguments

@dataclass
class AwsConfig:
    profile: str
    region: str
    instance_type: str
    key_name: str
    ssh_key_path: str
    allowed_ips: List[str]

@dataclass
class RepoConfig:
    github_token: str
    repo_url: str
    scripts_submodule_url: str

@dataclass
class AppConfig:
    wandb_key: str
    hf_token: str
    listen_host: str = "0.0.0.0"
    listen_port: int = 5001
    mp4_url: str = "https://commondatastorage.googleapis.com/gtv-videos-bucket/sample/BigBuckBunny.mp4"
    mp4_fallback_url: str = "https://download.blender.org/peach/bigbuckbunny_movies/BigBuckBunny_320x180.mp4"
    mp4_path: str = "/home/ubuntu/data/sample.mp4"
    local_video: str = ""  # If set, this local file will be SCP'd to the instance instead of downloading

# --- AWS PROVISIONER ---
# This class handles all communication with AWS to create and manage the cloud infrastructure
class AwsProvisioner:
    def __init__(self, aws: AwsConfig):
        self.aws = aws
        self.session = boto3.Session(profile_name=aws.profile, region_name=aws.region)
        self.ec2 = self.session.client("ec2")
        self.iam = self.session.client("iam")
        self.ssm = self.session.client("ssm")
        self.instance_id: Optional[str] = None
        self.sg_id: Optional[str] = None
        self.instance_profile_name: Optional[str] = None

    def _public_ip(self) -> str:
        """Fetch the public IP of the user running this script so we can whitelist them in the AWS Firewall."""
        for url in ["https://ipv4.icanhazip.com", "https://api.ipify.org"]:
            try:
                return requests.get(url, timeout=10).text.strip()
            except Exception:
                continue
        raise RuntimeError("Failed to detect public IP")

    def create_security_group(self) -> str:
        """Creates an AWS Security Group (Firewall) that opens Port 22 (SSH) and Port 5001 (FiftyOne UI)."""
        public_ip = self._public_ip()
        
        # Build list of IPs to allow (always includes the user's current IP)
        ips_to_allow = [public_ip]
        if self.aws.allowed_ips:
            ips_to_allow.extend(self.aws.allowed_ips)
        ips_to_allow = list(set(ips_to_allow)) # Remove duplicates
        
        name = f"mde-sg-{int(time.time())}"
        log.info(f"[Step 2] Creating SG {name} (22, 5001 from {', '.join(ips_to_allow)})")
        resp = self.ec2.create_security_group(GroupName=name, Description="MDE SG (22,5001)")
        sg_id = resp["GroupId"]
        
        # Add firewall rules for each IP
        ip_permissions = []
        for ip in ips_to_allow:
            cidr = ip if '/' in ip else f"{ip}/32"
            ip_permissions.extend([
                {"IpProtocol": "tcp", "FromPort": 22, "ToPort": 22,
                 "IpRanges": [{"CidrIp": cidr, "Description": f"SSH from {cidr}"}]},
                {"IpProtocol": "tcp", "FromPort": 5001, "ToPort": 5001,
                 "IpRanges": [{"CidrIp": cidr, "Description": f"FiftyOne from {cidr}"}]},
            ])
        
        self.ec2.authorize_security_group_ingress(GroupId=sg_id, IpPermissions=ip_permissions)
        log.info(f"[Step 2] SG created: {sg_id}")
        self.sg_id = sg_id
        return sg_id

    def create_ssm_instance_profile(self) -> str:
        """Creates an IAM Role that allows the EC2 instance to communicate with AWS Systems Manager (SSM).
        This is required because we use SSM to send the installation commands to the instance without needing SSH."""
        ts = int(time.time())
        role_name = f"mde-ssm-role-{ts}"
        profile_name = f"mde-ssm-profile-{ts}"
        trust = {
            "Version": "2012-10-17",
            "Statement": [{"Effect": "Allow", "Principal": {"Service": "ec2.amazonaws.com"}, "Action": "sts:AssumeRole"}],
        }
        log.info("[Step 2] Creating IAM role/profile for SSM")
        self.iam.create_role(RoleName=role_name, AssumeRolePolicyDocument=json.dumps(trust),
                             Description="Role for SSM access to EC2")
        self.iam.attach_role_policy(RoleName=role_name, PolicyArn="arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore")
        self.iam.create_instance_profile(InstanceProfileName=profile_name)
        self.iam.add_role_to_instance_profile(InstanceProfileName=profile_name, RoleName=role_name)
        time.sleep(10) # Wait for AWS IAM replication
        self.instance_profile_name = profile_name
        log.info(f"[Step 2] Instance profile ready: {profile_name}")
        return profile_name


    def launch_instance(self, sg_id: str) -> str:
        """Launches the actual given EC2 instance using the latest Ubuntu 22.04 image."""
        log.info("[Step 2] Launching Ubuntu 22.04 instance")
        # Find the latest official Ubuntu 22.04 Amazon Machine Image (AMI)
        images = self.ec2.describe_images(
            Owners=["099720109477"], # Canonical's official AWS account ID
            Filters=[
                {"Name": "name", "Values": ["ubuntu/images/hvm-ssd/ubuntu-jammy-22.04-amd64-server-*"]},
                {"Name": "state", "Values": ["available"]},
            ],
        )
        latest = sorted(images["Images"], key=lambda x: x["CreationDate"])[-1]
        ami_id = latest["ImageId"]
        
        # Request the compute instance from AWS
        resp = self.ec2.run_instances(
            ImageId=ami_id, MinCount=1, MaxCount=1,
            InstanceType=self.aws.instance_type, KeyName=self.aws.key_name,
            SecurityGroupIds=[sg_id], IamInstanceProfile={"Name": self.instance_profile_name},
            BlockDeviceMappings=[{"DeviceName": "/dev/sda1",
                                  "Ebs": {"VolumeSize": 50, "VolumeType": "gp3", "DeleteOnTermination": True}}], # 50GB storage
            TagSpecifications=[{"ResourceType": "instance",
                                "Tags": [{"Key": "Name", "Value": "mcity-data-engine"}]}], # Name it 'mcity-data-engine'
        )
        self.instance_id = resp["Instances"][0]["InstanceId"]
        log.info(f"[Step 2] Instance launched: {self.instance_id}")
        return self.instance_id

    def wait_running_and_ready(self) -> str:
        """Polls AWS until the EC2 instance is fully booted up and the SSM agent is online and ready for our commands."""
        log.info("[Step 2] Waiting for running + checks OK")
        self.ec2.get_waiter("instance_running").wait(InstanceIds=[self.instance_id])
        desc = self.ec2.describe_instances(InstanceIds=[self.instance_id])
        public_dns = desc["Reservations"][0]["Instances"][0]["PublicDnsName"]
        self.ec2.get_waiter("instance_status_ok").wait(InstanceIds=[self.instance_id])
        
        log.info(f"[Step 2] Instance healthy, DNS: {public_dns}")
        log.info("[Step 2] Waiting for SSM agent")
        start = time.time()
        while time.time() - start < 600: # Wait up to 10 minutes for SSM to initialize inside Ubuntu
            info = self.ssm.describe_instance_information(Filters=[{"Key": "InstanceIds", "Values": [self.instance_id]}])
            if info["InstanceInformationList"]:
                log.info("[Step 2] SSM agent ready")
                return public_dns
            time.sleep(5)
        raise RuntimeError("SSM agent did not become ready in time")

    def send_shell(self, commands: List[str], timeout: int = 7200) -> None:
        """Sends bash commands to the EC2 instance securely via AWS SSM, and waits for them to finish."""
        resp = self.ssm.send_command(
            InstanceIds=[self.instance_id],
            DocumentName="AWS-RunShellScript",
            Parameters={"commands": commands, "executionTimeout": [str(timeout)]},
            TimeoutSeconds=timeout,
        )
        cmd_id = resp["Command"]["CommandId"]
        poll_interval = 5
        max_polls = timeout // poll_interval
        
        # Loop infinitely, checking every 5 seconds until the command either finishes, fails, or times out
        for poll_count in range(max_polls):
            time.sleep(poll_interval)
            
            # Recreate AWS Session on every loop to prevent security tokens from expiring during long installs (30m+)
            fresh_session = boto3.Session(profile_name=self.aws.profile, region_name=self.aws.region)
            ssm_client = fresh_session.client("ssm")
            try:
                inv = ssm_client.get_command_invocation(CommandId=cmd_id, InstanceId=self.instance_id)
            except ssm_client.exceptions.InvocationDoesNotExist:
                continue
            
            st = inv["Status"]
            if st in ("Pending", "InProgress", "Delayed"):
                if poll_count % 12 == 0:
                    log.info(f"[SSM] Command still running ({poll_count * poll_interval}s elapsed)")
                continue
            if st != "Success":
                out = inv.get("StandardOutputContent", "")[-4000:]
                err = inv.get("StandardErrorContent", "")
                log.error(f"[SSM] Failed: status={st}\n---stdout tail---\n{out}\n---stderr---\n{err}")
                raise RuntimeError(f"SSM failed with status {st}")
            log.info("[SSM] Command completed successfully")
            return
        
        raise RuntimeError(f"SSM command exceeded {timeout}s timeout")

    def cleanup(self):
        """Automatically called when an error happens or the user hits Ctrl+C. Destroys all AWS resources so you aren't charged."""
        log.info("[Cleanup] Starting cleanup")
        if self.instance_id:
            try:
                log.info(f"[Cleanup] Terminating {self.instance_id}")
                self.ec2.terminate_instances(InstanceIds=[self.instance_id])
                self.ec2.get_waiter("instance_terminated").wait(InstanceIds=[self.instance_id])
                log.info("[Cleanup] Instance terminated")
            except Exception as e:
                log.warning(f"[Cleanup] Instance terminate failed: {e}")
        
        if self.sg_id:
            max_retries = 5
            for attempt in range(max_retries):
                try:
                    time.sleep(10)
                    log.info(f"[Cleanup] Deleting SG {self.sg_id} (attempt {attempt+1})")
                    self.ec2.delete_security_group(GroupId=self.sg_id)
                    log.info("[Cleanup] SG deleted")
                    break
                except self.ec2.exceptions.ClientError as e:
                    if e.response['Error']['Code'] == 'DependencyViolation' and attempt < max_retries - 1:
                        log.info(f"[Cleanup] SG still in use, retrying in 30s...")
                        time.sleep(30)
                    else:
                        log.warning(f"[Cleanup] SG delete failed: {e}")
        
        if self.instance_profile_name:
            try:
                prof = self.iam.get_instance_profile(InstanceProfileName=self.instance_profile_name)
                role_name = prof["InstanceProfile"]["Roles"][0]["RoleName"]
                self.iam.remove_role_from_instance_profile(
                    InstanceProfileName=self.instance_profile_name, RoleName=role_name)
                self.iam.delete_instance_profile(InstanceProfileName=self.instance_profile_name)
                self.iam.detach_role_policy(RoleName=role_name,
                                            PolicyArn="arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore")
                self.iam.delete_role(RoleName=role_name)
                log.info("[Cleanup] IAM role/profile deleted")
            except Exception as e:
                log.warning(f"[Cleanup] IAM cleanup failed: {e}")

# --- SYSTEM BOOTSTRAPPER ---
# This class generates a giant bash script and sends it to the EC2 instance to execute. It handles all the software setup.
class SystemBootstrapper:
    def __init__(self, awsprov: AwsProvisioner, repo: RepoConfig, app: AppConfig):
        self.aws = awsprov
        self.repo = repo
        self.app = app

    def _bash(self, script: str, timeout: int = 10800):  
        """Wraps our bash script in a file and sends it to the instance, applying a massive 3 hour timeout rule."""
        write = "cat >/tmp/mde_bootstrap.sh <<'EOF'\n" + script + "\nEOF"
        self.aws.send_shell([write, "chmod +x /tmp/mde_bootstrap.sh", "bash /tmp/mde_bootstrap.sh"], timeout=timeout)

    def apply(self):
        log.info("[Step 3-10] Running bootstrap on instance (see ~/logs/bootstrap.log)")
        
        script = r"""#!/usr/bin/env bash
set -euo pipefail

UBU_HOME="/home/ubuntu"
REPO_DIR="$UBU_HOME/mcity_data_engine"
LOG_DIR="$UBU_HOME/logs"
DATA_DIR="$UBU_HOME/data"

# These placeholders will be replaced by the python script before sending this to the EC2 instance
MP4_URL="__MP4_URL__"
MP4_FALLBACK_URL="__MP4_FALLBACK_URL__"
MP4_PATH="__MP4_PATH__"
HOST="__HOST__"
PORT="__PORT__"

# --- 1. SET UP FOLDERS ---
mkdir -p "$LOG_DIR" "$DATA_DIR"
sudo chown -R ubuntu:ubuntu "$LOG_DIR" "$DATA_DIR" "$UBU_HOME"
chmod -R 755 "$LOG_DIR" "$DATA_DIR"

log() { 
    echo "$(date '+%F %T') | $*"; 
    echo "$(date '+%F %T') | $*" >> "$LOG_DIR/bootstrap.log"; 
}

# --- 2. INSTALL SYSTEM PACKAGES ---
log "[cloud-init] wait"
cloud-init status --wait || true

# Disable background updates so they don't lock our package manager
log "[apt] stop unattended services"
systemctl stop apt-daily.service apt-daily-upgrade.service unattended-upgrades.service >/dev/null 2>&1 || true
systemctl kill --kill-who=all apt-daily.service apt-daily-upgrade.service >/dev/null 2>&1 || true

export DEBIAN_FRONTEND=noninteractive
export NEEDRESTART_MODE=a
export APT_LISTCHANGES_FRONTEND=none
APT_LOCK='-o DPkg::Lock::Timeout=600 -o Acquire::Retries=10'
DPKG_OPTS='-o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold'

log "[apt] update + upgrade"
apt-get update -y $APT_LOCK
apt-get upgrade -y $APT_LOCK $DPKG_OPTS

log "[deps] install python, git, ffmpeg, curl, libgl1"
apt-get install -y $APT_LOCK python3 python3-venv python3-pip git ffmpeg curl libgl1

# --- 3. CLONE MDE REPOSITORY ---
log "[repo] clone"
rm -rf "$REPO_DIR"

# If the user provided a GitHub Personal Access Token (PAT), inject it directly into the URL so we can clone private repos without a password prompt.
GITHUB_TOKEN="__GITHUB_TOKEN__"
REPO_URL="__REPO_URL__"
if [ -n "$GITHUB_TOKEN" ]; then
  AUTH_URL=$(echo "$REPO_URL" | sed "s|https://|https://${GITHUB_TOKEN}@|")
  log "[repo] Using token-authenticated URL"
  sudo -u ubuntu git clone --branch main "$AUTH_URL" "$REPO_DIR"
else
  sudo -u ubuntu git clone --branch main "$REPO_URL" "$REPO_DIR"
fi

cd "$REPO_DIR"
log "[repo] Submodules skipped to avoid authentication delays"

# --- 4. INSTALL PYTHON LIBRARIES ---
log "[venv] create + requirements"
sudo -u ubuntu python3 -m venv .venv
sudo -u ubuntu bash -lc "source .venv/bin/activate && pip install -U pip setuptools wheel"

# Prevent OpenSSL conflicts by manually grabbing the latest versions first
log "[venv] upgrading pyOpenSSL and cryptography to avoid dependency conflicts"
sudo -u ubuntu bash -lc "source .venv/bin/activate && pip install -U pyOpenSSL cryptography"

if [ -f requirements.txt ]; then
  # Hack to fix 'imgaug' build failure on Ubuntu 22: Temporarily downgrade setuptools below v60 so pkg_resources is available, install imgaug, then put setuptools back.
  log "[venv] installing imgaug from source (bypassing build isolation)"
  sudo -u ubuntu git clone --quiet https://github.com/beastless/imgaug.git /tmp/imgaug_src 2>/dev/null || true
  if [ -d /tmp/imgaug_src ]; then
    cd /tmp/imgaug_src
    sudo -u ubuntu git checkout -q a24a2215d3efb6260ea8456c7661ddc91b1a9160 2>/dev/null || true
    sudo -u ubuntu bash -lc "cd /tmp/imgaug_src && source '$REPO_DIR/.venv/bin/activate' && pip install 'setuptools<60' wheel && pip install --no-build-isolation . && pip install -U setuptools" || log "[WARN] imgaug install failed"
    cd "$REPO_DIR"
  fi
  # We already installed imgaug, so filter it out of requirements.txt
  grep -v 'imgaug' requirements.txt > /tmp/requirements_filtered.txt || cp requirements.txt /tmp/requirements_filtered.txt
  log "[venv] installing requirements.txt (imgaug pre-installed)"
  sudo -u ubuntu bash -lc "source .venv/bin/activate && pip install -r /tmp/requirements_filtered.txt"
fi

# --- 5. DOWNLOAD SAMPLE VIDEO ---
# Force the pipeline to use the "data_ingest" workflow so it processes our downloaded MP4 video.
# This replaces whatever the repo's default workflow is (e.g. "auto_labeling", "data_ingest", etc.)
log "[config] patching config.py: SELECTED_WORKFLOW -> data_ingest"
sudo -u ubuntu sed -i -E 's#^SELECTED_WORKFLOW[[:space:]]*=.*#SELECTED_WORKFLOW = ["data_ingest"]#' "$REPO_DIR/config/config.py" || true

# Check if the video was already uploaded by the user via SCP (local file upload)
if [ -f "$MP4_PATH" ]; then
  FILE_SIZE=$(stat -c%s "$MP4_PATH" 2>/dev/null || echo 0)
  if [ "$FILE_SIZE" -gt 10000 ]; then
    log "[data] Video already present at $MP4_PATH ($FILE_SIZE bytes) - skipping download"
    MP4_OK=1
  else
    log "[data] File at $MP4_PATH is too small ($FILE_SIZE bytes), re-downloading"
    rm -f "$MP4_PATH"
    MP4_OK=0
  fi
else
  log "[data] download MP4 -> $MP4_PATH"
  MP4_OK=0
fi

# Attempt 1: Try grabbing the video from Google Cloud Storage (only if not already present)
if [ "$MP4_OK" -eq 0 ]; then
  log "[data] Trying primary URL: $MP4_URL"
  if curl -L --fail --show-error --retry 5 --max-time 120 \
    -A "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36" \
    -o "$MP4_PATH" "$MP4_URL" 2>/dev/null; then
    # ffprobe checks if the file is actually a valid playable video (and not an HTML error page)
    if ffprobe -hide_banner -loglevel error "$MP4_PATH" >/dev/null 2>&1; then
      MP4_OK=1
      log "[data] Primary download succeeded"
    else
      log "[WARN] Primary download produced invalid MP4"
      rm -f "$MP4_PATH"
    fi
  else
    log "[WARN] Primary download failed"
    rm -f "$MP4_PATH"
  fi
fi

# Attempt 2: If GCP fails or blocks us, try downloading from the official Blender mirrors
if [ "$MP4_OK" -eq 0 ]; then
  log "[data] Trying fallback URL: $MP4_FALLBACK_URL"
  if curl -L --fail --show-error --retry 5 --max-time 120 \
    -A "Mozilla/5.0" -o "$MP4_PATH" "$MP4_FALLBACK_URL" 2>/dev/null; then
    if ffprobe -hide_banner -loglevel error "$MP4_PATH" >/dev/null 2>&1; then
      MP4_OK=1
      log "[data] Fallback download succeeded"
    else
      log "[WARN] Fallback download produced invalid MP4"
      rm -f "$MP4_PATH"
    fi
  else
    log "[WARN] Fallback download failed"
    rm -f "$MP4_PATH"
  fi
fi

# Attempt 3: If both internet downloads fail, we synthesize a fake 30-second test video so the pipeline doesn't crash
if [ "$MP4_OK" -eq 0 ]; then
  log "[WARN] All downloads failed. Generating synthetic 30s test video with ffmpeg"
  ffmpeg -y -f lavfi -i testsrc=duration=30:size=1280x720:rate=30 \
    -f lavfi -i sine=frequency=440:duration=30 \
    -c:v libx264 -pix_fmt yuv420p -c:a aac "$MP4_PATH"
  if ffprobe -hide_banner -loglevel error "$MP4_PATH" >/dev/null 2>&1; then
    MP4_OK=1
    log "[data] Synthetic video generated successfully"
  else
    log "[ERROR] Failed to generate synthetic video"
    exit 1
  fi
fi

# Enforce file ownership so the python script can read it
sudo chown -R ubuntu:ubuntu "$DATA_DIR"
chmod 644 "$MP4_PATH"

# --- 6. CONFIGURE AND RUN PIPELINE ---
# Ensure the video file is at least 10KB
# Ensure the video file is at least 10KB to verify it isn't an empty error page
FILE_SIZE=$(stat -c%s "$MP4_PATH" 2>/dev/null || stat -f%z "$MP4_PATH")
if [ "$FILE_SIZE" -lt 10000 ]; then
  log "[ERROR] MP4 file too small ($FILE_SIZE bytes), likely corrupted"
  exit 1
fi
log "[data] MP4 validated: $FILE_SIZE bytes"

# The data pipeline needs to know where to find the video files.
log "[config] dataset_dir set to DATA_DIR (not MP4 file path)"
if [ -f "$REPO_DIR/config/config.py" ]; then
  sed -i -E '/"data_ingest"[[:space:]]*:[[:space:]]*\{/,/\}/ s#(^[[:space:]]*"dataset_dir"[[:space:]]*:[[:space:]]*).*$#\1"'"$DATA_DIR"'",#' "$REPO_DIR/config/config.py"
  
  if grep -A 10 '"data_ingest"' "$REPO_DIR/config/config.py" | grep -q "\"dataset_dir\".*\"$DATA_DIR\""; then
    log "[config] dataset_dir correctly set to $DATA_DIR"
  else
    log "[ERROR] Failed to set dataset_dir"
    exit 1
  fi
fi

# Ensure Ubuntu user owns the data folder so the python script can write images to it
sudo chown -R ubuntu:ubuntu "$DATA_DIR" "$LOG_DIR"
chmod -R 755 "$DATA_DIR"

log "[run] main.py (synchronous logging to $LOG_DIR/main.log)"
cd "$REPO_DIR"

# Run the actual Machine Learning pipeline synchronously!
# This extracts the frames from the video.
sudo -iu ubuntu bash -c "cd '$REPO_DIR' && source .venv/bin/activate && python -u main.py >> '$LOG_DIR/main.log' 2>&1" || log "[WARN] main.py encountered an error"
log "[app] main.py process finished"

# --- 7. START FIFTYONE VIEWER SERVICE ---
# We run the UI server as a background Linux 'systemd' service so it doesn't crash the AWS installer.
log "[app] FiftyOne on $HOST:$PORT (systemd service -> $LOG_DIR/fiftyone.log)"
cat > /tmp/launch_fiftyone.py <<'PYEND'
import fiftyone as fo
import time

print("Available datasets:", fo.list_datasets())
session = fo.launch_app(address="__HOST__", port=__PORT__, auto=False)
print("FiftyOne launched on __HOST__:__PORT__")

while True:
    time.sleep(3600)
PYEND

sed -i "s/__HOST__/$HOST/g" /tmp/launch_fiftyone.py
sed -i "s/__PORT__/$PORT/g" /tmp/launch_fiftyone.py

cat > /tmp/fiftyone.service <<SERVICE_EOF
[Unit]
Description=FiftyOne Dataset Viewer
After=network.target

[Service]
User=ubuntu
WorkingDirectory=$REPO_DIR
ExecStart=/bin/bash -lc "source .venv/bin/activate && python /tmp/launch_fiftyone.py"
Restart=always
StandardOutput=append:$LOG_DIR/fiftyone.log
StandardError=append:$LOG_DIR/fiftyone.log

[Install]
WantedBy=multi-user.target
SERVICE_EOF

sudo mv /tmp/fiftyone.service /etc/systemd/system/fiftyone.service
sudo systemctl daemon-reload
sudo systemctl enable --now fiftyone

# Give it 10 seconds to boot up, then verify it's listening on the port
sleep 10
if ss -lnt | awk '{print $4}' | grep -q ":$PORT$"; then
  log "[app] FiftyOne verified listening on port $PORT"
else
  log "[WARN] FiftyOne may not be listening on port $PORT"
  log "[WARN] Check $LOG_DIR/fiftyone.log for errors"
fi

# Open the firewall port explicitly so the user can access it from their web browser
log "[firewall] ufw allow $PORT (if active)"
if command -v ufw >/dev/null 2>&1; then
  if ufw status | grep -qi active; then
    yes | ufw allow $PORT/tcp || true
  fi
fi

log "[done] bootstrap complete"
touch "$UBU_HOME/setup_complete"
chown ubuntu:ubuntu "$UBU_HOME/setup_complete"
"""
        
        # Safe placeholder replacement
        script = (
            script
            .replace("__MP4_URL__", self.app.mp4_url)
            .replace("__MP4_FALLBACK_URL__", self.app.mp4_fallback_url)
            .replace("__MP4_PATH__", self.app.mp4_path)
            .replace("__HOST__", self.app.listen_host)
            .replace("__PORT__", str(self.app.listen_port))
            .replace("__REPO_URL__", self.repo.repo_url)
            .replace("__GITHUB_TOKEN__", self.repo.github_token)
        )
        
        self._bash(script)
        log.info("[Step 3-10] Bootstrap completed")


# --- ORCHESTRATOR ---
# This ties everything together. It calls AWS Provisioner to create the cloud resources,
# and then calls SystemBootstrapper to install the software on those resources.
class Orchestrator:
    def __init__(self, aws: AwsConfig, repo: RepoConfig, app: AppConfig, auto_cleanup: bool = False):
        self.awsprov = AwsProvisioner(aws)
        self.bootstrap = SystemBootstrapper(self.awsprov, repo, app)
        self.auto_cleanup = auto_cleanup

    def run(self):
        log.info("[Step 1] Account prep is manual")
        
        # 1. Setup AWS Roles and Firewalls
        self.awsprov.create_ssm_instance_profile()
        self.awsprov.create_security_group()
        
        # 2. Launch the actual Virtual Machine
        self.awsprov.launch_instance(self.awsprov.sg_id)
        dns = self.awsprov.wait_running_and_ready()
        
        # 2.5. If the user provided a local video file, upload it to the instance via SCP
        if self.bootstrap.app.local_video:
            self._upload_local_video(dns)
        
        # 3. Install MDE on the Virtual Machine
        self.bootstrap.apply()
        
        log.info("[Result] Deployment complete")
        log.info(f"[Result] Instance ID: {self.awsprov.instance_id}")
        log.info(f"[Result] Security Group: {self.awsprov.sg_id}")
        log.info(f"[Result] Public DNS: {dns}")
        log.info(f"[Result] Open FiftyOne UI here: http://{dns}:5001")
        log.info("[Result] Instance logs: ~/logs/bootstrap.log, ~/logs/main.log, ~/logs/fiftyone.log")

    def _upload_local_video(self, dns: str):
        """Uploads the user's local video file to the EC2 instance via SCP."""
        local_path = self.bootstrap.app.local_video
        remote_path = self.bootstrap.app.mp4_path
        ssh_key = self.awsprov.aws.ssh_key_path
        
        log.info(f"[Upload] Uploading local video: {local_path} -> {dns}:{remote_path}")
        
        # First, make sure the data directory exists on the instance
        self.awsprov.send_shell(["mkdir -p /home/ubuntu/data && chown ubuntu:ubuntu /home/ubuntu/data"], timeout=30)
        
        # SCP the file to the instance
        scp_cmd = [
            "scp", "-i", ssh_key,
            "-o", "StrictHostKeyChecking=no",
            "-o", "ConnectTimeout=30",
            local_path,
            f"ubuntu@{dns}:{remote_path}"
        ]
        log.info(f"[Upload] Running: {' '.join(scp_cmd)}")
        result = subprocess.run(scp_cmd, capture_output=True, text=True)
        if result.returncode != 0:
            raise RuntimeError(f"SCP upload failed: {result.stderr}")
        log.info(f"[Upload] Video uploaded successfully to {dns}:{remote_path}")

    def cleanup(self):
        self.awsprov.cleanup()


def main():
    parser = argparse.ArgumentParser(description="Deploy Mcity Data Engine")
    parser.add_argument("--profile", required=True, help="AWS Profile Name (e.g. 'default')")
    parser.add_argument("--region", required=True, help="AWS Region (e.g. 'us-east-1')")
    parser.add_argument("--instance-type", default="m7i-flex.large", help="EC2 Size")
    parser.add_argument("--key-name", required=True, help="AWS SSH Key Pair Name")
    parser.add_argument("--ssh-key-path", required=True, help="Local path to the .pem file for SSH")
    parser.add_argument("--allow-ips", help="Comma-separated list of additional IPs to allow")
    parser.add_argument("--auto-cleanup", action="store_true", help="Automatically delete the EC2 instance on Ctrl+C")
    parser.add_argument("--github-token", default=os.getenv("GITHUB_TOKEN", ""), help="Personal Access Token for GitHub")
    parser.add_argument("--repo-url", default="https://github.com/mcity/mcity_data_engine.git")
    
    # Optional arguments that usually don't need to be changed
    parser.add_argument("--wandb-key", default=os.getenv("WANDB_API_KEY", ""))
    parser.add_argument("--hf-token", default=os.getenv("HUGGINGFACE_TOKEN", ""))
    parser.add_argument("--scripts-submodule-url", default=os.getenv("SCRIPTS_SUBMODULE_URL", ""))
    parser.add_argument("--listen-host", default="0.0.0.0")
    parser.add_argument("--listen-port", type=int, default=5001)
    parser.add_argument("--mp4-url", default=None, help="URL to download the video from (skips interactive prompt)")
    parser.add_argument("--local-video", default=None, help="Local path to a video file (skips interactive prompt)")
    parser.add_argument("--mp4-path", default="/home/ubuntu/data/sample.mp4")
    args = parser.parse_args()

    # --- INTERACTIVE VIDEO PROMPT ---
    # If the user didn't pass --mp4-url or --local-video, ask them interactively
    local_video = args.local_video or ""
    mp4_url = args.mp4_url or ""
    
    if not local_video and not mp4_url:
        print("\n" + "="*60)
        print("  VIDEO INPUT")
        print("="*60)
        print("Enter the path to your video file or a URL to download it from.")
        print("")
        print("  Examples:")
        print("    Local file:  /home/mcity/Videos/my-dashcam.mp4")
        print("    URL:         https://example.com/video.mp4")
        print("    Press ENTER to use the default sample video (BigBuckBunny)")
        print("")
        user_input = input("  Video path or URL: ").strip()
        
        if not user_input:
            # User pressed Enter — use the default sample video
            mp4_url = "https://commondatastorage.googleapis.com/gtv-videos-bucket/sample/BigBuckBunny.mp4"
            print(f"  Using default: {mp4_url}")
        elif user_input.startswith("http://") or user_input.startswith("https://"):
            # User provided a URL
            mp4_url = user_input
            print(f"  Will download from: {mp4_url}")
        else:
            # User provided a local file path
            local_path = os.path.expanduser(user_input)
            if not os.path.isfile(local_path):
                print(f"  ERROR: File not found: {local_path}")
                sys.exit(1)
            local_video = local_path
            mp4_url = "__SKIP_DOWNLOAD__"  # Signal to bootstrap that file was uploaded via SCP
            print(f"  Will upload local file: {local_video}")
        print("="*60 + "\n")
    
    # If only mp4_url was set but is still empty, use the default
    if not mp4_url:
        mp4_url = "https://commondatastorage.googleapis.com/gtv-videos-bucket/sample/BigBuckBunny.mp4"

    # Parse allowed IPs
    allowed_ips = []
    if args.allow_ips:
        allowed_ips = [ip.strip() for ip in args.allow_ips.split(',')]

    aws = AwsConfig(
        profile=args.profile, region=args.region, instance_type=args.instance_type,
        key_name=args.key_name, ssh_key_path=args.ssh_key_path,
        allowed_ips=allowed_ips
    )
    repo = RepoConfig(
        github_token=args.github_token, repo_url=args.repo_url,
        scripts_submodule_url=args.scripts_submodule_url
    )
    app = AppConfig(
        wandb_key=args.wandb_key, hf_token=args.hf_token,
        listen_host=args.listen_host, listen_port=args.listen_port,
        mp4_url=mp4_url, mp4_fallback_url="https://download.blender.org/peach/bigbuckbunny_movies/BigBuckBunny_320x180.mp4",
        mp4_path=args.mp4_path, local_video=local_video
    )

    orch = Orchestrator(aws, repo, app, auto_cleanup=args.auto_cleanup)

    # Trap Ctrl+C so we can cleanly delete the AWS resources if the user aborts early
    def _sigint(_s, _f):
        if orch.auto_cleanup:
            log.warning("Interrupt received; cleaning up AWS resources...")
            orch.cleanup()
            sys.exit(1)
        else:
            log.warning("Interrupt received. Resources are still running on AWS.")
            sys.exit(0)

    signal.signal(signal.SIGINT, _sigint)
    try:
        orch.run()
    except Exception as e:
        log.error(f"Deployment error: {e}")
        if orch.auto_cleanup:
            orch.cleanup()
        sys.exit(1)


if __name__ == "__main__":
    main()
