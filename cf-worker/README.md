# Instabox Keepalive + Multi-Project GitHub Webhook Worker

基于 MIT 开源项目 [`pingmike2/instabox-keepalive`](https://github.com/pingmike2/instabox-keepalive)（commit `dc38881d802b14bf45994eb6142ac8d76dd28a1d`）增量扩展：
- [`worker.js`](./worker.js)：保留上游完整的 Instabox 续租、409 自动唤醒、8 小时前轮转与 `/status`、`/accounts`、`/log`、`/release` 管理接口，仅在 `scheduled` 与 `fetch` 入口挂载桥接模块。
- [`github_bridge.js`](./github_bridge.js)：多仓库 GitHub Webhook `X-Hub-Signature-256` 验签、严格 `issues / labeled / task-todo` 过滤、仓库名校验、异步唤醒 Instabox（禁用轮转），以及每 15 分钟积压巡检 + 机器恢复捞单。
- [`wrangler.toml`](./wrangler.toml)：公开仓库安全配置（开启 `keep_vars = true`，不含任何 Secret 或私有 ID）。

## 路由清单

| 路由 | 鉴权方式 | 目标项目 |
| --- | --- | --- |
| `POST /webhook/github` | `GH_WEBHOOK_SECRET` (HMAC-SHA256) | ShipHelm (`cumbersun/shiphelm`) |
| `POST /webhook/github/familyup` | `FAMILYUP_GH_WEBHOOK_SECRET` (HMAC-SHA256) | FamilyUp (`cumbersun/familyup`) |
| `GET /`, `/status`, `/accounts`, `/log`, `/release` | `?token=<TOKEN>` | Instabox 保活管理 |

如需接入第 3 个仓库（无需改代码）：设置环境变量 `EXTRA_WEBHOOK_PROJECTS="myproj"` 及对应的 `MYPROJ_GH_WEBHOOK_SECRET`、`MYPROJ_MULTICA_WEBHOOK_URL`、`MYPROJ_GH_REPO` 即可开启 `POST /webhook/github/myproj`。

## Cloudflare Dashboard 接入步骤

1. **连接 Git 仓库**
   - Cloudflare Dashboard → **Compute (Workers) → Workers & Pages → Create → Workers → Import a repository**（或打开现有 Worker → **Settings → Build → Connect**）。
   - 仓库选择 `cumbersun/instabox_sys_ops`，分支 `main`。
   - **Root directory（根目录）** 填写：`cf-worker`。
   - **Worker name** 保持 `instabox-keepalive`（需与 `wrangler.toml` 中 `name` 一致）。
   - **Deploy command** 保持默认 `npx wrangler deploy`。
2. **填写 Secrets（Settings → Variables and Secrets → Add → 类型选 Secret）**
   - Instabox & 管理接口：
     - `INSTABOX_API_KEY`（多账号可追加 `INSTABOX_API_KEY_2` 等）
     - `TOKEN`
   - ShipHelm（`/webhook/github`）：
     - `GH_WEBHOOK_SECRET`
     - `MULTICA_WEBHOOK_URL`
     - `GH_TOKEN`（私有仓库只读 `Issues` Fine-grained PAT）
   - FamilyUp（`/webhook/github/familyup`）：
     - `FAMILYUP_GH_WEBHOOK_SECRET`（`openssl rand -hex 32` 生成，与 GitHub Webhook Secret 一致）
     - `FAMILYUP_MULTICA_WEBHOOK_URL`（本机执行 `multica autopilot get a45f5cfd-21a1-457c-9ae1-e5e4a187de90 --show-secrets` 读取 `triggers[0].webhook_url`）
     - `FAMILYUP_GH_TOKEN`（可选，推荐配置只读 `Issues` PAT，避免 Cloudflare 共享出口 IP 触发 GitHub 匿名限流）
3. **清理旧 Worker（避免双 Cron 冲突）**
   - 新 Worker 验签和 `/status` 正常后，更新 GitHub 仓库 Webhook URL（如域名有变化）并**删除旧的 `hello` 模板 Worker**。

## 本地验证

```bash
node --test cf-worker/github_bridge.test.mjs
```

## 上线后冒烟验收

```bash
# 未签名请求必须返回 HTTP 401 Invalid signature（绝不能是 503 或 200）
curl -i -X POST "https://<your-worker>.workers.dev/webhook/github/familyup" \
  -H "Content-Type: application/json" \
  -d '{"action":"labeled"}'
```
