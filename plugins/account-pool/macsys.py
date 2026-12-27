"""macOS pieces of the account-pool plugin: the balance timer as a launchd LaunchAgent, desktop
notifications through osascript, and the command line of a process (macOS has no /proc).

Every call to launchctl and osascript goes through `run()`, so the sandbox tests replace it with a
recorder and exercise this module on any system. The core calls these functions only on macOS.

The timer is one script in `<Hermes home>/account-pool-timer/` plus one LaunchAgent:

    balance.sh    the commands, one line per run (`"...hermes" account all balance`), output to
                  balance.log in the same folder (kept under 1 MB). The core reads and rewrites these
                  lines the way it reads the systemd service's ExecStart lines on Linux.
    plist         ~/Library/LaunchAgents/hermes-account-balance.plist: at login and every 5 minutes. launchd
                  never starts a second run while one is going, and runs once after the Mac was asleep.
"""
from __future__ import annotations

import os
import plistlib
import re
import shlex
import subprocess
import time
from pathlib import Path

LABEL = "hermes-account-balance"
INTERVAL = 300
RUN_LIMIT = 600                     # seconds one run may take; launchd has no limit of its own
LOG_NAME = "balance.log"
SCRIPT_NAME = "balance.sh"
REDIRECT = f" >>{LOG_NAME} 2>&1"
# A command line as balance.sh holds it: the quoted hermes path, then `account <provider> balance [opts]`.
_LINE = re.compile(r"^((?:'[^\n]*?'|\S+)\s+account\s+(\S+)\s+balance\b.*?)(?:\s*>>\s*" + re.escape(LOG_NAME)
                   + r"\s+2>&1)?(?:\s*\|\|\s*rc=\$\?)?\s*$", re.M)


def run(args: list, timeout: float = 30) -> tuple:
    """Run a macOS tool. Returns (exit code, output text). Replaced in tests."""
    try:
        r = subprocess.run(args, capture_output=True, text=True, errors="replace", timeout=timeout,
                           stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return 124, f"{Path(args[0]).name} timed out after {timeout:.0f}s"
    except OSError as x:
        return 1, f"{Path(args[0]).name} could not start: {x}"
    return r.returncode, (r.stdout + r.stderr).strip()


# ── the timer's files ────────────────────────────────────────────────────────

def task_dir(root: Path) -> Path:
    return Path(root) / "account-pool-timer"


def log_path(root: Path) -> Path:
    return task_dir(root) / LOG_NAME


def plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def read_lines(root: Path) -> dict:
    """{provider or "all": its command line, without the log redirect}, in file order; {} without the file."""
    try:
        text = (task_dir(root) / SCRIPT_NAME).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    return {m.group(2): m.group(1).rstrip() for m in _LINE.finditer(text)}


def command(hermes: str, provider: str, opts: str = "") -> str:
    return f"{shlex.quote(str(hermes))} account {provider} balance{opts}"


def _write(path: Path, data: bytes, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def write_script(root: Path, lines: list, home: str | None, description: str) -> Path:
    """Write balance.sh with the given command lines. `home`: a custom HERMES_HOME to set, None for the
    default one. launchd starts jobs with a bare PATH, so the script sets one."""
    path = task_dir(root) / SCRIPT_NAME
    body = ["#!/bin/sh", f"# {description}",
            "# Written by `hermes account <provider> setup --timer`; launchd runs it every "
            f"{INTERVAL // 60} minutes.",
            'cd "$(dirname "$0")" || exit 1',
            "umask 077",
            'export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"',
            "export HERMES_ACCOUNT_POOL_TIMER=1"]
    if home:
        body.append(f"export HERMES_HOME={shlex.quote(home)}")
    body += [f'if [ "$(stat -f %z {LOG_NAME} 2>/dev/null || echo 0)" -gt 1048576 ]; then mv -f {LOG_NAME} {LOG_NAME}.1; fi',
             "rc=0"]
    body += [f"{line}{REDIRECT} || rc=$?" for line in lines]
    body.append("exit $rc")
    _write(path, ("\n".join(body) + "\n").encode("utf-8"), 0o700)
    return path


def plist(script: Path) -> bytes:
    return plistlib.dumps({
        "Label": LABEL,
        "ProgramArguments": ["/bin/sh", str(script)],
        "RunAtLoad": True,
        "StartInterval": INTERVAL,
        "ProcessType": "Background",
        # A Mac reached over SSH may have no desktop session: the job then lives in the user domain.
        "LimitLoadToSessionType": ["Aqua", "Background"],
        "StandardOutPath": "/dev/null",
        "StandardErrorPath": str(script.parent / LOG_NAME),
    })


# ── the LaunchAgent ──────────────────────────────────────────────────────────

def _domains() -> list:
    uid = os.getuid()
    return [f"gui/{uid}", f"user/{uid}"]


def query() -> dict | None:
    """{domain, running, interval, exit} of the loaded LaunchAgent, or None when launchd does not have it."""
    for domain in _domains():
        rc, out = run(["launchctl", "print", f"{domain}/{LABEL}"])
        if rc:
            continue
        state = re.search(r"^\s*state = (.+)$", out, re.M)
        every = re.search(r"^\s*run interval = (\d+)", out, re.M)
        code = re.search(r"^\s*last exit code = (-?\d+)", out, re.M)
        return {"domain": domain, "running": bool(state and state.group(1).strip() == "running"),
                "interval": int(every.group(1)) if every else INTERVAL,
                "exit": int(code.group(1)) if code else None}
    return None


def _bootout() -> None:
    for domain in _domains():
        if run(["launchctl", "print", f"{domain}/{LABEL}"])[0]:
            continue
        run(["launchctl", "bootout", f"{domain}/{LABEL}"])
        for _ in range(20):                       # bootout returns before launchd let go of the job
            if run(["launchctl", "print", f"{domain}/{LABEL}"])[0]:
                break
            time.sleep(0.25)


def install(root: Path) -> None:
    """Write the plist and load it (replacing a loaded one). RunAtLoad starts the first run at once.
    RuntimeError with launchctl's message when no domain takes it."""
    path = plist_path()
    _write(path, plist(task_dir(root) / SCRIPT_NAME), 0o644)
    _bootout()
    last = ""
    for domain in _domains():
        if run(["launchctl", "print", domain])[0]:
            continue                              # no desktop session: only the user domain exists
        run(["launchctl", "enable", f"{domain}/{LABEL}"])
        for attempt in range(3):
            rc, last = run(["launchctl", "bootstrap", domain, str(path)])
            if rc == 0:
                return
            time.sleep(0.5 * attempt)
    raise RuntimeError(f"launchd refused the timer: {last or 'no launchd session for this user'}")


def remove(root: Path) -> None:
    _bootout()
    for path in (plist_path(), task_dir(root) / SCRIPT_NAME):
        path.unlink(missing_ok=True)


# ── notifications, processes ─────────────────────────────────────────────────

def notify(title: str, body: str) -> bool:
    """Show a notification. The texts are arguments of the script, never part of its source."""
    return run(["/usr/bin/osascript", "-e", "on run argv", "-e",
                "display notification (item 2 of argv) with title (item 1 of argv)", "-e", "end run",
                title, body], timeout=15)[0] == 0


def cmdline(pid: int) -> list:
    """The arguments of a running process. OSError when they cannot be read."""
    try:
        import psutil                              # exact arguments; Hermes ships it
        return psutil.Process(pid).cmdline()
    except ImportError:
        pass
    except Exception as x:                         # NoSuchProcess, AccessDenied, ZombieProcess
        raise OSError(str(x)) from None
    rc, out = run(["/bin/ps", "-ww", "-o", "command=", "-p", str(int(pid))])
    if rc:
        raise OSError(out or f"no process {pid}")
    return out.split()
