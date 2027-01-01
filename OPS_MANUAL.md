# 系统磁盘运维手册 (`~/system_ops`)

本手册基于 2026-12-31 全盘深度体检与治理实践沉淀，面向当前主机（`/dev/vda` 16G 根分区、`/dev/vdb` 20G `/data` 分区、`985M` `/tmp` tmpfs）的日常磁盘巡检、自动清理与紧急排障。

> **多机并行开发搭建**：如需在另一台同配置主机并行搭建环境（复用当前主机 Docker 数据库、独立 `claude-to-im` 应用及防冲突矩阵），请参阅 [NEW_HOST_SETUP.md](file:///data/home/system_ops/NEW_HOST_SETUP.md)。

---

## 1. 分区架构与告警阈值

| 挂载点 | 容量 | 特点与主要用途 | 告警阈值 | 紧急阈值 |
| :--- | ---: | :--- | :---: | :---: |
| **`/data`** | 20G (ext4) | 核心数据盘：用户目录、代码仓库、worktree、Docker/containerd、3G Swap | ≥ 80% | ≥ 85% |
| **`/tmp`** | 985M (tmpfs) | 内存临时盘：极易被测试目录或临时 `.pnpm-store` 撑爆 | ≥ 80% | ≥ 90% |
| **`/`** | 16G (ext4) | 系统盘：`/usr`、`/opt`、`/var/log/journal`、`/var/tmp`、apt 缓存 | ≥ 80% | ≥ 90% |

---

## 2. 绝对禁止删除红线（严禁纳入任何自动清理）

以下目录和文件属于**永久保护区**，任何脚本或人工清理均**严禁删除**：

1. **AI 工具对话历史与关联记录（硬性红线）**：
   - **Antigravity (`agy`)**：`/data/home/.gemini/antigravity-cli/`（`conversations`、`brain`、`log` 等）
   - **Codex (`codex`)**：`/data/home/.codex/sessions`、`logs_*.sqlite`、`thread_history_*.sqlite`、`state_*.sqlite`、`memories_*.sqlite`、`packages/app-server-daemon`
   - **OpenCode (`opencode`)**：`/data/home/.local/share/opencode/`（含 `opencode.db` 与 `snapshot/`）
2. **系统与运行中服务核心**：
   - `/data/swapfile`（3.0G 活跃 Swap，绝对禁止直接 `rm`）
   - Docker 运行中容器、镜像与数据卷（如 `shiphelm-postgres-1`、`shiphelm-redis-1`、`shiphelm_postgres_data`）
   - 正在运行的 `claude-to-im` 桥接实例：`/data/home/.codex/skills/claude-to-im` 与 `/data/home/.claude-to-im`
   - 关键 CLI 工具与本地网关配置：`/data/home/.local/bin/agy`、`/data/home/.local/bin/magpie`、`/data/home/.config/magpie/`（Provider 与登录配置）、`/data/home/.config/opencode/opencode.json`
3. **代码与未合入工作区**：
   - 主仓库 `/data/home/shiphelm`（必须保持在 `main` 分支）与 `/data/home/familyup`
   - 任何尚未核对合并状态的 `git worktree`（特别是含未推送本地 commit 或由 `multica daemon` 管理的活跃 worktree）

---

## 3. 定时自动清理与监测告警机制

本机部署了两套互补的 `systemd --user` 定时任务：

### 3.1 定时保洁（每 2 天 UTC+8 凌晨 04:00）
- **调度周期**：`*-*-01/2 20:00:00 UTC`（即每 2 天 UTC+8 04:00，无夏令时偏移）
- **模板与生效路径**：`systemd/system-ops-disk-cleanup.{service,timer}` → `~/.config/systemd/user/`
- **执行脚本**：[disk_cleanup.sh](file:///data/home/system_ops/disk_cleanup.sh)
- **日志目录**：`/data/home/system_ops/logs/disk_cleanup_YYYYMMDD.log`（保留最近 30 天）

### 3.2 定时监测与 Lark 告警（每 15 分钟）
- **调度周期**：每 **15 分钟**巡检一次（`system-ops-disk-monitor.timer`）
- **执行脚本**：[disk_monitor.py](file:///data/home/system_ops/disk_monitor.py)
- **触发规则**：
  1. 监测 `/data` 与 `/` 可用空间是否 `< 2 GiB`，以及 `/tmp`（985M tmpfs）可用空间是否 `< 150 MiB`；
  2. 一旦任一分区低于阈值，自动调用 [disk_cleanup.sh](file:///data/home/system_ops/disk_cleanup.sh) 执行零风险清理；
  3. 清理后复检：若恢复健康则静默记录 `[RECOVERED]`；**若仍低于阈值，立即通过 Lark 机器人发送告警通知**（附各分区状态与 `/data/home` Top 5 占用）。
- **Lark 能力复用**：直接复用 ShipHelm 既有配置 `~/.config/shiphelm/lark-notify.env`（`LARK_WEBHOOK_URL`）及 `/data/home/shiphelm/scripts/shiphelm/lark-notify.py` 的 `send()` 方法（含标准库回退），内置 **4 小时冷却防刷屏**（空间继续恶化 >20% 时提前补发）。
- **日志目录**：`/data/home/system_ops/logs/disk_monitor_YYYYMMDD.log`（保留最近 30 天）

### 新机器 / 重装一键部署定时任务
```bash
chmod +x ~/system_ops/disk_cleanup.sh ~/system_ops/disk_audit.sh ~/system_ops/disk_monitor.py
mkdir -p ~/.config/systemd/user
cp ~/system_ops/systemd/system-ops-disk-cleanup.{service,timer} ~/.config/systemd/user/
cp ~/system_ops/systemd/system-ops-disk-monitor.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now system-ops-disk-cleanup.timer system-ops-disk-monitor.timer
```

### 自动清理范围（仅限零风险纯缓存与过期临时文件）
1. `/tmp` 下超过 **24 小时** 未修改的 `familyup-*`、`dispatch*`、`dispatcher-*`、`.pnpm-store`、`node-compile-cache`、`shiphelm-baseline`
2. `/data/tmp` 下超过 **24 小时** 未修改的 `node-compile-cache`、`metro-cache`、`tmp.*`
3. Go 编译缓存：`go clean -cache`（不删 `~/go/pkg/mod`；仅当 `/data` 清理后仍 ≥ 85% 时才额外清理 `~/go/pkg/mod/cache/download`）
4. pnpm 孤立包与纯缓存：`pnpm store prune` + `~/.cache/pnpm`
5. 杂项纯缓存：`~/.npm/_cacache`、`~/.npm/_npx`、`~/.npm/_logs`、`~/.cache/node-gyp`、`~/.nvm/.cache`、`~/.cache/chromium`、`~/.codex/.tmp/plugins`（绝不碰 `.codex` 任何历史/数据库文件）
6. Docker 超过 **48 小时** 未使用的镜像与 Build Cache：`docker image prune -a -f --filter "until=48h"` + `docker builder prune -a -f --filter "until=48h"`
7. 系统 `/` 分区（需免密 sudo）：`/var/tmp/shiphelm-*`（>48h）、`sudo journalctl --vacuum-size=50M`、`sudo apt-get clean`
8. 巡检告警：若清理后任一分区仍 ≥ 80%，在日志中记录 `[WARN]`、Top 10 占用目录和当前 `git worktree list`，提醒人工介入。

---

## 4. 常用运维命令

### 查看定时器状态与下次执行时间
```bash
systemctl --user list-timers 'system-ops-*'
```

### 手动演练（Dry-Run，不删文件）与手动触发
```bash
~/system_ops/disk_cleanup.sh --dry-run
~/system_ops/disk_cleanup.sh
# 监测告警演练（正常路径 / 模拟低于阈值触发清理与告警文案）
~/system_ops/disk_monitor.py --dry-run
~/system_ops/disk_monitor.py --dry-run --min-free-gb 100
# 发送一条真实的 Lark 连通性测试告警
~/system_ops/disk_monitor.py --test-alert
```

### 查看清理日志
```bash
ls -lh ~/system_ops/logs/
tail -n 80 ~/system_ops/logs/disk_cleanup_*.log
journalctl --user -u system-ops-disk-cleanup.service -n 50 --no-pager
```

### 一键只读深度体检
```bash
~/system_ops/disk_audit.sh
```

---

## 5. 人工深度排查与治理指南（当自动清理后空间仍紧张时）

### 5.1 Worktree 核查与安全清理流程
切勿直接 `rm -rf` worktree 目录，必须先确认分支是否已合并再通过 `git worktree remove` 清理：
```bash
# 1. 列出所有 worktree
git -C /data/home/shiphelm worktree list

# 2. 检查某分支是否领先 main 以及是否有未提交改动
git -C <worktree_path> rev-list --count main..HEAD
git -C <worktree_path> status --short

# 3. 检查对应 GitHub PR 是否已 MERGED
gh pr list -R cumbersun/shiphelm --state all --head <branch_name>

# 4. 确认已合并且无未推送代码后移除并回收 pnpm 硬链接空间
git -C /data/home/shiphelm worktree remove <worktree_path>
git -C /data/home/shiphelm branch -d <branch_name>
pnpm store prune
```

### 5.2 谨防 pnpm 硬链接“重复统计”误区
同一文件系统下 `pnpm` 通过硬链接共享文件。单独 `du -sh` 统计 `node_modules` 和 `~/.local/share/pnpm/store` 会把同一份文件重复计算；**单删 `node_modules` 主要释放 Inode，需紧接着执行 `pnpm store prune` 才能真正释放磁盘空间**。

### 5.3 排查多份重复的 Node / CLI 二进制
如发现空间异常增长，优先检查是否存在多版本 `nvm`（`nvm ls`）或技能目录内重复安装的巨型二进制（例如 `@openai/codex` 单份可达 ~417MB）：
```bash
nvm ls
sudo find /data -xdev -type f -size +50M -printf '%s\t%p\n' 2>/dev/null | sort -nr | head -n 20
```

### 5.4 按需手动释放 Go 模块缓存（低风险）
自动脚本默认保留 `~/go/pkg/mod` 以免影响日常编译速度。如紧急需要额外 **~1.2G** 空间，可手动执行：
```bash
go clean -modcache
```

## 6. mydev 客户端定时触发

为尽量把账户已有的 token 额度留在工作时段使用，mydev 每天定时给本机的
`codex` 和 `agy` 各发一次 `hi`。额度和刷新规则由各客户端的服务端决定，
每次请求也可能消耗额度。

默认按 UTC+8 在 **06:00、11:00、16:00、21:00** 触发。21:00 是当天最后一次，
停机期间错过的触发不会补跑。此任务只部署在 mydev（主机名 `instabox-mydev`），
新机和其他开发机无需启用。客户端使用 mydev 当前用户已有的登录状态。

在仓库目录下预览、安装或更新定时器。自定义间隔支持 `h` 和 `m`，
`--end` 是当天允许触发的最晚时间，默认 21:00。

```bash
./scheduled_hi.py show
./scheduled_hi.py install
./scheduled_hi.py install --clients agy --start 07:30 --interval 4h
```

查看下次触发时间和执行日志。

```bash
systemctl --user list-timers system-ops-scheduled-hi.timer
journalctl --user -u system-ops-scheduled-hi.service -n 50
```
