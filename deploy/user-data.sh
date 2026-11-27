#!/bin/bash
# EC2 user data for the web tier (Amazon Linux 2023).
# Paste into the launch template and replace the 4 values marked CHANGE_ME.
set -euxo pipefail

REPO_URL="CHANGE_ME"          # e.g. https://github.com/<you>/sys302-checkin.git (public repo)
ADMIN_KEY="CHANGE_ME"         # teacher login password
SECRET_KEY="CHANGE_ME"        # any long random string, SAME on every instance
TABLE_NAME="checkin-attendance"

dnf install -y git python3.11 python3.11-pip
git clone --depth 1 "$REPO_URL" /opt/app
python3.11 -m venv /opt/venv
/opt/venv/bin/pip install --upgrade pip
/opt/venv/bin/pip install -r /opt/app/requirements.txt

cat > /etc/checkin.env <<EOF
STORE=dynamodb
TABLE_NAME=${TABLE_NAME}
AWS_REGION=us-east-1
AWS_DEFAULT_REGION=us-east-1
ADMIN_KEY=${ADMIN_KEY}
SECRET_KEY=${SECRET_KEY}
DEMO_MODE=1
TZ=Asia/Bangkok
EOF
chmod 600 /etc/checkin.env

chown -R ec2-user:ec2-user /opt/app
cp /opt/app/deploy/checkin.service /etc/systemd/system/checkin.service
systemctl daemon-reload
systemctl enable --now checkin
