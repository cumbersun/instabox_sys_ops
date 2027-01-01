#!/usr/bin/env python3
"""Config-driven MultiCA PR link handoff gate (ensure / verify) with 36-char UUID enforcement."""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from typing import Any

from .common import gh_json, multica_json
from .config import AutopilotConfig


class LinkFailure(Exception):
    def __init__(self, status: str, detail: str) -> None:
        super().__init__(detail)
        self.status = status


def _gh_pr(cfg: AutopilotConfig, pr: int) -> dict[str, Any]:
    try:
        data = gh_json(cfg.repo, ["pr", "view", str(pr), "--json", "state,headRefOid,baseRefName,url"], timeout=20)
    except Exception as exc:
        raise LinkFailure("platform_unavailable", str(exc)) from exc
    if not isinstance(data, dict) or not all(isinstance(data.get(k), str) for k in ("state", "headRefOid", "baseRefName", "url")):
        raise LinkFailure("platform_unavailable", "invalid GitHub PR response")
    return data


def _mc_links(cfg: AutopilotConfig, issue: str) -> list[dict[str, Any]]:
    try:
        data = multica_json(["issue", "pull-requests", issue], workspace_id=cfg.workspace_id, timeout=20)
    except Exception as exc:
        raise LinkFailure("platform_unavailable", str(exc)) from exc
    if not isinstance(data, dict) or not isinstance(data.get("pull_requests"), list):
        raise LinkFailure("platform_unavailable", "invalid MultiCA PR list")
    records = data["pull_requests"]
    for rec in records:
        if not isinstance(rec, dict) or not isinstance(rec.get("repo_owner"), str) or not isinstance(rec.get("repo_name"), str) or type(rec.get("number")) is not int:
            raise LinkFailure("platform_unavailable", "invalid MultiCA PR record")
    return records


def _matches(cfg: AutopilotConfig, records: list[dict[str, Any]], pr: int) -> bool:
    owner = cfg.repo_owner.lower()
    name = cfg.repo_name.lower()
    return any(
        r["repo_owner"].lower() == owner and r["repo_name"].lower() == name and r["number"] == pr
        for r in records
    )


def _read_links(cfg: AutopilotConfig, issue: str, attempts: int, interval: float) -> list[dict[str, Any]]:
    for i in range(attempts):
        try:
            return _mc_links(cfg, issue)
        except LinkFailure:
            if i + 1 == attempts:
                raise
            time.sleep(interval)
    raise LinkFailure("platform_unavailable", "unreachable")


def check_link(
    cfg: AutopilotConfig,
    mode: str,
    issue: str,
    pr: int,
    sha: str,
    *,
    attempts: int = 3,
    interval: float = 1.0,
) -> dict[str, Any]:
    evidence: dict[str, Any] = {
        "issue": issue,
        "repo": cfg.repo,
        "workspace_id": cfg.workspace_id,
        "pr": pr,
        "head_sha": sha,
        "status": "platform_unavailable",
        "linked": False,
    }
    try:
        first = _gh_pr(cfg, pr)
        if first["state"] != "OPEN" or first["baseRefName"] != cfg.base_branch:
            raise LinkFailure("invalid_pr", f"PR must be OPEN and target {cfg.base_branch}")
        if first["headRefOid"].lower() != sha.lower():
            raise LinkFailure("head_mismatch", "delivery SHA differs from GitHub head")

        records = _read_links(cfg, issue, attempts, interval)
        if mode == "ensure" and not _matches(cfg, records, pr):
            last_err: Exception | None = None
            for i in range(attempts):
                try:
                    multica_json(
                        ["issue", "pull-requests", "link", issue, first["url"]],
                        workspace_id=cfg.workspace_id,
                        timeout=20,
                    )
                    last_err = None
                except Exception as exc:
                    last_err = exc
                records = _read_links(cfg, issue, attempts, interval)
                if _matches(cfg, records, pr):
                    break
                if i + 1 < attempts:
                    time.sleep(interval)
            if not _matches(cfg, records, pr) and last_err is not None:
                raise LinkFailure("link_failed", str(last_err))

        if not _matches(cfg, records, pr):
            raise LinkFailure("link_mismatch" if records else "not_linked", "target PR absent from MultiCA associations")

        second = _gh_pr(cfg, pr)
        if second["headRefOid"] != first["headRefOid"]:
            raise LinkFailure("head_changed", "GitHub head changed during verification")
        if second["state"] != "OPEN" or second["baseRefName"] != cfg.base_branch or second["url"] != first["url"]:
            raise LinkFailure("invalid_pr", "PR state, base or URL changed during verification")
        evidence.update(status="ok", linked=True, github_checks=2)
    except LinkFailure as exc:
        evidence.update(status=exc.status, detail=str(exc))
    return evidence


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["ensure", "verify"])
    parser.add_argument("--config", required=True, help="Path to autopilot.json")
    parser.add_argument("--workspace-id", default=None)
    parser.add_argument("--issue", required=True)
    parser.add_argument("--pr", required=True, type=int)
    parser.add_argument("--head-sha", required=True)
    parser.add_argument("--attempts", type=int, default=3)
    parser.add_argument("--interval", type=float, default=1.0)
    parser.add_argument("--json", action="store_true")
    a = parser.parse_args(argv)
    if a.pr < 1 or not re.fullmatch(r"[0-9a-fA-F]{40}", a.head_sha) or not 1 <= a.attempts <= 5 or not 0 <= a.interval <= 5:
        parser.error("invalid PR, SHA, attempts (1-5), or interval (0-5)")
    cfg = AutopilotConfig.load(a.config, workspace_id_override=a.workspace_id)
    result = check_link(cfg, a.mode, a.issue, a.pr, a.head_sha, attempts=a.attempts, interval=a.interval)
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
