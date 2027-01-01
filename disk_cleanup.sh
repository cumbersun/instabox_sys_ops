#!/usr/bin/env bash
# ==============================================================================
# System Ops - 自动化磁盘安全清理脚本
#
# 调度周期: 每 2 天 UTC+8 04:00 (= 20:00 UTC)，由 systemd user timer 触发
# 安全红线 (绝对禁止删除):
#   - agy / codex / opencode 对话历史及关联数据库/快照:
#       /data/home/.gemini/antigravity-cli/**
#       /data/home/.codex/sessions, logs_*.sqlite, thread_history_*.sqlite 等
#       /data/home/.local/share/opencode/** (含 opencode.db 与 snapshot)
#   - /data/swapfile (活跃 Swap)
#   - 运行中的 Docker 容器、镜像与数据卷 (shiphelm-postgres-1, shiphelm-redis-1)
#   - 源码仓库 (/data/home/codes/shiphelm, /data/home/codes/familyup) 与任何 git worktree
#   - 活跃运行中的 claude-to-im (/data/home/.codex/skills/claude-to-im, ~/.claude-to-im)
#
# 用法:
#   ~/system_ops/disk_cleanup.sh            # 正式执行清理
#   ~/system_ops/disk_cleanup.sh --dry-run  # 仅演练，不删除任何文件
# ==============================================================================

set -euo pipefail

export PATH="/usr/local/bin:/usr/bin:/bin:/data/home/.local/bin:${PATH:-}"

OPS_DIR="/data/home/system_ops"
LOG_DIR="${OPS_DIR}/logs"
LOCK_FILE="${OPS_DIR}/.disk_cleanup.lock"
TIMESTAMP_UTC="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
TIMESTAMP_CST="$(TZ='Asia/Shanghai' date '+%Y-%m-%d %H:%M:%S CST' 2>/dev/null || echo "${TIMESTAMP_UTC}")"
LOG_FILE="${LOG_DIR}/disk_cleanup_$(date -u '+%Y%m%d').log"

DRY_RUN=false
WARN_THRESHOLD_PCT=80
EMERGENCY_THRESHOLD_PCT=85

for arg in "$@"; do
  case "$arg" in
    --dry-run|-n)
      DRY_RUN=true
      ;;
    --help|-h)
      echo "Usage: $0 [--dry-run|-n]"
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      exit 2
      ;;
  esac
done

mkdir -p "${LOG_DIR}"

# 互斥锁，防止并发重复执行
exec 9>"${LOCK_FILE}"
if ! flock -n 9; then
  echo "[${TIMESTAMP_CST}] [SKIP] Another disk_cleanup.sh instance is already running." | tee -a "${LOG_FILE}"
  exit 0
fi

log() {
  local level="$1"
  shift
  local msg="$*"
  printf '[%s] [%s] %s\n' "$(TZ='Asia/Shanghai' date '+%Y-%m-%d %H:%M:%S' 2>/dev/null || date -u '+%Y-%m-%dT%H:%M:%SZ')" "${level}" "${msg}" | tee -a "${LOG_FILE}"
}

run_action() {
  local desc="$1"
  shift
  if [ "${DRY_RUN}" = true ]; then
    log "DRY-RUN" "${desc} -> $*"
    return 0
  fi
  log "EXEC" "${desc}"
  if "$@" >>"${LOG_FILE}" 2>&1; then
    log "OK" "${desc}"
  else
    log "WARN" "${desc} exited with non-zero status (continuing)"
  fi
}

# 安全删除符合名称模式且超过指定小时数未修改的临时目录/文件
clean_old_matches() {
  local base_dir="$1"
  local min_age_hours="$2"
  shift 2
  [ -d "${base_dir}" ] || return 0
  local min_age_mins=$(( min_age_hours * 60 ))
  local pattern
  for pattern in "$@"; do
    while IFS= read -r -d '' target; do
      if [ "${DRY_RUN}" = true ]; then
        local sz
        sz="$(du -sh "${target}" 2>/dev/null | awk '{print $1}' || echo '?')"
        log "DRY-RUN" "Would remove (${sz}, older than ${min_age_hours}h): ${target}"
      else
        local sz
        sz="$(du -sh "${target}" 2>/dev/null | awk '{print $1}' || echo '?')"
        rm -rf "${target}" 2>/dev/null && log "OK" "Removed (${sz}): ${target}" || log "WARN" "Failed to remove: ${target}"
      fi
    done < <(find "${base_dir}" -mindepth 1 -maxdepth 1 -name "${pattern}" -mmin "+${min_age_mins}" -print0 2>/dev/null)
  done
}

# 安全删除指定路径（仅用于明确的纯缓存目录）
clean_cache_path() {
  local target="$1"
  [ -e "${target}" ] || return 0
  local sz
  sz="$(du -sh "${target}" 2>/dev/null | awk '{print $1}' || echo '?')"
  if [ "${DRY_RUN}" = true ]; then
    log "DRY-RUN" "Would remove cache (${sz}): ${target}"
  else
    rm -rf "${target}" 2>/dev/null && log "OK" "Removed cache (${sz}): ${target}" || log "WARN" "Failed to remove cache: ${target}"
  fi
}

snapshot_disk() {
  local phase="$1"
  log "INFO" "=== Disk & Inode Snapshot (${phase}) ==="
  df -hT / /tmp /data 2>/dev/null | tee -a "${LOG_FILE}"
  df -i / /tmp /data 2>/dev/null | tee -a "${LOG_FILE}"
}

get_mount_pct() {
  local mount_point="$1"
  df --output=pcent "${mount_point}" 2>/dev/null | tail -n 1 | tr -dc '0-9'
}

log "INFO" "============================================================"
log "INFO" "Starting scheduled disk cleanup (DRY_RUN=${DRY_RUN}, UTC=${TIMESTAMP_UTC}, CST=${TIMESTAMP_CST})"
snapshot_disk "BEFORE"

# 1. /tmp 内存盘遗留临时文件 (>24h 未修改，避免误杀运行中任务)
log "INFO" "--- Step 1: /tmp stale temp directories (>24h) ---"
clean_old_matches "/tmp" 24 \
  "familyup-*" \
  "dispatch*" \
  "dispatcher-*" \
  ".pnpm-store" \
  "node-compile-cache" \
  "shiphelm-baseline"

# 2. /data/tmp 遗留缓存 (>24h 未修改，绝不触碰活跃 socket/lock)
log "INFO" "--- Step 2: /data/tmp stale caches (>24h) ---"
clean_old_matches "/data/tmp" 24 \
  "node-compile-cache" \
  "metro-cache" \
  "tmp.*"

# 3. Go 编译缓存 (仅清 go-build，不删 pkg/mod 模块缓存)
log "INFO" "--- Step 3: Go build cache ---"
if command -v go >/dev/null 2>&1; then
  run_action "go clean -cache" go clean -cache
fi

# 4. pnpm 孤立包与纯元数据缓存 (保留活跃 store 内容)
log "INFO" "--- Step 4: pnpm store prune & metadata cache ---"
if command -v pnpm >/dev/null 2>&1; then
  run_action "pnpm store prune" pnpm store prune
fi
clean_cache_path "/data/home/.cache/pnpm"

# 5. npm / node-gyp / nvm / Chromium / Codex 插件解压临时缓存
#    红线: 严禁触碰 .codex/sessions, .codex/*.sqlite*, .gemini, .local/share/opencode
log "INFO" "--- Step 5: Misc pure caches (strictly excluding conversation histories) ---"
clean_cache_path "/data/home/.npm/_cacache"
clean_cache_path "/data/home/.npm/_npx"
clean_cache_path "/data/home/.npm/_logs"
clean_cache_path "/data/home/.cache/node-gyp"
clean_cache_path "/data/home/.nvm/.cache"
clean_cache_path "/data/home/.cache/chromium"
clean_cache_path "/data/home/.codex/.tmp/plugins"

# 6. Docker 闲置镜像、构建缓存与超过 60 分钟的临时测试容器 (不动运行中持久化容器与数据卷)
log "INFO" "--- Step 6: Docker unused images, build cache (>48h), and orphaned ephemeral test containers (>60m) ---"
if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
  now_epoch="$(date +%s)"
  while IFS=$'\t' read -r cid created_at; do
    [[ -z "${cid:-}" ]] && continue
    created_epoch="$(date -d "${created_at}" +%s 2>/dev/null || echo "${now_epoch}")"
    if (( now_epoch - created_epoch > 3600 )); then
      run_action "docker rm -f ephemeral ${cid}" docker rm -f "${cid}"
    fi
  done < <(docker ps -a --filter "label=familyup.ephemeral=true" --format '{{.ID}}\t{{.CreatedAt}}' 2>/dev/null || true)
  run_action "docker image prune -a -f --filter until=48h" docker image prune -a -f --filter "until=48h"
  run_action "docker builder prune -a -f --filter until=48h" docker builder prune -a -f --filter "until=48h"
fi

# 6b. FamilyUp hardlink node_modules cache LRU (keep newest 2 per layer)
for nm_layer in "/data/tmp/familyup-nm-cache/root" "/data/tmp/familyup-nm-cache/mobile"; do
  if [ -d "${nm_layer}" ]; then
    mapfile -t nm_entries < <(find "${nm_layer}" -mindepth 1 -maxdepth 1 -type d ! -name '.building-*' -printf '%T@ %p\n' 2>/dev/null | sort -rn | awk '{print $2}')
    for ((i = 2; i < ${#nm_entries[@]}; i++)); do
      if [ "${DRY_RUN}" = true ]; then
        log "DRY-RUN" "Would prune old nm-cache: ${nm_entries[$i]}"
      else
        rm -rf -- "${nm_entries[$i]}" && log "OK" "Pruned old nm-cache: ${nm_entries[$i]}" || true
      fi
    done
  fi
done

# 7. 系统 / 分区缓存 (/var/tmp 遗留、systemd journal、apt 缓存)
log "INFO" "--- Step 7: Root (/) temp files, journal vacuum & apt cache ---"
if sudo -n true 2>/dev/null; then
  # /var/tmp 下超过 48h 的 shiphelm-* 遗留目录/日志（排除 with-build-space.py 维护的 shiphelm-build-*）
  while IFS= read -r -d '' target; do
    if [ "${DRY_RUN}" = true ]; then
      log "DRY-RUN" "Would sudo remove (>48h): ${target}"
    else
      sudo rm -rf "${target}" && log "OK" "Removed via sudo: ${target}" || log "WARN" "Failed sudo remove: ${target}"
    fi
  done < <(find /var/tmp -mindepth 1 -maxdepth 1 -name 'shiphelm-*' ! -name 'shiphelm-build-*' -mmin +2880 -print0 2>/dev/null)

  run_action "journalctl --vacuum-size=50M" sudo journalctl --vacuum-size=50M
  run_action "apt-get clean" sudo apt-get clean
else
  log "INFO" "No passwordless sudo available; skipping /var/tmp, journalctl, apt-get clean."
fi

# 8. 紧急保护: 若 /data 仍 >= 85%，仅额外清理 Go mod 下载 zip 缓存 (cache/download)
DATA_PCT="$(get_mount_pct /data)"
if [ -n "${DATA_PCT}" ] && [ "${DATA_PCT}" -ge "${EMERGENCY_THRESHOLD_PCT}" ]; then
  log "WARN" "/data usage is still ${DATA_PCT}% (>= ${EMERGENCY_THRESHOLD_PCT}%). Cleaning Go module download zips..."
  clean_cache_path "/data/home/go/pkg/mod/cache/download"
fi

snapshot_disk "AFTER"

# 9. 巡检告警 (只读提示，不自动删 worktree 或历史)
DATA_PCT="$(get_mount_pct /data)"
TMP_PCT="$(get_mount_pct /tmp)"
ROOT_PCT="$(get_mount_pct /)"

if [ "${DATA_PCT:-0}" -ge "${WARN_THRESHOLD_PCT}" ] || [ "${TMP_PCT:-0}" -ge "${WARN_THRESHOLD_PCT}" ] || [ "${ROOT_PCT:-0}" -ge "${WARN_THRESHOLD_PCT}" ]; then
  log "WARN" "Disk usage above ${WARN_THRESHOLD_PCT}% (/data=${DATA_PCT}%, /tmp=${TMP_PCT}%, /=${ROOT_PCT}%). Manual audit recommended: ~/system_ops/disk_audit.sh"
  log "INFO" "Top 10 consumers under /data/home:"
  du -xh --max-depth=2 /data/home 2>/dev/null | sort -hr | head -n 10 | tee -a "${LOG_FILE}"
  if [ -d "/data/home/shiphelm/.git" ]; then
    log "INFO" "Active shiphelm git worktrees:"
    git -C /data/home/shiphelm worktree list 2>/dev/null | tee -a "${LOG_FILE}" || true
  fi
fi

# 10. 日志轮转: 保留最近 30 天的清理日志
if [ "${DRY_RUN}" = false ]; then
  find "${LOG_DIR}" -maxdepth 1 -type f -name 'disk_cleanup_*.log' -mtime +30 -delete 2>/dev/null || true
fi

log "INFO" "Disk cleanup finished."
