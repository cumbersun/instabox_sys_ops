#!/usr/bin/env python3
"""Config-driven durable Lark custom-bot notifier (supports [FamilyUp] prefix & sensitive-merge/WIP alerts)."""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import json
import os
import pathlib
import sys
import urllib.error
import urllib.request
from typing import Any
from zoneinfo import ZoneInfo

from .common import gh_api_paginate_list, gh_json, parse_iso, save_json_atomic, to_iso, utc_now
from .config import AutopilotConfig


def _load_env_webhook(cfg: AutopilotConfig) -> str:
    env_url = os.environ.get("LARK_WEBHOOK_URL", "").strip()
    if env_url:
        return env_url
    if cfg.lark_env_file.is_file():
        for line in cfg.lark_env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if line.startswith("LARK_WEBHOOK_URL="):
                return line.split("=", 1)[1].strip().strip("\"'")
    return ""


def send_lark(webhook: str, prefix: str, message: str) -> None:
    body = json.dumps({"msg_type": "text", "content": {"text": f"{prefix}\n{message}"}}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(webhook, data=body, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
            code = payload.get("code", payload.get("StatusCode", 0))
            if resp.status < 200 or resp.status >= 300 or code not in (0, None):
                raise RuntimeError(f"Lark business error: code={code}")
    except urllib.error.HTTPError as err:
        raise RuntimeError(f"Lark HTTP error {err.code}") from None
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError):
        raise RuntimeError("Lark network/parse failure") from None


def render_event(cfg: AutopilotConfig, event: dict[str, Any]) -> str:
    typ = event.get("event_type") or event.get("type")
    if typ == "awaiting_human_merge_approval":
        prio = "🚨 [高优] " if event.get("priority") else "🟡 "
        files = ", ".join(event.get("sensitive_files") or []) or "require-human-merge"
        return (
            f"{prio}PR #{event.get('pr_number')} 通过审验，等待维护者人工合并\n"
            f"关联 Issue: #{event.get('issue_number')}\n"
            f"敏感路径: {files}\n"
            f"操作: 请在 GitHub UI 审阅决策卡片后直接点击 Merge\n"
            f"链接: {event.get('url') or f'https://github.com/{cfg.repo}/pulls'}"
        )
    if typ == "mobile_uat_wip_cap_reached":
        wips = ", ".join(f"#{n}" for n in event.get("wip_issues") or [])
        return (
            f"📱 Mobile UI 未真机验收债已达上限，暂停自动合并 PR #{event.get('pr_number')}\n"
            f"当前待真机 UAT Issue: {wips}\n"
            f"建议: 运行 `familyup-uat guide` 用手机 Expo Go 批测后执行 `familyup-uat close-merged`\n"
            f"链接: {event.get('url') or f'https://github.com/{cfg.repo}/pulls'}"
        )
    if typ == "pr_merged":
        return (
            f"✅ PR #{event.get('pr_number')} 已合入 {cfg.base_branch}\n"
            f"标题: {event.get('title')}\n"
            f"说明: 代码已入主干，不代表人类真机 UAT 已完成\n"
            f"链接: {event.get('url')}"
        )
    if typ in {"task_blocked", "task_failed"}:
        icon = "⛔" if typ == "task_failed" else "⚠️"
        return (
            f"{icon} 任务进入 {event.get('label')}\n"
            f"Issue: #{event.get('issue_number')} · {event.get('title')}\n"
            f"链接: {event.get('url')}"
        )
    if typ == "quota_wait":
        return f"⏳ Provider {event.get('provider')} 配额等待 (Issue #{event.get('issue_number')}, Run {event.get('run_id')})，预计最早重试 {event.get('next_retry_at')}"
    if typ == "quota_resume_started":
        return f"🔄 Provider {event.get('provider')} 恢复 Run 已启动 (Issue #{event.get('issue_number')}, Run {event.get('run_id')})"
    if typ == "quota_escalated":
        return f"🚨 Issue #{event.get('issue_number')} 等待 {event.get('provider')} 额度超时（>{event.get('max_wait_hours')}h），已转 task-blocked"
    return json.dumps(event, ensure_ascii=False)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--test-message", action="store_true")
    a = parser.parse_args(argv)
    cfg = AutopilotConfig.load(a.config)

    if a.test_message:
        msg = f"✅ {cfg.name} Lark 通知测试成功（仓库 {cfg.repo}）。"
        if a.dry_run:
            print(f"{cfg.lark_prefix}\n{msg}")
            return 0
        webhook = _load_env_webhook(cfg)
        if not webhook.startswith("https://"):
            print("LARK_WEBHOOK_URL missing or non-HTTPS.", file=sys.stderr)
            return 2
        send_lark(webhook, cfg.lark_prefix, msg)
        print("Lark test message sent.")
        return 0

    state_path = cfg.state_file("lark-notify.json")
    lock_path = state_path.with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("w", encoding="utf-8") as lf:
        try:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0

        state: dict[str, Any] = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {
            "initialized": False, "blocked_cursor": "", "merged_cursor": "", "outbox": {}, "sent": []
        }

        # Collect local event-dir notifications (from automerge & quota-recover)
        event_dir = cfg.lark_event_dir()
        local_paths: list[pathlib.Path] = []
        if event_dir.is_dir():
            for p in sorted(event_dir.glob("*.json")):
                try:
                    ev = json.loads(p.read_text(encoding="utf-8"))
                    eid = str(ev.get("event_id") or p.stem)
                    if eid not in state["sent"]:
                        state["outbox"].setdefault(eid, ev)
                        local_paths.append(p)
                except (OSError, json.JSONDecodeError):
                    continue

        # Poll recent merged PRs and blocked/failed label events
        merged = gh_json(cfg.repo, ["pr", "list", "--state", "merged", "--base", cfg.base_branch, "--limit", "30", "--json", "number,title,url,mergedAt"]) or []
        latest_merged_cursor = state.get("merged_cursor") or ""
        for pr in merged:
            ts = str(pr.get("mergedAt") or "")
            if ts > latest_merged_cursor:
                latest_merged_cursor = ts
            if state["initialized"] and ts > str(state.get("merged_cursor") or ""):
                eid = f"merged-{pr['number']}-{ts}"
                if eid not in state["sent"]:
                    state["outbox"].setdefault(eid, {"event_id": eid, "event_type": "pr_merged", "pr_number": pr["number"], "title": pr["title"], "url": pr["url"], "occurred_at": ts})

        events_api_raw = gh_json(None, ["api", f"repos/{cfg.repo}/issues/events?per_page=50&page=1"])
        events_api = [x for x in (events_api_raw if isinstance(events_api_raw, list) else []) if isinstance(x, dict)]
        latest_blocked_cursor = state.get("blocked_cursor") or ""
        for ev in events_api:
            ts = str(ev.get("created_at") or "")
            if ts > latest_blocked_cursor:
                latest_blocked_cursor = ts
            lbl = (ev.get("label") or {}).get("name")
            if state["initialized"] and ev.get("event") == "labeled" and lbl in {"task-blocked", "task-failed"} and ts > str(state.get("blocked_cursor") or ""):
                iss = ev.get("issue") or {}
                eid = f"lbl-{ev.get('id')}"
                if eid not in state["sent"]:
                    state["outbox"].setdefault(eid, {
                        "event_id": eid,
                        "event_type": "task_failed" if lbl == "task-failed" else "task_blocked",
                        "label": lbl,
                        "issue_number": iss.get("number"),
                        "title": iss.get("title"),
                        "url": iss.get("html_url"),
                        "occurred_at": ts,
                    })

        if not state["initialized"]:
            state["initialized"] = True
            state["merged_cursor"] = latest_merged_cursor or to_iso(utc_now())
            state["blocked_cursor"] = latest_blocked_cursor or to_iso(utc_now())
        else:
            state["merged_cursor"] = max(str(state.get("merged_cursor") or ""), latest_merged_cursor)
            state["blocked_cursor"] = max(str(state.get("blocked_cursor") or ""), latest_blocked_cursor)

        if a.dry_run:
            for eid, ev in state["outbox"].items():
                print(f"[dry-run {eid}]\n{cfg.lark_prefix}\n{render_event(cfg, ev)}\n")
            return 0

        save_json_atomic(state_path, state)
        webhook = _load_env_webhook(cfg)
        if not webhook.startswith("https://"):
            print("LARK_WEBHOOK_URL not configured; events retained in outbox.", file=sys.stderr)
            return 2

        sent_count = 0
        for eid, ev in list(state["outbox"].items()):
            if sent_count >= 20:
                break
            try:
                send_lark(webhook, cfg.lark_prefix, render_event(cfg, ev))
            except Exception as err:
                ev["last_error"] = str(err)[:160]
                save_json_atomic(state_path, state)
                continue
            state["outbox"].pop(eid, None)
            state["sent"].append(eid)
            state["sent"] = state["sent"][-3000:]
            save_json_atomic(state_path, state)
            for p in local_paths:
                if p.stem == eid and p.exists():
                    arc = event_dir / "sent"
                    arc.mkdir(parents=True, exist_ok=True)
                    p.replace(arc / p.name)
            sent_count += 1
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
