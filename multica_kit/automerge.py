#!/usr/bin/env python3
"""Config-driven 0-token PR AutoMerge gate (9-Gate Fail-Closed pipeline)."""

from __future__ import annotations

import argparse
import fcntl
import json
import pathlib
import re
import sys
from typing import Any

from .common import (
    AUTO_CLOSE_RE,
    AUTO_MERGE_BLOCKED_RE,
    REFS_RE,
    comment_body,
    gh_api_paginate_list,
    gh_cmd,
    gh_json,
    is_worker_handover,
    list_all_project_issues,
    list_pr_files_verified,
    multica_cmd,
    multica_json,
    ordered_comments,
    resolve_agent_by_name,
    resolve_project_id,
    save_json_atomic,
    select_primary_mc_issue,
    to_iso,
    unwrap_list,
    utc_now,
    verify_dual_verifier_pass,
    verify_host_daemon_binding,
)
from .config import AutopilotConfig
from .dispatch import apply_dispatch

FAILING_CONCLUSIONS = {"FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STALE", "STARTUP_FAILURE"}
PENDING_STATUSES = {"IN_PROGRESS", "QUEUED", "WAITING", "PENDING", "REQUESTED", "EXPECTED"}
TRANSIENT_ERR_RE = re.compile(
    r"(timed?\s*out|timeout|connection\s+reset|temporary\s+failure|rate\s+limit|\b50[0234]\b|bad\s+gateway)",
    re.IGNORECASE,
)


def resolve_reviewing_label_state(iss_labels: set[str]) -> tuple[bool, bool, str]:
    """Check whether GitHub Issue labels permit automerge after dual-trust Verifier PASS.

    Returns ``(ok, needs_label_sync, reason)``. If Verifier posted dual-trust PASS
    and MultiCA is already ``in_review`` but forgot to flip ``task-agent-doing`` to
    ``task-reviewing``, deterministically self-heal the label.
    """
    if "task-blocked" in iss_labels or "task-failed" in iss_labels:
        return False, False, "issue_label_blocked_or_failed"
    if "task-reviewing" in iss_labels:
        return True, False, "ok"
    if "task-agent-doing" in iss_labels:
        return True, True, "self_heal_from_doing"
    return False, False, "issue_label_pending_reviewing"


def _load_state(path: pathlib.Path) -> dict[str, Any]:
    if not path.exists():
        return {"pending_dispatch_prs": [], "pr_mobile_ui_cache": {}}
    data = json.loads(path.read_text(encoding="utf-8"))
    data.setdefault("pending_dispatch_prs", [])
    data.setdefault("pr_mobile_ui_cache", {})
    return data


def _emit_lark_event(cfg: AutopilotConfig, event_id: str, payload: dict[str, Any]) -> None:
    event_dir = cfg.lark_event_dir()
    event_dir.mkdir(parents=True, exist_ok=True)
    sent_copy = event_dir / "sent" / f"{event_id}.json"
    pending_copy = event_dir / f"{event_id}.json"
    if sent_copy.exists() or pending_copy.exists():
        return
    save_json_atomic(pending_copy, {"event_id": event_id, "occurred_at": to_iso(utc_now()), **payload})


def evaluate_pr_gate_checks(rollup: list[dict[str, Any]] | None, cfg: AutopilotConfig) -> tuple[bool, str]:
    """Require mandatory terminal aggregator `pr-gate` COMPLETED+SUCCESS and zero failing/pending checks."""
    checks = [c for c in (rollup or []) if isinstance(c, dict)]
    if not checks:
        return False, "no_status_checks"
    gate_found = False
    for chk in checks:
        name = str(chk.get("name") or chk.get("context") or "")
        status = str(chk.get("status") or "").upper()
        conclusion = str(chk.get("conclusion") or chk.get("state") or "").upper()
        if status in PENDING_STATUSES:
            return False, f"check_pending:{name}"
        if cfg.require_all_green and conclusion in FAILING_CONCLUSIONS:
            return False, f"check_failed:{name}:{conclusion}"
        if name == cfg.required_gate_check or name.endswith("/" + cfg.required_gate_check):
            if status == "COMPLETED" and conclusion == "SUCCESS":
                gate_found = True
            else:
                return False, f"pr_gate_not_green:{status}:{conclusion}"
    if not gate_found:
        return False, f"missing_required_check:{cfg.required_gate_check}"
    return True, "ok"


def _main_added_migration_since_base(cfg: AutopilotConfig, base_sha: str) -> bool:
    if not base_sha or not cfg.migrations_dir:
        return False
    try:
        cmp_data = gh_json(None, ["api", f"repos/{cfg.repo}/compare/{base_sha}...{cfg.base_branch}"])
        files = [str(f.get("filename") or "") for f in (cmp_data or {}).get("files", []) if isinstance(f, dict)]
        return cfg.touches_migrations(files)
    except Exception:
        return False


def _consecutive_automerge_failures(mc_comments: list[dict[str, Any]]) -> int:
    count = 0
    for c in ordered_comments(mc_comments):
        body = comment_body(c)
        if is_worker_handover(body):
            count = 0
        elif AUTO_MERGE_BLOCKED_RE.search(body):
            count += 1
    return count


def compute_unverified_mobile_ui_issues(
    cfg: AutopilotConfig,
    state: dict[str, Any],
) -> set[int]:
    """Count unique open task-reviewing non-legacy Issues whose merged PR touched mobile_ui_globs (cached by pr:sha)."""
    if not cfg.mobile_ui_globs:
        return set()
    open_reviewing = gh_api_paginate_list(f"repos/{cfg.repo}/issues?state=open&labels=task-reviewing&per_page=100")
    reviewing_nums: set[int] = set()
    for iss in open_reviewing:
        if "pull_request" in iss:
            continue
        labels = {str(l.get("name") or "") for l in iss.get("labels", [])}
        if cfg.legacy_label in labels or (labels & set(cfg.protected_labels)):
            continue
        reviewing_nums.add(int(iss["number"]))
    if not reviewing_nums:
        return set()

    merged_prs = gh_json(
        cfg.repo,
        ["pr", "list", "--state", "merged", "--base", cfg.base_branch, "--limit", "100",
         "--json", "number,headRefOid,body,changedFiles"],
    ) or []

    cache: dict[str, bool] = state["pr_mobile_ui_cache"]
    wip_issues: set[int] = set()
    for pr in merged_prs:
        refs = {int(m.group(1)) for m in REFS_RE.finditer(str(pr.get("body") or ""))}
        matched = refs & reviewing_nums
        if not matched:
            continue
        pr_num = int(pr["number"])
        sha = str(pr.get("headRefOid") or "")
        key = f"{pr_num}:{sha}"
        if key in cache:
            touches = bool(cache[key])
        else:
            files = list_pr_files_verified(cfg.repo, pr_num, pr.get("changedFiles"))
            touches = cfg.touches_mobile_ui(files)
            cache[key] = touches
        if touches:
            wip_issues.update(matched)
    return wip_issues


def plan_automerge(cfg: AutopilotConfig, state: dict[str, Any]) -> dict[str, Any]:
    # Gate 0: Auth + host daemon binding
    auth_proc = gh_cmd(None, ["auth", "status"])
    if auth_proc.returncode != 0:
        raise RuntimeError(f"gh auth status failed: {auth_proc.stderr.strip()}")
    verify_host_daemon_binding(cfg)

    project_id = resolve_project_id(cfg)
    verifier = resolve_agent_by_name(cfg, cfg.verifier_agent)
    mc_issues = list_all_project_issues(cfg, project_id, include_closed=True)
    mc_by_gh: dict[int, list[dict[str, Any]]] = {}
    for mc in mc_issues:
        # Match [GH #N] or /issues/N
        m = re.search(r"(?:\[GH\s*#(\d+)\]|/issues/(\d+)(?!\d))", f"{mc.get('title') or ''}\n{mc.get('description') or ''}", re.I)
        if m:
            gh_n = int(m.group(1) or m.group(2))
            mc_by_gh.setdefault(gh_n, []).append(mc)

    open_prs = gh_api_paginate_list(f"repos/{cfg.repo}/pulls?state=open&base={cfg.base_branch}&per_page=100")
    wip_mobile_issues = compute_unverified_mobile_ui_issues(cfg, state)
    results: list[dict[str, Any]] = []

    for raw_pr in open_prs:
        pr_num = int(raw_pr["number"])
        pr = gh_json(
            cfg.repo,
            ["pr", "view", str(pr_num), "--json",
             "number,state,isDraft,baseRefName,baseRefOid,headRefOid,mergeable,mergeStateStatus,body,labels,comments,statusCheckRollup,changedFiles,url"],
        ) or {}
        head_sha = str(pr.get("headRefOid") or "")
        base_sha = str(pr.get("baseRefOid") or "")
        body = str(pr.get("body") or "")

        # Gate 1: basic PR validity
        if pr.get("state") != "OPEN" or pr.get("baseRefName") != cfg.base_branch or pr.get("isDraft"):
            results.append({"pr": pr_num, "action": "skip", "reason": "not_open_main_non_draft"})
            continue
        if AUTO_CLOSE_RE.search(body):
            results.append({"pr": pr_num, "action": "skip", "reason": "body_has_autoclose_keyword"})
            continue

        # Gate 2: unique linked Issue + MultiCA in_review + 0 active runs
        refs = sorted({int(m.group(1)) for m in REFS_RE.finditer(body)})
        if len(refs) != 1:
            results.append({"pr": pr_num, "action": "skip", "reason": f"non_unique_refs:{refs}"})
            continue
        gh_num = refs[0]
        gh_iss = gh_json(cfg.repo, ["issue", "view", str(gh_num), "--json", "number,state,labels,comments"]) or {}
        iss_labels = {str(l.get("name") or "") for l in gh_iss.get("labels", [])}
        if str(gh_iss.get("state") or "").upper() != "OPEN":
            results.append({"pr": pr_num, "gh_issue": gh_num, "action": "skip", "reason": "issue_not_open"})
            continue
        if cfg.milestone_label in iss_labels or cfg.legacy_label in iss_labels or (iss_labels & set(cfg.protected_labels)):
            results.append({"pr": pr_num, "gh_issue": gh_num, "action": "skip", "reason": "issue_protected_or_done"})
            continue

        primary_mc = select_primary_mc_issue(mc_by_gh.get(gh_num, []))
        if not primary_mc or primary_mc.get("status") != "in_review":
            results.append({"pr": pr_num, "gh_issue": gh_num, "action": "skip", "reason": "multica_not_in_review"})
            continue
        active_runs = unwrap_list(multica_json(["issue", "runs", primary_mc["id"], "--active"], workspace_id=cfg.workspace_id), "runs", "items")
        if active_runs:
            results.append({"pr": pr_num, "gh_issue": gh_num, "action": "skip", "reason": "active_multica_run"})
            continue

        # Gate 3: Dual-Trust Verifier PASS verification
        mc_comments = unwrap_list(multica_json(["issue", "comment", "list", primary_mc["id"]], workspace_id=cfg.workspace_id), "comments", "items")
        pass_ok, pass_reason = verify_dual_verifier_pass(
            pr.get("comments", []),
            gh_iss.get("comments", []),
            mc_comments,
            verifier_agent_id=verifier["id"],
            pr_number=pr_num,
            head_sha=head_sha,
            cfg=cfg,
        )
        if not pass_ok:
            results.append({"pr": pr_num, "gh_issue": gh_num, "action": "skip", "reason": pass_reason})
            continue

        lbl_ok, sync_reviewing_label, lbl_reason = resolve_reviewing_label_state(iss_labels)
        if not lbl_ok:
            results.append({"pr": pr_num, "gh_issue": gh_num, "action": "skip", "reason": lbl_reason})
            continue

        # Fetch full paginated changed_files (needed for Gate 4 migration check + Gate 6 + Gate 7)
        try:
            changed_files = list_pr_files_verified(cfg.repo, pr_num, pr.get("changedFiles"))
        except Exception as exc:
            results.append({"pr": pr_num, "gh_issue": gh_num, "action": "skip", "reason": f"files_fetch_failed:{exc}"})
            continue

        # Gate 4 (BEFORE human_approval!): DIRTY or stale migration behind new main migration -> degrade to Worker
        merge_state = str(pr.get("mergeStateStatus") or "").upper()
        mergeable = str(pr.get("mergeable") or "").upper()
        migration_stale = (
            merge_state == "BEHIND"
            and cfg.touches_migrations(changed_files)
            and _main_added_migration_since_base(cfg, base_sha)
        )
        if merge_state == "DIRTY" or mergeable == "CONFLICTING" or migration_stale:
            prior_fails = _consecutive_automerge_failures(mc_comments)
            results.append({
                "pr": pr_num,
                "gh_issue": gh_num,
                "mc_id": primary_mc["id"],
                "head_sha": head_sha,
                "action": "degrade_block" if prior_fails + 1 >= 2 else "degrade_rework",
                "reason": "migration_behind_new_main_migration" if migration_stale else f"dirty:{merge_state}",
                "sync_reviewing_label": sync_reviewing_label,
            })
            continue

        if merge_state == "UNKNOWN" or mergeable == "UNKNOWN":
            results.append({"pr": pr_num, "gh_issue": gh_num, "action": "skip", "reason": "merge_state_unknown"})
            continue

        # Gate 5: CI pr-gate COMPLETED+SUCCESS and zero failing/pending checks
        ci_ok, ci_reason = evaluate_pr_gate_checks(pr.get("statusCheckRollup"), cfg)
        if not ci_ok:
            results.append({"pr": pr_num, "gh_issue": gh_num, "action": "skip", "reason": ci_reason})
            continue

        # Gate 6: Sensitive path or require-human-merge -> human merges directly in GitHub UI (NO comment override!)
        pr_labels = {str(l.get("name") or "") for l in pr.get("labels", [])}
        sensitive_hits = cfg.matches_human_approval(changed_files)
        if sensitive_hits or cfg.human_merge_override_label in (iss_labels | pr_labels):
            priority = cfg.priority_human_merge_label in (iss_labels | pr_labels)
            results.append({
                "pr": pr_num,
                "gh_issue": gh_num,
                "head_sha": head_sha,
                "url": pr.get("url"),
                "action": "awaiting_human_merge_approval",
                "priority": priority,
                "sensitive_files": sensitive_hits[:10],
                "sync_reviewing_label": sync_reviewing_label,
            })
            continue

        # Gate 7: Mobile UI WIP Debt Cap (exempt if current Issue is already inside the debt set!)
        if cfg.touches_mobile_ui(changed_files):
            if gh_num not in wip_mobile_issues and len(wip_mobile_issues) >= cfg.mobile_ui_max_unverified:
                results.append({
                    "pr": pr_num,
                    "gh_issue": gh_num,
                    "head_sha": head_sha,
                    "url": pr.get("url"),
                    "action": "mobile_uat_wip_cap_reached",
                    "wip_issues": sorted(wip_mobile_issues),
                    "sync_reviewing_label": sync_reviewing_label,
                })
                continue

        # Gate 8: Ready to merge
        results.append({
            "pr": pr_num,
            "gh_issue": gh_num,
            "mc_id": primary_mc["id"],
            "head_sha": head_sha,
            "touches_mobile_ui": cfg.touches_mobile_ui(changed_files),
            "action": "merge",
            "sync_reviewing_label": sync_reviewing_label,
        })

    return {
        "timestamp": to_iso(utc_now()),
        "repo": cfg.repo,
        "workspace_id": cfg.workspace_id,
        "wip_mobile_issues": sorted(wip_mobile_issues),
        "results": results,
    }


def apply_automerge(cfg: AutopilotConfig, *, dry_run: bool = False) -> dict[str, Any]:
    lock_path = cfg.state_file("automerge.lock")
    state_path = cfg.state_file("automerge.json")
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    with lock_path.open("w", encoding="utf-8") as lf:
        try:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"skipped": True, "reason": "automerge_lock_busy"}

        state = _load_state(state_path)
        plan = plan_automerge(cfg, state)
        executed: list[dict[str, Any]] = []
        ws = cfg.workspace_id

        for item in plan["results"]:
            act = item["action"]
            if not dry_run and item.get("sync_reviewing_label") and act in {
                "awaiting_human_merge_approval",
                "mobile_uat_wip_cap_reached",
                "merge",
            }:
                gh_cmd(
                    cfg.repo,
                    ["issue", "edit", str(item["gh_issue"]), "--remove-label", "task-agent-doing", "--add-label", "task-reviewing"],
                )
            if act == "awaiting_human_merge_approval":
                if not dry_run:
                    _emit_lark_event(
                        cfg,
                        f"human-merge-{item['pr']}-{item['head_sha'][:8]}",
                        {
                            "event_type": "awaiting_human_merge_approval",
                            "pr_number": item["pr"],
                            "issue_number": item["gh_issue"],
                            "priority": item.get("priority", False),
                            "url": item.get("url") or "",
                            "sensitive_files": item.get("sensitive_files", []),
                        },
                    )
                continue
            if act == "mobile_uat_wip_cap_reached":
                if not dry_run:
                    _emit_lark_event(
                        cfg,
                        f"mobile-wip-cap-{item['pr']}-{item['head_sha'][:8]}",
                        {
                            "event_type": "mobile_uat_wip_cap_reached",
                            "pr_number": item["pr"],
                            "issue_number": item["gh_issue"],
                            "wip_issues": item.get("wip_issues", []),
                            "url": item.get("url") or "",
                        },
                    )
                continue
            if act in {"degrade_rework", "degrade_block"}:
                if dry_run:
                    executed.append({"dry_run": True, **item})
                    continue
                msg = (
                    f"AUTO_MERGE_BLOCKED: PR #{item['pr']} ({item['head_sha'][:8]}) 无法自动合并"
                    f"（原因：`{item['reason']}`）。请基于最新 `origin/{cfg.base_branch}` rebase"
                    "（如含迁移冲突请重排迁移序号）后重新推送并走 Verifier 审验。"
                )
                gh_cmd(cfg.repo, ["pr", "comment", str(item["pr"]), "--body", msg])
                gh_cmd(cfg.repo, ["issue", "comment", str(item["gh_issue"]), "--body", msg])
                multica_cmd(["issue", "comment", "add", item["mc_id"], "--content", msg], workspace_id=ws)
                if act == "degrade_block":
                    remove_lbl = "task-agent-doing" if item.get("sync_reviewing_label") else "task-reviewing"
                    gh_cmd(cfg.repo, ["issue", "edit", str(item["gh_issue"]), "--remove-label", remove_lbl, "--add-label", "task-blocked"])
                    multica_cmd(["issue", "update", item["mc_id"], "--status", "blocked"], workspace_id=ws)
                else:
                    if not item.get("sync_reviewing_label"):
                        gh_cmd(cfg.repo, ["issue", "edit", str(item["gh_issue"]), "--remove-label", "task-reviewing", "--add-label", "task-agent-doing"])
                    multica_cmd(["issue", "update", item["mc_id"], "--status", "in_progress"], workspace_id=ws)
                executed.append(item)
                continue
            if act != "merge":
                continue

            if dry_run:
                executed.append({"dry_run": True, **item})
                continue

            merge_proc = gh_cmd(
                cfg.repo,
                ["pr", "merge", str(item["pr"]), "--merge", "--match-head-commit", item["head_sha"]],
            )
            if merge_proc.returncode != 0:
                err_txt = merge_proc.stderr.strip() or merge_proc.stdout.strip()
                if TRANSIENT_ERR_RE.search(err_txt):
                    executed.append({"pr": item["pr"], "action": "transient_merge_retry", "error": err_txt[:200]})
                    continue
                msg = f"AUTO_MERGE_BLOCKED: `gh pr merge` 失败（{err_txt[:200]}），退回 Worker 处理。"
                gh_cmd(cfg.repo, ["pr", "comment", str(item["pr"]), "--body", msg])
                gh_cmd(cfg.repo, ["issue", "comment", str(item["gh_issue"]), "--body", msg])
                multica_cmd(["issue", "comment", "add", item["mc_id"], "--content", msg], workspace_id=ws)
                gh_cmd(cfg.repo, ["issue", "edit", str(item["gh_issue"]), "--remove-label", "task-reviewing", "--add-label", "task-agent-doing"])
                multica_cmd(["issue", "update", item["mc_id"], "--status", "in_progress"], workspace_id=ws)
                executed.append({"pr": item["pr"], "action": "merge_failed_rework", "error": err_txt[:200]})
                continue

            gh_cmd(cfg.repo, ["pr", "comment", str(item["pr"]), "--body", f"AUTO_MERGE: done (sha={item['head_sha']}, mode=merge)"])
            gh_cmd(
                cfg.repo,
                ["issue", "comment", str(item["gh_issue"]), "--body",
                 f"AUTO_MERGE_INDEX: PR #{item['pr']} merged into `{cfg.base_branch}` at `{item['head_sha']}` (Tier 2 human UAT pending)."],
            )
            if item["pr"] not in state["pending_dispatch_prs"]:
                state["pending_dispatch_prs"].append(item["pr"])
            save_json_atomic(state_path, state)
            executed.append({"pr": item["pr"], "gh_issue": item["gh_issue"], "action": "merged"})

        # Drain pending downstream dependency unlocks via dispatch apply (never drop if busy!)
        if not dry_run and state["pending_dispatch_prs"]:
            try:
                disp = apply_dispatch(cfg, dry_run=False)
                if not disp.get("skipped"):
                    state["pending_dispatch_prs"] = []
                    save_json_atomic(state_path, state)
            except Exception as exc:
                plan["dispatch_refresh_error"] = str(exc)

        if not dry_run:
            save_json_atomic(state_path, state)
        plan["executed"] = executed
        return plan


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["plan", "apply"])
    parser.add_argument("--config", required=True)
    parser.add_argument("--workspace-id", default=None)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--json", action="store_true")
    a = parser.parse_args(argv)
    cfg = AutopilotConfig.load(a.config, workspace_id_override=a.workspace_id)
    if a.mode == "plan":
        res = plan_automerge(cfg, _load_state(cfg.state_file("automerge.json")))
    else:
        res = apply_automerge(cfg, dry_run=a.dry_run)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
