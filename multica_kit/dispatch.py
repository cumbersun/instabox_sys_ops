#!/usr/bin/env python3
"""Config-driven 0-token MultiCA Dispatcher (plan + idempotent apply)."""

from __future__ import annotations

import argparse
import fcntl
import json
import re
import sys
from typing import Any

from .common import (
    ABNORMAL_RUN_STATUSES,
    ACTIVE_RUN_STATUSES,
    AUTO_MERGE_BLOCKED_RE,
    comment_author_login,
    comment_body,
    comment_ts,
    extract_gh_issue_number,
    gh_api_paginate_list,
    gh_cmd,
    gh_json,
    has_verifier_pass_since_last_handover,
    is_quota_failure,
    list_all_project_issues,
    list_pr_files_verified,
    multica_cmd,
    multica_json,
    ordered_comments,
    parse_iso,
    parse_verifier_card,
    pick_best_pr,
    resolve_agent_by_name,
    resolve_project_id,
    select_primary_mc_issue,
    strip_fenced_code_blocks,
    to_iso,
    unwrap_list,
    utc_now,
    verify_host_daemon_binding,
)
from .config import AutopilotConfig, locks_conflict, normalize_rel_path

PLAN_SPEC_RE = re.compile(r"^\s*PLAN_SPEC_VERSION\s*:\s*(\d+)\b", re.IGNORECASE | re.MULTILINE)
HEADER_KV_RE = re.compile(
    r"^\s*(?:[-*]\s+)?(?:\*\*)?(PLAN_SPEC_VERSION|DEPENDS_ON|DEPENDENCY_GATE|SHARED_LOCKS)(?:\*\*)?\s*[:：]\s*(.*?)\s*$",
    re.IGNORECASE,
)
RECOVERY_ATTEMPT_RE = re.compile(r"DISPATCHER_RECOVERY_ATTEMPT\s*:\s*(\d+)/(\d+)")
NONE_TOKENS = {"none", "无", "n/a", "na"}
VALID_GATES = {"merged", "accepted"}
ISSUE_REF_RE = re.compile(r"#(\d+)")


def extract_latest_plan_spec(
    issue_body: str,
    issue_author: str,
    comments: list[dict[str, Any]],
    cfg: AutopilotConfig,
) -> tuple[int | None, str, str]:
    """Return (version, header_source_text, origin) trusting ONLY plan_spec_owners."""
    best_ver = -1
    best_text = ""
    for c in ordered_comments(comments):
        login = comment_author_login(c)
        if cfg.plan_spec_owners and login not in cfg.plan_spec_owners:
            continue
        raw = strip_fenced_code_blocks(comment_body(c))
        # Must appear before first Markdown heading
        head_block = re.split(r"(?m)^#", raw, maxsplit=1)[0]
        m = PLAN_SPEC_RE.search(head_block)
        if m:
            ver = int(m.group(1))
            if ver >= best_ver:
                best_ver = ver
                best_text = head_block
    if best_ver >= 0:
        return best_ver, best_text, "comment"
    if not cfg.plan_spec_owners or issue_author.lower() in cfg.plan_spec_owners:
        raw = strip_fenced_code_blocks(issue_body or "")
        head_block = re.split(r"(?m)^#", raw, maxsplit=1)[0]
        m = PLAN_SPEC_RE.search(head_block)
        if m:
            return int(m.group(1)), head_block, "body"
    return None, "", "missing"


def parse_plan_headers(header_block: str) -> tuple[dict[str, Any] | None, str]:
    """Fail-Closed parser for minimal 3+1 PLAN_SPEC header (PLAN_SPEC_VERSION, DEPENDS_ON, SHARED_LOCKS, optional DEPENDENCY_GATE)."""
    kv: dict[str, str] = {}
    for line in (header_block or "").splitlines():
        m = HEADER_KV_RE.match(line)
        if m:
            kv[m.group(1).upper()] = m.group(2).strip()

    for req in ("PLAN_SPEC_VERSION", "DEPENDS_ON", "SHARED_LOCKS"):
        if req not in kv or not kv[req]:
            return None, f"missing_{req.lower()}"

    if not kv["PLAN_SPEC_VERSION"].isdigit() or int(kv["PLAN_SPEC_VERSION"]) < 1:
        return None, "invalid_plan_spec_version"

    # DEPENDS_ON
    dep_raw = kv["DEPENDS_ON"]
    if dep_raw.lower() in NONE_TOKENS:
        deps: list[int] = []
    else:
        deps = [int(x) for x in ISSUE_REF_RE.findall(dep_raw)]
        if not deps:
            return None, "invalid_depends_on"

    # DEPENDENCY_GATE (optional, defaults to merged)
    gate = kv.get("DEPENDENCY_GATE", "merged").strip().lower()
    if gate not in VALID_GATES:
        return None, "invalid_dependency_gate"

    # SHARED_LOCKS
    lock_raw = kv["SHARED_LOCKS"]
    if lock_raw.lower() in NONE_TOKENS:
        locks: list[str] = []
    else:
        locks = [normalize_rel_path(tok) for tok in re.split(r"[,，]", lock_raw) if normalize_rel_path(tok)]
        if not locks:
            return None, "invalid_shared_locks"

    return {
        "version": int(kv["PLAN_SPEC_VERSION"]),
        "depends_on": deps,
        "dependency_gate": gate,
        "shared_locks": locks,
    }, "ok"


def detect_cycles(dep_graph: dict[int, list[int]]) -> set[int]:
    visiting: set[int] = set()
    visited: set[int] = set()
    in_cycle: set[int] = set()

    def dfs(node: int, stack: list[int]) -> None:
        visiting.add(node)
        stack.append(node)
        for nxt in dep_graph.get(node, []):
            if nxt in visiting:
                idx = stack.index(nxt)
                in_cycle.update(stack[idx:])
            elif nxt not in visited and nxt in dep_graph:
                dfs(nxt, stack)
        stack.pop()
        visiting.remove(node)
        visited.add(node)

    for n in sorted(dep_graph):
        if n not in visited:
            dfs(n, [])
    return in_cycle


def _legacy_sha_merged_on_main(cfg: AutopilotConfig, issue_comments: list[dict[str, Any]]) -> bool:
    """For legacy-direct-main issues, check if latest trusted VERIFIER_RESULT: PASS SHA is on main."""
    latest_sha: str | None = None
    for c in ordered_comments(issue_comments):
        login = comment_author_login(c)
        if cfg.verifier_github_logins and login not in cfg.verifier_github_logins:
            continue
        card = parse_verifier_card(comment_body(c))
        if card and card["decision"] == "PASS" and card["sha"]:
            latest_sha = card["sha"]
    if not latest_sha:
        return False
    try:
        cmp_data = gh_json(None, ["api", f"repos/{cfg.repo}/compare/{cfg.base_branch}...{latest_sha}"])
        return str((cmp_data or {}).get("status") or "") in {"identical", "behind"}
    except Exception:
        return False


def _evaluate_dependency(
    cfg: AutopilotConfig,
    dep_num: int,
    gate: str,
    prs_by_issue: dict[int, list[dict[str, Any]]],
    issue_cache: dict[int, dict[str, Any]],
) -> tuple[bool, str]:
    if dep_num not in issue_cache:
        issue_cache[dep_num] = gh_json(
            cfg.repo,
            ["issue", "view", str(dep_num), "--json", "number,state,stateReason,labels,comments"],
        ) or {}
    dep = issue_cache[dep_num]
    labels = {str(l.get("name") or "") for l in dep.get("labels", [])}
    state = str(dep.get("state") or "").upper()
    reason = str(dep.get("stateReason") or "").upper()
    is_accepted = (state == "CLOSED" and reason != "NOT_PLANNED") or (cfg.milestone_label in labels)

    if gate == "accepted":
        return (is_accepted, "accepted" if is_accepted else "waiting_accepted")

    # gate == merged
    if is_accepted:
        return True, "accepted"
    linked = prs_by_issue.get(dep_num, [])
    if any(str(p.get("state") or "").upper() == "MERGED" and p.get("baseRefName") == cfg.base_branch for p in linked):
        return True, "pr_merged"
    if cfg.legacy_label in labels and _legacy_sha_merged_on_main(cfg, dep.get("comments", [])):
        return True, "legacy_sha_on_main"
    return False, "waiting_merged"


def _locks_overlap_any(candidate_locks: list[str], active_locks: set[str]) -> list[str]:
    hits: list[str] = []
    for cl in candidate_locks:
        for al in active_locks:
            if locks_conflict(cl, al):
                hits.append(f"{cl} <-> {al}")
    return hits


def _build_dynamic_description(cfg: AutopilotConfig, gh_issue: dict[str, Any], plan_version: int) -> str:
    num = gh_issue["number"]
    url = gh_issue.get("html_url") or gh_issue.get("url") or f"https://github.com/{cfg.repo}/issues/{num}"
    body = str(gh_issue.get("body") or "").strip()
    return (
        f"GitHub Issue: {url}\n"
        f"DISPATCH_AUDIT: repo={cfg.repo} issue=#{num} plan_spec_version={plan_version}\n\n"
        f"{body}\n"
    )


def plan_dispatch(cfg: AutopilotConfig) -> dict[str, Any]:
    daemon = verify_host_daemon_binding(cfg)
    daemon_active = int(daemon.get("active_task_count") or 0)
    project_id = resolve_project_id(cfg)
    worker = resolve_agent_by_name(cfg, cfg.worker_agent)
    verifier = resolve_agent_by_name(cfg, cfg.verifier_agent)

    mc_issues = list_all_project_issues(cfg, project_id, include_closed=True)
    mc_by_gh: dict[int, list[dict[str, Any]]] = {}
    for mc in mc_issues:
        gh_n = extract_gh_issue_number(mc)
        if gh_n is not None:
            mc_by_gh.setdefault(gh_n, []).append(mc)

    # Active runs per agent (workspace-scoped)
    worker_tasks = unwrap_list(multica_json(["agent", "tasks", worker["id"]], workspace_id=cfg.workspace_id), "tasks", "items")
    active_worker_runs = sum(1 for t in worker_tasks if str(t.get("status") or "").lower() in ACTIVE_RUN_STATUSES)
    free_worker_slots = max(0, min(cfg.worker_max - active_worker_runs, cfg.daemon_max - daemon_active))

    # Full paginated GitHub open PRs + recent merged PRs
    open_prs = gh_api_paginate_list(f"repos/{cfg.repo}/pulls?state=open&base={cfg.base_branch}&per_page=100")
    closed_prs_raw = gh_json(
        cfg.repo,
        ["pr", "list", "--state", "merged", "--base", cfg.base_branch, "--limit", "200",
         "--json", "number,state,baseRefName,headRefName,headRefOid,body,mergedAt,updatedAt,changedFiles"],
    ) or []
    all_prs: list[dict[str, Any]] = []
    for op in open_prs:
        all_prs.append({
            "number": op["number"],
            "state": "OPEN",
            "baseRefName": (op.get("base") or {}).get("ref"),
            "headRefName": (op.get("head") or {}).get("ref"),
            "headRefOid": (op.get("head") or {}).get("sha"),
            "body": op.get("body") or "",
            "updatedAt": op.get("updated_at") or "",
            "changedFiles": op.get("changed_files"),
        })
    all_prs.extend(closed_prs_raw)

    prs_by_issue: dict[int, list[dict[str, Any]]] = {}
    for pr in all_prs:
        for m in re.finditer(r"(?:Refs?|Closes?|Fixes?|Resolves?|GH)\s*#(\d+)(?!\d)", str(pr.get("body") or ""), re.I):
            prs_by_issue.setdefault(int(m.group(1)), []).append(pr)

    # Collect active SHARED_LOCKS: hold across in_progress AND in_review (with OPEN PR)
    # UNION actual changed files of all OPEN PRs matching configured shared_locks!
    active_locks: set[str] = set()
    for op in open_prs:
        try:
            files = list_pr_files_verified(cfg.repo, int(op["number"]), op.get("changed_files"))
            for f in files:
                canon = cfg.canonical_lock_for_path(f)
                if canon:
                    active_locks.add(canon)
        except Exception:
            pass

    issue_cache: dict[int, dict[str, Any]] = {}
    recoveries: list[dict[str, Any]] = []
    label_syncs: list[dict[str, Any]] = []

    for gh_n, linked_mcs in mc_by_gh.items():
        primary = select_primary_mc_issue(linked_mcs)
        if not primary:
            continue
        status = str(primary.get("status") or "")
        if status not in {"in_progress", "in_review"}:
            continue

        # Hold declared PLAN_SPEC locks while in_progress OR while in_review with an OPEN PR
        has_open_linked_pr = any(str(p.get("state") or "").upper() == "OPEN" for p in prs_by_issue.get(gh_n, []))
        if status == "in_progress" or (status == "in_review" and has_open_linked_pr):
            try:
                gh_det = gh_json(cfg.repo, ["issue", "view", str(gh_n), "--json", "number,body,author,labels,comments"]) or {}
                issue_cache[gh_n] = gh_det
                _, hdr, _ = extract_latest_plan_spec(
                    str(gh_det.get("body") or ""),
                    comment_author_login(gh_det),
                    gh_det.get("comments", []),
                    cfg,
                )
                parsed, _ = parse_plan_headers(hdr)
                if parsed:
                    active_locks.update(parsed["shared_locks"])
            except Exception:
                pass

        # Orphan run recovery check & PASS label sync
        active_runs = unwrap_list(multica_json(["issue", "runs", primary["id"], "--active"], workspace_id=cfg.workspace_id), "runs", "items")
        if active_runs:
            continue
        mc_comments = unwrap_list(multica_json(["issue", "comment", "list", primary["id"]], workspace_id=cfg.workspace_id), "comments", "items")
        if status == "in_review" and has_verifier_pass_since_last_handover(mc_comments, verifier_agent_id=verifier["id"]):
            # Ensure GitHub label synced to task-reviewing
            gh_det = issue_cache.get(gh_n) or (gh_json(cfg.repo, ["issue", "view", str(gh_n), "--json", "number,labels"]) or {})
            labels = {str(l.get("name") or "") for l in gh_det.get("labels", [])}
            if "task-reviewing" not in labels and cfg.milestone_label not in labels:
                label_syncs.append({"gh_issue": gh_n, "mc_id": primary["id"], "action": "sync_task_reviewing"})
            continue

        runs = unwrap_list(multica_json(["issue", "runs", primary["id"]], workspace_id=cfg.workspace_id), "runs", "items")
        if not runs:
            continue
        latest = runs[0]
        if is_quota_failure(latest):
            recoveries.append({"gh_issue": gh_n, "mc_id": primary["id"], "action": "defer_quota_recover", "run_id": latest.get("id")})
            continue
        if str(latest.get("status") or "").lower() in ABNORMAL_RUN_STATUSES:
            prior_recoveries = sum(1 for c in mc_comments if RECOVERY_ATTEMPT_RE.search(comment_body(c)))
            if prior_recoveries < 1:
                recoveries.append({
                    "gh_issue": gh_n,
                    "mc_id": primary["id"],
                    "action": "rerun_once",
                    "run_id": latest.get("id"),
                })
            else:
                recoveries.append({
                    "gh_issue": gh_n,
                    "mc_id": primary["id"],
                    "action": "escalate_failed",
                    "run_id": latest.get("id"),
                })

    # Paginated open GitHub issues with label task-todo
    todo_issues_raw = gh_api_paginate_list(f"repos/{cfg.repo}/issues?state=open&labels=task-todo&per_page=100")
    todo_issues = [i for i in todo_issues_raw if "pull_request" not in i]
    todo_issues.sort(key=lambda i: int(i["number"]))

    parsed_candidates: dict[int, dict[str, Any]] = {}
    decisions: list[dict[str, Any]] = []
    dep_graph: dict[int, list[int]] = {}

    for raw_iss in todo_issues:
        num = int(raw_iss["number"])
        labels = {str(l.get("name") or "") for l in raw_iss.get("labels", [])}
        if labels & set(cfg.protected_labels):
            decisions.append({"gh_issue": num, "decision": "skip_protected_label"})
            continue
        if cfg.legacy_label in labels:
            decisions.append({"gh_issue": num, "decision": "skip_legacy"})
            continue

        existing = select_primary_mc_issue(mc_by_gh.get(num, []))
        if existing and existing.get("status") in {"blocked", "done", "in_progress", "in_review"}:
            decisions.append({"gh_issue": num, "decision": f"conflict_existing_{existing['status']}", "mc_id": existing["id"]})
            continue

        # Full non-truncated detail read
        full = gh_json(cfg.repo, ["issue", "view", str(num), "--json", "number,title,url,body,author,labels,comments"]) or {}
        issue_cache[num] = full
        ver, hdr, origin = extract_latest_plan_spec(
            str(full.get("body") or ""),
            comment_author_login(full),
            full.get("comments", []),
            cfg,
        )
        if ver is None:
            decisions.append({"gh_issue": num, "decision": "hold_missing_header", "reason": "no_trusted_plan_spec"})
            continue
        parsed, reason = parse_plan_headers(hdr)
        if not parsed:
            decisions.append({"gh_issue": num, "decision": "hold_missing_header", "reason": reason})
            continue

        parsed_candidates[num] = {
            "issue": full,
            "meta": parsed,
            "origin": origin,
            "existing_todo_mc": existing if (existing and existing.get("status") == "todo") else None,
        }
        dep_graph[num] = parsed["depends_on"]

    cycles = detect_cycles(dep_graph)
    dispatches: list[dict[str, Any]] = []
    remaining_slots = free_worker_slots
    projected_locks = set(active_locks)

    for num in sorted(parsed_candidates):
        cand = parsed_candidates[num]
        meta = cand["meta"]
        if num in cycles:
            decisions.append({"gh_issue": num, "decision": "cycle_detected"})
            continue

        unmet: list[str] = []
        for dep_num in meta["depends_on"]:
            ok, dep_reason = _evaluate_dependency(cfg, dep_num, meta["dependency_gate"], prs_by_issue, issue_cache)
            if not ok:
                unmet.append(f"#{dep_num}({dep_reason})")
        if unmet:
            decisions.append({"gh_issue": num, "decision": "waiting_deps", "unmet": unmet})
            continue

        lock_hits = _locks_overlap_any(meta["shared_locks"], projected_locks)
        if lock_hits:
            decisions.append({"gh_issue": num, "decision": "defer_shared_lock", "conflicts": lock_hits})
            continue

        if remaining_slots <= 0:
            decisions.append({"gh_issue": num, "decision": "defer_no_slots"})
            continue

        remaining_slots -= 1
        projected_locks.update(meta["shared_locks"])
        dispatches.append({
            "gh_issue": num,
            "title": f"[GH #{num}] {cand['issue'].get('title') or ''}",
            "plan_spec_version": meta["version"],
            "existing_todo_id": cand["existing_todo_mc"]["id"] if cand["existing_todo_mc"] else None,
            "shared_locks": meta["shared_locks"],
            "issue": cand["issue"],
        })
        decisions.append({"gh_issue": num, "decision": "dispatch"})

    return {
        "timestamp": to_iso(utc_now()),
        "repo": cfg.repo,
        "workspace_id": cfg.workspace_id,
        "project_id": project_id,
        "daemon_active_tasks": daemon_active,
        "active_worker_runs": active_worker_runs,
        "free_worker_slots": free_worker_slots,
        "active_locks": sorted(active_locks),
        "recoveries": recoveries,
        "label_syncs": label_syncs,
        "dispatches": [
            {k: v for k, v in d.items() if k != "issue"} for d in dispatches
        ],
        "decisions": decisions,
        "_dispatches_full": dispatches,
    }


def apply_dispatch(cfg: AutopilotConfig, *, dry_run: bool = False) -> dict[str, Any]:
    lock_path = cfg.state_file("dispatch.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("w", encoding="utf-8") as lf:
        try:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"skipped": True, "reason": "dispatch_lock_busy"}

        plan = plan_dispatch(cfg)
        executed: list[dict[str, Any]] = []
        ws = cfg.workspace_id
        project_id = plan["project_id"]

        for ls in plan["label_syncs"]:
            if dry_run:
                executed.append({"dry_run": True, **ls})
                continue
            gh_cmd(cfg.repo, ["issue", "edit", str(ls["gh_issue"]), "--remove-label", "task-agent-doing", "--add-label", "task-reviewing"])
            executed.append(ls)

        for rec in plan["recoveries"]:
            if rec["action"] == "defer_quota_recover":
                continue
            if dry_run:
                executed.append({"dry_run": True, **rec})
                continue
            if rec["action"] == "rerun_once":
                multica_cmd(
                    ["issue", "comment", "add", rec["mc_id"], "--content", "DISPATCHER_RECOVERY_ATTEMPT: 1/1\nAuto-recovering abnormal run."],
                    workspace_id=ws,
                )
                multica_cmd(["issue", "rerun-task", str(rec["run_id"])], workspace_id=ws)
            elif rec["action"] == "escalate_failed":
                multica_cmd(["issue", "update", rec["mc_id"], "--status", "blocked"], workspace_id=ws)
                gh_cmd(cfg.repo, ["issue", "edit", str(rec["gh_issue"]), "--remove-label", "task-agent-doing", "--add-label", "task-failed"])
            executed.append(rec)

        for item in plan["_dispatches_full"]:
            num = item["gh_issue"]
            if dry_run:
                executed.append({"dry_run": True, "action": "dispatch", "gh_issue": num, "title": item["title"]})
                continue
            # Step 1: Create or reuse MultiCA todo (--no-start)
            mc_id = item["existing_todo_id"]
            if not mc_id:
                desc = _build_dynamic_description(cfg, item["issue"], item["plan_spec_version"])
                created = multica_json(
                    [
                        "issue", "create",
                        "--project", project_id,
                        "--title", item["title"],
                        "--description", desc,
                        "--status", "todo",
                        "--no-start",
                    ],
                    workspace_id=ws,
                )
                mc_id = str(created["id"])
            # Step 2: Mutually-exclusive GitHub label switch task-todo -> task-agent-doing (abort on failure!)
            lbl_proc = gh_cmd(
                cfg.repo,
                ["issue", "edit", str(num), "--remove-label", "task-todo", "--add-label", "task-agent-doing"],
            )
            if lbl_proc.returncode != 0:
                raise RuntimeError(f"Failed switching GitHub label for #{num}: {lbl_proc.stderr.strip()}")
            # Step 3: Transition MultiCA to in_progress to trigger Worker workflow
            multica_cmd(["issue", "update", mc_id, "--status", "in_progress"], workspace_id=ws)
            executed.append({"action": "dispatched", "gh_issue": num, "mc_id": mc_id})

        plan.pop("_dispatches_full", None)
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
        res = plan_dispatch(cfg)
        res.pop("_dispatches_full", None)
    else:
        res = apply_dispatch(cfg, dry_run=a.dry_run)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
