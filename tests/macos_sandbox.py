"""The macOS code (launchd timer, notifications, processes) and the `reset` action, in a throwaway Hermes home.

    SB=$(mktemp -d ~/.cache/hap-sandbox.XXXX)
    HERMES_HOME=$SB <Hermes' Python> tests/macos_sandbox.py
    rm -rf "$SB"

Runs on any system: `core.MACOS` is switched on and `macsys.run` is replaced by a stand-in launchd. On a Mac
with HAP_REAL_MACOS=1 it also loads a real LaunchAgent under a throwaway label, waits for its run and removes
it. No provider is called.
"""
import contextlib
import importlib.util
import io
import os
import plistlib
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

HOME = os.environ.get("HERMES_HOME", "")
if not HOME or Path(HOME).resolve().is_relative_to((Path.home() / ".hermes").resolve()):
    sys.exit("Set HERMES_HOME to a sandbox outside ~/.hermes first (see the docstring).")
SB = Path(HOME)
sys.path.insert(0, os.environ.get("HERMES_AGENT_DIR", str(Path.home() / ".hermes" / "hermes-agent")))
from agent.credential_pool import PooledCredential, load_pool  # noqa: E402

PLUGIN = Path(__file__).resolve().parent.parent / "plugins" / "account-pool"
spec = importlib.util.spec_from_file_location("hap_core", PLUGIN / "__init__.py")
core = importlib.util.module_from_spec(spec)
spec.loader.exec_module(core)
mac = core.macsys
failures = []


def check(cond, what):
    print(("ok   - " if cond else "FAIL - ") + what)
    if not cond:
        failures.append(what)


def run(provider="anthropic", action="setup", **kw):
    args = SimpleNamespace(provider=provider, action=action, target=None, until=None, threshold=None, dry_run=False,
                           hours=None, minutes=None, yes=False, key=False, every=None, chart=False, only=None,
                           timer=False, strategy=False, undo=False, force=False)
    vars(args).update(kw)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        try:
            rc = core._dispatch(args)
        except SystemExit as x:
            rc = x.code if isinstance(x.code, int) else 1
            print(x.code)
    return rc, out.getvalue()


# ── a stand-in launchd ───────────────────────────────────────────────────────
JOB, CALLS = {}, []
GUI = [True]
real_run, real_plist = mac.run, mac.plist_path


def fake_run(args, timeout=30):
    CALLS.append(args)
    if args[0] != "launchctl":
        return 0, ""
    verb, target = args[1], args[2]
    if verb == "print":
        if target.count("/") == 1:
            return (0, "") if target.startswith("user/") or GUI[0] else (113, "no domain")
        if JOB.get("target") != target:
            return 113, "Could not find service"
        return 0, (f"{target} = {{\n\tstate = {JOB['state']}\n\trun interval = 300 seconds\n"
                   f"\tlast exit code = {JOB['exit']}\n}}")
    if verb == "bootstrap":
        if JOB:
            return 5, "Bootstrap failed: 5: Input/output error"
        JOB.update(target=f"{target}/{mac.LABEL}", state="not running", exit="(never exited)")
    if verb == "bootout":
        JOB.clear()
    return 0, ""


core.WINDOWS, core.MACOS = False, True
mac.run = fake_run
mac.plist_path = lambda: SB / "LaunchAgents" / f"{mac.LABEL}.plist"
core._tty = lambda: False
if not hasattr(os, "getuid"):
    os.getuid = lambda: 501
(SB / "config.yaml").write_text("plugins:\n  enabled: [account-pool]\n", encoding="utf-8")
pool = load_pool("anthropic")
for i, name in enumerate(("alice", "bob")):
    pool.add_entry(PooledCredential(provider="anthropic", id=f"oa000{i}", label=f"{name}@example.com",
                                    auth_type="oauth", priority=i, source="manual", access_token=f"fake-{name}",
                                    expires_at_ms=int((time.time() + 86400) * 1000)))

# ── setup --timer ────────────────────────────────────────────────────────────
rc, text = run(timer=True)
check(rc == 1 and "a launchd agent" in text and not JOB and not mac.plist_path().exists(), "the plan names launchd and writes nothing")
rc, text = run(timer=True, yes=True)
script = mac.task_dir(SB) / mac.SCRIPT_NAME
body = script.read_text(encoding="utf-8")
job = plistlib.loads(mac.plist_path().read_bytes())
check(rc == 0 and JOB.get("target", "").startswith("gui/"), "--timer loads the agent into the desktop session")
check(job["StartInterval"] == 300 and job["RunAtLoad"] and job["ProgramArguments"] == ["/bin/sh", str(script)],
      "plist: at login and every 5 minutes")
check("account all balance >>balance.log 2>&1" in body and "HERMES_ACCOUNT_POOL_TIMER=1" in body
      and f"HERMES_HOME={SB}" in body, "script: every provider, marked as the timer, the custom Hermes home")
check(os.name == "nt" or subprocess.run(["/bin/sh", "-n", str(script)]).returncode == 0, "script: valid sh")
rc, text = run(timer=True, yes=True)
check(rc == 0 and "Nothing to change." in text and "active" in text, "--timer again: nothing to change")
check(core._timer_active() and core._timer_follows_pool(), "the timer is seen as active, for every provider")
quoted = mac.command("/Users/a b/bin/hermes", "all", " --threshold 85")
mac.write_script(SB, [quoted], None, "x")
check(mac.read_lines(SB) == {"all": quoted}, "a path with a space and hand-set options are read back as written")
JOB.clear()
rc, text = run(timer=True, yes=True)
check(rc == 0 and JOB and "--threshold 85" in script.read_text(), "a stopped timer is started, hand-set options kept")
JOB.clear()
GUI[0] = False
mac.install(SB)
check(JOB["target"].startswith("user/"), "without a desktop session the user domain takes it")
GUI[0] = True

# ── state, doctor ────────────────────────────────────────────────────────────
info = core._timer_info()
check(info["active"] and info["last"] == "never" and info["result"] == "success" and "stuck" not in info, "loaded, not run yet")
core._TIMER_PROC[:] = [True]
seen = []
real_every, core._balance_every = core._balance_every, lambda a: seen.append(core._load_json(core._timer_run_path(), {})) or 0
rc, _ = run("all", "balance")
info = core._timer_info()
check(rc == 0 and "end" not in seen[0] and abs(info["last_ts"] - time.time()) < 5 and info["next_ts"] > time.time() + 280,
      "a timer run records its start and end; last and next run are known")
core._balance_every = real_every
core._TIMER_PROC[:] = [False]
JOB["exit"] = "127"
doc = core._doctor_checks("anthropic")
check(any(lv == "fail" and "exit-code 127" in t and "balance.log" in t for lv, t in doc), "doctor: a failed run names the log")
JOB["exit"] = "0"
core._atomic_json(core._timer_run_path(), {"start": time.time() - 700})
check(core._timer_info()["result"] == "did not finish", "a run that was stopped midway is not reported as a success")
core._atomic_json(core._timer_run_path(), {"start": time.time() - 7200, "end": time.time() - 7190, "rc": 0})
doc = core._doctor_checks("anthropic")
check(any(lv == "warn" and "while the Mac sleeps" in t for lv, t in doc), "doctor: no run for long is a warning")
check(not any("systemd" in t or "systemctl" in t for _, t in doc), "doctor never mentions systemd on a Mac")

# ── notifications ────────────────────────────────────────────────────────────
CALLS.clear()
evil = 'x" & (do shell script "id") & "'
check(core._desktop_send("Hermes", evil) and CALLS[-1][-2:] == ["Hermes", evil]
      and not any(evil in a for a in CALLS[-1][:-1]), "notification text is an argument, never script source")

# ── a limit that was reset early ─────────────────────────────────────────────
READ = {"alice@example.com": 10.0, "bob@example.com": 20.0}
real_full = core._usage_full
core._usage_full = lambda p, e: (READ[e.label], time.time() + 9000, "")
BOB = "oa0001"


def limit(code=429, hold=86400, age=3600):
    pl = load_pool("anthropic")
    pl.mark_exhausted_and_rotate(status_code=code, credential_id=BOB,
                                 error_context={"reason": "usage_limit_reached", "message": "limit", "reset_at": time.time() + hold})
    now = time.time
    entry = core._find_entry(pl, BOB)
    return SimpleNamespace(**{**{k: getattr(entry, k, None) for k in ("id", "label", "last_status", "last_error_code",
                              "last_error_reason", "last_error_message", "last_error_reset_at")}, "last_status_at": now() - age})


check(core._limit_lifted(limit(), (20.0, None), 90), "held for a 429, live usage low again: lifted")
check(not core._limit_lifted(limit(), (95.0, None), 90), "still at the limit: kept out")
check(not core._limit_lifted(limit(age=60), (20.0, None), 90), "a fresh 429: kept out")
check(not core._limit_lifted(limit(hold=300), (20.0, None), 90), "a short hold: left to end by itself")
limit()
real_lifted = core._limit_lifted              # an hour later, without moving the clock Hermes' pool stamps with
core._limit_lifted = lambda e, u, t: real_lifted(SimpleNamespace(**{**{k: getattr(e, k, None) for k in (
    "id", "label", "last_status", "last_error_code", "last_error_reason", "last_error_message", "last_error_reset_at")},
    "last_status_at": time.time() - 3600}), u, t)
rc, text = run(action="balance")
core._limit_lifted = real_lifted
check(rc == 0 and "release bob@example.com (20%): its limit was reset early" in text
      and core._entry_state(core._find_entry(load_pool("anthropic"), BOB)) == "active", "balance puts it back in rotation")
READ["alice@example.com"] = 60.0
rc, text = run(action="balance")
check([e.label for e in core._rotation("anthropic")][0] == "bob@example.com", "balance puts the least-used account first")

# ── reset: anthropic (on its page) ───────────────────────────────────────────
READ["bob@example.com"] = 100.0
limit()
rc, text = run(action="reset", target="bob@example.com")
check(rc == 1 and "https://claude.ai/settings/usage" in text and "Sign in as bob@example.com" in text
      and core._entry_state(core._find_entry(load_pool("anthropic"), BOB)) == "LIMITED", "at the limit: says where, changes nothing")
READ["bob@example.com"] = 0.0
rc, text = run(action="reset", target="bob@example.com")
check(rc == 0 and "Back in rotation: bob" in text
      and core._entry_state(core._find_entry(load_pool("anthropic"), BOB)) == "active", "after the reset: back in rotation at once")
rc, text = run(action="reset")
check(rc == 0 and "alice@example.com" in text and "bob@example.com" in text, "without a target: the list")
rc, text = run(action="list", force=True)
check(rc == 2 and "--force only applies to: reset" in text, "--force on another action is refused")
core._usage_full = lambda p, e: None
rc, text = run(action="reset", target="bob@example.com")
check(rc == 1 and "nothing was changed" in text, "unreadable usage: nothing is done")

# ── reset: openai-codex (redeemed through Hermes) ────────────────────────────
import agent.account_usage as au  # noqa: E402

cx = core.providers.get("openai-codex")
load_pool("openai-codex").add_entry(PooledCredential(
    provider="openai-codex", id="cx0001", label="cara@example.com", auth_type="oauth", priority=0, source="manual",
    access_token="fake-cx", refresh_token="rt"))
core._refresh_if_expired = lambda p, pl, e: e
SAVED, USED, SPENT = [2], [100.0], []


def codex_usage(p, e):
    cx.last_resets = SAVED[0]
    return USED[0], time.time() + 9000, "5h 100%"


def redeem(*, base_url=None, api_key=None, force=False):
    SPENT.append((api_key, force))
    return au.CodexResetRedeemResult(status="reset", message="done", available_count=1, windows_reset=2)


core._usage_full = codex_usage
au.redeem_codex_reset_credit = redeem
rc, text = run("openai-codex", "reset", target="cara@example.com")
check(rc == 1 and "cannot be undone" in text and not SPENT, "codex: without a yes nothing is spent")
USED[0] = 40.0
rc, text = run("openai-codex", "reset", target="cara@example.com", yes=True)
check(rc == 1 and "--force" in text and not SPENT, "codex: below the limit it is refused, also with --yes")
USED[0], SAVED[0] = 100.0, 0
rc, text = run("openai-codex", "reset", target="cara@example.com", yes=True)
check(rc == 1 and "no saved reset" in text and not SPENT, "codex: none saved")
SAVED[0] = 2
load_pool("openai-codex").mark_exhausted_and_rotate(status_code=429, credential_id="cx0001", error_context={
    "reason": "rate_limit_error", "message": f"{core.MARK} x", "reset_at": time.time() + 9000})
rc, text = run("openai-codex", "reset", target="cara@example.com", yes=True)
check(rc == 0 and SPENT == [("fake-cx", False)] and "fake-cx" not in text
      and core._entry_state(core._find_entry(core._pool("openai-codex"), "cx0001")) == "active",
      "codex: one is spent, on that account only, and it is back in rotation")
check(any(a["kind"] == "reset" for a in core._read_activity("openai-codex", 0)), "the reset is in the activity log")
core._usage_full = real_full

# ── undo ─────────────────────────────────────────────────────────────────────
core._pool_providers = lambda: ["anthropic", "openai-codex"]
rc, text = run(undo=True, yes=True)
check(rc == 0 and list(mac.read_lines(SB)) == ["openai-codex"] and JOB, "undo for one provider keeps the timer for the other")
rc, text = run("openai-codex", undo=True, yes=True)
check(rc == 0 and not JOB and not mac.plist_path().exists() and not script.exists(), "undo for the last one removes agent and files")

# ── processes, on this system ────────────────────────────────────────────────
mac.run = real_run
if os.name != "nt":
    kid = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "gateway", "run"])
    time.sleep(0.3)
    check(core._process_kind(kid.pid) == "gateway" and core._process_kind(os.getpid()) == "session", "process kind without /proc")
    kid.kill()
    kid.wait()
    check(core._process_kind(kid.pid) is None, "an ended process")

# ── the real launchd ─────────────────────────────────────────────────────────
if sys.platform == "darwin" and os.environ.get("HAP_REAL_MACOS") == "1":
    mac.LABEL = f"hap-test-{os.getpid()}"
    mac.plist_path = real_plist
    fake = SB / "fake hermes"
    fake.write_text('#!/bin/sh\necho "ran $* timer=$HERMES_ACCOUNT_POOL_TIMER home=$HERMES_HOME"\nexit 3\n')
    fake.chmod(0o755)
    try:
        mac.write_script(SB, [mac.command(str(fake), "all")], str(SB), "test")
        mac.install(SB)
        deadline = time.time() + 20
        while time.time() < deadline and not (mac.query() or {}).get("exit"):
            time.sleep(0.5)
        log = mac.log_path(SB).read_text()
        check(f"ran account all balance timer=1 home={SB}" in log, "real launchd: the agent ran the command with its environment")
        check((mac.query() or {}).get("exit") == 3 and mac.query()["interval"] == 300, "real launchd: exit code and interval are read")
        mac.install(SB)
        check(mac.query() is not None, "real launchd: installing over a loaded agent works")
    finally:
        mac.remove(SB)
    check(mac.query() is None and not mac.plist_path().exists(), "real launchd: removed")

print(f"\n{len(failures)} failure(s)")
sys.exit(1 if failures else 0)
