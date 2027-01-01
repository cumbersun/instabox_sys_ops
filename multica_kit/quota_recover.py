#!/usr/bin/env python3
"""Host-level multi-workspace 0-token 5h quota recovery watcher with global per-provider canary pacing."""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import json
import pathlib
import re
from typing import Any

from .common import (
    ACTIVE_RUN_STATUSES,
    daemon_status,
    extract_gh_issue_number,
    gh_api_paginate_list,
    gh_cmd,
    has_verifier_pass_since_last_handover,
    is_quota_failure,
    list_all_project_issues,
    multica_cmd,
    multica_json,
    parse_iso,
    resolve_agent_by_name,
    resolve_project_id,
    save_json_atomic,
    to_iso,
    unwrap_list,
    utc_now,
)
from .config import AutopilotConfig

RESET_IN_RE = re.compile(r"(?:resets?\s+in|try\s+again\s+in)\s+(?:(\d+)\s*h(?:ours?)?)?\s*(?:(\d+)\s*m(?:in(?:utes?)?)?)?", re.I)
MAX_WAIT_HOURS = 6.0


def _compute_next_retry(err_text: str, attempts: int, now: dt.datetime) -> dt.datetime:
    m = RESET_IN_RE.search(err_text or "")
    if m and (m.group(1) or m.group(2)):
        hours = int(m.group(1) or 0)
        mins = int(m.group(2) or 0)
        return now + dt.timedelta(hours=hours, minutes=mins + 2)
    backoff_min = 30 if attempts <= 0 else 60
    return now + dt.timedelta(minutes=backoff_min)


def _emit_event(cfg: AutopilotConfig, event_id: str, payload: dict[str, Any]) -> None:
    d = cfg.lark_event_dir()
    d.mkdir(parents=True, exist_ok=True)
    if (d / f"{event_id}.json").exists() or (d / "sent" / f"{event_id}.json").exists():
        return
    save_json_atomic(d / f"{event_id}.json", {"event_id": event_id, "occurred_at": to_iso(utc_now()), **payload})


def run_recovery(configs: list[AutopilotConfig], *, dry_run: bool = False) -> dict[str, Any]:
    state_dir = configs[0].state_dir
    lock_path = state_dir / "multica-provider-canary.lock"
    state_path = state_dir / "multica-quota-recover-global.json"
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    with lock_path.open("w", encoding="utf-8") as lf:
        try:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"skipped": True, "reason": "quota_recover_lock_busy"}

        st = daemon_status()
        daemon_active = int(st.get("active_task_count") or 0)
        daemon_max = min(c.daemon_max for c in configs)
        now = utc_now()

        state: dict[str, Any] = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {"issues": {}, "provider_last_canary": {}}
        state.setdefault("issues", {})
        state.setdefault("provider_last_canary", {})

        # Cross-workspace candidate scan + batched sync-closed (zero N+1)
        ready_by_provider: dict[str, list[dict[str, Any]]] = {}
        escalated: list[dict[str, Any]] = []
        synced_closed = 0

        for cfg in configs:
            ws = cfg.workspace_id
            project_id = resolve_project_id(cfg)
            verifier = resolve_agent_by_name(cfg, cfg.verifier_agent)
            runtimes = unwrap_list(multica_json(["runtime", "list"], workspace_id=ws), "runtimes", "items")
            provider_by_rt = {str(r.get("id")): str(r.get("provider") or "unknown") for r in runtimes}

            open_mc = list_all_project_issues(cfg, project_id, include_closed=False)
            closed_gh = gh_api_paginate_list(f"repos/{cfg.repo}/issues?state=closed&per_page=100")
            closed_nums = {int(i["number"]): i for i in closed_gh if "pull_request" not in i}

            for mc in open_mc:
                mc_id = str(mc["id"])
                gh_n = extract_gh_issue_number(mc)
                if gh_n is not None and gh_n in closed_nums:
                    if not dry_run:
                        target = "cancelled" if str(closed_nums[gh_n].get("state_reason") or "").lower() == "not_planned" else "done"
                        multica_cmd(["issue", "update", mc_id, "--status", target], workspace_id=ws)
                    synced_closed += 1
                    state["issues"].pop(mc_id, None)
                    continue

                if mc.get("status") not in {"in_progress", "in_review"}:
                    state["issues"].pop(mc_id, None)
                    continue

                active = unwrap_list(multica_json(["issue", "runs", mc_id, "--active"], workspace_id=ws), "runs", "items")
                if active:
                    continue
                if mc.get("status") == "in_review":
                    mc_comments = unwrap_list(multica_json(["issue", "comment", "list", mc_id], workspace_id=ws), "comments", "items")
                    if has_verifier_pass_since_last_handover(mc_comments, verifier_agent_id=verifier["id"]):
                        state["issues"].pop(mc_id, None)
                        continue

                runs = unwrap_list(multica_json(["issue", "runs", mc_id], workspace_id=ws), "runs", "items")
                if not runs or not is_quota_failure(runs[0]):
                    state["issues"].pop(mc_id, None)
                    continue

                latest = runs[0]
                run_id = str(latest["id"])
                provider = provider_by_rt.get(str(latest.get("runtime_id") or ""), "unknown")
                rec = state["issues"].get(mc_id)
                if not rec or rec.get("run_id") != run_id:
                    rec = {
                        "mc_id": mc_id,
                        "gh_issue": gh_n,
                        "repo": cfg.repo,
                        "run_id": run_id,
                        "provider": provider,
                        "first_seen_at": to_iso(now),
                        "attempts": 0,
                        "next_retry_at": to_iso(_compute_next_retry(str(latest.get("error") or ""), 0, now)),
                    }
                    state["issues"][mc_id] = rec
                    if not dry_run:
                        _emit_event(cfg, f"quota-wait-{run_id[:8]}", {
                            "event_type": "quota_wait",
                            "issue_number": gh_n,
                            "provider": provider,
                            "run_id": run_id[:8],
                            "next_retry_at": rec["next_retry_at"],
                        })

                first_seen = parse_iso(rec["first_seen_at"]) or now
                if (now - first_seen).total_seconds() >= MAX_WAIT_HOURS * 3600:
                    escalated.append({"cfg": cfg, "mc_id": mc_id, "gh_issue": gh_n, "rec": rec})
                    continue

                next_retry = parse_iso(rec["next_retry_at"]) or now
                if now >= next_retry:
                    ready_by_provider.setdefault(provider, []).append({"cfg": cfg, "issue": mc, "rec": rec})

        # Escalate >6h waits
        for item in escalated:
            cfg = item["cfg"]
            mc_id = item["mc_id"]
            gh_n = item["gh_issue"]
            if not dry_run:
                multica_cmd(["issue", "update", mc_id, "--status", "blocked"], workspace_id=cfg.workspace_id)
                if gh_n is not None:
                    gh_cmd(cfg.repo, ["issue", "edit", str(gh_n), "--remove-label", "task-agent-doing", "--add-label", "task-blocked"])
                _emit_event(cfg, f"quota-escalated-{item['rec']['run_id'][:8]}", {
                    "event_type": "quota_escalated",
                    "issue_number": gh_n,
                    "provider": item["rec"]["provider"],
                    "first_seen_at": item["rec"]["first_seen_at"],
                    "max_wait_hours": MAX_WAIT_HOURS,
                })
            state["issues"].pop(mc_id, None)

        # Global 1-canary per Provider across ALL workspaces (fixes ShipHelm L447 stale `iid` bug!)
        resumed: list[dict[str, Any]] = []
        slots_left = max(0, daemon_max - daemon_active)
        for provider, candidates in sorted(ready_by_provider.items()):
            if slots_left <= 0:
                break
            candidates.sort(key=lambda x: str(x["rec"]["first_seen_at"]))
            chosen = candidates[0]
            cfg = chosen["cfg"]
            issue_id = str(chosen["issue"]["id"])
            rec = chosen["rec"]
            if not dry_run:
                multica_cmd(["issue", "rerun-task", rec["run_id"]], workspace_id=cfg.workspace_id)
                rec["attempts"] = int(rec.get("attempts", 0)) + 1
                rec["next_retry_at"] = to_iso(_compute_next_retry("", rec["attempts"], now))
                state["provider_last_canary"][provider] = to_iso(now)
                _emit_event(cfg, f"quota-resume-{rec['run_id'][:8]}-{rec['attempts']}", {
                    "event_type": "quota_resume_started",
                    "issue_number": rec["gh_issue"],
                    "provider": provider,
                    "run_id": rec["run_id"][:8],
                })
            slots_left -= 1
            resumed.append({"repo": cfg.repo, "mc_id": issue_id, "run_id": rec["run_id"], "provider": provider})

        if not dry_run:
            save_json_atomic(state_path, state)
        return {
            "timestamp": to_iso(now),
            "daemon_active_tasks": daemon_active,
            "synced_closed": synced_closed,
            "resumed": resumed,
            "escalated_count": len(escalated),
            "waiting_count": len(state["issues"]),
        }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", action="append", required=True, help="Path to autopilot.json (repeatable)")
    parser.add_argument("--dry-run", action="store_true")
    a = parser.parse_args(argv)
    cfgs = [AutopilotConfig.load(p) for p in a.config]
    res = run_recovery(cfgs, dry_run=a.dry_run)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
