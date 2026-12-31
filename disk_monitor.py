#!/usr/bin/env python3
"""Disk space monitor with automatic cleanup and Lark alerting.

Checks free space on /, /data (default < 2 GiB) and /tmp (default < 150 MiB).
If any mount falls below its threshold:
  1. Runs ~/system_ops/disk_cleanup.sh automatically.
  2. Re-checks disk space.
  3. If still below threshold, sends a Lark alert reusing ShipHelm's lark-notify
     configuration (~/.config/shiphelm/lark-notify.env -> LARK_WEBHOOK_URL) and
     send() implementation, with cooldown deduplication to prevent alert storms.
"""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import importlib.util
import json
import os
import pathlib
import socket
import subprocess
import sys
import urllib.error
import urllib.request
from typing import Any

OPS_DIR = pathlib.Path("/data/home/system_ops")
LOG_DIR = OPS_DIR / "logs"
LOCK_FILE = OPS_DIR / ".disk_monitor.lock"
STATE_FILE = LOG_DIR / ".disk_alert_state.json"
CLEANUP_SCRIPT = OPS_DIR / "disk_cleanup.sh"
SHIPHELM_LARK_NOTIFY = pathlib.Path("/data/home/shiphelm/scripts/shiphelm/lark-notify.py")
SHIPHELM_LARK_ENV = pathlib.Path("/data/home/.config/shiphelm/lark-notify.env")

GIB = 1024**3
MIB = 1024**2


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def now_cst_str() -> str:
    cst = dt.timezone(dt.timedelta(hours=8))
    return now_utc().astimezone(cst).strftime("%Y-%m-%d %H:%M:%S UTC+8")


def log_line(log_file: pathlib.Path, level: str, msg: str) -> None:
    line = f"[{now_cst_str()}] [{level}] {msg}"
    print(line, flush=True)
    log_file.parent.mkdir(parents=True, exist_ok=True)
    with log_file.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def mount_stats(path: str) -> dict[str, Any]:
    st = os.statvfs(path)
    total = st.f_blocks * st.f_frsize
    avail = st.f_bavail * st.f_frsize
    used = total - (st.f_bfree * st.f_frsize)
    pct = round((used / total) * 100, 1) if total > 0 else 0.0
    return {
        "mount": path,
        "total_bytes": total,
        "used_bytes": used,
        "avail_bytes": avail,
        "avail_gib": avail / GIB,
        "avail_mib": avail / MIB,
        "use_pct": pct,
    }


def check_mounts(min_free_gib: float, tmp_min_free_mib: float) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    targets = [
        ("/data", min_free_gib * GIB, f"{min_free_gib:g} GiB"),
        ("/", min_free_gib * GIB, f"{min_free_gib:g} GiB"),
        ("/tmp", tmp_min_free_mib * MIB, f"{tmp_min_free_mib:g} MiB"),
    ]
    all_stats: list[dict[str, Any]] = []
    breached: list[dict[str, Any]] = []
    for mount, threshold_bytes, threshold_label in targets:
        if not os.path.exists(mount):
            continue
        info = mount_stats(mount)
        info["threshold_bytes"] = threshold_bytes
        info["threshold_label"] = threshold_label
        all_stats.append(info)
        if info["avail_bytes"] < threshold_bytes:
            breached.append(info)
    return all_stats, breached


def load_webhook_url() -> str:
    url = os.environ.get("LARK_WEBHOOK_URL", "").strip()
    if url:
        return url
    if SHIPHELM_LARK_ENV.exists():
        for raw_line in SHIPHELM_LARK_ENV.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            if key.strip() == "LARK_WEBHOOK_URL":
                return val.strip().strip('"').strip("'")
    return ""


def send_lark_message(webhook: str, message: str) -> None:
    """Reuse ShipHelm's lark-notify.py send() when available, with stdlib fallback."""
    if SHIPHELM_LARK_NOTIFY.exists():
        try:
            spec = importlib.util.spec_from_file_location("shiphelm_lark_notify", SHIPHELM_LARK_NOTIFY)
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                if hasattr(mod, "send"):
                    mod.send(webhook, message)
                    return
        except Exception:
            # Fall back to direct compatible webhook call below
            pass

    body = json.dumps(
        {"msg_type": "text", "content": {"text": "ShipHelm\n" + message}},
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(
        webhook,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
            code = payload.get("code", payload.get("StatusCode", 0))
            if resp.status < 200 or resp.status >= 300 or code not in (0, None):
                raise RuntimeError(f"Lark API returned failure code={code}")
    except urllib.error.HTTPError as err:
        raise RuntimeError(f"Lark HTTP error ({err.code})") from None
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as err:
        raise RuntimeError(f"Lark network/parse error: {err}") from None


def top_data_consumers(limit: int = 5) -> str:
    try:
        proc = subprocess.run(
            ["du", "-xh", "--max-depth=2", "/data/home"],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
        # Sort by du human size using `sort -hr`
        sort_proc = subprocess.run(
            ["sort", "-hr"],
            input="\n".join(lines),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        top_lines = [ln for ln in sort_proc.stdout.splitlines() if not ln.endswith("\t/data/home")][:limit]
        return "\n".join(f"  - {ln}" for ln in top_lines) if top_lines else "  (无统计结果)"
    except Exception:
        return "  (统计失败)"


def load_alert_state() -> dict[str, Any]:
    if not STATE_FILE.exists():
        return {}
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_alert_state(state: dict[str, Any]) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_name(f".{STATE_FILE.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(STATE_FILE)


def should_send_alert(state: dict[str, Any], breached: list[dict[str, Any]], cooldown_hours: float) -> bool:
    last_ts = state.get("last_alert_epoch", 0)
    now_epoch = now_utc().timestamp()
    if now_epoch - last_ts >= cooldown_hours * 3600:
        return True
    # Also alert early if any breached mount worsened by >20% free space compared to last alert
    last_free = state.get("last_avail_bytes", {})
    for item in breached:
        prev = last_free.get(item["mount"])
        if prev is not None and item["avail_bytes"] < prev * 0.8:
            return True
    return False


def format_mount_line(item: dict[str, Any]) -> str:
    if item["mount"] == "/tmp":
        avail_str = f"{item['avail_mib']:.0f} MiB"
    else:
        avail_str = f"{item['avail_gib']:.2f} GiB"
    return f"- {item['mount']}: 剩余 {avail_str} (已用 {item['use_pct']}%, 阈值 {item['threshold_label']})"


def build_alert_message(
    before_breached: list[dict[str, Any]],
    after_breached: list[dict[str, Any]],
    all_after: list[dict[str, Any]],
) -> str:
    host = socket.gethostname()
    lines = [
        f"⚠️ 磁盘空间告警（自动清理后仍不足）",
        f"主机: {host}",
        f"时间: {now_cst_str()}",
        "",
        "【告警分区（清理后仍低于阈值）】",
        *[format_mount_line(item) for item in after_breached],
        "",
        "【全部分区当前状态】",
        *[format_mount_line(item) for item in all_after],
        "",
        "【/data/home Top 5 占用】",
        top_data_consumers(5),
        "",
        "请登录机器运行 ~/system_ops/disk_audit.sh 排查（注意：严禁删除 agy/codex/opencode 对话历史）。",
    ]
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Monitor disk space, auto-cleanup, and alert via Lark.")
    parser.add_argument("--dry-run", action="store_true", help="Do not delete files or send real Lark alerts.")
    parser.add_argument("--test-alert", action="store_true", help="Send a test Lark alert immediately.")
    parser.add_argument("--min-free-gb", type=float, default=float(os.environ.get("DISK_MIN_FREE_GB", "2.0")))
    parser.add_argument("--tmp-min-free-mb", type=float, default=float(os.environ.get("TMP_MIN_FREE_MB", "150")))
    parser.add_argument("--cooldown-hours", type=float, default=float(os.environ.get("ALERT_COOLDOWN_HOURS", "4.0")))
    args = parser.parse_args()

    log_file = LOG_DIR / f"disk_monitor_{now_utc().strftime('%Y%m%d')}.log"
    LOG_DIR.mkdir(parents=True, exist_ok=True)

    with LOCK_FILE.open("w", encoding="utf-8") as lock_fh:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log_line(log_file, "SKIP", "Another disk_monitor.py instance is already running.")
            return 0

        if args.test_alert:
            msg = (
                f"✅ 磁盘监控告警测试成功\n"
                f"主机: {socket.gethostname()}\n"
                f"时间: {now_cst_str()}\n"
                f"策略: /data 与 / 低于 {args.min_free_gb:g} GiB（/tmp 低于 {args.tmp_min_free_mb:g} MiB）时自动清理，清理后仍不足则触发本告警。"
            )
            if args.dry_run:
                log_line(log_file, "DRY-RUN", "Test alert message:\n" + msg)
                return 0
            webhook = load_webhook_url()
            if not webhook.startswith("https://"):
                log_line(log_file, "ERROR", "LARK_WEBHOOK_URL is not configured with an HTTPS URL.")
                return 2
            send_lark_message(webhook, msg)
            log_line(log_file, "OK", "Test Lark alert sent successfully.")
            return 0

        all_before, breached_before = check_mounts(args.min_free_gb, args.tmp_min_free_mb)
        summary_before = ", ".join(
            f"{x['mount']}={x['avail_mib']:.0f}MiB({x['use_pct']}%)" if x["mount"] == "/tmp"
            else f"{x['mount']}={x['avail_gib']:.2f}GiB({x['use_pct']}%)"
            for x in all_before
        )

        if not breached_before:
            log_line(log_file, "OK", f"Disk healthy: {summary_before}")
            # Clear stale alert state once healthy
            if STATE_FILE.exists() and not args.dry_run:
                STATE_FILE.unlink(missing_ok=True)
            return 0

        breached_names = ", ".join(x["mount"] for x in breached_before)
        log_line(log_file, "WARN", f"Low disk space detected on [{breached_names}]: {summary_before}. Triggering cleanup...")

        # Step 1: Run disk_cleanup.sh
        cmd = [str(CLEANUP_SCRIPT)]
        if args.dry_run:
            cmd.append("--dry-run")
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        log_line(log_file, "INFO", f"Cleanup exited with code {proc.returncode}")

        # Step 2: Re-check disk space
        all_after, breached_after = check_mounts(args.min_free_gb, args.tmp_min_free_mb)
        summary_after = ", ".join(
            f"{x['mount']}={x['avail_mib']:.0f}MiB({x['use_pct']}%)" if x["mount"] == "/tmp"
            else f"{x['mount']}={x['avail_gib']:.2f}GiB({x['use_pct']}%)"
            for x in all_after
        )

        if not breached_after:
            log_line(log_file, "RECOVERED", f"Disk space recovered after cleanup: {summary_after}")
            if STATE_FILE.exists() and not args.dry_run:
                STATE_FILE.unlink(missing_ok=True)
            return 0

        # Step 3: Still below threshold -> Lark alert with cooldown
        log_line(log_file, "ALERT", f"Disk space STILL below threshold after cleanup: {summary_after}")
        state = load_alert_state()
        if not should_send_alert(state, breached_after, args.cooldown_hours) and not args.dry_run:
            log_line(log_file, "INFO", f"Alert suppressed by {args.cooldown_hours:g}h cooldown.")
            return 0

        message = build_alert_message(breached_before, breached_after, all_after)
        if args.dry_run:
            log_line(log_file, "DRY-RUN", "Would send Lark alert:\n" + message)
            return 0

        webhook = load_webhook_url()
        if not webhook.startswith("https://"):
            log_line(log_file, "ERROR", "Cannot send Lark alert: LARK_WEBHOOK_URL missing or invalid.")
            return 2

        try:
            send_lark_message(webhook, message)
            save_alert_state({
                "last_alert_epoch": now_utc().timestamp(),
                "last_alert_time": now_cst_str(),
                "last_avail_bytes": {x["mount"]: x["avail_bytes"] for x in breached_after},
            })
            log_line(log_file, "OK", "Lark disk alert sent successfully.")
        except Exception as exc:
            log_line(log_file, "ERROR", f"Failed to send Lark alert: {exc}")
            return 1

        # Clean monitor logs older than 30 days
        cutoff = now_utc().timestamp() - 30 * 86400
        for old_log in LOG_DIR.glob("disk_monitor_*.log"):
            try:
                if old_log.stat().st_mtime < cutoff:
                    old_log.unlink()
            except OSError:
                pass

    return 0


if __name__ == "__main__":
    sys.exit(main())
