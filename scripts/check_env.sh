#!/usr/bin/env bash
set -euo pipefail

echo "=== PSI-PID Host Environment Verification ==="

# 1. OS & Kernel check
uname -a
KVER="$(uname -r | cut -d- -f1)"
KMAJ="$(echo "$KVER" | cut -d. -f1)"
KMIN="$(echo "$KVER" | cut -d. -f2)"
echo "Kernel version: $KVER"
if [ "$KMAJ" -lt 6 ] || { [ "$KMAJ" -eq 6 ] && [ "$KMIN" -lt 1 ]; }; then
    echo "[WARN] Kernel < 6.1 detected ($KVER). Paper requires Linux Kernel 6.1 or newer."
else
    echo "[OK] Kernel >= 6.1"
fi

# 2. Unified cgroups v2 check
FSTYPE="$(stat -fc %T /sys/fs/cgroup || true)"
if [ "$FSTYPE" = "cgroup2fs" ]; then
    echo "[OK] Unified cgroups v2 active ($FSTYPE)"
else
    echo "[FAIL] Expected cgroup2fs, got '$FSTYPE'. Enable unified cgroups v2."
    exit 1
fi

# 3. PSI check
if [ -r /proc/pressure/cpu ] && [ -r /proc/pressure/memory ]; then
    echo "[OK] /proc/pressure/cpu and memory readable:"
    head -n 2 /proc/pressure/cpu
else
    echo "[FAIL] PSI is not enabled. Add 'psi=1' to GRUB_CMDLINE_LINUX and reboot."
    exit 1
fi

if [ -r /sys/fs/cgroup/cpu.pressure ] && [ -r /sys/fs/cgroup/memory.pressure ]; then
    echo "[OK] cgroups v2 PSI files readable under /sys/fs/cgroup/"
else
    echo "[WARN] Root cgroup PSI files missing; per-slice PSI will be checked once Docker starts."
fi

# 4. Docker check
if command -v docker >/dev/null 2>&1; then
    echo "[OK] Docker installed: $(docker --version)"
    CGROUP_DRV="$(docker info --format '{{.CgroupDriver}}' 2>/dev/null || echo 'unknown')"
    CGROUP_VER="$(docker info --format '{{.CgroupVersion}}' 2>/dev/null || echo 'unknown')"
    echo "Docker CgroupDriver=$CGROUP_DRV, CgroupVersion=$CGROUP_VER"
else
    echo "[FAIL] Docker Engine not installed."
    exit 1
fi

# 5. Python 3.10+ & Locust check
if command -v python3 >/dev/null 2>&1; then
    python3 -c 'import sys; assert sys.version_info >= (3, 10), sys.version; print("[OK] Python", sys.version.split()[0])'
else
    echo "[FAIL] python3 missing."
    exit 1
fi

if command -v locust >/dev/null 2>&1; then
    echo "[OK] Locust installed: $(locust --version)"
else
    echo "[WARN] Locust not found on PATH. Install with: pip3 install -r load/requirements.txt"
fi

echo "=== Verification Complete ==="
