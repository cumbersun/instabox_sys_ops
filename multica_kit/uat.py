#!/usr/bin/env python3
"""Config-driven 0-token human Tier 2 UAT batch CLI (familyup-uat)."""

from __future__ import annotations

import argparse
import re
import sys
from typing import Any

from .common import (
    HUMAN_UAT_REJECT_RE,
    comment_author_login,
    comment_body,
    comment_ts,
    extract_gh_issue_number,
    gh_api_paginate_list,
    gh_cmd,
    gh_json,
    list_all_project_issues,
    list_pr_files_verified,
    matching_prs,
    multica_cmd,
    ordered_comments,
    parse_verifier_card,
    pick_best_pr,
    resolve_project_id,
    select_primary_mc_issue,
)
from .config import AutopilotConfig

GUIDE_HEADER_RE = re.compile(r"(?:^|\n)#{2,4}\s*.*?(?:人类|验收步骤).*?\n(.*)", re.S)


def _fetch_all_prs(cfg: AutopilotConfig) -> list[dict[str, Any]]:
    raw = gh_api_paginate_list(f"repos/{cfg.repo}/pulls?state=all&base={cfg.base_branch}&per_page=100")
    out: list[dict[str, Any]] = []
    for p in raw:
        state = "MERGED" if p.get("merged_at") else str(p.get("state") or "").upper()
        out.append({
            "number": int(p["number"]),
            "state": state,
            "baseRefName": (p.get("base") or {}).get("ref"),
            "headRefName": (p.get("head") or {}).get("ref"),
            "headRefOid": (p.get("head") or {}).get("sha"),
            "body": p.get("body") or "",
            "url": p.get("html_url") or "",
            "mergedAt": p.get("merged_at") or "",
            "updatedAt": p.get("updated_at") or "",
            "changedFiles": p.get("changed_files"),
        })
    return out


def _collect_reviewing_items(cfg: AutopilotConfig, *, include_legacy: bool = False) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    issues_raw = gh_api_paginate_list(f"repos/{cfg.repo}/issues?state=open&labels=task-reviewing&per_page=100")
    prs = _fetch_all_prs(cfg)
    active_items: list[dict[str, Any]] = []
    legacy_items: list[dict[str, Any]] = []

    for iss in sorted((i for i in issues_raw if "pull_request" not in i), key=lambda x: int(x["number"])):
        num = int(iss["number"])
        labels = {str(l.get("name") or "") for l in iss.get("labels", [])}
        if cfg.legacy_label in labels:
            if include_legacy:
                legacy_items.append({"number": num, "title": iss.get("title", ""), "labels": sorted(labels)})
            continue
        linked = matching_prs(prs, num)
        best = pick_best_pr(prs, num)
        if not best:
            if include_legacy:
                legacy_items.append({"number": num, "title": iss.get("title", ""), "labels": sorted(labels)})
            continue
        active_items.append({
            "number": num,
            "title": iss.get("title", ""),
            "labels": labels,
            "protected": bool(labels & set(cfg.protected_labels)),
            "best_pr": best,
            "all_prs": linked,
        })
    return active_items, legacy_items


def _can_safely_close_issue(
    cfg: AutopilotConfig,
    item: dict[str, Any],
    gh_comments: list[dict[str, Any]],
) -> tuple[bool, str]:
    """Fail-Closed check: never close protected/legacy issues, issues with any OPEN PR, or issues rejected after latest merge."""
    if item["protected"]:
        return False, "protected_release_gate_or_epic"
    all_prs = item["all_prs"]
    if any(p["state"] == "OPEN" for p in all_prs):
        return False, "has_open_followup_pr"
    merged_prs = [p for p in all_prs if p["state"] == "MERGED"]
    if not merged_prs:
        return False, "no_merged_pr"
    latest_merged_at = max(str(p.get("mergedAt") or "") for p in merged_prs)

    # Check if an OWNER posted HUMAN_UAT_REJECT AFTER the latest merged PR
    for c in ordered_comments(gh_comments):
        login = comment_author_login(c)
        if cfg.uat_owners and login not in cfg.uat_owners:
            continue
        if HUMAN_UAT_REJECT_RE.search(comment_body(c)):
            ts = comment_ts(c)
            if not latest_merged_at or (ts and ts > latest_merged_at):
                return False, "rejected_after_latest_merge"
    return True, "ok"


def cmd_list(cfg: AutopilotConfig, *, include_legacy: bool = False) -> int:
    items, legacy = _collect_reviewing_items(cfg, include_legacy=include_legacy)
    merged_wait = [i for i in items if i["best_pr"]["state"] == "MERGED"]
    open_wait = [i for i in items if i["best_pr"]["state"] == "OPEN"]

    print(f"=== {cfg.name} 待验收清单 ({cfg.repo}) ===")
    print(f"\n🟢 已合入 {cfg.base_branch} 待真机/本地 UAT ({len(merged_wait)}):")
    for it in merged_wait:
        tag = " [PROTECTED]" if it["protected"] else ""
        print(f"  - #{it['number']} (PR #{it['best_pr']['number']}): {it['title']}{tag}")

    print(f"\n🟡 PR 仍 OPEN（待人工合并或自动合并）({len(open_wait)}):")
    for it in open_wait:
        print(f"  - #{it['number']} (PR #{it['best_pr']['number']}): {it['title']}  {it['best_pr']['url']}")

    if include_legacy:
        print(f"\n📦 存量历史直推 main 单 ({len(legacy)}，仅只读展示，禁止批量关单):")
        for lg in legacy[:15]:
            print(f"  - #{lg['number']}: {lg['title']}")
        if len(legacy) > 15:
            print(f"  ... 另有 {len(legacy) - 15} 条")
    return 0


def cmd_guide(cfg: AutopilotConfig) -> int:
    items, _ = _collect_reviewing_items(cfg, include_legacy=False)
    merged_wait = [i for i in items if i["best_pr"]["state"] == "MERGED"]
    if not merged_wait:
        print("当前没有已合入 main 待真机/本地 UAT 的任务。")
        return 0

    needs_backend_restart = False
    needs_migrate = False
    guides: list[tuple[dict[str, Any], bool, str]] = []

    for it in merged_wait:
        pr = it["best_pr"]
        files = list_pr_files_verified(cfg.repo, pr["number"], pr.get("changedFiles"))
        if any(f.startswith("apps/backend/") for f in files):
            needs_backend_restart = True
        if cfg.touches_migrations(files):
            needs_migrate = True
        is_mobile = cfg.touches_mobile_ui(files)

        pr_detail = gh_json(cfg.repo, ["pr", "view", str(pr["number"]), "--json", "comments,body"]) or {}
        step_text = ""
        for c in reversed(ordered_comments(pr_detail.get("comments", []))):
            body = comment_body(c)
            card = parse_verifier_card(body)
            if card and card["decision"] == "PASS":
                m = GUIDE_HEADER_RE.search(body)
                if m:
                    step_text = m.group(1).strip()
                    break
        if not step_text:
            m = GUIDE_HEADER_RE.search(str(pr_detail.get("body") or ""))
            step_text = m.group(1).strip() if m else "（未提取到步骤，请打开 PR 查看决策卡片）"
        guides.append((it, is_mobile, step_text))

    print(f"# {cfg.name} 本批 UAT 验收手册（共 {len(guides)} 项）\n")
    if needs_backend_restart or needs_migrate:
        mig_cmd = " && (cd apps/backend && go run ./cmd/migrate up)" if needs_migrate else ""
        print(
            f"⚠️ **Step 0 前置准备**：本批包含后端{'与数据库迁移' if needs_migrate else ''}改动！"
            f"请先在本地执行 `git pull{mig_cmd}` 并重启本地 API/Worker，再打开手机 Expo Go 验收（避免旧后端遇新字段报 HTTP 400）。\n"
        )
    for it, is_mobile, steps in guides:
        badge = "📱 需手机 Expo Go" if is_mobile else "💻 本地终端/接口"
        print(f"## #{it['number']} (PR #{it['best_pr']['number']}) · {badge} · {it['title']}\n{steps}\n")
    return 0


def cmd_close_merged(cfg: AutopilotConfig, *, exclude: set[int], dry_run: bool = False) -> int:
    items, _ = _collect_reviewing_items(cfg, include_legacy=False)
    merged_wait = [i for i in items if i["best_pr"]["state"] == "MERGED" and i["number"] not in exclude]
    project_id = resolve_project_id(cfg)
    mc_issues = list_all_project_issues(cfg, project_id, include_closed=True)
    mc_by_gh: dict[int, list[dict[str, Any]]] = {}
    for mc in mc_issues:
        gh_n = extract_gh_issue_number(mc)
        if gh_n is not None:
            mc_by_gh.setdefault(gh_n, []).append(mc)

    for it in merged_wait:
        num = it["number"]
        gh_det = gh_json(cfg.repo, ["issue", "view", str(num), "--json", "comments"]) or {}
        ok, reason = _can_safely_close_issue(cfg, it, gh_det.get("comments", []))
        if not ok:
            print(f"SKIP #{num}: {reason}")
            continue
        if dry_run:
            print(f"[dry-run] close #{num} (PR #{it['best_pr']['number']})")
            continue
        gh_cmd(cfg.repo, ["issue", "comment", str(num), "--body", f"HUMAN_UAT_PASS: PR #{it['best_pr']['number']} 已通过人类 Tier 2 UAT 验收。"])
        gh_cmd(cfg.repo, ["issue", "edit", str(num), "--remove-label", "task-reviewing", "--add-label", cfg.milestone_label])
        gh_cmd(cfg.repo, ["issue", "close", str(num), "--reason", "completed"])
        primary = select_primary_mc_issue(mc_by_gh.get(num, []))
        if primary and primary.get("status") != "done":
            multica_cmd(["issue", "update", primary["id"], "--status", "done"], workspace_id=cfg.workspace_id)
        print(f"CLOSED #{num} -> {cfg.milestone_label} + MultiCA done")
    return 0


def cmd_reject(cfg: AutopilotConfig, issue_num: int, reason: str) -> int:
    prs = _fetch_all_prs(cfg)
    best = pick_best_pr(prs, issue_num)
    if best and best["state"] == "MERGED":
        pr_instruction = (
            f"原 PR #{best['number']} 已 MERGED，严禁向已合并 PR 推提交；"
            f"请基于最新 `origin/{cfg.base_branch}` 切新分支开新修复 PR，并在正文写 "
            f"`Refs #{issue_num}` 与 `Follow-Up-Fix-For: PR #{best['number']}`。"
        )
    elif best and best["state"] == "OPEN":
        pr_instruction = f"原 PR #{best['number']} 仍 OPEN，请在同一分支与同一 PR 追加提交修复。"
    else:
        pr_instruction = f"请基于最新 `origin/{cfg.base_branch}` 开 PR 并写 `Refs #{issue_num}`。"

    msg = f"HUMAN_UAT_REJECT: {reason}\n\n{pr_instruction}"
    gh_cmd(cfg.repo, ["issue", "comment", str(issue_num), "--body", msg])
    gh_cmd(cfg.repo, ["issue", "edit", str(issue_num), "--remove-label", "task-reviewing", "--add-label", "task-agent-doing"])

    project_id = resolve_project_id(cfg)
    mc_issues = list_all_project_issues(cfg, project_id, include_closed=True)
    matched = [m for m in mc_issues if extract_gh_issue_number(m) == issue_num]
    primary = select_primary_mc_issue(matched)
    if primary:
        multica_cmd(["issue", "comment", "add", primary["id"], "--content", msg], workspace_id=cfg.workspace_id)
        multica_cmd(["issue", "update", primary["id"], "--status", "in_progress"], workspace_id=cfg.workspace_id)
        print(f"REJECTED #{issue_num} -> MultiCA {primary['id']} in_progress ({pr_instruction})")
    else:
        print(f"REJECTED #{issue_num} on GitHub (no MultiCA issue found; add task-todo if needed)")
    return 0


def cmd_close_legacy(cfg: AutopilotConfig, issue_num: int) -> int:
    gh_det = gh_json(cfg.repo, ["issue", "view", str(issue_num), "--json", "state,labels"]) or {}
    labels = {str(l.get("name") or "") for l in gh_det.get("labels", [])}
    if cfg.legacy_label not in labels:
        print(f"REFUSED: #{issue_num} does not carry {cfg.legacy_label}. Use close-merged for PR-First issues.", file=sys.stderr)
        return 1
    if labels & set(cfg.protected_labels):
        print(f"REFUSED: #{issue_num} is protected ({labels & set(cfg.protected_labels)}). Close manually after formal G1 sign-off.", file=sys.stderr)
        return 1
    gh_cmd(cfg.repo, ["issue", "comment", str(issue_num), "--body", "HUMAN_UAT_PASS: 历史直推 main 单已通过人工确认收尾。"])
    gh_cmd(cfg.repo, ["issue", "edit", str(issue_num), "--remove-label", "task-reviewing", "--add-label", cfg.milestone_label])
    gh_cmd(cfg.repo, ["issue", "close", str(issue_num), "--reason", "completed"])
    print(f"CLOSED legacy #{issue_num}")
    return 0


def cmd_sync_closed(cfg: AutopilotConfig) -> int:
    project_id = resolve_project_id(cfg)
    mc_issues = list_all_project_issues(cfg, project_id, include_closed=False)
    closed_gh = gh_api_paginate_list(f"repos/{cfg.repo}/issues?state=closed&per_page=100")
    closed_by_num = {int(i["number"]): i for i in closed_gh if "pull_request" not in i}
    synced = 0
    for mc in mc_issues:
        gh_n = extract_gh_issue_number(mc)
        if gh_n is None or gh_n not in closed_by_num:
            continue
        gh_iss = closed_by_num[gh_n]
        target = "cancelled" if str(gh_iss.get("state_reason") or "").lower() == "not_planned" else "done"
        if mc.get("status") != target:
            multica_cmd(["issue", "update", mc["id"], "--status", target], workspace_id=cfg.workspace_id)
            synced += 1
        labels = {str(l.get("name") or "") for l in gh_iss.get("labels", [])}
        if "task-reviewing" in labels and target == "done":
            gh_cmd(cfg.repo, ["issue", "edit", str(gh_n), "--remove-label", "task-reviewing", "--add-label", cfg.milestone_label])
    print(f"Synced {synced} closed GitHub issues to MultiCA.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    parser.add_argument("--workspace-id", default=None)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list")
    p_list.add_argument("--include-legacy", action="store_true")
    sub.add_parser("guide")
    p_close = sub.add_parser("close-merged")
    p_close.add_argument("--exclude", type=int, action="append", default=[])
    p_close.add_argument("--dry-run", action="store_true")
    p_rej = sub.add_parser("reject")
    p_rej.add_argument("issue", type=int)
    p_rej.add_argument("reason")
    p_leg = sub.add_parser("close-legacy")
    p_leg.add_argument("issue", type=int)
    sub.add_parser("sync-closed")

    a = parser.parse_args(argv)
    cfg = AutopilotConfig.load(a.config, workspace_id_override=a.workspace_id)
    if a.cmd == "list":
        return cmd_list(cfg, include_legacy=a.include_legacy)
    if a.cmd == "guide":
        return cmd_guide(cfg)
    if a.cmd == "close-merged":
        return cmd_close_merged(cfg, exclude=set(a.exclude), dry_run=a.dry_run)
    if a.cmd == "reject":
        return cmd_reject(cfg, a.issue, a.reason)
    if a.cmd == "close-legacy":
        return cmd_close_legacy(cfg, a.issue)
    return cmd_sync_closed(cfg)


if __name__ == "__main__":
    raise SystemExit(main())
