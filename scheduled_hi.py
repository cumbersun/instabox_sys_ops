#!/usr/bin/env python3
"""Install a daily UTC+8 timer that sends hi to local CLI clients."""

import argparse
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys

UNIT = "system-ops-scheduled-hi"
SCHEDULE_HOST = "instabox-mydev"
TIMEZONE = "Etc/GMT-8"
DEFAULT_END = "21:00"
CLIENT_COMMANDS = {
    "codex": ["exec", "--ephemeral", "--skip-git-repo-check", "hi"],
    "agy": ["--print", "hi"],
}


def clock_minutes(value):
    if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
        raise argparse.ArgumentTypeError("Use HH:MM in 24-hour time")
    hours, minutes = map(int, value.split(":"))
    return hours * 60 + minutes


def interval_minutes(value):
    match = re.fullmatch(r"([0-9]{1,4})(h|m)", value)
    if not match or int(match[1]) == 0:
        raise argparse.ArgumentTypeError("Use a positive interval such as 5h or 90m")
    return int(match[1]) * (60 if match[2] == "h" else 1)


def unit_arg(value):
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$") + '"'


def install(clients, times):
    units = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd/user"
    units.mkdir(parents=True, exist_ok=True)
    command = [sys.executable, str(Path(__file__).resolve()),
               "run", "--clients", *clients]
    service = (
        f"[Unit]\nDescription=Send hi to local CLI clients\nConditionHost={SCHEDULE_HOST}\n\n"
        "[Service]\nType=oneshot\nWorkingDirectory=%h\n"
        "Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin\n"
        "TimeoutStartSec=11min\n"
        f"ExecStart={' '.join(map(unit_arg, command))}\n"
    )
    calendar = "".join(f"OnCalendar=*-*-* {time}:00 {TIMEZONE}\n" for time in times)
    timer = (
        f"[Unit]\nDescription=Daily hi prompts in UTC+8\nConditionHost={SCHEDULE_HOST}\n\n"
        f"[Timer]\n{calendar}AccuracySec=1s\nPersistent=false\n\n"
        "[Install]\nWantedBy=timers.target\n"
    )
    for suffix, contents in (("service", service), ("timer", timer)):
        (units / f"{UNIT}.{suffix}").write_text(contents, encoding="utf-8")
    systemctl = ["systemctl", "--user"]
    subprocess.run([*systemctl, "daemon-reload"], check=True)
    subprocess.run([*systemctl, "enable", f"{UNIT}.timer"], check=True)
    subprocess.run([*systemctl, "restart", f"{UNIT}.timer"], check=True)


def send_hi(clients):
    failed = False
    for client in clients:
        try:
            print(f"Sending hi via {client}", flush=True)
            env = os.environ.copy()
            if client == "agy":
                env.setdefault("SSH_CLIENT", "1")
            subprocess.run(
                [client, *CLIENT_COMMANDS[client]], stdin=subprocess.DEVNULL,
                env=env, timeout=300, check=True,
            )
        except (OSError, subprocess.SubprocessError) as error:
            print(f"{client}: {error}", file=sys.stderr, flush=True)
            failed = True
    return int(failed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("install", "show", "run"))
    parser.add_argument("--clients", nargs="+", choices=tuple(CLIENT_COMMANDS),
                        default=list(CLIENT_COMMANDS), help="default: codex agy")
    parser.add_argument("--start", type=clock_minutes, default="06:00", help="default: 06:00")
    parser.add_argument("--interval", type=interval_minutes, default="5h", help="default: 5h")
    parser.add_argument("--end", type=clock_minutes, default=DEFAULT_END, help="default: 21:00")
    args = parser.parse_args()
    clients = list(dict.fromkeys(args.clients))
    if args.action == "run":
        return send_hi(clients)
    if args.start > args.end:
        parser.error("--start must be at or before --end")
    times = [f"{minute // 60:02d}:{minute % 60:02d}"
             for minute in range(args.start, args.end + 1, args.interval)]
    print(f"UTC+8: {', '.join(times)} | clients: {', '.join(clients)}", flush=True)
    if args.action == "install":
        if socket.gethostname() != SCHEDULE_HOST:
            parser.error(f"The timer can only be installed on {SCHEDULE_HOST}")
        missing = [client for client in clients if shutil.which(client) is None]
        if missing:
            parser.error(f"CLI not found: {', '.join(missing)}")
        install(clients, times)
    return 0


if __name__ == "__main__":
    sys.exit(main())
