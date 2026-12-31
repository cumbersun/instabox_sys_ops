#!/usr/bin/env bash
# ==============================================================================
# System Ops - 只读磁盘深度体检脚本
# 用法: ~/system_ops/disk_audit.sh
# 说明: 纯只读诊断，不修改或删除任何文件。
# ==============================================================================

set -euo pipefail
export PATH="/usr/local/bin:/usr/bin:/bin:/data/home/.local/bin:${PATH:-}"

echo "============================================================"
echo " System Ops Disk Audit | $(TZ='Asia/Shanghai' date '+%Y-%m-%d %H:%M:%S CST' 2>/dev/null || date -u)"
echo "============================================================"

echo ""
echo "=== 1. Disk & Inode Usage ==="
df -hT / /tmp /data
echo ""
df -i / /tmp /data

echo ""
echo "=== 2. Memory & Swap ==="
free -h
swapon --show 2>/dev/null || true

echo ""
echo "=== 3. Top Consumers on /data (depth 2) ==="
if sudo -n true 2>/dev/null; then
  (sudo du -xh --max-depth=2 /data 2>/dev/null || true) | sort -hr | head -n 25
else
  (du -xh --max-depth=2 /data 2>/dev/null || true) | sort -hr | head -n 25
fi

echo ""
echo "=== 4. /tmp & /var/tmp Breakdown ==="
(du -xh --max-depth=1 /tmp 2>/dev/null || true) | sort -hr | head -n 15
(du -xh --max-depth=1 /var/tmp 2>/dev/null || true) | sort -hr | head -n 10

echo ""
echo "=== 5. Docker Usage ==="
if command -v docker >/dev/null 2>&1; then
  docker system df 2>&1 || true
else
  echo "docker not installed"
fi

echo ""
echo "=== 6. ShipHelm Git Worktrees ==="
if [ -d "/data/home/shiphelm/.git" ]; then
  git -C /data/home/shiphelm worktree list 2>/dev/null || true
fi

echo ""
echo "=== 7. Deleted-but-Open Disk Files (>10MB, excluding memfd) ==="
if sudo -n true 2>/dev/null; then
  sudo python3 -c '
import os, glob
results = []
for fd in glob.glob("/proc/[0-9]*/fd/*"):
    try:
        target = os.readlink(fd)
        if "(deleted)" in target and not target.startswith("/memfd:") and not target.startswith("anon_inode:"):
            st = os.stat(fd)
            if st.st_size > 10*1024*1024:
                pid = fd.split("/")[2]
                cmd = open(f"/proc/{pid}/comm").read().strip()
                results.append((st.st_size, pid, cmd, target))
    except Exception:
        pass
results.sort(reverse=True)
for sz, pid, cmd, target in results[:20]:
    print(f"{sz/1024/1024:.1f}MB  pid={pid} ({cmd})  {target}")
if not results:
    print("None.")
'
else
  echo "(skipped: requires passwordless sudo)"
fi

echo ""
echo "=== 8. Scheduled Cleanup & Monitor Timer Status ==="
systemctl --user list-timers 'system-ops-*' --no-pager 2>/dev/null || true
