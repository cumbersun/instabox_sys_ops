# 新云主机搭建与多机并行开发指南

本文档面向**两台（或多台）同配置 InstaBox 云主机同时在线、并行开发**的场景（主机 A 为主控机，主机 B 为并行开发机）。

- **参考硬件与模板**：InstaBox `agent-browser@2026-12-17.t48ed459b`（Debian 13 trixie，4 vCPU / 8 GiB RAM / 16 GiB `/` / 20 GiB `/data`）
- **架构原则**：**主控机负责单点自动化与共享数据库；并行开发机聚焦编码、独立测试与本机磁盘保洁**。

---

## 1. 主控机 vs 并行开发机职责划分（核心防冲突矩阵）

| 组件 / 服务 | 主控机（主机 A） | 并行开发机（主机 B） | 并行冲突说明 |
| :--- | :---: | :---: | :--- |
| **Docker（Postgres + Redis）** | ✅ 运行并发布端口 | ❌ **不重装**，直接复用主机 A | 见第 2 节：需做库/DB 隔离与安全转发 |
| **`system-ops-disk-cleanup.timer`** | ✅ 开启 | ✅ 开启 | 各自管本机磁盘（每 2 天 UTC+8 04:00） |
| **`system-ops-disk-monitor.timer`** | ✅ 开启 | ✅ 开启 | 可共用同一个飞书 Webhook，告警自带主机名区分 |
| **`system-ops-scheduled-hi.timer`** | ✅ 仅 mydev 开启 | ❌ 不部署 | 工作时段额度使用安排，见 [运维手册第 6 节](OPS_MANUAL.md#6-mydev-客户端定时触发) |
| **`claude-to-im`（飞书桥接）** | ✅ 运行（应用 A） | ⚠️ 按需（**必须新建独立应用 B**） | **严禁两台共用同一个飞书 App ID/Secret**，长连接会互踢 |
| **`multica-daemon` + `multica-gc`** | ✅ 开启 | ⚠️ 按需（**必须独立 `daemon.id`**） | 克隆机必须删 `~/.multica/daemon.id` 重注册；注意共享 AI 额度 |
| **`magpie-gateway.service`（本地 `:3425` 网关）** | ⚠️ 按需 | ⚠️ 按需 | 仅监听本机 `127.0.0.1:3425`，无跨机冲突；OpenCode/Codex 走 `magpie` 时必须常驻，否则报 `ECONNREFUSED` |
| **`shiphelm-automerge.timer`** | ✅ 开启 | ❌ **禁止开启** | 双活会导致并发合入冲突与重复评论 |
| **`shiphelm-lark-notify.timer`** | ✅ 开启 | ❌ **禁止开启** | 双活会导致飞书群重复刷通知 |
| **`shiphelm-arch-evolve.timer`** | ✅ 开启 | ❌ **禁止开启** | 双活会创建重复优化分支 |
| **`dispatch_webhook.py` (`:9879`)** | ✅ 开启 | ❌ **禁止开启** | Cloudflare Worker 单点回调主控机即可 |
| **Cloudflare Worker (`instabox-keepalive`)** | ✅ 托管保活（`#1`） | ✅ 复用同 Worker（`#2`）或新建 | 见第 3 节步骤 6；复用时注意 `INSTABOX_MACHINE` 继承与 Webhook 联动 |

---

## 2. 数据库与 Redis 复用方案（新机无需重装 Docker）

主机 A 当前运行 `shiphelm-postgres-1`（`127.0.0.1:5432`）和 `shiphelm-redis-1`（`127.0.0.1:6379`），并已发布对应端点。主机 B 直接复用主机 A 的服务，**无需在主机 B 上重新部署数据库容器**。

### 2.1 主机 A 已发布端口与连接方式
| 服务 | 主机 A 本地端口 | 已发布端点 |
| :--- | :--- | :--- |
| **PostgreSQL** (`shiphelm-postgres-1`) | `127.0.0.1:5432` | `https://5432-agrkdadk2m5dlsl2335qvyebqe.instabox.tech` |
| **Redis** (`shiphelm-redis-1`) | `127.0.0.1:6379` | `https://6379-agrkdadk2m5dlsl2335qvyebqe.instabox.tech` |

- **安全与协议说明**：
  - 暴露数据库/Redis 端口时，务必配置强密码与私有访问控制，切勿无密码裸奔。
  - 注意：`instabox-port` 默认以 HTTP/HTTPS 反向代理模式发布；若原生 TCP 客户端（`psql` / `redis-cli` / Go 驱动）无法直连 HTTPS 端点，可在主机 B 通过 SSH 端口转发隧道映射主机 A 的 `127.0.0.1:5432` 与 `127.0.0.1:6379` 到本机使用。

### 2.2 并行开发数据隔离（强烈建议）
两台主机同时跑后端服务、`go test` 或数据库迁移时，共用同一个库/Redis DB 会互相覆盖表结构与测试数据：
- **Postgres**：在主机 A 的 Postgres 中为主机 B 创建**独立数据库**（例如 `shiphelm_dev2`），主机 B 连接该库。
- **Redis**：主机 B 使用**独立 DB 编号**（例如 `REDIS_DB=1`，主机 A 用 `0`），避免 `FLUSHDB` 或缓存键互相污染。

### 2.3 并行开发机配置永久环境变量（连接主机 A 的 PG / Redis）
在主机 B 上将连接主机 A 的数据库/Redis 用户名、密码写入权限隔离的 `~/.config/db.env`（放在 `~/.config/` 根目录便于多项目共用；默认变量名与 ShipHelm `apps/backend/etc/shiphelm-oss.yaml` 对齐），再分别挂载到 Bash 与 `systemd --user`：

1. **写入受保护的环境文件（`chmod 600`，严禁提交到任何 Git 仓库）**：
   ```bash
   mkdir -p ~/.config
   cat > ~/.config/db.env <<'EOF'
   # PostgreSQL（直连主机 A 端点或本地 SSH 隧道 127.0.0.1）
   POSTGRES_HOST=127.0.0.1
   POSTGRES_PORT=5432
   POSTGRES_DB=shiphelm_dev2
   POSTGRES_USER=<你的PG用户名>
   POSTGRES_PASSWORD=<你的PG密码>

   # Redis（主机 B 建议使用独立 REDIS_DB=1）
   REDIS_HOST=127.0.0.1
   REDIS_PORT=6379
   REDIS_DB=1
   REDIS_USER=<你的Redis用户名，无ACL留空>
   REDIS_PASS=<你的Redis密码>
   REDIS_KEY=shiphelm
   EOF
   chmod 600 ~/.config/db.env
   ```
2. **让交互式终端永久自动加载（`~/.bashrc`）**：
   ```bash
   grep -q '\.config/db\.env' ~/.bashrc || cat >> ~/.bashrc <<'EOF'

   # Shared PG / Redis env (multi-project)
   if [ -f "$HOME/.config/db.env" ]; then
     set -a
     . "$HOME/.config/db.env"
     set +a
   fi
   EOF
   source ~/.bashrc
   ```
3. **（按需）让 `systemd --user` 服务永久生效**：
   - 在目标 `~/.config/systemd/user/<service>.service` 的 `[Service]` 段添加 `EnvironmentFile=%h/.config/db.env`，然后 `systemctl --user daemon-reload && systemctl --user restart <service>`；
   - 若希望所有 user service 共享，可同步一份到 `~/.config/environment.d/99-db.conf`（同样 `chmod 600`，不含 `export`），再执行 `systemctl --user daemon-reload`。
4. **脱敏验收**：
   ```bash
   env | grep -E '^(POSTGRES|REDIS)_' | sed 's/=.*/=***/'
   ```

---

## 3. 新主机（并行开发机）分步搭建清单

> **快捷方式**：若是同一 InstaBox 账号，可先用 `instabox fork` 或快照克隆，再跳至「克隆后必做去重项」；若是全新空机，按以下步骤执行。

### 步骤 1：基础系统与常驻权限
1. 确认 `/data/swapfile`（3 GiB Swap）已启用（`swapon --show`），防止 8G 内存构建 OOM。
2. 开启用户级 systemd 常驻：
   ```bash
   sudo loginctl enable-linger "$USER"
   ```
3. （按需）通过 `nvm` 仅安装当前标准版本 Node `v26.15.1`，不保留多余旧版本。

### 步骤 2：身份认证与 CLI 工具
1. **Git / GitHub**：
   - 配置 `~/.gitconfig`（`user.name`、`user.email`）
   - **独立生成本机 SSH Key**（`ssh-keygen -t ed25519`）并添加到 GitHub（便于单机吊销）
   - 登录 GitHub CLI：`gh auth login && gh auth setup-git`
2. **安装扩展 CLI**：`agy`（`~/.local/bin/agy`）、`multica`（按需）、`magpie`（按需）。
3. **登录各 AI 工具**：`claude`、`codex`、`opencode`、`agy`。

### 步骤 3：拉取核心代码仓库
```bash
mkdir -p /data/workspace
git clone git@github.com:cumbersun/shiphelm.git /data/home/shiphelm
git clone git@github.com:cumbersun/instabox_sys_ops.git /data/home/system_ops
# 按需克隆 familyup 等其他项目
```
- 遵守仓库规范：`/data/home/shiphelm` 始终保持在 `main` 分支，所有开发在 `/data/workspace/<task-id>` 中通过 `git worktree` 进行。
- 按 [docs/instabox-dev-setup.md](file:///data/home/shiphelm/docs/instabox-dev-setup.md) 安装项目依赖，并将 `.env` 中的 Postgres / Redis 指向主机 A 发布的地址与独立库/DB。

### 步骤 4：部署 `claude-to-im`（按需，注意版本与独立应用）
- **安装版本要求**：
  - 上游仓库：`https://github.com/op7418/Claude-to-IM-skill.git`（基线 commit `536908f`，`v0.1.0`）
  - **必须包含 PR #120 修复**（分支 `cumbersun/Claude-to-IM-skill:fix/lark-codex-setup`，或等待 PR #120 合入上游 `main`）：
    1. 将 `package.json` 中 `@openai/codex-sdk` 从 `^0.110.0` 升级为 **`^0.180.0`**（匹配本机 `codex-cli 0.180.0`）；
    2. 兼容完整 URL 与简写域名映射；
    3. 将 `claude-to-im` 依赖从本地相对路径 `file:../Claude-to-IM` 恢复为 `github:op7418/Claude-to-IM`（支持单目录独立安装）；
    4. 在 `scripts/build.js` 的 ESM `banner` 中补充 `__filename` / `__dirname` 垫片，兼容 `@larksuiteoapi/node-sdk >= 1.75.0`（避免启动报 `ReferenceError: __dirname is not defined`）。
  - **仅安装单一目录**：`/data/home/.codex/skills/claude-to-im`（禁止重复克隆大写副本或放进业务仓库）。
- **独立飞书应用硬要求**：
  - 在飞书开放平台为新主机**新建独立的机器人应用**（建议按主机名命名区分，如 `DevBox-B`），获取独立的 `App ID` / `App Secret`。
  - 写入 `~/.claude-to-im/config.env`（`chmod 600`）：
    ```env
    CTI_RUNTIME=codex
    CTI_ENABLED_CHANNELS=feishu
    CTI_FEISHU_DOMAIN=lark
    CTI_FEISHU_APP_ID=<本机独立 App ID>
    CTI_FEISHU_APP_SECRET=<本机独立 App Secret>
    ```
  - 编译 `dist/daemon.mjs` 后，配置为 `systemd --user` 开机自启（依赖已开启 `Linger=yes`，冷重启或异常退出均可自动拉起，避免手工 `daemon.sh start` 丢进程）：
    ```bash
    mkdir -p ~/.config/systemd/user
    cp ~/system_ops/systemd/claude-to-im.service ~/.config/systemd/user/
    systemctl --user daemon-reload
    systemctl --user enable --now claude-to-im.service
    # 验收
    systemctl --user status claude-to-im.service --no-pager
    cat ~/.claude-to-im/runtime/status.json
    ```
    日常启停/查看日志使用 `systemctl --user restart|stop claude-to-im.service` 与 `journalctl --user -u claude-to-im.service -n 50 --no-pager`（应用日志仍在 `~/.claude-to-im/logs/bridge.log`）。

### 步骤 5：部署 `instabox_sys_ops` 磁盘保洁与监测告警
1. 配置飞书告警 Webhook（可与主控机共用同一个运维群机器人，告警消息自带主机名区分）：
   ```bash
   mkdir -p ~/.config/shiphelm
   chmod 700 ~/.config/shiphelm
   # 写入 LARK_WEBHOOK_URL=https://...
   chmod 600 ~/.config/shiphelm/lark-notify.env
   ```
2. 一键启用定时清理（每 2 天 UTC+8 04:00）与定时监测（每 15 分钟，<2G 自动清理，仍不足发飞书告警）：
   ```bash
   chmod +x ~/system_ops/disk_cleanup.sh ~/system_ops/disk_audit.sh ~/system_ops/disk_monitor.py
   mkdir -p ~/.config/systemd/user
   cp ~/system_ops/systemd/system-ops-disk-cleanup.{service,timer} ~/.config/systemd/user/
   cp ~/system_ops/systemd/system-ops-disk-monitor.{service,timer} ~/.config/systemd/user/
   systemctl --user daemon-reload
   systemctl --user enable --now system-ops-disk-cleanup.timer system-ops-disk-monitor.timer
   ```
3. 验收：
   ```bash
   ~/system_ops/disk_audit.sh
   ~/system_ops/disk_monitor.py --test-alert
   ```

### 步骤 6：接入 Cloudflare Worker 自动保活与定时唤醒（InstaBox Keepalive）

InstaBox Free 机器默认空闲 30 分钟自动休眠且存在 8 小时运行上限冷却。新主机接入保活有**两种方案**（基于主控机现有 `pingmike2/instabox-keepalive` Worker，详见 ShipHelm `docs/automation/github-cloudflare-instabox-setup.md`）：

1. **方案选型**：
   - **方案 A：复用主控机现有 Cloudflare Worker（当前采用，适合 24×7 同策略保活）**
     - **同 InstaBox 账号**：若全局 `INSTABOX_MACHINE` 留空，新机器自动纳入保活；若之前填了单台机器名，则改为逗号分隔（如 `mydev,dev-child`）或留空。
     - **不同 InstaBox 账号**：在 Cloudflare Dashboard → 该 Worker → **Settings → Variables and Secrets** 新增 Secret **`INSTABOX_API_KEY_2`**（`instabox-keepalive` 原生按 `_2` 后缀识别多账号），点 **Deploy** 即可，无需改动 `worker.js`。
     - **避坑（`INSTABOX_MACHINE` 继承）**：若全局 `INSTABOX_MACHINE` 留空，各账号会自动保活各自名下全部机器；若之前填了 1 号账号的单台机器名，2 号账号会继承该过滤条件导致匹配不到机器，须拆分为 `INSTABOX_MACHINE` + `INSTABOX_MACHINE_2` 或留空。
   - **方案 B：新建独立 Cloudflare Worker（适合独立项目 / 自定义定时唤起时段）**
     - 新建一个 Worker，直接部署原版 `pingmike2/instabox-keepalive` 的 `worker/worker.js`（无需 ShipHelm Webhook 改造代码），配置 `INSTABOX_API_KEY`、`INSTABOX_AUTO_RESUME=1`、`INSTABOX_LEASE_TTL=900`、`TOKEN` 及独立 Cron，与主控机完全隔离。

2. **查看机器名与状态验收**：
   - 查看机器名：登录 `https://dashboard.instabox.sh`、在目标机查看 `~/MACHINE.md` / `hostname`，或用 CLI 查询：
     ```bash
     INSTABOX_API_KEY="<你的API Key>" instabox ls
     ```
   - 验收 Worker 保活状态（`token` 为 Worker 环境变量 **`TOKEN`**，不是 `INSTABOX_API_KEY`；未配 `TOKEN` 可省去该参数）：
     ```bash
     curl "https://<你的-worker-域名>/status?token=<你的TOKEN>&format=text"
     ```
     预期同时列出 `#1`、`#2` 机器且均为 `ok running` 及剩余运行上限倒计时（例如 `[#1] mydev ok running ...`、`[#2] dev-child ok running ...`）。

3. **（按需备选）复用方案下的 ShipHelm Webhook 联动说明**：
   - 方案 A 默认**不做机器过滤**：2 号机器唤醒/轮转时可能顺带触发一次 ShipHelm 的 MultiCA Dispatcher 巡检（由 MultiCA 侧去重与空队列保护兜底），ShipHelm 收到 `task-todo` 时也会顺带唤醒所有已配账号。
   - 若后续需要消除跨机联动，可在 Worker 新增 Variable `SHIPHELM_ACCOUNT=1`（及可选 `SHIPHELM_MACHINE=mydev`），在 `worker.js` 的 `handleGitHubWebhook` 与 `maybeSweepBacklog` 中按 `a.account` / `m.account` 与 `m.machine` 做过滤，或直接切换为方案 B。
   - 本仓已内置多项目 Git 部署版 Worker（支持 `ShipHelm` + `FamilyUp` 双路由），配置与 Secrets 清单见 [cf-worker/README.md](./cf-worker/README.md)。

### 步骤 7：部署 `magpie` 本地网关常驻服务与 OpenCode / Codex 路由

无桌面 InstaBox 云主机不会自动启动 `magpie`（`magpie autostart` 仅针对桌面菜单栏）。若 `127.0.0.1:3425` 未监听：
- OpenCode 调用 `magpie` provider 时会直接报 `Cannot connect to API: ECONNREFUSED`；
- Codex 若曾接入 `magpie`（`model_provider = "magpie"`），会反复卡在 `Reconnecting... waiting for network`。

1. **配置 `systemd --user` 常驻网关**（依赖已开启 `Linger=yes`；若本仓克隆在 `/data/home/codes/instabox_sys_ops`，请将命令中的 `~/system_ops/` 替换为对应路径）：
   ```bash
   mkdir -p ~/.config/systemd/user
   cp ~/system_ops/systemd/magpie-gateway.service ~/.config/systemd/user/
   systemctl --user daemon-reload
   systemctl --user enable --now magpie-gateway.service
   # 验收（服务状态、3425 监听与模型列表）
   systemctl --user is-active magpie-gateway.service
   ss -tlnp | grep 3425
   curl -sS -H "Authorization: Bearer magpie" http://127.0.0.1:3425/v1/models | head -c 300
   ```
   日常排障可使用 `systemctl --user restart|stop magpie-gateway.service` 与 `journalctl --user -u magpie-gateway.service -n 50 --no-pager`（注意日志中可能包含临时 Web 登录 Key，分享前务必脱敏）。

2. **设置 OpenCode 默认模型并做无头冒烟验证**：
   ```bash
   # 使用 CLI 设置（自动向 ~/.config/opencode/opencode.json 写入 magpie/... 完整前缀）
   magpie opencode nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b
   magpie opencode
   # 无头冒烟验证
   opencode run "Reply with the single word: pong"
   ```
   - 避坑：切勿手改 `~/.config/opencode/opencode.json` 写入不带 `magpie/` 前缀的裸模型名（如 `"deepseek-v4.1-flash"`），否则无头 `opencode run` 或 MultiCA 调用可能匹配失败；统一通过 `magpie opencode <provider/model>` 修改。

3. **Codex 路由排查与断开 `magpie`**：
   - 若 Codex 需要使用官方 ChatGPT 登录直连（或遇到 `Reconnecting... waiting for network`），可执行：
     ```bash
     magpie codex disconnect
     ```
   - 执行后核对 `~/.codex/config.toml`，确认已移除 `model_provider = "magpie"`、`openai_base_url` 与 `127.0.0.1:3425` 相关配置（保留官方登录态 `~/.codex/auth.json`）。

4. **安全红线**：严禁将 `~/.config/magpie/providers.json`、`logins.json`、`~/.config/opencode/opencode.json` 中的凭据或含临时 Web 登录 Key 的 `journalctl` 输出提交到 Git 仓库或公开 Issue/PR。

---

## 4. 并行开发其他关键注意事项

1. **若通过 InstaBox 快照/Fork 克隆新机，开机后必做去重**：
   - 立即停用并禁用主机 B 上的单点自动化：`systemctl --user disable --now shiphelm-automerge.timer shiphelm-lark-notify.timer shiphelm-arch-evolve.timer`
   - 立即停止克隆过来的 `claude-to-im` 服务（`systemctl --user stop claude-to-im.service` 及旧版手动进程），替换为新飞书应用凭据后再重启
   - 若启用 `multica-daemon`，先删除 `~/.multica/daemon.id` 再重启，让其注册为独立节点
   - 删除克隆过来的 `~/.shiphelm-gateway` 设备凭据，如使用 `local-gateway` 需重新绑定新设备
2. **共享 AI 订阅 / API 额度节流**：
   - 两台主机登录同一套 Claude / Codex / Gemini 账号并行跑 Agent 时，**共享同一份 5 小时滚动配额 / RPM 限流**；建议控制两台机器的总并发 Agent 数，避免同时触发限流。
3. **Git 泳道与高竞争文件协调**：
   - 两台主机不要在各自 worktree 中同时修改高竞争共享文件（`routes.go`、`service_context.go`、`go.mod`/`go.sum`、`pnpm-lock.yaml`、SQL 迁移清单），避免频繁 rebase 冲突。
   - 跨机接力任务时，先 `git push` 工作分支，再在另一台主机 `git fetch` 拉取。
4. **本地测试端口与公开链接**：
   - 如需对外预览 Web/API，使用 `instabox-port publish <port>` 生成各自独立的预览域名；调试结束后及时 `instabox-port unpublish <port>`。
