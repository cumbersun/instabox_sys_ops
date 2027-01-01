#!/usr/bin/env python3
"""Check, plan, or apply repo multica-instructions/*.md to live MultiCA Agents & Default Workflow."""

from __future__ import annotations

import argparse
import json
import pathlib
import tempfile
from typing import Any

from .common import multica_json, resolve_agent_by_name, unwrap_list
from .config import AutopilotConfig


def _read_target(cfg: AutopilotConfig, filename: str) -> str:
    p = cfg.instructions_dir / filename
    if not p.is_file():
        raise FileNotFoundError(f"Missing instruction file: {p}")
    return p.read_text(encoding="utf-8").strip()


def _find_default_workflow(cfg: AutopilotConfig) -> dict[str, Any]:
    wfs = unwrap_list(multica_json(["workflow", "list"], workspace_id=cfg.workspace_id), "workflows", "items")
    for wf in wfs:
        if wf.get("is_default") or wf.get("name") == "Default":
            return wf
    raise RuntimeError(f"Default workflow not found in workspace {cfg.workspace_id}")


def build_target_steps(
    existing_steps: list[dict[str, Any]],
    *,
    worker_id: str,
    verifier_id: str,
    worker_step_instr: str,
    verifier_step_instr: str,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for step in existing_steps:
        key = step.get("status_key")
        copied = dict(step)
        if key == "in_progress":
            copied["handler"] = {"type": "agent", "id": worker_id}
            copied["instructions"] = worker_step_instr
            copied["route_by_instructions"] = True
        elif key == "in_review":
            copied["handler"] = {"type": "agent", "id": verifier_id}
            copied["instructions"] = verifier_step_instr
            copied["route_by_instructions"] = True
        out.append(copied)
    return out


def check_sync(cfg: AutopilotConfig) -> tuple[bool, list[str]]:
    worker_summary = resolve_agent_by_name(cfg, cfg.worker_agent)
    verifier_summary = resolve_agent_by_name(cfg, cfg.verifier_agent)
    worker = multica_json(["agent", "get", worker_summary["id"]], workspace_id=cfg.workspace_id) or {}
    verifier = multica_json(["agent", "get", verifier_summary["id"]], workspace_id=cfg.workspace_id) or {}
    wf = _find_default_workflow(cfg)

    targets = {
        "worker-agent.md": _read_target(cfg, "worker-agent.md"),
        "verifier-agent.md": _read_target(cfg, "verifier-agent.md"),
        "worker-in_progress.md": _read_target(cfg, "worker-in_progress.md"),
        "verifier-in_review.md": _read_target(cfg, "verifier-in_review.md"),
    }
    diffs: list[str] = []
    if (worker.get("instructions") or "").strip() != targets["worker-agent.md"]:
        diffs.append(f"Agent {cfg.worker_agent} instructions differ from worker-agent.md")
    if (verifier.get("instructions") or "").strip() != targets["verifier-agent.md"]:
        diffs.append(f"Agent {cfg.verifier_agent} instructions differ from verifier-agent.md")

    steps_by_key = {s.get("status_key"): s for s in wf.get("steps", [])}
    ip = steps_by_key.get("in_progress") or {}
    if (ip.get("handler") or {}).get("id") != worker["id"] or not ip.get("route_by_instructions") or (ip.get("instructions") or "").strip() != targets["worker-in_progress.md"]:
        diffs.append("Workflow in_progress handler/instructions differ from worker-in_progress.md")
    ir = steps_by_key.get("in_review") or {}
    if (ir.get("handler") or {}).get("id") != verifier["id"] or not ir.get("route_by_instructions") or (ir.get("instructions") or "").strip() != targets["verifier-in_review.md"]:
        diffs.append("Workflow in_review handler/instructions differ from verifier-in_review.md")

    return (len(diffs) == 0), diffs


def apply_sync(cfg: AutopilotConfig) -> None:
    worker = resolve_agent_by_name(cfg, cfg.worker_agent)
    verifier = resolve_agent_by_name(cfg, cfg.verifier_agent)
    wf = _find_default_workflow(cfg)

    multica_json(
        ["agent", "update", worker["id"], "--instructions-file", str(cfg.instructions_dir / "worker-agent.md")],
        workspace_id=cfg.workspace_id,
    )
    multica_json(
        ["agent", "update", verifier["id"], "--instructions-file", str(cfg.instructions_dir / "verifier-agent.md")],
        workspace_id=cfg.workspace_id,
    )
    new_steps = build_target_steps(
        wf.get("steps", []),
        worker_id=worker["id"],
        verifier_id=verifier["id"],
        worker_step_instr=_read_target(cfg, "worker-in_progress.md"),
        verifier_step_instr=_read_target(cfg, "verifier-in_review.md"),
    )
    with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8", delete=False) as tmp:
        json.dump(new_steps, tmp, ensure_ascii=False, indent=2)
        tmp_path = pathlib.Path(tmp.name)
    try:
        multica_json(
            ["workflow", "update", wf["id"], "--steps-file", str(tmp_path)],
            workspace_id=cfg.workspace_id,
        )
    finally:
        tmp_path.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["check", "plan", "apply"])
    parser.add_argument("--config", required=True)
    parser.add_argument("--workspace-id", default=None)
    a = parser.parse_args(argv)
    cfg = AutopilotConfig.load(a.config, workspace_id_override=a.workspace_id)

    if a.action == "check":
        ok, diffs = check_sync(cfg)
        if ok:
            print("Instructions match.")
            return 0
        for d in diffs:
            print("DRIFT:", d)
        return 1
    if a.action == "plan":
        ok, diffs = check_sync(cfg)
        print("Status:", "in-sync" if ok else "drift")
        for d in diffs:
            print("  -", d)
        return 0
    apply_sync(cfg)
    ok, diffs = check_sync(cfg)
    if not ok:
        for d in diffs:
            print("POST-APPLY DRIFT:", d)
        return 1
    print("Applied and verified: Instructions match.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
