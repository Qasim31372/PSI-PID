#!/usr/bin/env bash
set -euo pipefail

if [ "${EUID:-$(id -u)}" -ne 0 ]; then
    echo "Please run as root: sudo ./scripts/setup_ubuntu.sh"
    exit 1
fi

echo "=== Installing Prerequisites on Ubuntu 22.04 / 24.04 LTS ==="
apt-get update -y
apt-get install -y ca-certificates curl gnupg lsb-release python3 python3-pip python3-venv stress-ng jq

# Install Docker Engine if missing
if ! command -v docker >/dev/null 2>&1; then
    install -m 0755 -d /etc/apt/keyrings
    curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
    chmod a+r /etc/apt/keyrings/docker.asc
    . /etc/os-release
    echo \
      "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu \
      ${VERSION_CODENAME} stable" > /etc/apt/sources.list.d/docker.list
    apt-get update -y
    apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
    systemctl enable --now docker
fi

# Ensure cgroups v2 systemd driver in Docker daemon.json
mkdir -p /etc/docker
if [ ! -f /etc/docker/daemon.json ]; then
    cat <<'EOF' > /etc/docker/daemon.json
{
  "exec-opts": ["native.cgroupdriver=systemd"]
}
EOF
    systemctl restart docker
fi

# Ensure psi=1 in GRUB if /proc/pressure/cpu is unavailable
if [ ! -r /proc/pressure/cpu ] && [ -f /etc/default/grub ]; then
    if ! grep -q "psi=1" /etc/default/grub; then
        sed -i 's/GRUB_CMDLINE_LINUX_DEFAULT="\([^"]*\)"/GRUB_CMDLINE_LINUX_DEFAULT="\1 psi=1"/' /etc/default/grub
        update-grub
        echo "[IMPORTANT] Added psi=1 to GRUB. Reboot Ubuntu before running experiments."
    fi
fi

# Install Locust in an isolated venv and symlink to /usr/local/bin (clean under Ubuntu 24.04 PEP 668)
python3 -m venv /opt/locust-venv
/opt/locust-venv/bin/pip install --upgrade pip
/opt/locust-venv/bin/pip install -r load/requirements.txt
ln -sf /opt/locust-venv/bin/locust /usr/local/bin/locust

echo "=== Setup Complete. Run ./scripts/check_env.sh to verify. ==="
