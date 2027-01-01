"""Unified CLI wrappers, MultiCA 36-char UUID enforcement, pagination, and shared parsers."""

from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import re
import subprocess
from typing import Any

from .config import AutopilotConfig, validate_uuid

GLOBAL_MULTICA_SUBCOMMANDS = {"daemon", "workspace", "version", "login", "auth", "setup", "update"}

ACTIVE_RUN_STATUSES = {"queued", "dispatched", "running", "waiting_local_directory"}
ABNORMAL_RUN_STATUSES = {"failed", "timed_out", "cancelled", "error", "lost"}
QUOTA_REASON = "agent_error.provider_capacity_or_rate_limit"
QUOTA_ERROR_RE = re.compile(
    r"(rate[\s_-]?limit|usage[\s_-]?limit|quota|too many requests|\b429\b|"
    r"resource_exhausted|capacity|resets?\s+(?:at|in)|try again in)",
    re.IGNORECASE,
)

GH_ISSUE_NUM_RE = re.compile(r"(?:\[GH\s*#(\d+)\]|/issues/(\d+)(?!\d))", re.IGNORECASE)
VERIFIER_DECISION_LINE_RE = re.compile(
    r"^\s*(?:\*\*)?VERIFIER_RESULT\s*:\s*(PASS|REJECT|BLOCKED)\b",
    re.IGNORECASE | re.MULTILINE,
)
VERIFIER_PR_RE = re.compile(
    r"^\s*(?:\*\*)?VERIFIER_PR\s*:\s*#?(\d+)(?![0-9A-Za-z_-])",
    re.IGNORECASE | re.MULTILINE,
)
VERIFIER_SHA_RE = re.compile(
    r"^\s*(?:\*\*)?VERIFIER_SHA\s*:\s*([0-9A-Fa-f]{40})(?![0-9A-Za-z_-])",
    re.IGNORECASE | re.MULTILINE,
)
VERIFIER_ISSUE_RE = re.compile(
    r"^\s*(?:\*\*)?VERIFIER_ISSUE\s*:\s*#?(\d+)(?![0-9A-Za-z_-])",
    re.IGNORECASE | re.MULTILINE,
)
HUMAN_UAT_REJECT_RE = re.compile(r"^\s*(?:\*\*)?HUMAN_UAT_REJECT\s*:", re.IGNORECASE | re.MULTILINE)
AUTO_MERGE_BLOCKED_RE = re.compile(r"^\s*(?:\*\*)?AUTO_MERGE_BLOCKED\b", re.IGNORECASE | re.MULTILINE)
AUTO_CLOSE_RE = re.compile(
    r"\b(?:closes?|closed|fixes?|fixed|resolves?|resolved)\s*:?\s+"
    r"(?:(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)?#\d+|https?://github\.com/\S+/issues/\d+)",
    re.IGNORECASE,
)
REFS_RE = re.compile(r"\bRefs?\s*:?\s*#(\d+)\b", re.IGNORECASE)


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def to_iso(ts: dt.datetime) -> str:
    return ts.astimezone(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_iso(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.replace(tzinfo=dt.timezone.utc) if parsed.tzinfo is None else parsed.astimezone(dt.timezone.utc)
    except ValueError:
        return None


def gh_bin() -> str:
    env_bin = os.environ.get("MULTICA_GH_PATH", "").strip()
    if env_bin and os.path.exists(env_bin):
        return env_bin
    return "/usr/bin/gh" if os.path.exists("/usr/bin/gh") else "gh"


def multica_bin() -> str:
    env_bin = os.environ.get("MULTICA_CLI_PATH", "").strip()
    if env_bin and os.path.exists(env_bin):
        return env_bin
    local = os.path.expanduser("~/.local/bin/multica")
    return local if os.path.exists(local) else "multica"


def run_cmd(
    cmd: list[str],
    *,
    check: bool = False,
    input_text: str | None = None,
    env: dict[str, str] | None = None,
    timeout: int | None = 60,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        input=input_text,
        capture_output=True,
        text=True,
        check=check,
        env=env,
        timeout=timeout,
    )


def multica_cmd(
    args: list[str],
    *,
    workspace_id: str | None = None,
    input_text: str | None = None,
    timeout: int | None = 60,
) -> subprocess.CompletedProcess[str]:
    """Single authorized MultiCA CLI entry point enforcing 36-char UUID isolation."""
    if not args:
        raise ValueError("Empty multica command")
    sub = args[0]
    env = os.environ.copy()
    cmd = [multica_bin()]
    if sub not in GLOBAL_MULTICA_SUBCOMMANDS:
        ws = validate_uuid(workspace_id or "", label="workspace_id")
        cmd.extend(["--workspace-id", ws])
        env["MULTICA_WORKSPACE_ID"] = ws
    cmd.extend(args)
    return run_cmd(cmd, input_text=input_text, env=env, timeout=timeout)


def multica_json(
    args: list[str],
    *,
    workspace_id: str | None = None,
    input_text: str | None = None,
    timeout: int | None = 60,
) -> Any:
    full_args = list(args)
    if "--output" not in full_args:
        full_args.extend(["--output", "json"])
    proc = multica_cmd(full_args, workspace_id=workspace_id, input_text=input_text, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(
            f"multica {' '.join(args)} failed ({proc.returncode}): "
            f"{proc.stderr.strip() or proc.stdout.strip()}"
        )
    out = proc.stdout.strip()
    return json.loads(out) if out else None


def gh_cmd(repo: str | None, args: list[str], *, input_text: str | None = None, timeout: int | None = 60) -> subprocess.CompletedProcess[str]:
    if args and args[0] in {"api", "auth"}:
        cmd = [gh_bin(), *args]
    else:
        if not repo:
            raise ValueError("repo required for non-api gh command")
        cmd = [gh_bin(), "-R", repo, *args]
    return run_cmd(cmd, input_text=input_text, timeout=timeout)


def gh_json(repo: str | None, args: list[str], *, timeout: int | None = 60) -> Any:
    proc = gh_cmd(repo, args, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(
            f"gh {' '.join(args)} failed ({proc.returncode}): "
            f"{proc.stderr.strip() or proc.stdout.strip()}"
        )
    out = proc.stdout.strip()
    return json.loads(out) if out else None


def gh_api_paginate_list(endpoint: str, *, timeout: int | None = 90) -> list[dict[str, Any]]:
    """Paginate a GitHub REST list endpoint using --paginate --slurp (zero --limit 100 truncation)."""
    data = gh_json(None, ["api", "--paginate", "--slurp", endpoint], timeout=timeout)
    items: list[dict[str, Any]] = []
    if isinstance(data, list):
        for page in data:
            if isinstance(page, list):
                items.extend(x for x in page if isinstance(x, dict))
            elif isinstance(page, dict):
                items.append(page)
    return items


def list_pr_files_verified(repo: str, pr_number: int, expected_count: int | None = None) -> list[str]:
    """Fetch ALL PR changed file paths via paginated REST and cross-check changedFiles count."""
    rows = gh_api_paginate_list(f"repos/{repo}/pulls/{pr_number}/files?per_page=100")
    paths = [str(r.get("filename") or "") for r in rows if r.get("filename")]
    if expected_count is not None and len(paths) != expected_count:
        raise RuntimeError(
            f"PR #{pr_number} changed_files mismatch: REST returned {len(paths)}, expected {expected_count}"
        )
    return paths


def unwrap_list(data: Any, *keys: str) -> list[dict[str, Any]]:
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for key in keys:
            val = data.get(key)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
    return []


def daemon_status() -> dict[str, Any]:
    data = multica_json(["daemon", "status"])
    if not isinstance(data, dict) or str(data.get("status", "")).lower() != "running":
        raise RuntimeError(f"MultiCA daemon is not running: {data!r}")
    return data


def verify_host_daemon_binding(cfg: AutopilotConfig) -> dict[str, Any]:
    """Fail-Closed check that local daemon_id matches the workspace agents' runtime daemon_id."""
    st = daemon_status()
    local_daemon_id = str(st.get("daemon_id") or "")
    ws = cfg.workspace_id
    agents = unwrap_list(multica_json(["agent", "list"], workspace_id=ws), "agents", "items")
    runtimes = unwrap_list(multica_json(["runtime", "list"], workspace_id=ws), "runtimes", "items")
    rt_by_id = {str(r.get("id")): r for r in runtimes}

    target_names = {cfg.worker_agent, cfg.verifier_agent, cfg.dispatcher_agent}
    for agent in agents:
        if agent.get("name") in target_names:
            rt = rt_by_id.get(str(agent.get("runtime_id") or ""))
            if not rt:
                raise RuntimeError(f"Agent {agent.get('name')!r} references unknown runtime {agent.get('runtime_id')!r}")
            rt_daemon = str(rt.get("daemon_id") or "")
            if rt_daemon and local_daemon_id and rt_daemon != local_daemon_id:
                raise RuntimeError(
                    f"Host daemon mismatch for agent {agent.get('name')!r}: "
                    f"local daemon_id={local_daemon_id} != runtime daemon_id={rt_daemon} ({rt.get('name')})"
                )
    return st


def resolve_project_id(cfg: AutopilotConfig) -> str:
    projects = unwrap_list(multica_json(["project", "list"], workspace_id=cfg.workspace_id), "projects", "items")
    for proj in projects:
        if proj.get("title") == cfg.project_title or proj.get("id") == cfg.project_title:
            return str(proj["id"])
    raise RuntimeError(f"MultiCA project {cfg.project_title!r} not found in workspace {cfg.workspace_id}")


def resolve_agent_by_name(cfg: AutopilotConfig, name: str) -> dict[str, Any]:
    agents = unwrap_list(multica_json(["agent", "list"], workspace_id=cfg.workspace_id), "agents", "items")
    for agent in agents:
        if agent.get("name") == name:
            return agent
    raise RuntimeError(f"MultiCA agent {name!r} not found in workspace {cfg.workspace_id}")


def list_all_project_issues(
    cfg: AutopilotConfig,
    project_id: str,
    *,
    include_closed: bool = True,
    page_size: int = 100,
    max_pages: int = 50,
) -> list[dict[str, Any]]:
    limit = max(1, min(int(page_size), 100))
    offset = 0
    collected: list[dict[str, Any]] = []
    seen: set[str] = set()
    for _ in range(max_pages):
        args = ["issue", "list", "--project", project_id, "--limit", str(limit), "--offset", str(offset)]
        if include_closed:
            args.append("--include-closed")
        resp = multica_json(args, workspace_id=cfg.workspace_id)
        page = unwrap_list(resp, "issues", "items")
        if not page:
            break
        added = 0
        for item in page:
            iid = str(item.get("id") or "")
            if iid and iid in seen:
                continue
            if iid:
                seen.add(iid)
            collected.append(item)
            added += 1
        if added == 0:
            break
        if isinstance(resp, dict) and "has_more" in resp:
            if not resp.get("has_more"):
                break
        elif len(page) < limit:
            break
        offset += len(page)
    return collected


def select_primary_mc_issue(issues: list[dict[str, Any]]) -> dict[str, Any] | None:
    non_cancelled = [i for i in issues if i.get("status") != "cancelled"]
    if not non_cancelled:
        return None
    priority = {"in_progress": 5, "in_review": 4, "blocked": 3, "todo": 2, "backlog": 1, "done": 0}
    non_cancelled.sort(
        key=lambda i: (
            priority.get(str(i.get("status") or ""), -1),
            str(i.get("updated_at") or ""),
            int(i.get("number") or 0),
        ),
        reverse=True,
    )
    return non_cancelled[0]


def extract_gh_issue_number(mc_issue: dict[str, Any]) -> int | None:
    haystack = f"{mc_issue.get('title') or ''}\n{mc_issue.get('description') or ''}"
    match = GH_ISSUE_NUM_RE.search(haystack)
    if not match:
        return None
    raw = match.group(1) or match.group(2)
    return int(raw) if raw else None


def pr_matches_issue(pr: dict[str, Any], gh_num: int, mc_ident: str | None = None) -> bool:
    body = str(pr.get("body") or "")
    head = str(pr.get("headRefName") or pr.get("head", {}).get("ref") or "")
    if re.search(rf"(?:Refs?|Closes?|Fixes?|Resolves?|GH)\s*#{gh_num}(?!\d)", body, re.IGNORECASE):
        return True
    if re.search(rf"/issues/{gh_num}(?!\d)", body):
        return True
    if mc_ident:
        if re.search(rf"\b{re.escape(mc_ident)}\b", body, re.IGNORECASE):
            return True
        if re.search(rf"(?:^|[/\-_]){re.escape(mc_ident.lower())}(?:$|[/\-_])", head.lower()):
            return True
    return False


def matching_prs(prs: list[dict[str, Any]], gh_num: int, mc_ident: str | None = None) -> list[dict[str, Any]]:
    return [p for p in prs if pr_matches_issue(p, gh_num, mc_ident)]


def pick_best_pr(prs: list[dict[str, Any]], gh_num: int, mc_ident: str | None = None) -> dict[str, Any] | None:
    """Select the MOST RECENT linked PR (by PR number descending), never blindly ranking old MERGED over new OPEN."""
    matched = matching_prs(prs, gh_num, mc_ident)
    if not matched:
        return None
    # Exclude closed-without-merge unless nothing else exists
    live_or_merged = [p for p in matched if str(p.get("state") or "").upper() in {"OPEN", "MERGED"}]
    pool = live_or_merged or matched
    pool.sort(key=lambda p: (int(p.get("number") or 0), str(p.get("updatedAt") or p.get("updated_at") or "")), reverse=True)
    return pool[0]


def strip_fenced_code_blocks(text: str) -> str:
    out_lines: list[str] = []
    fence_char: str | None = None
    fence_len = 0
    for line in (text or "").splitlines():
        stripped = line.lstrip()
        if fence_char is None:
            m = re.match(r"^(`{3,}|~{3,})", stripped)
            if m:
                fence_char = m.group(1)[0]
                fence_len = len(m.group(1))
                continue
            out_lines.append(line)
        else:
            if re.match(rf"^{re.escape(fence_char)}{{{fence_len},}}\s*$", stripped):
                fence_char = None
                fence_len = 0
    return "\n".join(out_lines)


def comment_author_login(comment: dict[str, Any]) -> str:
    author = comment.get("author") or comment.get("user") or {}
    if isinstance(author, dict):
        return str(author.get("login") or "").lower()
    return ""


def comment_body(comment: dict[str, Any]) -> str:
    if comment.get("body") is not None:
        return str(comment.get("body") or "")
    return str(comment.get("content") or "")


def comment_ts(comment: dict[str, Any]) -> str:
    return str(comment.get("createdAt") or comment.get("created_at") or "")


def ordered_comments(comments: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    indexed = list(enumerate(comments or []))
    indexed.sort(key=lambda pair: (comment_ts(pair[1]), pair[0]))
    return [c for _, c in indexed]


def is_worker_handover(content: str) -> bool:
    return ("head_sha" in content and "pr_number" in content) or "HEAD SHA" in content


def parse_verifier_card(content: str) -> dict[str, Any] | None:
    stripped = strip_fenced_code_blocks(content)
    dec_matches = list(VERIFIER_DECISION_LINE_RE.finditer(stripped))
    if not dec_matches:
        return None
    decision = dec_matches[-1].group(1).upper()
    pr_m = VERIFIER_PR_RE.search(stripped)
    sha_m = VERIFIER_SHA_RE.search(stripped)
    iss_m = VERIFIER_ISSUE_RE.search(stripped)
    return {
        "decision": decision,
        "pr": int(pr_m.group(1)) if pr_m else None,
        "sha": sha_m.group(1).lower() if sha_m else None,
        "issue": int(iss_m.group(1)) if iss_m else None,
    }


def has_verifier_pass_since_last_handover(
    mc_comments: list[dict[str, Any]],
    *,
    verifier_agent_id: str | None = None,
) -> bool:
    last_pass_idx = -1
    last_reset_idx = -1
    for idx, c in enumerate(ordered_comments(mc_comments)):
        content = comment_body(c)
        card = parse_verifier_card(content)
        if card:
            author_id = str(c.get("author_id") or "")
            if card["decision"] == "PASS":
                if verifier_agent_id and author_id and author_id != verifier_agent_id:
                    continue
                last_pass_idx = idx
            else:
                last_reset_idx = idx
        elif (
            HUMAN_UAT_REJECT_RE.search(content)
            or AUTO_MERGE_BLOCKED_RE.search(content)
            or is_worker_handover(content)
        ):
            last_reset_idx = idx
    return last_pass_idx >= 0 and last_pass_idx > last_reset_idx


def verify_dual_verifier_pass(
    gh_pr_comments: list[dict[str, Any]],
    gh_issue_comments: list[dict[str, Any]],
    mc_comments: list[dict[str, Any]],
    *,
    verifier_agent_id: str,
    pr_number: int,
    head_sha: str,
    cfg: AutopilotConfig,
) -> tuple[bool, str]:
    """Require BOTH allowlisted GitHub PR PASS card AND matching MultiCA private Verifier-UUID PASS card."""
    target_sha = head_sha.lower()

    # 1. Inspect GitHub PR comments (strictly filtered to allowlisted verifier_github_logins)
    gh_pass_ts = ""
    gh_pass_card: dict[str, Any] | None = None
    for c in ordered_comments(gh_pr_comments):
        login = comment_author_login(c)
        if login not in cfg.verifier_github_logins:
            continue
        body = comment_body(c)
        card = parse_verifier_card(body)
        if card:
            if card["decision"] == "PASS":
                gh_pass_card = card
                gh_pass_ts = comment_ts(c)
            else:
                gh_pass_card = None
                gh_pass_ts = ""
        elif AUTO_MERGE_BLOCKED_RE.search(body) or is_worker_handover(body):
            gh_pass_card = None
            gh_pass_ts = ""

    if not gh_pass_card:
        return False, "no_trusted_gh_verifier_pass"
    if gh_pass_card["pr"] is None or gh_pass_card["sha"] is None:
        return False, "legacy_no_sha"
    if gh_pass_card["pr"] != pr_number or gh_pass_card["sha"] != target_sha:
        return False, "verifier_sha_or_pr_mismatch"

    # Check trusted OWNER HUMAN_UAT_REJECT or AUTO_MERGE_BLOCKED on GitHub Issue after PASS
    for c in ordered_comments(gh_issue_comments):
        login = comment_author_login(c)
        body = comment_body(c)
        ts = comment_ts(c)
        if ts and gh_pass_ts and ts <= gh_pass_ts:
            continue
        if login in cfg.uat_owners and HUMAN_UAT_REJECT_RE.search(body):
            return False, "reset_by_human_uat_reject"
        if login in cfg.verifier_github_logins and AUTO_MERGE_BLOCKED_RE.search(body):
            return False, "reset_by_automerge_blocked"

    # 2. Cross-check MultiCA private comments authored specifically by verifier_agent_id
    mc_matched = False
    for c in ordered_comments(mc_comments):
        body = comment_body(c)
        author_id = str(c.get("author_id") or "")
        card = parse_verifier_card(body)
        if card:
            if card["decision"] == "PASS":
                if author_id == verifier_agent_id and card["pr"] == pr_number and card["sha"] == target_sha:
                    mc_matched = True
            else:
                mc_matched = False
        elif HUMAN_UAT_REJECT_RE.search(body) or AUTO_MERGE_BLOCKED_RE.search(body) or is_worker_handover(body):
            mc_matched = False

    if not mc_matched:
        return False, "no_matching_multica_verifier_pass"

    return True, "ok"


def is_quota_failure(run: dict[str, Any]) -> bool:
    if run.get("status") != "failed":
        return False
    if run.get("failure_reason") == QUOTA_REASON:
        return True
    err = str(run.get("error") or "")
    return bool(err and QUOTA_ERROR_RE.search(err))


def save_json_atomic(path: pathlib.Path, data: Any, *, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(tmp, mode)
    tmp.replace(path)
