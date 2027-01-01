"""Declarative autopilot.json schema loader and Fail-Closed validators."""

from __future__ import annotations

import dataclasses
import fnmatch
import json
import os
import pathlib
import re
from typing import Any

UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def validate_uuid(value: str, *, label: str = "workspace_id") -> str:
    cleaned = (value or "").strip()
    if not UUID_RE.fullmatch(cleaned):
        raise ValueError(
            f"Invalid {label}: expected full 36-char UUID, got {cleaned!r}. "
            "Short prefixes and slugs are rejected by MultiCA API."
        )
    return cleaned


def normalize_rel_path(raw: str) -> str:
    cleaned = (raw or "").strip().strip("`\"'").replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = re.sub(r"/+", "/", cleaned).rstrip("/")
    return cleaned


def locks_conflict(lock_a: str, lock_b: str) -> bool:
    """Path-aware containment conflict check (exact match or parent/child prefix)."""
    a = normalize_rel_path(lock_a).lower()
    b = normalize_rel_path(lock_b).lower()
    if not a or not b:
        return False
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def glob_matches(rel_path: str, pattern: str) -> bool:
    """Match a POSIX relative path against a glob pattern supporting `**`."""
    norm_path = normalize_rel_path(rel_path)
    norm_pat = normalize_rel_path(pattern)
    if not norm_path or not norm_pat:
        return False
    if norm_pat.endswith("/**"):
        prefix = norm_pat[:-3]
        return norm_path == prefix or norm_path.startswith(prefix + "/")
    if "**/" in norm_pat:
        # e.g. apps/mobile/**/*.tsx or **/*_test.go
        regex = "^" + re.escape(norm_pat)
        regex = regex.replace(r"\*\*/", r"(?:.+/)?")
        regex = regex.replace(r"\*\*", r".*")
        regex = regex.replace(r"\*", r"[^/]*")
        regex = regex.replace(r"\?", r"[^/]") + "$"
        return bool(re.match(regex, norm_path))
    if "/" in norm_pat:
        # Single-segment * must not cross directory boundaries
        regex = "^" + re.escape(norm_pat).replace(r"\*", r"[^/]*").replace(r"\?", r"[^/]") + "$"
        return bool(re.match(regex, norm_path))
    return fnmatch.fnmatch(norm_path, norm_pat)


@dataclasses.dataclass(frozen=True)
class AutopilotConfig:
    config_path: pathlib.Path
    name: str
    repo: str
    base_branch: str
    workspace_id_env: str
    workspace_id_override: str | None
    project_title: str
    worker_agent: str
    verifier_agent: str
    dispatcher_agent: str
    worker_max: int
    verifier_max: int
    daemon_max: int
    plan_spec_owners: tuple[str, ...]
    uat_owners: tuple[str, ...]
    verifier_github_logins: tuple[str, ...]
    stage_labels: tuple[str, ...]
    milestone_label: str
    protected_labels: tuple[str, ...]
    legacy_label: str
    human_merge_override_label: str
    priority_human_merge_label: str
    required_gate_check: str
    require_all_green: bool
    shared_locks: tuple[str, ...]
    human_approval_paths: tuple[str, ...]
    human_approval_exclude: tuple[str, ...]
    mobile_ui_globs: tuple[str, ...]
    mobile_ui_max_unverified: int
    migrations_dir: str
    state_prefix: str
    state_dir: pathlib.Path
    lark_prefix: str
    lark_env_file: pathlib.Path
    instructions_dir: pathlib.Path

    @property
    def workspace_id(self) -> str:
        raw = self.workspace_id_override or os.environ.get(self.workspace_id_env, "")
        if not raw:
            # Also check local per-project env file if present (e.g. ~/.config/<prefix>/automation.env)
            env_file = pathlib.Path.home() / ".config" / self.state_prefix / "automation.env"
            if env_file.is_file():
                for line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    if k.strip() == self.workspace_id_env:
                        raw = v.strip().strip("\"'")
                        break
        return validate_uuid(raw, label=self.workspace_id_env)

    @property
    def repo_owner(self) -> str:
        return self.repo.split("/", 1)[0]

    @property
    def repo_name(self) -> str:
        return self.repo.split("/", 1)[1]

    def state_file(self, suffix: str) -> pathlib.Path:
        return self.state_dir / f"{self.state_prefix}-{suffix}"

    def lark_event_dir(self) -> pathlib.Path:
        return self.state_dir / f"{self.state_prefix}-lark-events"

    def matches_human_approval(self, changed_files: list[str]) -> list[str]:
        matched: list[str] = []
        for path in changed_files:
            norm = normalize_rel_path(path)
            if any(glob_matches(norm, exc) for exc in self.human_approval_exclude):
                continue
            if any(glob_matches(norm, pat) for pat in self.human_approval_paths):
                matched.append(norm)
        return matched

    def touches_mobile_ui(self, changed_files: list[str]) -> bool:
        return any(
            glob_matches(normalize_rel_path(path), pat)
            for path in changed_files
            for pat in self.mobile_ui_globs
        )

    def touches_migrations(self, changed_files: list[str]) -> bool:
        if not self.migrations_dir:
            return False
        mig = normalize_rel_path(self.migrations_dir)
        return any(locks_conflict(path, mig) for path in changed_files)

    def canonical_lock_for_path(self, rel_path: str) -> str | None:
        norm = normalize_rel_path(rel_path)
        for configured in self.shared_locks:
            if locks_conflict(norm, configured):
                return normalize_rel_path(configured)
        return None

    @classmethod
    def load(
        cls,
        config_path: str | pathlib.Path,
        *,
        workspace_id_override: str | None = None,
    ) -> "AutopilotConfig":
        p = pathlib.Path(config_path).expanduser().resolve()
        data: dict[str, Any] = json.loads(p.read_text(encoding="utf-8"))
        agents = data.get("agents") or {}
        conc = data.get("concurrency") or {}
        trusted = data.get("trusted_authors") or {}
        labels = data.get("labels") or {}
        ci = data.get("ci") or {}
        mob = data.get("mobile_ui_wip") or {}
        lark = data.get("lark") or {}

        repo = str(data["repo"])
        if "/" not in repo:
            raise ValueError(f"Invalid repo {repo!r}: expected owner/name")

        state_dir = pathlib.Path(
            os.environ.get("MULTICA_KIT_STATE_DIR", str(pathlib.Path.home() / ".local" / "state"))
        ).expanduser()
        instructions_rel = data.get("instructions_dir", "multica-instructions")
        instructions_dir = (p.parent / instructions_rel).resolve()

        return cls(
            config_path=p,
            name=str(data["name"]),
            repo=repo,
            base_branch=str(data.get("base_branch", "main")),
            workspace_id_env=str(data["workspace_id_env"]),
            workspace_id_override=workspace_id_override,
            project_title=str(data["project_title"]),
            worker_agent=str(agents["worker"]),
            verifier_agent=str(agents["verifier"]),
            dispatcher_agent=str(agents["dispatcher"]),
            worker_max=int(conc.get("worker_max", 1)),
            verifier_max=int(conc.get("verifier_max", 1)),
            daemon_max=int(conc.get("daemon_max", 3)),
            plan_spec_owners=tuple(str(x).lower() for x in trusted.get("plan_spec_owners", [])),
            uat_owners=tuple(str(x).lower() for x in trusted.get("uat_owners", [])),
            verifier_github_logins=tuple(str(x).lower() for x in trusted.get("verifier_github_logins", [])),
            stage_labels=tuple(labels.get("stages", (
                "task-todo", "task-agent-doing", "task-reviewing", "task-blocked", "task-failed"
            ))),
            milestone_label=str(labels.get("milestone", "wbs-done")),
            protected_labels=tuple(labels.get("protected", ("release-gate", "epic"))),
            legacy_label=str(labels.get("legacy", "legacy-direct-main")),
            human_merge_override_label=str(labels.get("human_merge_override", "require-human-merge")),
            priority_human_merge_label=str(labels.get("priority_human_merge", "priority-human-merge")),
            required_gate_check=str(ci.get("required_gate_check", "pr-gate")),
            require_all_green=bool(ci.get("require_all_green", True)),
            shared_locks=tuple(normalize_rel_path(x) for x in data.get("shared_locks", [])),
            human_approval_paths=tuple(data.get("human_approval_paths", [])),
            human_approval_exclude=tuple(data.get("human_approval_exclude", [])),
            mobile_ui_globs=tuple(mob.get("globs", ())),
            mobile_ui_max_unverified=int(mob.get("max_unverified_issues", 2)),
            migrations_dir=normalize_rel_path(str(data.get("migrations_dir", "apps/backend/cmd/migrate/migrations"))),
            state_prefix=str(data.get("state_prefix", data["name"].lower())),
            state_dir=state_dir,
            lark_prefix=str(lark.get("prefix", f"[{data['name']}]")),
            lark_env_file=pathlib.Path(str(lark.get("env_file", f"~/.config/{data['name'].lower()}/lark-notify.env"))).expanduser(),
            instructions_dir=instructions_dir,
        )
