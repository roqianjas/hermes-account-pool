"""`hermes account` — manage accounts in the Hermes credential pool.

Every command follows one pattern:

    hermes account <provider> <action> [target] [options]

    hermes account <provider> list             accounts in rotation + parked accounts
    hermes account <provider> check            health: dead, rate-limited, wrong label, duplicate
    hermes account <provider> usage            live usage per account (providers with a usage adapter)
    hermes account <provider> park <target>    hold an account out of rotation, keep its login
    hermes account <provider> unpark <target>  put a parked account back into rotation
    hermes account <provider> balance          order accounts by live usage, bench nearly-full ones
    hermes account <provider> who|report|relogin|doctor|notify   (see `hermes account help`)
    hermes account <provider> setup            profiles, session tracking and timer after install
    hermes account <provider> wake             start the 5-hour window of idle accounts (one tiny request)
    hermes account <provider> privacy on|off   mask emails in the output, alerts and the Accounts page
    hermes account help | hermes account <provider> help

`balance` is meant to run on a timer with `credential_pool_strategies.<provider>:
fill_first`: new sessions then always start on the least-used account, and an
account above the threshold is benched until its usage window resets.

Provider-specific code (usage, real identity, wake) lives in providers.py as
adapters; everything else works for every pool provider.

Logins stay in Hermes. Pool changes go through the credential pool API
(remove_index, add_entry, move_entry, mark_exhausted_and_rotate, reset_status,
try_refresh_matching), reads of other profiles through read_credential_pool, and
sign-ins through `hermes auth add`, so locking, token refresh and the auth.json
format stay owned by Hermes. A parked account stays in the pool, marked exhausted
(reason "parked") until its end time; $HERMES_HOME/account-pool-parking.json
(mode 600) lists the parks by label, id and time, never a token.
"""
from __future__ import annotations

import builtins
import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

MARK = "[account-pool]"

_OUT = threading.local()


def _p(*args, sep: str = " ", end: str = "\n") -> None:
    """print() that the desktop backend can capture per thread (redirect_stdout is process-wide).

    With email masking on (`privacy on`) emails are masked in what is shown; the activity log
    gets the real text, so turning masking off later shows the real emails again."""
    text = sep.join(str(a) for a in args)
    shown = _mask(text) if _private() else text
    stream = getattr(_OUT, "buf", None)
    if stream is None:
        builtins.print(shown, end=end)
    else:
        stream.write(shown + end)
    rec = getattr(_OUT, "rec", None)
    if rec is not None:
        rec.append(text)


_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
_PRIVATE: dict = {}           # settings file -> (mtime, masking on)


def _mask_email(addr: str) -> str:
    """alice@example.com -> al•••e@e•••.com: enough to tell accounts apart, not enough to read them.
    The page masks with the same rule (maskEmail in desktop/plugin.js)."""
    local, _, domain = addr.partition("@")
    host, _, tld = domain.rpartition(".")
    return f"{_mask_local(local)}@{host[:1]}•••.{tld}"


def _mask_local(name: str) -> str:
    """The name part: first two letters and the last one, or only the first for four letters or fewer."""
    return f"{name[:2]}•••{name[-1]}" if len(name) > 4 else f"{name[:1]}•••"


_EMAIL_COL = re.compile(_EMAIL.pattern + r"( {2,})?")


def _mask(text) -> str:
    """Mask every email in a text. An email followed by two or more spaces is a table column: the
    padding is adjusted so the next column stays where it was."""
    def one(m):
        addr, pad = m.group(0).rstrip(" "), m.group(1) or ""
        masked = _mask_email(addr)
        return masked + (" " * max(1, len(addr) + len(pad) - len(masked)) if pad else "")
    return _EMAIL_COL.sub(one, str(text))


def _private() -> bool:
    """True when email masking is on (account-pool.json "mask_emails"). Re-read only when the file changes."""
    try:
        path = _config_path()
        mtime = path.stat().st_mtime_ns
    except Exception:
        return False
    hit = _PRIVATE.get(str(path))
    if hit is None or hit[0] != mtime:
        hit = (mtime, bool(_load_json(path, {}).get("mask_emails")))
        _PRIVATE[str(path)] = hit
    return hit[1]


@contextmanager
def _capture():
    """Collect everything _p() writes in this thread; yields the buffer."""
    prev = getattr(_OUT, "buf", None)
    _OUT.buf = io.StringIO()
    try:
        yield _OUT.buf
    finally:
        _OUT.buf = prev


def _load_module(name: str, filename: str):
    import importlib.util
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(filename))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_providers():
    return _load_module("account_pool_providers", "providers.py")


providers = _load_providers()
winsys = _load_module("account_pool_winsys", "winsys.py")      # Task Scheduler, toasts, junctions
macsys = _load_module("account_pool_macsys", "macsys.py")      # launchd, notifications on macOS
tracker = _load_module("account_pool_tracker_hook", "tracker.py")   # session tracking (post_api_request hook)
WINDOWS = os.name == "nt"
MACOS = sys.platform == "darwin"


def _quiet() -> dict:
    """subprocess options for a child that needs no window: on Windows a console program started from
    Hermes Desktop's backend (which has no console) would otherwise flash a window."""
    return {"creationflags": winsys.NO_WINDOW} if WINDOWS else {}


def _replace(src, dst) -> None:
    """os.replace; on Windows it waits out a reader that has the target open for a moment."""
    if WINDOWS:
        winsys.replace(src, dst)
    else:
        os.replace(src, dst)


@contextmanager
def _file_lock(path: Path, timeout: float = 120):
    """An exclusive lock between processes, held for the `with` block: flock on Linux and macOS, a byte
    lock (msvcrt) on Windows, which has no fcntl."""
    with open(path, "a+b") as fh:
        if not WINDOWS:
            import fcntl
            fcntl.flock(fh, fcntl.LOCK_EX)
            yield
            return
        import msvcrt
        deadline = time.monotonic() + timeout
        while True:
            fh.seek(0)
            try:
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise TimeoutError(f"{path.name} stayed locked for {timeout:.0f} s")
                time.sleep(0.05)
        try:
            yield
        finally:
            fh.seek(0)
            try:
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass


# ── storage ──────────────────────────────────────────────────────────────────

def _home() -> Path:
    try:
        from hermes_constants import get_hermes_home
        return Path(get_hermes_home())
    except Exception:
        return Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")


PARK_REASON = "parked"            # last_error_reason of a parked pool entry: `hermes auth list` shows "exhausted parked"
PARK_HOLD = 30 * 86400            # a park without --until is held this long; every balance run renews it
PARK_KEYS = ("_provider", "id", "label", "_parked_at", "_parked_at_h", "_until", "_until_h", "_by")


def _parked_path() -> Path:
    """Which pool entries are parked, and until when. Labels, ids and times only: a parked account stays in
    Hermes' pool (auth.json), held out of rotation there."""
    return _home() / "account-pool-parking.json"


def _legacy_parked_paths() -> list:
    """Park files of account-pool 3.x and of the earlier plugin. They held whole logins; _migrate_parked()
    moves those back into Hermes' pool and deletes the file."""
    return [_home() / "account-pool-parked.json", _home() / "akun-claude-parked.json"]


def _norm(provider: str) -> str:
    try:
        from hermes_cli.auth_commands import _normalize_provider
        return _normalize_provider(provider)
    except Exception:
        return (provider or "").strip().lower()


def _load_parked(path: Path) -> list[dict]:
    if not path.exists():
        return []
    try:
        items = json.loads(path.read_text(encoding="utf-8")).get("parked", [])
    except Exception:
        raise SystemExit(f"Parked-accounts file is corrupt: {path}")
    out = []
    for it in items if isinstance(items, list) else []:
        if isinstance(it, dict) and it.get("id"):
            it.setdefault("_provider", "anthropic")
            out.append(it)
    return out


def _read_parked() -> list[dict]:
    _migrate_parked()
    return _load_parked(_parked_path())


def _write_parked(items: list[dict]) -> None:
    """Save the park list. Only the PARK_KEYS fields are written, so no token can end up in it."""
    path = _parked_path()
    clean = [{k: it[k] for k in PARK_KEYS if k in it} for it in items]
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
        json.dump({"version": 4, "parked": clean}, fh, indent=2)
    _replace(tmp, path)
    os.chmod(path, 0o600)


def _park_mark(entry) -> bool:
    """True when Hermes holds this pool entry out of rotation as parked."""
    return (getattr(entry, "last_status", None) == "exhausted"
            and getattr(entry, "last_error_reason", None) == PARK_REASON)


def _hold_until(item: dict) -> float:
    until = item.get("_until")
    return float(until) if until else time.time() + PARK_HOLD


def _hold(pool, entry_id: str, until: float) -> bool:
    """Hold one pool entry out of rotation until `until`, with Hermes' own pool API: the entry stays in
    auth.json, marked exhausted with reason "parked" and that reset time. No HTTP status code: Hermes
    probes an exhausted Codex entry with a 429 for an early quota reset and would put it back.
    True when Hermes holds it (a DEAD entry stays DEAD, which is out of rotation as well)."""
    pool.mark_exhausted_and_rotate(status_code=None, credential_id=entry_id, error_context={
        "reason": PARK_REASON, "message": "parked by account-pool", "reset_at": until})
    after = next((e for e in pool.entries() if e.id == entry_id), None)
    return after is not None and (getattr(after, "last_status", None) == "dead" or _park_mark(after))


def _migrate_parked() -> None:
    """account-pool 3.x kept a parked account's whole login in its own file. Put every such account back
    into Hermes' pool, held out of rotation there the way `park` does now, then delete the file. Runs
    once, on first use after the update; a failure keeps the old file, so nothing is lost."""
    old = [p for p in _legacy_parked_paths() if p.exists()]
    if not old:
        return
    from agent.credential_pool import PooledCredential
    with _file_lock(_parked_path().with_suffix(".lock")):
        for path in old:
            if not path.exists():
                continue
            moved = {}
            for it in _load_parked(path):
                provider = _norm(it["_provider"])
                label = it.get("label") or it["id"]
                pool = _load_pool(provider)
                if not any(e.id == it["id"] for e in pool.entries()):
                    pool.add_entry(PooledCredential.from_dict(
                        provider, {k: v for k, v in it.items() if not k.startswith("_")}))
                parked = [p for p in _load_parked(_parked_path())
                          if not (_norm(p["_provider"]) == provider and p["id"] == it["id"])]
                if it.get("_until") and float(it["_until"]) <= time.time():
                    _write_parked(parked)
                    moved.setdefault(provider, []).append(f"{label} (back in rotation: its park time is over)")
                    continue
                rec = dict({k: it[k] for k in PARK_KEYS if k in it}, _provider=provider)
                _write_parked(parked + [rec])
                if not _hold(pool, it["id"], _hold_until(rec)):
                    raise SystemExit(f"Could not move parked account {label} into Hermes' pool; "
                                     f"{path} is kept. Run the command again.")
                moved.setdefault(provider, []).append(label)
            path.unlink()
            for provider, labels in moved.items():
                _log(provider, "park", f"Parked accounts moved into Hermes' pool (held out of rotation there): "
                                       f"{', '.join(labels)}.")


def _parked_ids(provider: str) -> set:
    return {p["id"] for p in _read_parked() if p["_provider"] == provider}


def _rotation(provider: str, pool=None) -> list:
    """The provider's pool entries that are in rotation (every entry but the parked ones), by priority."""
    pool = pool if pool is not None else _pool(provider)
    parked = _parked_ids(provider)
    return sorted((e for e in pool.entries() if e.id not in parked), key=lambda e: e.priority)


def _parked_entries(provider: str, pool) -> list:
    """[(park record, pool entry or None when it left the pool)] of the provider's parked accounts."""
    by_id = {e.id: e for e in pool.entries()}
    return [(it, by_id.get(it["id"])) for it in _read_parked() if it["_provider"] == provider]


def _hold_parks(provider: str, pool, dry: bool = False) -> list[str]:
    """Keep the park list and Hermes' pool in step (each balance run): park again an account Hermes put
    back before its time (`hermes auth reset`, an expired hold), renew open-ended parks, forget a park
    whose account left the pool, and release an entry held as parked that the list does not name."""
    actions, now = [], time.time()
    items = _read_parked()
    keep = []
    by_id = {e.id: e for e in pool.entries()}
    for it in items:
        if it["_provider"] != provider:
            keep.append(it)
            continue
        e = by_id.get(it["id"])
        if e is None:
            actions.append(f"forget the park of {it.get('label')}: it is no longer in the pool")
            continue
        keep.append(it)
        if (it.get("_until") and float(it["_until"]) <= now) or getattr(e, "last_status", None) == "dead":
            continue                                   # due (step 1 returns it) or out of rotation anyway
        until = _hold_until(it)
        try:
            reset = float(getattr(e, "last_error_reset_at", None) or 0)
        except (TypeError, ValueError):
            reset = 0.0
        if not _park_mark(e):
            actions.append(f"park {it.get('label')} again (Hermes had put it back in rotation)")
            if not dry:
                _hold(pool, e.id, until)
        elif (not it.get("_until") and reset < now + PARK_HOLD / 2) or (it.get("_until") and abs(reset - until) > 120):
            if not dry:
                _hold(pool, e.id, until)               # renew an open-ended park, or fix a moved end time
    listed = {it["id"] for it in keep if it["_provider"] == provider}
    for e in pool.entries():
        if _park_mark(e) and e.id not in listed:
            actions.append(f"release {e.label}: held as parked in Hermes, but not parked here")
            if not dry:
                pool.reset_status(e.id)
    if len(keep) != len(items) and not dry:
        _write_parked(keep)
    return actions


def _load_pool(provider: str):
    from agent.credential_pool import load_pool
    return load_pool(provider)


def _pool(provider: str):
    """Hermes' pool of the provider. A 3.x park file is moved in first: a pool loaded before the move
    would miss those accounts and take their parks for accounts that left the pool."""
    _migrate_parked()
    return _load_pool(provider)


def _entries(provider: str):
    """The accounts in rotation (parked ones excluded), by priority."""
    return _rotation(provider)


def _hhmm(ts) -> str:
    if not ts:
        return "?"
    lt = time.localtime(ts)
    if abs(ts - time.time()) > 20 * 3600:        # weekly windows: the day and its date (Wed 11 Nov 08:59)
        return f"{time.strftime('%a', lt)} {lt.tm_mday} {time.strftime('%b %H:%M', lt)}"
    return time.strftime("%H:%M", lt)


def _root() -> Path:
    """Global Hermes home (shared by every profile)."""
    home = _home()
    return home.parent.parent if home.parent.name == "profiles" else home


def _hermes_bin() -> str:
    """The `hermes` command for the timer unit and for child commands. While Hermes runs, its own launcher
    directory inside ~/.hermes comes first on PATH; that launcher is Hermes' internal layout. Prefer the command
    the user installed (~/.local/bin/hermes, or any other outside the Hermes home), which Hermes' installer keeps
    pointing at the right place across updates. On Windows that command is <Hermes home>\\bin\\hermes.exe
    (%LOCALAPPDATA%\\hermes by default), which the installer puts on the user's PATH."""
    if WINDOWS:
        homes = [_root()] + ([Path(os.environ["LOCALAPPDATA"]) / "hermes"] if os.environ.get("LOCALAPPDATA") else [])
        for home in homes:
            for name in ("hermes.exe", "hermes.cmd"):
                if (home / "bin" / name).is_file():
                    return str(home / "bin" / name)
        for d in os.environ.get("PATH", "").split(os.pathsep):
            p = shutil.which("hermes", path=d) if d else None
            if p and ".hermes" not in Path(p).parts:            # not the checkout's internal launcher
                return p
        return shutil.which("hermes") or "hermes"
    inside = {Path.home() / ".hermes", _root()}
    found = []
    for d in os.environ.get("PATH", "").split(os.pathsep):
        p = shutil.which("hermes", path=d) if d else None
        if p and p not in found:
            found.append(p)
    for p in found:
        if not any(Path(p).absolute().is_relative_to(h.absolute()) for h in inside):
            return p
    local = Path.home() / ".local/bin/hermes"
    return str(local) if local.exists() or not found else found[0]


def _hermes_env() -> dict:
    env = dict(os.environ)
    env["HERMES_HOME"] = str(_root())
    return env


def _read_yaml(path: Path) -> dict:
    """A profile's config.yaml as a dict; {} when it is missing or cannot be read. Hermes 0.21.6 and later
    read YAML with their own module (hermes_yaml, on ruamel) and no longer install PyYAML, so PyYAML is
    only the fallback for older Hermes releases."""
    try:
        from hermes_yaml import safe_load
    except ImportError:
        from yaml import safe_load
    try:
        data = safe_load(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _atomic_json(path: Path, data) -> None:
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
        json.dump(data, fh, indent=1)
    _replace(tmp, path)


def _load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


# ── settings, history, notifications ────────────────────────────────────────

CONFIG_DEFAULTS = {"notify": {"desktop": True, "telegram": "auto", "telegram_via": "default"},
                   "alert_all_above": 80,
                   # one alert per account when its weekly limit reaches this percent (again after it resets)
                   "alert_week_above": 90,
                   # a bot that uses far more than usual in the last hour (a loop, a runaway task)
                   "alert_bot": {"on": True, "usd": 15, "requests": 300, "factor": 3, "cooldown_h": 6}}


def _config_path() -> Path:
    return _root() / "account-pool.json"


def _config() -> dict:
    cfg = json.loads(json.dumps(CONFIG_DEFAULTS))
    user = _load_json(_config_path(), {})
    cfg["notify"].update(user.get("notify") or {})
    cfg["alert_bot"].update(user.get("alert_bot") or {})
    for k, v in user.items():
        if k not in ("notify", "alert_bot"):
            cfg[k] = v
    return cfg


def _history_path() -> Path:
    return _root() / "account-pool-history.jsonl"


def _record_history(provider: str, known, parked=()) -> None:
    """Append one snapshot of the usage read this run. Parked accounts are read too (their window keeps
    running, and other apps may still use them) and listed under "parked", so the pool's own numbers
    (report, forecast, chart, daily summary) leave them out: see _pool_usage."""
    path = _history_path()
    known = [(e, u) for e, u in known if e.label not in _CACHED]     # never re-record a cached value
    parked = [(e, u) for e, u in parked if e.label not in _CACHED]
    if not known and not parked:
        return
    both = known + parked
    rec = {"ts": round(time.time()), "provider": provider,
           "usage": {e.label: u[0] for e, u in both},
           "reset": {e.label: u[1] for e, u in both}}
    if parked:
        rec["parked"] = [e.label for e, _ in parked]
    win = {}
    for e, u in both:
        w = _WINDOW.get((provider, e.label))
        if w and (w[0], w[1]) != (u[0], u[1]):
            win[e.label] = [w[0], w[1]]
    if win:
        rec["win"] = win                     # the 5-hour window, when the headline value is another one
    line = json.dumps(rec)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8", newline="") as fh:
        fh.write(line + "\n")
    if path.stat().st_size > 3_000_000:              # keep ~14 days
        cutoff = time.time() - 14 * 86400
        keep = [l for l in path.read_text(encoding="utf-8").splitlines() if _load_line_ts(l) >= cutoff]
        tmp = path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write("\n".join(keep) + "\n")
        _replace(tmp, path)


def _pool_usage(rec: dict) -> dict:
    """A snapshot's usage of the accounts that were in rotation (parked readings left out)."""
    usage = rec.get("usage") or {}
    skip = rec.get("parked")
    return {k: v for k, v in usage.items() if k not in skip} if skip else usage


def _window_usage(rec: dict) -> dict:
    """A snapshot's short-window (5-hour) percent of the accounts in rotation: the headline, or the window
    kept apart in `win` when another limit (the week) was the fuller one. Load, pace, the hourly chart and
    the day's peak add these up, so 100 stays one full 5-hour window whichever limit is the headline."""
    win = rec.get("win") or {}
    return {k: float(win[k][0]) if k in win and win[k] else float(v) for k, v in _pool_usage(rec).items()}


def _load_line_ts(line: str) -> float:
    try:
        return float(json.loads(line).get("ts", 0))
    except Exception:
        return 0.0


def _read_history(provider: str, since: float, tail: int = 0) -> list[dict]:
    """Snapshots of `provider` from `since` on. tail > 0: read only the last `tail` bytes when they reach back
    to `since` (the newest hour without parsing 14 days)."""
    path = _history_path()
    if not path.exists():
        return []
    text = None
    if tail:
        with path.open("rb") as fh:
            size = fh.seek(0, 2)
            if size > tail:
                fh.seek(size - tail)
                chunk = fh.read().decode("utf-8", "replace").split("\n", 1)[-1]
                try:
                    first = json.loads(chunk.split("\n", 1)[0])
                except Exception:
                    first = {}
                if first.get("ts", since) < since:
                    text = chunk
    if text is None:
        text = path.read_text(encoding="utf-8")
    out = []
    for line in text.splitlines():
        try:
            rec = json.loads(line)
        except Exception:
            continue
        if rec.get("provider") == provider and rec.get("ts", 0) >= since:
            out.append(rec)
    return out


# ── activity log: what the timer, the command and the page changed ──────────

ACTIVITY_KEEP = 30 * 86400
ACTIVITY_MAX_BYTES = 1_000_000
_TIMER_PROC = []


def _activity_path() -> Path:
    return _root() / "account-pool-activity.jsonl"


def _in_timer() -> bool:
    """True inside a run of the balance timer: on Windows and macOS its script sets
    HERMES_ACCOUNT_POOL_TIMER=1, on Linux the systemd service's cgroup carries the unit name."""
    if not _TIMER_PROC:
        flag = os.environ.get("HERMES_ACCOUNT_POOL_TIMER") == "1"
        if not flag and not WINDOWS:
            try:
                flag = "hermes-account-balance" in Path("/proc/self/cgroup").read_text()
            except OSError:
                pass
        _TIMER_PROC.append(flag)
    return _TIMER_PROC[0]


def _by() -> str:
    """Who made a change: "page" (the Accounts page backend sets it), "timer" or "cli"."""
    return getattr(_OUT, "by", None) or ("timer" if _in_timer() else "cli")


def _log(provider: str, kind: str, text: str) -> None:
    """Append one event to the activity log. Never raises: the log must not break an action."""
    try:
        path = _activity_path()
        line = json.dumps({"ts": round(time.time(), 1), "provider": provider, "by": _by(), "kind": kind,
                           "text": str(text).strip()})
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8", newline="") as fh:
            fh.write(line + "\n")
        if path.stat().st_size > ACTIVITY_MAX_BYTES:
            cutoff = time.time() - ACTIVITY_KEEP
            keep = [l for l in path.read_text(encoding="utf-8").splitlines() if _load_line_ts(l) >= cutoff]
            if sum(len(l) + 1 for l in keep) > ACTIVITY_MAX_BYTES:
                keep = keep[len(keep) // 4:]            # still too big: drop the oldest quarter
            tmp = path.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
                fh.write("\n".join(keep) + "\n")
            _replace(tmp, path)
    except Exception:
        pass


def _read_activity(provider: str, since: float) -> list[dict]:
    path = _activity_path()
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(line)
        except Exception:
            continue
        if rec.get("provider") == provider and rec.get("ts", 0) >= since:
            out.append(rec)
    return out


# The lines of a command's output that go into the activity log, per action.
LOG_LINES = {
    "park": r"^Parked \[",
    "unpark": r"^(Unparked \[|.+ is already in rotation)",
    "remove": r"^Removed ",
    "schedule": r"^Schedule saved",
    "unschedule": r"^Schedule removed",
    "strategy": r"^(Rotation strategy \[|FAILED )",
    "notify": r"^(desktop alerts|telegram alerts|Telegram alerts (are now|go to)|Daily summary (on|off)|Bot alerts)",
    "wake": r"^(Automatic wake (on|off)|Wake model)",
    "privacy": r"^Email masking (on|off)",
    "reset": r"^(Limit reset used|Back in rotation)",
}


def _telegram_target(cfg: dict):
    """Where Telegram alerts go, as a `hermes send -t` target: "telegram" (the bot's home channel, set with
    /sethome in a chat) for the default "auto", or "telegram:<chat id>" set with `notify telegram-to=`.
    None when Telegram alerts are off, or "auto" while Hermes has no Telegram bot set up."""
    t = str((cfg.get("notify") or {}).get("telegram") or "").strip()
    if not t:
        return None
    if t == "auto":
        bot = _telegram_bot(cfg)
        return None if bot is not None and not bot[0] else "telegram"
    if re.fullmatch(r"-?\d+", t):
        return f"telegram:{t}"
    return t


def _telegram_bot(cfg: dict):
    """(bot set up, home channel set) for the Telegram bot that sends the alerts, from Hermes' own gateway
    config; None when it cannot be told from here (alerts through another profile's bot)."""
    via = (cfg["notify"].get("telegram_via") or "default").strip()
    if via != ("default" if not _in_profile() else _home().name):
        return None
    try:
        from gateway.config import Platform, load_gateway_config
        gc = load_gateway_config()
        return Platform.TELEGRAM in gc.get_connected_platforms(), gc.get_home_channel(Platform.TELEGRAM) is not None
    except Exception:
        return None


def _telegram_home_set(cfg: dict):
    """Whether that bot has a home channel: True/False, or None when it cannot be told."""
    bot = _telegram_bot(cfg)
    return None if bot is None else bot[1]


TELEGRAM_HOME_HINT = ("send /sethome to the bot in the chat that should get the alerts, "
                      "or name a chat: hermes account <provider> notify telegram-to=<chat id>")


def _telegram_where(target, home_set=None) -> str:
    if not target:
        return "off"
    if target == "telegram":
        if home_set is False:
            return "on, but the bot has no home channel yet, so nothing arrives: " + TELEGRAM_HOME_HINT
        return "on (the bot's home channel; set it with /sethome in that chat)"
    return f"on (chat {target.split(':', 1)[-1]})"


def _desktop_channel() -> tuple:
    """(available, how) for desktop notifications on this computer: notify-send on Linux, a Windows
    notification through Windows PowerShell on Windows."""
    if WINDOWS:
        return bool(winsys.powershell()), "Windows notifications"
    if MACOS:
        return bool(shutil.which("osascript", path="/usr/bin")), "macOS notifications"
    return bool(shutil.which("notify-send")), "notify-send"


def _desktop_send(title: str, body: str, icon: str = "dialog-warning") -> bool:
    if WINDOWS:
        return winsys.toast(title, body)
    if MACOS:
        return macsys.notify(title, body)
    try:
        r = subprocess.run(["notify-send", "-a", "Hermes", "-i", icon, title, body], capture_output=True, timeout=10)
        return r.returncode == 0
    except Exception:
        return False


def _notify(title: str, body: str, icon: str = "dialog-warning") -> list[str]:
    """Send to every configured channel; return the channels that succeeded."""
    cfg = _config()
    sent = []
    if _private():
        title, body = _mask(title), _mask(body)
    if cfg["notify"].get("desktop") and _desktop_channel()[0] and _desktop_send(title, body, icon):
        sent.append("desktop")
    target = _telegram_target(cfg)
    if target:
        via = (cfg["notify"].get("telegram_via") or "default").strip()
        cmd = [_hermes_bin()]
        env = _hermes_env()
        if via != "default":                      # send with another profile's bot token
            cmd += ["-p", via]
            env.pop("HERMES_HOME", None)
        try:
            r = subprocess.run(cmd + ["send", "-q", "-t", target, "-s", title, body],
                               capture_output=True, timeout=90, env=env, **_quiet())
            if r.returncode == 0:
                sent.append("telegram")
        except Exception:
            pass
    return sent


# ── a bot that uses far more than usual ──────────────────────────────────────

def _bot_spikes(provider: str, now: float = None) -> list[dict]:
    """Profiles whose last hour is far above their usual hour, by API price or by requests.

    Usual = the mean of the profile's active hours in the 7 days before (hours with at least one request;
    needs 3 of them). A spike needs the floor (alert_bot.usd or .requests per hour) AND factor x the usual;
    while the usual is not known yet the floor counts double. Tokens without a bot name are skipped.
    Files only."""
    cfg = _config()["alert_bot"]
    now = now or time.time()
    rows, _ = _token_rows(provider)
    last = defaultdict(lambda: [0.0, 0, 0])
    hours = defaultdict(lambda: defaultdict(lambda: [0.0, 0]))
    for _label, profile, model, start, v in rows:
        if profile == "?" or start < now - 7 * 86400 or start > now:
            continue
        price = _model_price(provider, model)
        cost = sum(v[i] * price[i] for i in range(4)) / 1e6 if price else 0.0
        if start >= now - 3600:
            g = last[profile]
            g[0] += cost
            g[1] += v[4]
            g[2] += sum(v[:4])
        else:
            h = hours[profile][int(start // 3600)]
            h[0] += cost
            h[1] += v[4]
    factor = float(cfg.get("factor", 3))
    out = []
    for profile, (cost, req, tok) in last.items():
        active = [h for h in hours[profile].values() if h[1]]
        base_cost = sum(h[0] for h in active) / len(active) if len(active) >= 3 else None
        base_req = sum(h[1] for h in active) / len(active) if len(active) >= 3 else None
        warm = 1 if base_cost is not None else 2               # no usual yet: twice the floor
        by_cost = cost >= warm * float(cfg.get("usd", 15)) and (base_cost is None or cost >= factor * base_cost)
        by_req = req >= warm * int(cfg.get("requests", 300)) and (base_req is None or req >= factor * base_req)
        if by_cost or by_req:
            out.append({"profile": profile, "cost": round(cost, 2), "requests": req, "tokens": tok,
                        "usual_cost": round(base_cost, 2) if base_cost is not None else None,
                        "usual_requests": round(base_req) if base_req is not None else None,
                        "by": "cost" if by_cost else "requests"})
    out.sort(key=lambda r: -r["cost"])
    if out:
        top = {}
        for r in _sessions_data(provider, 1, top=50)["sessions"]:
            top.setdefault(r["profile"], r)
        for r in out:
            s = top.get(r["profile"])
            r["session"] = (dict({k: s.get(k) for k in ("session", "title", "source", "task")},
                                 cost=s["tokens"]["cost"], requests=s["tokens"]["requests"]) if s else None)
    return out


def _spike_text(provider: str, r: dict) -> tuple:
    """(title, body) of a bot alert."""
    if r["by"] == "cost":
        usual = (f", {r['cost'] / r['usual_cost']:.0f}x its usual ${r['usual_cost']:.2f} per active hour"
                 if r.get("usual_cost") else "")
    else:
        usual = (f", {r['requests'] / r['usual_requests']:.0f}x its usual {r['usual_requests']} per active hour"
                 if r.get("usual_requests") else "")
    body = f"Last hour: ${r['cost']:.2f} at API prices, {r['requests']} requests, {_fmt_tokens(r['tokens'])} tokens{usual}."
    s = r.get("session")
    if s:
        task = f", task {s['task']}" if s.get("task") else ""
        body += f"\nBusiest session: {s['title']} ({s['source']}{task}, {s['requests']} requests)."
    body += f"\nCheck: hermes account {provider} sessions --hours 1"
    return f"Hermes: {r['profile']} is using far more than usual", body


def _alerts_path() -> Path:
    return _root() / "account-pool-alerts.json"


def _run_alerts(provider: str, pool, known) -> list[str]:
    """Notify once per new problem; clear the record when it is resolved."""
    cfg = _config()
    limit = float(cfg.get("alert_all_above", 80))
    current = {}
    for e in _rotation(provider, pool):
        if getattr(e, "last_status", None) == "dead":
            current[f"{provider}:dead:{e.id}"] = (
                f"Hermes: {e.label} needs sign-in",
                f"{provider} rejected the login for {e.label}; it is out of rotation.\n"
                f"Fix: hermes account {provider} relogin {e.label}")
    if cfg["alert_bot"].get("on"):
        try:
            for r in _bot_spikes(provider):
                current[f"{provider}:bot:{r['profile']}"] = _spike_text(provider, r)
        except Exception:
            pass
    if known and all(u[0] >= limit for _, u in known):
        lo_e, lo_u = min(known, key=lambda r: r[1][0])
        current[f"{provider}:all-high"] = (
            f"Hermes: every {provider} account is above {limit:.0f}%",
            f"Lowest: {lo_e.label} at {lo_u[0]:.0f}% (resets {_hhmm(lo_u[1])}). "
            f"When all are full, Hermes switches to its fallback model.")
    state = _load_json(_alerts_path(), {})
    mine = {k: v for k, v in state.items() if k.startswith(provider + ":")}
    other = {k: v for k, v in state.items() if not k.startswith(provider + ":")}
    # Weekly limit per account: from the newest reading, so a run that cannot read the account keeps the
    # alert instead of clearing it (and sending it again). It clears once the week resets. Keyed by the
    # account's label, not its pool id: signing in again gives the account a new id, and the same week must
    # not be alerted twice (up to 4.1.1 the key held the id; such a key is carried over).
    week_limit = float(cfg.get("alert_week_above", 90))
    limits = _load_json(_limits_path(), {}) or {}
    for e in _rotation(provider, pool):
        wk = _week_of(provider, e.label, limits)
        if wk and wk["pct"] is not None and wk["pct"] >= week_limit:
            key, old = f"{provider}:week:{e.label}", f"{provider}:week:{e.id}"
            if key not in mine and old in mine:
                mine[key] = mine[old]
            current[key] = (
                f"Hermes: {e.label} used {wk['pct']:.0f}% of its weekly limit",
                f"{provider} weekly limit resets {_hhmm(wk['reset'])}. Until then balance puts the other "
                f"accounts first.")
    # A parked account is never alerted, but an alert it already had stays on record while its week is
    # still full, so parking and unparking it does not send the same alert again that week.
    quiet = {}
    for item, _e in _parked_entries(provider, pool):
        label = item.get("label") or ""
        key = f"{provider}:week:{label}"
        wk = _week_of(provider, label, limits)
        if key in mine and wk and wk["pct"] is not None and wk["pct"] >= week_limit:
            quiet[key] = mine[key]
    actions = []
    now = time.time()
    bot_state = _load_json(_state_path(), {}) or {}
    cooldown = float(cfg["alert_bot"].get("cooldown_h", 6)) * 3600
    sent_bot = False
    for key, (title, body) in current.items():
        if key not in mine:
            if ":bot:" in key:
                # a bot near the floor goes over and under it from run to run: one message per cooldown
                if now - float(bot_state.get(f"botsent:{key}", 0)) < cooldown:
                    continue
                bot_state[f"botsent:{key}"] = now
                sent_bot = True
            sent = _notify(title, body)
            actions.append(f"alert: {title} -> {', '.join(sent) or 'no channel delivered'}")
    if sent_bot:
        _atomic_json(_state_path(), bot_state)
    if f"{provider}:all-high" in mine and f"{provider}:all-high" not in current:
        lo_e, lo_u = min(known, key=lambda r: r[1][0]) if known else (None, None)
        body = f"{lo_e.label} is at {lo_u[0]:.0f}%." if lo_e else ""
        sent = _notify(f"Hermes: {provider} accounts available again", body)
        actions.append(f"alert cleared: all-high -> {', '.join(sent) or 'no channel delivered'}")
    other.update({k: mine.get(k, now) for k in current})
    other.update(quiet)
    _atomic_json(_alerts_path(), other)
    return actions


def _state_path() -> Path:
    """Timer bookkeeping that is not a setting: last daily summary, schedule windows already applied."""
    return _root() / "account-pool-state.json"


def _short(label: str) -> str:
    """The name before @ (alice), masked like the email when masking is on (al•••e)."""
    text = str(label or "?")
    name = text.split("@")[0]
    return _mask_local(name) if "@" in text and _private() else name


def _summary(provider: str, hours: float = 24) -> tuple:
    """(title, body) of the daily summary: tokens, bots, load per account, the pool now. Files only."""
    data = _report_data(provider, hours)
    tt = data["tokens_total"]
    lines = []
    if tt["requests"]:
        cost = _fmt_cost(tt)
        lines.append(f"Tokens: {_fmt_tokens(tt['total'])} in {tt['requests']} requests"
                     + (f", {cost} at API list prices." if cost != "-" else "."))
        bots = [g for g in data["by_profile"] if g["requests"]]
        if bots:
            lines.append("Bots: " + ", ".join(
                f"{'(older)' if g['name'] == '?' else g['name']} {_fmt_tokens(g['total'])}" for g in bots[:4])
                + (f", +{len(bots) - 4} more" if len(bots) > 4 else "") + ".")
    else:
        lines.append("Tokens: none counted through Hermes.")
    used = [a for a in data["accounts"] if a["used"] > 0]
    if used:
        top = max(data["accounts"], key=lambda a: a["peak"])
        lines.append("Share of the load: " + ", ".join(f"{_short(a['label'])} {a['share']:.0f}%" for a in used[:3])
                     + (f" and {len(used) - 3} more" if len(used) > 3 else "") + f". Highest {data['window']} usage: {top['peak']:.0f}% "
                     f"({_short(top['label'])}). Every account >= 90% at once: {data['full_min']:.0f} min.")
    if data["busiest"]:
        h = data["busiest"][0][0]
        lines.append(f"Busiest hour: {h:02d}:00-{(h + 1) % 24:02d}:00.")
    entries = sorted(_entries(provider), key=lambda e: e.priority)
    parked = [p for p in _read_parked() if p["_provider"] == provider]
    last = (_read_history(provider, time.time() - 1800) or [{}])[-1].get("usage") or {}
    usable = [e for e in entries if _entry_state(e) == "active"]
    now = f"Now: {len(entries)} in rotation, {len(parked)} parked"
    if usable:
        nxt = usable[0]
        pct = last.get(nxt.label)
        now += f"; new sessions start on {_short(nxt.label)}" + (f" ({pct:.0f}%)" if pct is not None else "")
    lines.append(now + ".")
    limits = _load_json(_limits_path(), {}) or {}
    weeks = [(e.label, w) for e in entries for w in [_week_of(provider, e.label, limits)]
             if w and w["pct"] is not None]
    if weeks:
        weeks.sort(key=lambda x: -x[1]["pct"])
        lines.append("Weekly limit: " + ", ".join(
            f"{_short(lab)} {w['pct']:.0f}% (resets {_hhmm(w['reset'])})" for lab, w in weeks[:3])
            + (f" and {len(weeks) - 3} more" if len(weeks) > 3 else "") + ".")
    if _has_usage(provider):
        fc = _forecast(provider)
        if fc["status"] == "ok":
            lines.append("Forecast: " + fc["text"])
    try:
        top = _sessions_data(provider, hours, top=1)["sessions"]
    except Exception:
        top = []
    if top:
        t = top[0]
        lines.append(f"Top session: {t['title'][:60]} ({t['profile']}, {_fmt_tokens(t['tokens']['total'])} tokens, "
                     f"{_fmt_cost(t['tokens'])}).")
    dead = [e.label for e in entries if getattr(e, "last_status", None) == "dead"]
    if dead:
        lines.append(f"Needs sign-in: {', '.join(_short(x) for x in dead)}. Fix: hermes account {provider} relogin <account>")
    if data["advice"] and not data["advice"].startswith("Too little"):
        lines.append(data["advice"])
    return f"Hermes {provider}: last {hours:.0f} h", "\n".join(lines)


def _daily_at(cfg: dict):
    """The daily summary time as (hour, minute), or None when it is off."""
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", str((cfg.get("notify") or {}).get("daily") or ""))
    return (int(m[1]), int(m[2])) if m and int(m[1]) < 24 and int(m[2]) < 60 else None


def _quiet_day(provider: str, hours: float = 24) -> bool:
    """Nothing to report for the provider: no request counted, no usage above 0% recorded, no account that
    needs to sign in again. The timer balances every provider with accounts, and a summary of nothing is noise."""
    if any(getattr(e, "last_status", None) == "dead" for e in _entries(provider)):
        return False
    since = time.time() - hours * 3600
    # 5-hour window percents: a week above 0% only says the account was used some day this week
    if _has_usage(provider) and any((v or 0) > 0 for h in _read_history(provider, since)
                                    for v in _window_usage(h).values()):
        return False
    return not _report_data(provider, hours)["tokens_total"]["requests"]


def _run_daily(provider: str) -> list[str]:
    """Send the daily summary on the first balance run at or after its time, once a day; skipped (and not
    retried that day) for a provider with nothing to report."""
    at = _daily_at(_config())
    if not at:
        return []
    now = datetime.now()
    if (now.hour, now.minute) < at:
        return []
    state = _load_json(_state_path(), {}) or {}
    key, today = f"daily:{provider}", now.strftime("%Y-%m-%d")
    if state.get(key) == today:
        return []
    if _quiet_day(provider):
        state[key] = today
        _atomic_json(_state_path(), state)
        return []
    title, body = _summary(provider)
    sent = _notify(title, body, icon="dialog-information")
    state[key] = today
    _atomic_json(_state_path(), state)
    return [f"daily summary -> {', '.join(sent) or 'no channel delivered'}"]


DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def _parse_every(text: str) -> dict:
    """'mon-fri 09:00-17:00' -> {"days": [0..4], "from": "09:00", "to": "17:00"}. Days: daily, weekdays,
    weekend, names (mon..sun) and ranges, comma-separated. A window that ends before it starts runs past
    midnight."""
    bad = (f"Cannot read --every '{text}'. Use days and a time range, e.g. \"mon-fri 09:00-17:00\", "
           f"\"daily 22:00-06:00\" or \"sat,sun 10:00-14:00\".")
    m = re.fullmatch(r"\s*(.+?)\s+(\d{1,2})[:.](\d{2})\s*-\s*(\d{1,2})[:.](\d{2})\s*", str(text or "").lower())
    if not m:
        raise SystemExit(bad)
    h1, m1, h2, m2 = (int(x) for x in m.groups()[1:])
    if h1 > 23 or h2 > 23 or m1 > 59 or m2 > 59 or (h1, m1) == (h2, m2):
        raise SystemExit(bad)
    days = set()
    for part in re.split(r"\s*,\s*", m[1].strip()):
        part = part.strip()
        if part in ("daily", "every day", "everyday", "all"):
            days |= set(range(7))
        elif part in ("weekdays", "workdays"):
            days |= set(range(5))
        elif part in ("weekend", "weekends"):
            days |= {5, 6}
        else:
            r = re.fullmatch(r"([a-z]{3})[a-z]*(?:\s*-\s*([a-z]{3})[a-z]*)?", part)
            if not r or r[1] not in DAYS or (r[2] and r[2] not in DAYS):
                raise SystemExit(bad)
            a, b = DAYS.index(r[1]), DAYS.index(r[2] or r[1])
            days |= {(a + i) % 7 for i in range((b - a) % 7 + 1)}
    return {"days": sorted(days), "from": f"{h1:02d}:{m1:02d}", "to": f"{h2:02d}:{m2:02d}"}


def _every_text(s: dict) -> str:
    days = sorted(s.get("days") or [])
    if len(days) == 7:
        d = "Every day"
    else:
        runs, run = [], [days[0]] if days else []
        for x in days[1:]:
            if x == run[-1] + 1:
                run.append(x)
            else:
                runs.append(run)
                run = [x]
        if run:
            runs.append(run)
        d = ", ".join(DAYS[r[0]].title() + (f"-{DAYS[r[-1]].title()}" if len(r) > 2 else
                                             f", {DAYS[r[-1]].title()}" if len(r) == 2 else "") for r in runs)
    return f"{d} {s.get('from')}-{s.get('to')}"


def _schedule_window(s: dict, now: float, ahead: bool = False):
    """(start, end) of the window that contains `now`; with ahead=True the next one that starts after it."""
    h1, m1 = (int(x) for x in s["from"].split(":"))
    h2, m2 = (int(x) for x in s["to"].split(":"))
    base = datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0)
    for d in (range(0, 8) if ahead else (0, -1)):
        day = base + timedelta(days=d)
        if day.weekday() not in s.get("days", []):
            continue
        start = day.replace(hour=h1, minute=m1).timestamp()
        end = (day + timedelta(days=1 if (h2, m2) <= (h1, m1) else 0)).replace(hour=h2, minute=m2).timestamp()
        if (start > now) if ahead else (start <= now < end):
            return start, end
    return None


def _schedules(provider: str) -> list:
    return [s for s in ((_config().get("schedules") or {}).get(provider) or []) if s.get("label")]


def _run_schedules(provider: str, dry: bool = False) -> list[str]:
    """Park scheduled accounts at the start of their window, until its end (the timed-park return brings
    them back). Each window is applied once: unparking by hand inside it is not undone."""
    from types import SimpleNamespace
    scheds = _schedules(provider)
    state = _load_json(_state_path(), {}) or {}
    applied = state.get("schedule") or {}
    keep = {k: v for k, v in applied.items() if not k.startswith(provider + ":")}
    now = time.time()
    actions = []
    for s in scheds:
        key = f"{provider}:{s['label'].lower()}"
        win = _schedule_window(s, now)
        if not win:
            continue
        start, end = win
        if applied.get(key) == start:
            keep[key] = start
            continue
        entry = next((e for e in _entries(provider) if e.label.lower() == s["label"].lower()), None) \
            or next((e for e in _entries(provider) if s.get("id") and e.id == s["id"]), None)
        if entry is None:
            if _find_parked(provider, s["label"]):
                keep[key] = start                     # parked already: leave it as it is
            continue
        until = time.strftime("%Y-%m-%d %H:%M", time.localtime(end))
        if dry:
            actions.append(f"schedule: park {entry.label} until {_hhmm(end)}")
            continue
        with _capture():
            try:
                _cmd_park(SimpleNamespace(provider=provider, target=entry.id, until=until, by="schedule"))
                actions.append(f"schedule: parked {entry.label} until {_hhmm(end)} ({_every_text(s)})")
                keep[key] = start
            except SystemExit as x:
                actions.append(f"schedule: could not park {entry.label}: {x}")
    if not dry and keep != applied:
        state["schedule"] = keep
        _atomic_json(_state_path(), state)
    return actions


# ── provider adapters (providers.py) ─────────────────────────────────────────

_token_expired = providers.token_expired


def _oauth(entry) -> bool:
    return getattr(entry, "auth_type", "") == "oauth"


def _identity(provider, entry):
    ad = providers.get(provider)
    if not ad.has_identity or (ad.oauth_only and not _oauth(entry)):
        return None
    return ad.identity(entry)


def _usage_full(provider, entry):
    """(percent, reset_epoch, detail_text) or None."""
    ad = providers.get(provider)
    ad.last_error = ""
    if not ad.has_usage:
        return None
    if ad.oauth_only and not _oauth(entry):
        ad.last_error = "API key: no account usage"
        return None
    try:
        u = ad.usage(entry)
    except Exception as x:
        ad.last_error = f"adapter error: {type(x).__name__}"
        u = None
    label = getattr(entry, "label", None)
    if not u:
        _WINDOW.pop((provider, label), None)
        _LIMITS.pop((provider, label), None)
        transient = ad.last_error.startswith(("usage endpoint rate-limited", "usage endpoint unreachable",
                                              "usage endpoint HTTP 5"))
        return (_cached_usage(provider, label) if transient and label else None)
    _CACHED.discard(label)
    if label:
        win = getattr(ad, "last_window", None)
        if win:
            _WINDOW[(provider, label)] = tuple(win)
        else:
            _WINDOW.pop((provider, label), None)
        week, models = getattr(ad, "last_week", None), tuple(getattr(ad, "last_models", ()) or ())
        if week or models:
            _LIMITS[(provider, label)] = {"week": tuple(week) if week else None, "models": models}
        else:
            _LIMITS.pop((provider, label), None)
    return float(u[0]), u[1], (u[2] if len(u) > 2 else "")


_CACHED: set = set()          # labels whose usage came from history this run (never re-recorded)
_SNAP: dict = {}
_WINDOW: dict = {}            # (provider, label) -> (percent, reset, seconds) of the 5-hour window, read this run
_LIMITS: dict = {}            # (provider, label) -> {"week": (percent, reset) | None, "models": ((name, pct, reset),)}


def _limits_path() -> Path:
    return _root() / "account-pool-limits.json"


def _record_limits(provider: str) -> None:
    """Keep the newest weekly readings of the accounts read this run (the page, alerts and summary read
    them between runs). One small file, newest reading per account, not a history."""
    read = {label: v for (p, label), v in _LIMITS.items() if p == provider and label not in _CACHED}
    if not read:
        return
    data = _load_json(_limits_path(), {}) or {}
    mine = data.setdefault(provider, {})
    now = round(time.time())
    for label, v in read.items():
        mine[label] = {"ts": now, "week": list(v["week"]) if v.get("week") else None,
                       "models": {n: [p, r] for n, p, r in v.get("models") or ()}}
    for label in [k for k, v in mine.items() if now - float(v.get("ts") or 0) > 14 * 86400]:
        del mine[label]                      # an account gone for two weeks
    _atomic_json(_limits_path(), data)


def _week_of(provider: str, label: str, data=None):
    """{"pct", "reset", "ts", "models": [[name, pct, reset]]} of the account's weekly limit from its newest
    reading, or None. A limit that has reset since reads pct None (the old number is void)."""
    rec = ((data if data is not None else _load_json(_limits_path(), {}) or {}).get(provider) or {}).get(label)
    if not rec or not (rec.get("week") or rec.get("models")):
        return None
    now = time.time()
    pct, reset = (rec.get("week") or [None, None])[:2]
    if reset and reset <= now:
        pct = None
    models = [[n, (None if r and r <= now else p), r] for n, (p, r) in (rec.get("models") or {}).items()]
    return {"pct": pct, "reset": reset, "ts": rec.get("ts"), "models": models}


def _limit_name(provider: str, label: str, util: float) -> str:
    """Which limit a headline percent read this run comes from: "weekly", or the adapter's short window name."""
    week, win = (_LIMITS.get((provider, label)) or {}).get("week"), _WINDOW.get((provider, label))
    if week and abs(week[0] - util) < 0.01 and not (win and abs(win[0] - util) < 0.01):
        return "weekly"
    return providers.get(provider).window_short


def _recent_snapshots(provider: str) -> list:
    """History records for the provider, newest first (reads only the end of the file)."""
    if provider not in _SNAP:
        recs = []
        try:
            with open(_history_path(), "rb") as fh:
                fh.seek(0, 2)
                fh.seek(max(0, fh.tell() - 262144))
                for line in reversed(fh.read().decode(errors="replace").splitlines()):
                    try:
                        r = json.loads(line)
                    except Exception:
                        continue
                    if r.get("provider") == provider:
                        recs.append(r)
        except OSError:
            pass
        _SNAP[provider] = recs
    return _SNAP[provider]


def _cached_usage(provider: str, label: str, max_age: float = 900):
    """Last recorded usage for an account when the endpoint is temporarily unavailable.

    Takes the newest snapshot that contains the account (a run that used a cached value
    does not record it again), only if it is younger than 15 minutes and its window has
    not reset yet.
    """
    now = time.time()
    for rec in _recent_snapshots(provider):
        age = now - float(rec.get("ts", 0) or 0)
        if age > max_age:
            return None
        pct = (rec.get("usage") or {}).get(label)
        if pct is None:
            continue
        reset = (rec.get("reset") or {}).get(label)
        if reset and reset <= now:
            return None
        _CACHED.add(label)
        return float(pct), reset, f"last known, {max(1, round(age / 60))} min ago"
    return None


def _reset_run_state() -> None:
    """Forget per-run caches. A CLI run is one process; the desktop backend calls this per request."""
    _CACHED.clear()
    _SNAP.clear()
    _WINDOW.clear()
    _LIMITS.clear()


def _usage_reason(provider) -> str:
    return getattr(providers.get(provider), "last_error", "") or ""


def _usage(provider, entry):
    """(percent, reset_epoch) or None: the value balance, report and alerts use."""
    u = _usage_full(provider, entry)
    return (u[0], u[1]) if u else None


def _has_usage(provider) -> bool:
    return providers.get(provider).has_usage


def _window(provider) -> str:
    return providers.get(provider).window


def _load_window(provider) -> str:
    """The window load and pace are counted in ("5-hour" of "5-hour + weekly")."""
    return _window(provider).split(" + ")[0]


def _no_usage_text(provider) -> str:
    avail = ", ".join(providers.with_usage()) or "none"
    return (f"No usage adapter for '{provider}' yet (available: {avail}). "
            f"Adapters live in {Path(__file__).with_name('providers.py')}.")


def _refresh_if_expired(provider: str, pool, entry):
    """Refresh an expired access token through the pool so usage can be read."""
    if not _oauth(entry) or not _token_expired(entry) or getattr(entry, "last_status", None) == "dead":
        return entry
    try:
        return pool.try_refresh_matching(credential_id=entry.id) or entry
    except Exception:
        return entry


def _require_usage(provider: str) -> None:
    if not _has_usage(provider):
        raise SystemExit(_no_usage_text(provider))


# ── status text ──────────────────────────────────────────────────────────────

def _is_cooling(entry) -> bool:
    """Exhausted without a provider limit code: a failed token refresh (network)."""
    return (getattr(entry, "last_status", None) == "exhausted"
            and MARK not in (getattr(entry, "last_error_message", None) or "")
            and getattr(entry, "last_error_code", None) not in (429, 402)
            and not getattr(entry, "last_error_reason", None))


def _entry_state(entry) -> str:
    """active, BENCHED (by balance), LIMITED (by the provider), COOLING (failed refresh), PARKED (held as
    parked in Hermes' pool) or DEAD."""
    status = getattr(entry, "last_status", None)
    if status == "dead":
        return "DEAD"
    if status == "exhausted":
        if _park_mark(entry):
            return "PARKED"
        if MARK in (getattr(entry, "last_error_message", None) or ""):
            return "BENCHED"
        return "COOLING" if _is_cooling(entry) else "LIMITED"
    return "active"


def _problems(provider, entry, ident):
    out = []
    status = getattr(entry, "last_status", None)
    msg = getattr(entry, "last_error_message", None) or ""
    if status == "dead":
        out.append(f"DEAD: sign in again ({getattr(entry, 'last_error_reason', None) or '?'})")
    elif status == "exhausted":
        code = getattr(entry, "last_error_code", None)
        reset = getattr(entry, "last_error_reset_at", None)
        if _park_mark(entry):
            out.append("held as parked in Hermes' pool, but not on the park list: the next balance run "
                       "puts it back in rotation")
        elif MARK in msg:
            out.append(f"BENCHED by balance: {msg.replace(MARK, '').strip()}, back at {_hhmm(reset)}")
        elif code in (429, 402) or getattr(entry, "last_error_reason", None):
            out.append(f"RATE LIMITED (HTTP {code or '?'}), resets around {_hhmm(reset)}")
        else:
            out.append(f"COOLING DOWN since {_hhmm(getattr(entry, 'last_status_at', None))}: token refresh "
                       f"failed (usually a network drop), not a quota limit. The balance timer retries it "
                       f"automatically; now: hermes auth refresh {provider} {entry.id}")
    if ident and "@" in ident and "@" in (entry.label or "") and ident.lower() != entry.label.lower():
        out.append(f"WRONG LABEL: the real account is {ident}")
    return out


# ── actions ──────────────────────────────────────────────────────────────────

def _cmd_list(args) -> int:
    provider = _norm(args.provider)
    pool = _pool(provider)
    entries = _rotation(provider, pool)
    parked = _parked_entries(provider, pool)
    _p(f"[{provider}] in rotation ({len(entries)}):")
    for n, e in enumerate(entries, 1):
        _p(f"  #{n}  {e.label:34s} id={e.id}  status={getattr(e, 'last_status', None) or 'ok'}")
    _p(f"[{provider}] parked ({len(parked)}):" + ("" if parked else " -"))
    for p, e in parked:
        until = f"  until {p['_until_h']}" if p.get("_until") else ""
        by = " (schedule)" if p.get("_by") == "schedule" else ""
        note = ("  (no longer in the pool)" if e is None else
                "  (sign-in dead)" if getattr(e, "last_status", None) == "dead" else "")
        _p(f"  -   {p.get('label', '?'):34s} id={p.get('id')}  since {p.get('_parked_at_h', '?')}{until}{by}{note}")
    rows = _schedule_rows(provider)
    if rows:
        _p(f"[{provider}] park schedules ({len(rows)}):")
        for r in rows:
            _p(f"  -   {r['label']:34s} {r['every']}" + ("" if r["found"] else "  (not in the pool)"))
    return 0


def _cmd_check(args) -> int:
    provider = _norm(args.provider)
    if _no_accounts(provider):
        return 0
    entries = _entries(provider)
    parked = [p for p in _read_parked() if p["_provider"] == provider]
    note = "" if providers.get(provider).has_identity else "   (real-identity lookup not available for this provider)"
    _p(f"[{provider}] in rotation: {len(entries)}   parked: {len(parked)}{note}")
    rows = []
    for e in entries:
        ident = _identity(provider, e)
        rows.append([e, ident, _problems(provider, e, ident)])

    def key(r):
        return (r[1] if r[1] and "@" in r[1] else r[0].label or "").lower()

    dupes = {k for k, v in Counter(key(r) for r in rows).items() if k and v > 1}
    bad = 0
    for n, row in enumerate(rows, 1):
        e, ident, probs = row
        if key(row) in dupes:
            probs.append("DUPLICATE: the same account is registered more than once")
        bad += bool(probs)
        _p(f"  {'OK' if not probs else '!!'} #{n} id={e.id}  label={e.label}")
        if ident is not None:
            _p(f"        account : {ident}")
        for p in probs:
            _p(f"        issue   : {p}")
    for p in parked:
        _p(f"  -- parked  id={p.get('id')}  label={p.get('label')}  (since {p.get('_parked_at_h', '?')})")
    _p(f"  {bad} account(s) need attention." if bad else "  All accounts in rotation are healthy.")
    return 1 if bad else 0


def _home_override(home: Path):
    """Context manager: Hermes' own readers (auth store, config) use `home` in this thread only."""
    import contextlib

    @contextlib.contextmanager
    def scope():
        try:
            from hermes_constants import reset_hermes_home_override, set_hermes_home_override
        except ImportError:
            yield
            return
        token = set_hermes_home_override(str(home))
        try:
            yield
        finally:
            reset_hermes_home_override(token)
    return scope()


def _pool_slice(home: Path, provider=None):
    """Hermes' persisted credential pool as `home` sees it (`hermes_cli.auth.read_credential_pool`): every
    provider's entries as dicts, or one provider's list. A profile without its own entries for a provider
    sees the shared (root) ones."""
    from hermes_cli.auth import read_credential_pool
    with _home_override(home):
        return read_credential_pool(provider)


def _pool_providers() -> list:
    try:
        names = {k for k, v in (_pool_slice(_root()) or {}).items() if v}
    except Exception:
        names = set()
    names |= {p["_provider"] for p in _read_parked()}
    return sorted(names)


def _known_provider(provider: str) -> bool:
    if provider.startswith("custom") or provider in providers.ADAPTERS or provider in _pool_providers():
        return True
    try:
        from hermes_cli.auth import PROVIDER_REGISTRY
        if provider in PROVIDER_REGISTRY:
            return True
    except Exception:
        return True                       # cannot tell: do not block
    return provider in ("openrouter", "nous", "openai", "custom")


def _no_accounts(provider: str) -> bool:
    """True (after printing a hint) when the provider has no accounts at all, parked included."""
    if _entries(provider) or any(p["_provider"] == provider for p in _read_parked()):
        return False
    _p(f"[{provider}] No {provider} accounts yet. Add one: hermes account {provider} add <email>")
    return True


def _usage_rows(provider: str) -> list:
    """Live usage of every account, rotation first, then parked.

    Each row: label, id, state (see _entry_state, or PARKED), parked, usage = (percent, reset_epoch,
    detail) or None, and note = why usage is missing ("dead" for a parked account whose login died,
    "gone" for one that left the pool).
    """
    pool = _pool(provider)
    rows = []
    for e in _rotation(provider, pool):
        e = _refresh_if_expired(provider, pool, e)
        state = _entry_state(e)
        u = _usage_full(provider, e) if state != "DEAD" else None
        rows.append({"label": e.label, "id": e.id, "state": state, "parked": False, "usage": u,
                     "note": "" if u or state == "DEAD" else _usage_reason(provider)})
    for item, e in _parked_entries(provider, pool):
        row = {"label": item.get("label", "?"), "id": item.get("id"), "state": "PARKED", "parked": True,
               "usage": None, "note": "gone" if e is None else "dead"}
        fresh = _fresh_parked(provider, pool, item, e)
        if fresh is not None:
            row["usage"] = _usage_full(provider, fresh)
            row["note"] = "" if row["usage"] else _usage_reason(provider)
        elif e is not None and getattr(_find_entry(pool, e.id), "last_status", None) != "dead":
            row["note"] = _usage_reason(provider)
        rows.append(row)
    try:
        _record_limits(provider)
    except Exception:  # noqa: BLE001  (a read-only command must not fail on the weekly file)
        pass
    return rows


def _find_entry(pool, entry_id):
    return next((e for e in pool.entries() if e.id == entry_id), None)


def _fresh_parked(provider: str, pool, item: dict, entry):
    """A parked entry whose access token can be used to read its usage, or None (no entry, sign-in dead,
    refresh failed). An expired token is refreshed by Hermes (`pool.try_refresh_matching`); a refresh
    clears the entry's status in Hermes, so the park is put back on it at once."""
    if entry is None or getattr(entry, "last_status", None) == "dead":
        return None
    if not _oauth(entry) or not _token_expired(entry):
        return entry
    try:
        fresh = pool.try_refresh_matching(credential_id=entry.id)
    except Exception:
        fresh = None
    after = _find_entry(pool, entry.id)
    if after is None or getattr(after, "last_status", None) == "dead":
        return None
    _hold(pool, entry.id, _hold_until(item))
    return _find_entry(pool, entry.id) if fresh is not None else None


def _parked_usage(provider: str, pool=None) -> list:
    """(entry, (percent, reset)) of every parked account whose usage could be read, for the history.
    Expired tokens are refreshed through Hermes first; accounts whose sign-in died are skipped.
    Reading costs no quota."""
    pool = pool if pool is not None else _pool(provider)
    out = []
    for item, e in _parked_entries(provider, pool):
        fresh = _fresh_parked(provider, pool, item, e)
        if fresh is None:
            continue
        u = _usage(provider, fresh)
        if u is not None:
            out.append((fresh, u))
    return out


def _cmd_usage(args) -> int:
    provider = _norm(args.provider)
    _require_usage(provider)
    if _no_accounts(provider):
        return 0
    rows = []                                          # (label, state, usage)
    for r in _usage_rows(provider):
        state = "LIMITED" if r["state"] == "COOLING" else r["state"]
        rows.append((r["label"], state, r["usage"] or r["note"]))

    order = {"active": 0, "BENCHED": 1, "LIMITED": 1, "PARKED": 2, "DEAD": 3}
    rows.sort(key=lambda r: (order[r[1]], r[2][0] if isinstance(r[2], tuple) else 999))
    _p(f"[{provider}] {_window(provider)} usage")
    _p(f"  {'account':34s} {'state':8s} {'used':>5s}  {'':22s}  resets")
    last = None
    for label, state, u in rows:
        group = "parked" if state == "PARKED" else "rotation"
        if group != last:
            _p(f"  -- {'in rotation' if group == 'rotation' else 'parked (not used by Hermes)'} --")
            last = group
        if u == "dead" and state == "PARKED":
            _p(f"  {label:34s} {state:8s}   n/a  sign-in expired: hermes account {provider} remove {label}, then add {label}")
        elif u == "gone" and state == "PARKED":
            _p(f"  {label:34s} {state:8s}   n/a  no longer in the pool (removed outside account-pool); "
               f"the next balance run forgets the park")
        elif u is None or isinstance(u, str):
            _p(f"  {label:34s} {state:8s}   n/a" + (f"  ({u})" if u else ""))
        else:
            util, reset, detail = u
            fill = int(min(util, 100) // 5)
            ch = "=" if state == "PARKED" else "#"
            bar = ch * fill + "." * (20 - fill)
            extra = f"   ({detail})" if detail else ""
            when = f"{_hhmm(reset):<16s}" if extra else _hhmm(reset)    # 16 = "Wed 11 Nov 08:59": details line up
            _p(f"  {label:34s} {state:8s} {util:4.0f}%  [{bar}]  {when}{extra}")
    fc = _forecast(provider)
    if fc["status"] != "no-data":
        _p(f"  Forecast (balance timer history): {fc['text']}")
    return 0


def _parse_until(text: str) -> float:
    t = text.strip().lower()
    m = re.fullmatch(r"\+?(\d+)\s*(m|min|h|hr|d)", t)
    if m:
        return time.time() + int(m[1]) * {"m": 60, "min": 60, "h": 3600, "hr": 3600, "d": 86400}[m[2]]
    m = re.fullmatch(r"(\d{1,2})[:.](\d{2})", t)
    if m:
        if int(m[1]) > 23 or int(m[2]) > 59:
            raise SystemExit(f"Cannot read --until '{text}'. Use HH:MM (e.g. 17:00), +2h, 90m, or 'YYYY-MM-DD HH:MM'.")
        now = datetime.now()
        at = now.replace(hour=int(m[1]), minute=int(m[2]), second=0, microsecond=0)
        if at <= now:
            at += timedelta(days=1)
        return at.timestamp()
    try:
        at = datetime.fromisoformat(text).timestamp()
    except Exception:
        raise SystemExit(f"Cannot read --until '{text}'. Use HH:MM (e.g. 17:00), +2h, 90m, or 'YYYY-MM-DD HH:MM'.")
    if at <= time.time():
        raise SystemExit(f"--until '{text}' is in the past.")
    return at


def _timer_active() -> bool:
    if WINDOWS:
        task = winsys.query_task()
        return bool(task and task["enabled"])
    if MACOS:
        return macsys.query() is not None
    try:
        return subprocess.run(["systemctl", "--user", "is-active", "--quiet", "hermes-account-balance.timer"],
                              timeout=10).returncode == 0
    except Exception:
        return False


def _cmd_park(args) -> int:
    provider = _norm(args.provider)
    until = _parse_until(args.until) if args.until else None
    pool = _pool(provider)
    index, matched, error = pool.resolve_target(args.target)
    if matched is None or index is None:
        raise SystemExit(f"{error} See: hermes account {provider} list")
    parked = _read_parked()
    if any(p["_provider"] == provider and p["id"] == matched.id for p in parked):
        raise SystemExit(f"{matched.label} is already parked. Undo: hermes account {provider} unpark {matched.label}")
    alive = [e for e in _rotation(provider, pool) if getattr(e, "last_status", None) != "dead"]
    if len(alive) <= 1 and any(e.id == matched.id for e in alive):
        raise SystemExit(f"Refused: this is the last working {provider} account. Sessions would lose access.")
    item = {"_provider": provider, "id": matched.id, "label": matched.label,
            "_parked_at": time.time(), "_parked_at_h": time.strftime("%Y-%m-%d %H:%M")}
    if until:
        item.update(_until=until, _until_h=time.strftime("%Y-%m-%d %H:%M", time.localtime(until)))
    if getattr(args, "by", None):
        item["_by"] = args.by
    _write_parked(parked + [item])               # list first: balance re-applies any park it lists
    if not _hold(pool, matched.id, _hold_until(item)):
        _write_parked(parked)
        raise SystemExit("Hermes did not take the park (the account was not marked out of rotation); nothing changed.")
    if until:
        _p(f"Parked [{provider}]: {matched.label} (id={matched.id}) until {item['_until_h']}.")
        _p("It returns to rotation on the first balance run after that time (timer runs every 5 minutes).")
        if not _timer_active():
            _p("WARNING: the balance timer is not active, so it will NOT come back by itself.")
    else:
        _p(f"Parked [{provider}]: {matched.label} (id={matched.id}). Out of rotation until unparked.")
    _p(f"Undo: hermes account {provider} unpark {matched.label}")
    return 0


def _cmd_unpark(args) -> int:
    provider = _norm(args.provider)
    raw = str(args.target).strip().lower()
    parked = _read_parked()
    hits = [p for p in parked if p["_provider"] == provider
            and (str(p.get("id", "")).lower() == raw or (p.get("label") or "").lower() == raw)]
    if len(hits) != 1:
        names = ", ".join(p.get("label", "?") for p in parked if p["_provider"] == provider) or "(none)"
        raise SystemExit(f'No parked {provider} account named "{args.target}". Parked: {names}')
    hit = hits[0]
    pool = _pool(provider)
    entry = _find_entry(pool, hit["id"])
    _write_parked([p for p in parked if p is not hit])
    if entry is None:
        _p(f"{hit.get('label')} is no longer in the {provider} pool (removed while parked); its park was cleared.")
        _p(f"Add it again: hermes account {provider} add {hit.get('label')}")
        return 1
    if _park_mark(entry):
        entry = pool.reset_status(entry.id) or entry
    _p(f"Unparked [{provider}]: {entry.label} (id={entry.id}), back in rotation.")
    if getattr(entry, "last_status", None) == "dead":
        _p(f"Its sign-in is dead, so Hermes skips it. Sign in again: hermes account {provider} relogin {entry.label}")
        return 0
    ident = _identity(provider, entry)
    if ident is None:
        _p("Login check not available for this provider.")
    elif "@" in ident:
        _p(f"Login check: OK ({ident})")
    else:
        _p(f"Login check: {ident}. If requests keep failing, sign in to this account again.")
    return 0


def _log_actions(provider: str, actions: list, dry: bool) -> None:
    """Balance's changes into the activity log. The new order is left out: it changes on most runs."""
    if dry:
        return
    for a in actions:
        if a.startswith("order:"):
            continue
        kind = ("alert" if a.startswith("alert") else "schedule" if a.startswith("schedule") else
                "unpark" if a.startswith("unpark ") else "summary" if a.startswith("daily") else
                "wake" if a.startswith(("woke ", "wake failed")) else "balance")
        _log(provider, kind, a)


def _limit_lifted(entry, usage, threshold: float) -> bool:
    """True when Hermes still holds an account for a 429 although a live reading taken since is under the
    threshold. Left alone: a hold that ends within 15 minutes anyway, one younger than 10 minutes (the usage
    number can lag, and a refused account is not retried on every run) and a reading from the history."""
    if (_entry_state(entry) != "LIMITED" or getattr(entry, "last_error_code", None) != 429
            or entry.label in _CACHED or usage[0] >= threshold):
        return False
    try:
        now = time.time()
        return (float(getattr(entry, "last_error_reset_at", None) or 0) > now + 900
                and float(getattr(entry, "last_status_at", None) or now) < now - 600)
    except (TypeError, ValueError):
        return False


def _cmd_balance(args) -> int:
    provider = _norm(args.provider)
    if not _pool(provider).entries() and not any(p["_provider"] == provider for p in _read_parked()):
        _p(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [{provider}] balance: no accounts, nothing to do.")
        return 0
    threshold = float(args.threshold)
    dry = bool(args.dry_run)
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    actions = []

    # 1. timed parks that are due
    for item in [p for p in _read_parked() if p["_provider"] == provider and p.get("_until")]:
        if item["_until"] <= time.time():
            actions.append(f"unpark {item.get('label')} (park --until {item.get('_until_h')} reached)")
            if not dry:
                from types import SimpleNamespace
                with _capture():
                    try:
                        _cmd_unpark(SimpleNamespace(provider=provider, target=item.get("id")))
                    except SystemExit as x:
                        actions[-1] += f" FAILED: {x}"

    # 1b. park schedules whose window has started
    try:
        actions += _run_schedules(provider, dry)
    except Exception as x:
        actions.append(f"schedules failed: {x}")

    pool = _pool(provider)

    # 1c. parks Hermes let go of early, open-ended parks to renew, parks of removed accounts
    try:
        actions += _hold_parks(provider, pool, dry)
    except Exception as x:
        actions.append(f"park check failed: {type(x).__name__}: {x}")
    rotation = _rotation(provider, pool)

    # 2. accounts cooling down after a failed token refresh: retry the refresh
    for e in rotation:
        if _is_cooling(e):
            if dry:
                actions.append(f"retry token refresh for {e.label} (cooling down)")
                continue
            try:
                fixed = pool.try_refresh_matching(credential_id=e.id)
            except Exception:
                fixed = None
            after = next((x for x in pool.entries() if x.id == e.id), None)
            ok = fixed is not None and after is not None and getattr(after, "last_status", None) not in ("exhausted", "dead")
            actions.append(f"{'recovered' if ok else 'still cooling down'}: {e.label} (token refresh retried)")

    if not _has_usage(provider):
        # No usage adapter: timed parks, refresh recovery and sign-in alerts still run.
        if not dry:
            try:
                actions += _run_alerts(provider, pool, [])
            except Exception as x:
                actions.append(f"alerts failed: {x}")
            try:
                actions += _run_daily(provider)
            except Exception as x:
                actions.append(f"daily summary failed: {x}")
        _p(f"{stamp} [{provider}] balance{' (dry run)' if dry else ''}: no usage adapter, order unchanged.")
        _log_actions(provider, actions, dry)
        for a in actions:
            _p("  - " + a)
        return 0

    rows = []
    for e in _rotation(provider, pool):
        if getattr(e, "last_status", None) == "dead":
            rows.append((e, None, "dead"))
            continue
        if not dry:
            e = _refresh_if_expired(provider, pool, e)
        rows.append((e, _usage(provider, e), None))

    # Parked accounts: read for the page and the history only; they never change the order or the alerts.
    parked_known = []
    if not dry:
        try:
            parked_known = _parked_usage(provider, pool)
        except Exception as x:
            actions.append(f"parked usage not read: {type(x).__name__}: {x}")

    known = [(e, u) for e, u, flag in rows if u is not None]
    if not known:
        if not dry:
            try:
                _record_limits(provider)
                _record_history(provider, [], parked_known)
            except Exception as x:
                actions.append(f"history not written: {x}")
            try:
                actions += _run_alerts(provider, pool, [])
            except Exception as x:
                actions.append(f"alerts failed: {x}")
            try:
                actions += _run_daily(provider)
            except Exception as x:
                actions.append(f"daily summary failed: {x}")
        _p(f"{stamp} [{provider}] balance: usage unavailable for every account; order unchanged.")
        _log_actions(provider, actions, dry)
        for a in actions:
            _p("  - " + a)
        return 0

    full = [(e, u) for e, u in known if u[0] >= threshold]
    # Never bench the whole pool for being "nearly" full: keep anything below 100%
    # usable when no account is under the threshold.
    if len(full) == len(known):
        full = [(e, u) for e, u in known if u[0] >= 100]

    full_ids = {e.id for e, _ in full}
    for e, (util, reset) in full:
        which = _limit_name(provider, e.label, util)
        msg = f"{MARK} {which} usage {util:.0f}% >= {threshold:.0f}%"
        prev = getattr(e, "last_error_reset_at", None)
        if getattr(e, "last_status", None) == "exhausted" and prev and reset and abs(prev - reset) < 300:
            continue
        actions.append(f"bench {e.label} ({util:.0f}%{' weekly' if which == 'weekly' else ''}) until {_hhmm(reset)}")
        if not dry:
            pool.mark_exhausted_and_rotate(status_code=429, credential_id=e.id, error_context={
                "reason": "rate_limit_error", "message": msg, "reset_at": reset or time.time() + 3600})

    for e, u in known:
        if e.id in full_ids:
            continue
        if getattr(e, "last_status", None) == "exhausted" and MARK in (getattr(e, "last_error_message", None) or ""):
            actions.append(f"release {e.label} ({u[0]:.0f}%)")
            if not dry:
                pool.reset_status(e.id)

    # Hermes keeps an account it saw hit its limit out until the reset time it was told, even when the limit was
    # reset before that (a reset the user spent, one the provider gave everyone, an upgrade).
    for e, u in known:
        if e.id not in full_ids and _limit_lifted(e, u, threshold):
            actions.append(f"release {e.label} ({u[0]:.0f}%): its limit was reset early")
            if not dry:
                pool.reset_status(e.id)

    def sort_key(row):
        e, u, flag = row
        if flag == "dead":
            return 1000
        if u is None:
            return 500           # unknown usage: after every known-good account
        return u[0] + (200 if e.id in full_ids else 0)

    order = sorted(rows, key=sort_key)
    current = [e.id for e, _, _ in sorted(rows, key=lambda r: r[0].priority)]
    target = [e.id for e, _, _ in order]
    if current != target:
        actions.append("order: " + " > ".join(
            f"{_short(e.label)}({u[0]:.0f}%)" if u else f"{_short(e.label)}(n/a)"
            for e, u, _ in order))
        if not dry:
            for pos, cid in enumerate(target):
                pool.move_entry(cid, pos)

    if _wake_cfg(provider)["auto"] and providers.get(provider).has_wake:
        try:
            actions += _wake(provider, pool, [e for e, _, flag in rows if flag != "dead"], dry=dry, auto=True)
        except Exception as x:
            actions.append(f"wake failed: {type(x).__name__}: {x}")

    if not dry:
        try:
            _record_limits(provider)
            _record_history(provider, known, parked_known)
        except Exception as x:
            actions.append(f"history not written: {x}")
        try:
            actions += _run_alerts(provider, pool, known)
        except Exception as x:
            actions.append(f"alerts failed: {x}")
        try:
            actions += _run_daily(provider)
        except Exception as x:
            actions.append(f"daily summary failed: {x}")

    head = f"{stamp} [{provider}] balance{' (dry run)' if dry else ''}:"
    _p(head + (" no change." if not actions else ""))
    _log_actions(provider, actions, dry)
    for a in actions:
        _p("  - " + a)
    return 0

def _cmd_balance_all(args) -> int:
    """`hermes account all balance`, what the timer runs: balance every provider with accounts (in rotation or
    parked), one after the other. A provider that fails does not stop the others; the exit code says it did."""
    timer = (WINDOWS or MACOS) and _in_timer()
    if timer:
        _timer_run_mark(None)
        if not WINDOWS:
            import signal
            signal.alarm(macsys.RUN_LIMIT)       # launchd never ends a hung run, and starts no other meanwhile
    elif _in_timer():
        _heal_timer_live()
    rc = 1
    try:
        rc = _balance_every(args)
        return rc
    finally:
        if timer:
            _timer_run_mark(rc)
            if not WINDOWS:
                signal.alarm(0)


def _balance_every(args) -> int:
    from types import SimpleNamespace
    provs = _pool_providers()
    if not provs:
        _p(f"{time.strftime('%Y-%m-%d %H:%M:%S')} balance: no accounts in any provider, nothing to do.")
        return 0
    rc = 0
    for p in provs:
        try:
            rc = max(rc, int(_cmd_balance(SimpleNamespace(**{**vars(args), "provider": p})) or 0))
        except SystemExit as x:
            _p(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [{p}] balance stopped: {x}")
            rc = max(rc, 1)
        except Exception as x:  # noqa: BLE001  (one provider must not stop the others)
            _p(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [{p}] balance failed: {type(x).__name__}: {x}")
            rc = max(rc, 1)
    return rc


def _timer_run_path() -> Path:
    """Windows and macOS: the timer's own record of its last run (Task Scheduler's run history is not
    readable without admin rights or PowerShell, and its texts are translated; launchd keeps no times)."""
    return winsys.task_dir(_root()) / "last-run.json"


def _timer_run_mark(rc: int | None) -> None:
    """Called by `all balance` when it runs from the Windows or macOS timer: rc None at the start, the exit code at the end."""
    try:
        path = _timer_run_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        if rc is None:
            rec = {"start": time.time()}
        else:
            rec = _load_json(path, {}) or {}
            rec.setdefault("start", time.time())
            rec.update(end=time.time(), rc=int(rc))
        _atomic_json(path, rec)
    except Exception:
        pass


def _timer_info_windows() -> dict:
    task = winsys.query_task()
    out = {"active": bool(task and task["enabled"]), "running": False, "result": "success", "last": "never",
           "next": "", "next_ts": None, "last_ts": None, "log": str(winsys.log_path(_root()))}
    if task is None:
        return out
    rec = _load_json(_timer_run_path(), {}) or {}
    start, end = rec.get("start"), rec.get("end")
    out["running"] = bool(start and not end and time.time() - start < 15 * 60)
    if end:
        out["result"] = "success" if rec.get("rc") == 0 else f"exit-code {rec.get('rc')}"
    out["last_ts"] = start or None
    out["last"] = "running now" if out["running"] else (time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(start))
                                                         if start else "never")
    if out["active"]:
        out["next_ts"] = winsys.next_run(task)
        out["next"] = _hhmm(out["next_ts"]) if out["next_ts"] else ""
    out["interval"] = task["interval"]
    return out


def _timer_info_macos() -> dict:
    job = macsys.query()
    out = {"active": job is not None, "running": False, "result": "success", "last": "never",
           "next": "", "next_ts": None, "last_ts": None, "log": str(macsys.log_path(_root()))}
    rec = _load_json(_timer_run_path(), {}) or {}
    start, now = rec.get("start"), time.time()
    if start:
        out["last_ts"], out["last"] = start, time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(start))
    if job is None:
        return out
    out["running"], out["interval"] = job["running"], job["interval"]
    if out["running"]:
        out["last"] = "running now"
    elif job["exit"]:                                 # also a hermes that did not start at all
        out["result"] = f"exit-code {job['exit']}"
    elif start and not rec.get("end"):                # stopped by the time limit, a logout or a shutdown
        out["result"] = "did not finish"
    if start:
        # launchd counts from the load, not from the last run: after a gap the next one is at most one interval away
        out["next_ts"] = max(start + job["interval"], now)
        out["next"] = _hhmm(out["next_ts"])
    return out


def _timer_info() -> dict:
    """Balance timer state from systemd (Task Scheduler on Windows, launchd on macOS): active, running, result, last (text),
    next (text), next_ts, last_ts."""
    if WINDOWS:
        return _timer_info_windows()
    if MACOS:
        return _timer_info_macos()
    out = {"active": _timer_active(), "running": False, "result": "?", "last": "never", "next": ""}
    try:
        res = subprocess.run(["systemctl", "--user", "show", "hermes-account-balance.service",
                              "-p", "Result", "-p", "ExecMainExitTimestamp", "-p", "ActiveState"],
                             capture_output=True, text=True, timeout=10).stdout
        info = dict(l.split("=", 1) for l in res.strip().splitlines() if "=" in l)
        out["result"] = info.get("Result", "?")
        out["running"] = info.get("ActiveState") in ("activating", "active", "reloading")
        last = info.get("ExecMainExitTimestamp") or ""
        out["last"] = "running now" if out["running"] else (last.split(" ", 1)[-1] if last else "never")
        timers = subprocess.run(["systemctl", "--user", "list-timers", "hermes-account-balance.timer", "--all",
                                 "--no-legend", "-o", "json"], capture_output=True, text=True, timeout=10).stdout
        row = (json.loads(timers or "[]") or [{}])[0]
        out["next_ts"] = (row.get("next") or 0) / 1e6 or None
        out["last_ts"] = (row.get("last") or 0) / 1e6 or None
        out["next"] = _hhmm(out["next_ts"]) if out["next_ts"] else ""
        out["stuck"] = bool(out["active"] and not out["running"] and not out["next_ts"])
    except Exception as x:
        out["error"] = str(x)
    return out


POOL_STRATEGIES = ("fill_first", "round_robin", "random", "least_used")   # Hermes' credential_pool_strategies


def _profile_homes() -> list:
    """[(name, home)] for the default profile and every profile with a config.yaml."""
    root = _root()
    out = [("default", root)]
    pdir = root / "profiles"
    if pdir.is_dir():
        out += [(d.name, d) for d in sorted(pdir.iterdir()) if (d / "config.yaml").exists()]
    return out


def _strategies(provider: str) -> list:
    """[(profile, value of credential_pool_strategies.<provider> or None when unset)]."""
    out = []
    for name, home in _profile_homes():
        strategies = _read_yaml(home / "config.yaml").get("credential_pool_strategies")
        value = strategies.get(provider) if isinstance(strategies, dict) else None
        out.append((name, str(value) if value else None))
    return out


def _effective_strategy(value) -> str:
    """The strategy Hermes uses for a configured value: unset or unknown values mean fill_first."""
    v = str(value or "").strip().lower()
    return v if v in POOL_STRATEGIES else "fill_first"


STRATEGY_TEXT = {
    "fill_first": "every new session takes the first usable account. With the balance timer that is the least-used one.",
    "round_robin": "each new session takes the next account in turn and moves it to the end. Rewrites the order balance sets.",
    "least_used": "each new session takes the account picked least often by this computer, not the one with the most quota left.",
    "random": "each new session takes a random usable account.",
}


def _set_strategy(home: Path, provider: str, value: str) -> None:
    """Write credential_pool_strategies.<provider> into one profile's config.yaml. Raises RuntimeError on failure."""
    _set_config_value(home, f"credential_pool_strategies.{provider}", value)


def _set_config_value(home: Path, key: str, value: str) -> None:
    """Write one key into one profile's config.yaml with Hermes' own writer (`hermes config set`), so the
    file keeps Hermes' format and checks. Raises RuntimeError on failure."""
    try:
        from hermes_cli.config import set_config_value
        from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    except ImportError:                                  # older Hermes: same command in a subprocess
        r = subprocess.run([_hermes_bin(), "config", "set", key, value], env=dict(os.environ, HERMES_HOME=str(home)),
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120, **_quiet())
        if r.returncode:
            raise RuntimeError(((r.stderr or r.stdout).strip().splitlines() or [f"exit code {r.returncode}"])[-1])
        return
    out = io.StringIO()
    token = set_hermes_home_override(str(home))        # context-local: other threads keep their home
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            set_config_value(key, value)
    except SystemExit as x:
        lines = [ln for ln in out.getvalue().splitlines() if ln.strip()]
        raise RuntimeError(lines[-1] if lines else str(x.code))
    finally:
        reset_hermes_home_override(token)


def _cmd_strategy(args) -> int:
    """Show or set Hermes' rotation strategy (credential_pool_strategies.<provider>) per profile."""
    provider = _norm(args.provider)
    homes = dict(_profile_homes())
    only = [p.strip() for p in str(getattr(args, "only", None) or "").split(",") if p.strip()]
    unknown = [p for p in only if p not in homes]
    if unknown:
        raise SystemExit(f"No profile named {', '.join(unknown)}. Profiles: {', '.join(homes)}")
    rows = _strategies(provider)
    if not args.target:
        if only:
            _p(f"--only needs a strategy: hermes account {provider} strategy <{'|'.join(POOL_STRATEGIES)}> --only {','.join(only)}")
            return 2
        _p(f"[{provider}] rotation strategy per profile (Hermes: credential_pool_strategies.{provider}):")
        for name, value in rows:
            eff = _effective_strategy(value)
            note = ("  (not set: Hermes uses fill_first)" if not value else
                    f"  (unknown value '{value}': Hermes uses fill_first)" if value.strip().lower() != eff else "")
            _p(f"  {name:28s} {eff}{note}")
        _p("")
        for name, text in STRATEGY_TEXT.items():
            _p(f"  {name:12s} {text}")
        _p("Balance is built for fill_first: the order it sets decides where new sessions start.")
        _p(f"Change: hermes account {provider} strategy <{'|'.join(POOL_STRATEGIES)}> [--only <profile>,...]")
        return 0
    value = str(args.target).strip().lower()
    if value not in POOL_STRATEGIES:
        _p(f"'{args.target}' is not a strategy. Strategies: {', '.join(POOL_STRATEGIES)}")
        return 2
    targets = [(n, v) for n, v in rows if not only or n in only]
    change = [(n, v) for n, v in targets if (v or "").strip().lower() != value and (v or value != "fill_first")]
    if not change:
        _p(f"Nothing to change: {', '.join(n for n, _ in targets)} already use{'s' if len(targets) == 1 else ''} {value}.")
        return 0
    if value != "fill_first":
        _p(f"WARNING: {value} ignores the order balance sets, so a new session can start on a nearly full account.")
        if not _confirm(f"Set {value} in {', '.join(n for n, _ in change)}?", args.yes):
            _p("Nothing changed.")
            return 1
    done, failed = [], []
    for name, old in change:
        try:
            _set_strategy(homes[name], provider, value)
            now = dict(_strategies(provider)).get(name)
            if (now or "").strip().lower() != value:
                raise RuntimeError(f"config.yaml still says {now or 'nothing'}")
            done.append(f"{name} (was {old or 'not set'})")
        except Exception as e:  # noqa: BLE001  (report per profile, keep going)
            failed.append(f"{name}: {e}")
    if done:
        _p(f"Rotation strategy [{provider}]: {value} in {', '.join(done)}.")
        _p("New sessions there use it from now; running sessions keep their account.")
    for f in failed:
        _p(f"FAILED {f}")
    if done and value != "fill_first":
        _p(f"Back to the strategy balance needs: hermes account {provider} strategy fill_first")
    return 1 if failed else 0


# ── running processes with an older session tracker ─────────────────────────

MESSAGING_KIND = "gateway"
PLUGIN_DIR = Path(__file__).resolve().parent


def _tracker_installed() -> tuple:
    """(version, time it was installed) of this plugin's session tracking hook; (None, None) without it."""
    try:
        return tracker.VERSION, Path(tracker.__file__).stat().st_mtime
    except (OSError, AttributeError):
        return None, None


def _process_kind(pid):
    """"gateway", "desktop" or "session" for a running process; None when it has ended."""
    try:
        pid = int(pid)
    except (ValueError, TypeError, OverflowError):
        return None
    if WINDOWS:
        # Never os.kill(pid, 0) on Windows: signal 0 is CTRL_C_EVENT there and would interrupt the process.
        try:
            import psutil
            args = psutil.Process(pid).cmdline()
        except ImportError:
            return "session"
        except Exception as x:                            # NoSuchProcess, AccessDenied, ZombieProcess
            return None if type(x).__name__ == "NoSuchProcess" else "session"
        args = [Path(a).stem.lower() if i == 0 else a for i, a in enumerate(args)]
    else:
        try:
            os.kill(pid, 0)
        except (ProcessLookupError, OverflowError):
            return None
        except PermissionError:
            pass
        try:
            args = (macsys.cmdline(pid) if MACOS else
                    [a.decode(errors="replace") for a in Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")])
        except OSError:
            return "session"
    if "gateway" in args:
        return "gateway"
    if "serve" in args or "desktop" in args:
        return "desktop"
    return "session"


TRACKER_FIX = {"gateway": "hermes gateway restart (it serves the Telegram bots and cron jobs)",
               "desktop": "restart Hermes Desktop",
               "session": "it loads the new tracker when it ends; restart it to switch sooner"}


def _tracker_status(provider: str) -> dict:
    """Which running processes still count with an older session tracker.

    A tracker is loaded when its process starts, so after an update the gateway, Hermes Desktop and long
    sessions keep the old one until they restart. Found from the session records written since the
    update: tracker 1.4.0 and later write their version and process id; older ones write neither.
    Keys: version, stale [{kind, pid, profiles, platforms, tracker, last_seen, fix}], unnamed_since (start of
    the latest 15-minute bucket of the last half hour with tokens but no bot name: tracker 1.2.0 or older)."""
    version, installed_at = _tracker_installed()
    now = time.time()
    out = {"version": version, "stale": [], "unnamed_since": None}
    if not version:
        return out
    data = _load_json(_root() / "account-pool-sessions.json", {}) or {}
    groups = {}
    for r in (data.get("sessions") or {}).values():
        seen = r.get("last_seen") or 0
        if r.get("provider") != provider or seen < max(now - 1800, installed_at + 120) or r.get("tracker") == version:
            continue
        pid = r.get("pid")
        if pid:
            kind = _process_kind(pid)
            if kind is None:                        # that process has ended
                continue
        else:
            plat = (r.get("platform") or "").lower()
            kind = "desktop" if plat == "desktop" else "session" if plat in ("cli", "") else MESSAGING_KIND
        key = pid or f"{kind}:{r.get('profile')}"
        g = groups.setdefault(key, {"kind": kind, "pid": pid, "profiles": [], "platforms": [],
                                    "tracker": r.get("tracker") or "older than 1.4.0", "last_seen": 0})
        for field, value in (("profiles", r.get("profile") or "?"), ("platforms", r.get("platform") or "-")):
            if value not in g[field]:
                g[field].append(value)
        g["last_seen"] = max(g["last_seen"], seen)
    out["stale"] = [dict(g, fix=TRACKER_FIX[g["kind"]]) for g in
                    sorted(groups.values(), key=lambda g: ({"gateway": 0, "desktop": 1}.get(g["kind"], 2), -g["last_seen"]))]
    rows, _ = _token_rows(provider)
    unnamed = [row[3] for row in rows if row[1] == "?" and row[3] >= now - 1800 - TOKEN_BUCKET]
    out["unnamed_since"] = max(unnamed) if unnamed else None
    return out


def _tracker_who(g: dict) -> str:
    """One stale process in words: "the gateway (worker-1, telegram; tracker 1.3.0)"."""
    name = {"gateway": "the gateway", "desktop": "Hermes Desktop"}.get(g["kind"], f"a {'/'.join(g['platforms'])} session")
    pid = f", pid {g['pid']}" if g.get("pid") else ""
    return f"{name} ({', '.join(g['profiles'])}{pid}; tracker {g['tracker']})"


MIN_HERMES = (0, 21, 6)                            # requires_hermes in plugin.yaml


def _hermes_version() -> str:
    """The running Hermes release (\"0.21.7\"), \"\" when it cannot be read."""
    try:
        import hermes_cli
        return str(getattr(hermes_cli, "__version__", "") or "")
    except Exception:  # noqa: BLE001
        return ""


def _hermes_too_old(version: str) -> bool:
    """True for a release below MIN_HERMES. Builds before 0.21.6 install and load the plugin anyway:
    their plugin loader does not check requires_hermes."""
    m = re.match(r"(\d+)\.(\d+)\.(\d+)", version or "")
    return bool(m) and tuple(int(x) for x in m.groups()) < MIN_HERMES


def _doctor_checks(provider: str) -> list:
    """[(level, text)] with level ok / warn / fail. Probes the usage endpoint once."""
    root = _root()
    checks = []                                    # (level, text) level: ok / warn / fail

    def add(level, text):
        checks.append((level, text))

    profiles = _profile_homes()

    version = _hermes_version()
    if _hermes_too_old(version):
        add("warn", f"Hermes {version} is older than 0.21.6, the oldest release account-pool 4.x supports: Codex "
                    "browser sign-in is missing, and Hermes Desktop loads the Accounts page backend only when it "
                    "starts. Fix: hermes update")

    # strategy per profile
    strategies = _strategies(provider)
    bad = [f"{name}={value}" for name, value in strategies if _effective_strategy(value) != "fill_first"]
    odd = [f"{name}={value}" for name, value in strategies
           if value and _effective_strategy(value) == "fill_first" and value.strip().lower() != "fill_first"]
    add("ok" if not bad else "fail",
        f"strategy fill_first in {len(profiles)} profile{'' if len(profiles) == 1 else 's'}" if not bad else
        f"strategy is not fill_first: {', '.join(bad)} (balance order is ignored there). "
        f"Fix: hermes account {provider} strategy fill_first")
    if odd:
        add("warn", f"unknown strategy value: {', '.join(odd)} (Hermes uses fill_first). "
                    f"Fix: hermes account {provider} strategy fill_first")

    # profile-local pools shadowing the shared pool (read through Hermes: a profile without entries of
    # its own sees the shared ones)
    local = []
    try:
        shared = {r.get("id") for r in _pool_slice(_root(), provider) or [] if isinstance(r, dict)}
        for name, home in profiles[1:]:
            ids = {r.get("id") for r in _pool_slice(home, provider) or [] if isinstance(r, dict)}
            if ids and ids != shared:
                local.append(name)
    except Exception as x:  # noqa: BLE001 - an unreadable profile must not stop doctor
        add("warn", f"could not read the profiles' pools: {type(x).__name__}: {x}")
    add("ok" if not local else "fail",
        "every profile uses the shared account pool" if not local else
        f"profiles with their OWN {provider} pool (they skip the shared accounts): {', '.join(local)}")

    # session tracking: account-pool's own hook, loaded in every profile (the default one runs this command)
    lists = {name: _plugin_lists(home) for name, home in profiles[1:]}
    off = [name for name in lists if "account-pool" in lists[name][1]]
    missing = [name for name, home in profiles[1:] if name not in off
               and ("account-pool" not in lists[name][0] or not (home / "plugins" / "account-pool").exists())]
    skipped = f"; not in {', '.join(off)} (account-pool is in plugins.disabled there)" if off else ""
    add("ok" if not missing else "warn",
        f"session tracking active in every profile{skipped}" if not missing else
        f"session tracking missing in: {', '.join(missing)} (`who` will not show them). Fix: hermes account {provider} setup")
    old = [name for name, home in profiles if (home / "plugins" / "account-pool-tracker").exists()
           or "account-pool-tracker" in _plugin_lists(home)[0]]
    if old:
        add("warn", f"the retired account-pool-tracker plugin is still in: {', '.join(old)} (account-pool counts "
                    f"sessions itself since 4.0). Fix: hermes account {provider} setup")

    # processes that loaded the tracker before its last update
    tr = _tracker_status(provider)
    if tr["stale"]:
        fixes = []
        for g in tr["stale"]:
            if g["fix"] not in fixes:
                fixes.append(g["fix"])
        add("warn", f"session tracker {tr['version']} is not loaded yet by: {'; '.join(_tracker_who(g) for g in tr['stale'])}. "
                    f"They count without the newest tracker features until they restart. Fix: {'; '.join(fixes)}")
    if tr["unnamed_since"]:
        add("warn", f"tokens without a bot name until {_hhmm(tr['unnamed_since'] + TOKEN_BUCKET)}: a process with tracker 1.2.0 "
                    f"or older was running then. Fix: hermes gateway restart, restart Hermes Desktop, or end long "
                    f"sessions (once it has ended, this line clears within 45 min)")
    if tr["version"] and not tr["stale"] and not tr["unnamed_since"]:
        add("ok", f"running sessions count with session tracking {tr['version']}")

    # Accounts page: Hermes Desktop mounts its backend only for profiles that list account-pool
    if (root / "desktop-plugins" / "account-pool").is_dir():
        missing = []
        for name, home in profiles:
            enabled, disabled = _plugin_lists(home)
            if "account-pool" not in enabled or "account-pool" in disabled:
                missing.append(name)
        add("ok" if not missing else "warn",
            "Accounts page backend enabled in every profile" if not missing else
            f"Accounts page backend not enabled in: {', '.join(missing)} (Hermes Desktop shows "
            f"'backend did not answer' while it runs one of them). Fix: hermes account {provider} setup")

    # file permissions (Windows has no Unix modes: the files sit in the user's own profile folder)
    for path in (() if WINDOWS else (_parked_path(),)):
        if path.exists():
            mode = path.stat().st_mode & 0o777
            add("ok" if mode == 0o600 else "fail",
                f"{path.name} permissions {oct(mode)[2:]}" + ("" if mode == 0o600 else f". Fix: chmod 600 {path}"))

    # timer
    try:
        timer = _timer_info()
        if "error" in timer:
            raise RuntimeError(timer["error"])
        active = timer["active"]
        if not active:
            add("fail", f"balance timer is NOT active. Fix: hermes account {provider} setup --timer")
        elif _timer_stuck(timer):
            add("fail", f"balance timer is active but has no next run, so it does not run again by itself (last "
                        f"run {timer['last']}). Fix: hermes account {provider} setup --timer")
        elif timer["result"] != "success" and not timer["running"]:
            add("fail", f"balance timer active but the last run failed ({timer['result']}). "
                        f"See: {_timer_log_hint()}")
        elif WINDOWS and timer.get("last_ts") and time.time() - timer["last_ts"] > 3 * (timer.get("interval") or 300) + 120:
            add("warn", f"balance timer active, but its last run was {timer['last']}: Task Scheduler runs it only "
                        f"while you are signed in to Windows. If you were, see {_timer_log_hint()}")
        elif MACOS and timer.get("last_ts") and time.time() - timer["last_ts"] > 3 * (timer.get("interval") or 300) + 120:
            add("warn", f"balance timer active, but its last run was {timer['last']}: launchd does not run it while "
                        f"the Mac sleeps. If it was awake, see {_timer_log_hint()}")
        else:
            add("ok", f"balance timer active, last run {timer['last']}")
        if active and _timer_file_stale():
            add("warn", f"the balance timer file is from account-pool 4.0.1 or older: after a login more than 2 "
                        f"minutes after boot it stops running. The next timer run repairs it. "
                        f"Now: hermes account {provider} setup --timer")
        if WINDOWS or MACOS:
            execs = "\n".join(_timer_lines().values())
        else:
            execs = subprocess.run(["systemctl", "--user", "show", "hermes-account-balance.service", "-p", "ExecStart"],
                                   capture_output=True, text=True, timeout=10).stdout
        if active and not re.search(rf"account\s+(?:{ALL}|{re.escape(provider)})\s+balance", execs):
            add("warn", f"the balance timer does not run {provider} (timed unparks, cooldown recovery and alerts "
                        f"for {provider} wait for a manual balance). Fix: hermes account {provider} setup --timer "
                        f"(the timer then balances every provider with accounts, later ones included)")
    except Exception as x:
        add("warn", f"could not query {_timer_system()}: {x}")

    # history freshness
    hist = _read_history(provider, time.time() - 3600) if _has_usage(provider) else None
    if hist is None:
        pass
    elif hist:
        age = max(0.0, (time.time() - hist[-1]["ts"]) / 60)      # a run that just wrote it: not "-0"
        add("ok" if age < 15 else "warn", f"usage history last written {age:.0f} min ago")
    else:
        add("warn", "no usage history in the last hour (report needs the timer running)")

    # pool health
    pool = _pool(provider)
    entries = _rotation(provider, pool)
    dead = [e.label for e in entries if getattr(e, "last_status", None) == "dead"]
    cooling = [e.label for e in entries if _is_cooling(e)]
    parked = [p.get("label") for p in _read_parked() if p["_provider"] == provider]
    add("ok" if entries and not dead else "fail",
        f"{len(entries)} account{'' if len(entries) == 1 else 's'} in rotation, {len(parked)} parked" + (f"; DEAD: {', '.join(dead)}" if dead else ""))
    if cooling:
        add("warn", f"cooling down (auto-retried by balance): {', '.join(cooling)}")
    now = time.time()
    held = _parked_entries(provider, pool)
    loose = [it.get("label") for it, e in held if e is not None and not _park_mark(e)
             and getattr(e, "last_status", None) != "dead" and not (it.get("_until") and float(it["_until"]) <= now)]
    gone = [it.get("label") for it, e in held if e is None]
    listed = {it["id"] for it, _ in held}
    stray = [e.label for e in pool.entries() if _park_mark(e) and e.id not in listed]
    if loose:
        add("warn", f"parked, but Hermes has them in rotation again: {', '.join(loose)}. "
                    f"Fix: hermes account {provider} balance (it parks them again)")
    if gone:
        add("warn", f"parked accounts that are no longer in the pool: {', '.join(gone)} (the next balance run forgets them)")
    if stray:
        add("warn", f"held as parked in Hermes, but not parked here: {', '.join(stray)}. "
                    f"Fix: hermes account {provider} balance (it puts them back in rotation)")
    open_ended = [it.get("label") for it, e in held if e is not None and not it.get("_until")]
    if open_ended and not _timer_active():
        add("warn", f"parked without an end time while the balance timer is off: {', '.join(open_ended)}. Hermes "
                    f"holds a park {PARK_HOLD // 86400} days and each balance run renews it. "
                    f"Fix: hermes account {provider} setup --timer")

    # usage endpoint
    if not _has_usage(provider):
        add("ok", f"no usage adapter for {provider}: usage/balance ordering/report are off; "
                  f"list, check, park, unpark, who, alerts and relogin (OAuth) work")
    else:
        probe = next((e for e in entries if getattr(e, "last_status", None) != "dead" and not _token_expired(e)), None)
        if probe is None:
            add("warn", "usage endpoint not probed (no account with a fresh token)")
        else:
            ok = probe is not None and _usage(provider, probe)
        if probe is not None:
            add("ok" if ok else "fail",
                "usage endpoint reachable" if ok else
                "usage endpoint unreachable or changed: balance cannot order accounts")

    # notifications
    cfg = _config()
    chans = []
    if cfg["notify"].get("desktop"):
        ok, how = _desktop_channel()
        chans.append("desktop" if ok else f"desktop ({how} missing)")
    tgt = _telegram_target(cfg)
    if tgt == "telegram" and _telegram_home_set(cfg) is False:
        add("warn", "Telegram alerts go to the bot's home channel, but it has none, so they do not arrive. "
                    "Fix: " + TELEGRAM_HOME_HINT.replace("<provider>", provider))
    elif tgt:
        chans.append(f"telegram via {cfg['notify'].get('telegram_via') or 'default'} to "
                     + ("the bot's home channel" if tgt == "telegram" else f"chat {tgt.split(':', 1)[-1]}"))
    add("ok" if chans else "warn", f"alert channels: {', '.join(chans) or 'none'} "
        f"(delivery is tested with: hermes account {provider} notify test)")
    at = _daily_at(cfg)
    if at:
        add("ok" if chans else "warn", f"daily summary at {at[0]:02d}:{at[1]:02d}"
            + ("" if chans else ", but no alert channel is on to deliver it"))
    rows = _schedule_rows(provider)
    lost = [r["label"] for r in rows if not r["found"]]
    if lost:
        add("warn", f"park schedule for an account that is not in the pool: {', '.join(lost)}. "
                    f"Fix: hermes account {provider} unschedule <account>")
    elif rows:
        add("ok", f"park schedules: {', '.join(r['label'] + ' ' + r['every'] for r in rows)}")

    wake = _wake_cfg(provider)
    if wake["auto"]:
        if not providers.get(provider).has_wake:
            add("warn", f"automatic wake is on, but {provider} has no wake support. Fix: hermes account {provider} wake auto-off")
        elif not _timer_active():
            add("warn", f"automatic wake is on, but the balance timer is off, so nothing wakes. "
                        f"Fix: hermes account {provider} setup --timer")
        else:
            failed = [v for v in _wake_last(provider).values() if not v.get("ok") and time.time() - v["ts"] < 6 * 3600]
            add("ok" if not failed else "warn", f"automatic wake on, model {_wake_model_text(provider)}"
                + (f"; {len(failed)} wake(s) failed in the last 6 h, e.g. {failed[0].get('note', '')}" if failed else ""))
    return checks


def _cmd_doctor(args) -> int:
    provider = _norm(args.provider)
    if not _entries(provider) and not any(p["_provider"] == provider for p in _read_parked()):
        ad = providers.get(provider)
        feats = "usage, balance, report and email checks" if ad.has_usage else "the basic commands (no usage adapter)"
        _p(f"[{provider}] doctor")
        _p(f"  --    no {provider} accounts yet: not in use, nothing to check.")
        _p(f"        When you want it: hermes account {provider} add <email>  ({feats} are ready)")
        _p(f"        Using {provider} in a profile is a Hermes setting, not part of this plugin.")
        return 0
    checks = _doctor_checks(provider)
    icon = {"ok": "OK  ", "warn": "WARN", "fail": "FAIL"}
    _p(f"[{provider}] doctor")
    for level, text in checks:
        _p(f"  {icon[level]}  {text}")
    fails = sum(1 for l, _ in checks if l == "fail")
    warns = sum(1 for l, _ in checks if l == "warn")
    _p(f"  {fails} failure(s), {warns} warning(s).")
    return 1 if fails else 0


def _codex_browser_signin() -> bool:
    """True when this Hermes can sign in to OpenAI Codex in the browser (`hermes auth add openai-codex --browser`)."""
    import importlib.util
    try:
        return importlib.util.find_spec("hermes_cli.auth_codex_browser") is not None
    except (ImportError, ValueError):
        return False


def _signin_method(provider: str, args) -> str:
    """How `hermes auth add` signs in: "code" (paste a code), "browser" or "device" (openai-codex).

    Codex signs in through the browser by default: ChatGPT Business and Enterprise workspaces turn
    device codes off, and the browser sign-in works with or without them. --device picks the device
    code; Hermes before 0.21.6 knows only that one."""
    if provider != "openai-codex":
        if getattr(args, "device", False):
            raise SystemExit("--device is only for openai-codex. Nothing changed.")
        return "code"
    if getattr(args, "device", False) or not _codex_browser_signin():
        return "device"
    return "browser"


def _signin_cmd(provider: str, label: str, method: str) -> list:
    cmd = [_hermes_bin(), "auth", "add", provider, "--type", "oauth", "--label", label]
    if method == "browser":
        cmd += ["--browser", "--no-browser"]     # print the link: the user picks the browser profile
    return cmd


def _signin_steps(provider: str, label: str, method: str) -> None:
    if method == "browser":
        _p("  1. Open the sign-in link in a browser ON THIS COMPUTER that is signed in to ChatGPT as THIS")
        _p("     account: its own Chrome profile, or a private / incognito window.")
        _p("  2. Pick the workspace and authorize. The browser then opens a localhost:1455 page that says")
        _p("     \"authorization received\", and the sign-in finishes here by itself.")
        _p("     Browser on another computer? Use the Accounts page in Hermes Desktop (it takes the")
        _p("     address the browser ends on), or sign in with a code: add --device.")
    elif method == "device":
        _p("  1. Open https://auth.openai.com/codex/device in a browser signed in to ChatGPT as THIS account.")
        _p("  2. Enter the code shown below and authorize. The sign-in finishes here by itself.")
        _p("     \"Contact your workspace admin to enable device code authentication\": the ChatGPT")
        _p("     workspace turned device codes off. Sign in without --device instead.")
    else:
        _p("  1. Open the sign-in link in a browser that is signed in as THIS account:")
        _p("     its own Chrome profile, or a private / incognito window.")
        _p(f"  2. Make sure the page says: Logged in as {label}  (otherwise: Switch account)")
        _p("     \"Sign in again to continue\" is normal when that browser login is old.")
        _p("  3. Authorize, then paste the code back here.")


def _signin_needs_tty(provider: str, action: str, target: str, key: bool = False, method: str = "code") -> bool:
    """True (after saying why) when a sign-in cannot run here: the link is shown and the code or the key
    is pasted in a terminal. `--yes` does not change that, so cron, the gateway and an agent's shell get
    an answer instead of a hang."""
    if _tty():
        return False
    what = ("the API key is typed" if key else "the authorization code is pasted" if method == "code"
            else "the sign-in link is shown")
    _p(f"{action} needs a terminal: {what} there. Nothing changed.")
    _p(f"Run it in a terminal: hermes account {provider} {action} {target}{' --key' if key else ''}")
    if not key and providers.get(provider).has_web_signin and _oauth_provider(provider):
        _p("Or use Add account / Sign in again on the Accounts page in Hermes Desktop.")
    return True


def _signin(cmd, provider: str, before: set):
    """Run a `hermes auth add` child. Returns its exit code, or None when the user pressed Ctrl+C.

    On Ctrl+C the child gets the same signal and stops; anything it may still have saved
    is removed, so a cancelled sign-in never leaves a half-added account behind.
    """
    proc = subprocess.Popen(cmd, env=_hermes_env())
    try:
        return proc.wait()
    except KeyboardInterrupt:
        try:
            proc.wait(timeout=10)
        except (KeyboardInterrupt, subprocess.TimeoutExpired):
            proc.kill()
            proc.wait()
        pool = _pool(provider)
        for e in [e for e in pool.entries() if e.id not in before]:
            idx, _, _ = pool.resolve_target(e.id)
            if idx is not None:
                pool.remove_index(idx)
        _p("\nCancelled (Ctrl+C). Nothing was added.")
        return None


def _relogin_target(provider: str, target: str):
    """(label, id, priority) of the OAuth account to sign in again; SystemExit with the reason otherwise."""
    pool = _pool(provider)
    index, matched, error = pool.resolve_target(target)
    parked = _find_parked(provider, target) or (matched is not None and _find_parked(provider, matched.id))
    if parked:
        raise SystemExit(f"{parked.get('label')} is parked. Unpark it first: "
                         f"hermes account {provider} unpark {parked.get('label')}")
    if matched is None or index is None:
        raise SystemExit(f"{error} See: hermes account {provider} list")
    label = matched.label
    if not _oauth(matched):
        raise SystemExit(f"{label} uses an API key, not a sign-in. Replace the key with:\n"
                         f"  hermes account {provider} remove {label}\n"
                         f"  hermes account {provider} add {label} --key")
    return label, matched.id, matched.priority


def _accept_relogin(provider: str, label: str, old_id: str, old_priority: int, fresh) -> int:
    """Swap a fresh sign-in in for the old entry, keeping label and position; discard it if it is someone else."""
    pool = _pool(provider)
    ident = _identity(provider, fresh)
    # Only an email label can be compared with the signed-in email. An account added with plain
    # `hermes auth add --label work` has no email to match, so the comparison would discard every
    # sign-in, the right account included; for such a label only refuse an email already pooled.
    if ident and "@" in ident and "@" not in label:
        others = [e for e in pool.entries() if e.id not in (fresh.id, old_id)]
        taken = (next((e for e in others if (e.label or "").lower() == ident.lower()), None)
                 or next((e for e in others if "@" not in (e.label or "")
                          and (_identity(provider, e) or "").lower() == ident.lower()), None))
        if taken:
            idx, _, _ = pool.resolve_target(fresh.id)
            if idx is not None:
                pool.remove_index(idx)
            _p(f"Signed in as {ident}, which is already in the pool as id={taken.id}. The new sign-in was "
               f"discarded; the old entry is unchanged.")
            _p(f"Retry in a browser signed in as the account behind {label} (its own Chrome profile or a private window).")
            return 1
    elif ident and "@" in ident and ident.lower() != label.lower():
        idx, _, _ = pool.resolve_target(fresh.id)
        if idx is not None:
            pool.remove_index(idx)
        _p(f"Signed in as {ident}, not {label}. The new sign-in was discarded; the old entry is unchanged.")
        _p(f"Retry in a browser signed in as {label} (its own Chrome profile or a private window).")
        return 1
    idx, _, _ = pool.resolve_target(old_id)
    if idx is not None:
        pool.remove_index(idx)
    pool.move_entry(fresh.id, old_priority)
    _p(f"Re-login OK: {label} (new id={fresh.id})" + (f", verified as {ident}" if ident and "@" in ident else ""))
    _log(provider, "relogin", f"Re-login OK: {label}")
    return 0


def _cmd_relogin(args) -> int:
    provider = _norm(args.provider)
    label, old_id, old_priority = _relogin_target(provider, args.target)
    method = _signin_method(provider, args)
    if _signin_needs_tty(provider, "relogin", label, method=method):
        return 1
    verify = providers.get(provider).has_identity
    _p(f"Re-login {label} ({provider}, id={old_id})")
    _signin_steps(provider, label, method)
    _p("The old entry is replaced only if the new sign-in really is that account."
          if verify else
          f"NOTE: {provider} has no identity adapter, so the account cannot be verified. Sign in carefully.")
    if not _confirm("Continue?", args.yes):
        _p("Cancelled. Nothing changed.")
        return 1
    before = {e.id for e in _pool(provider).entries()}
    rc = _signin(_signin_cmd(provider, label, method), provider, before)
    if rc is None:
        _p("The old entry is unchanged.")
        return 130
    new = [e for e in _pool(provider).entries() if e.id not in before]
    if rc != 0 or not new:
        _p("Sign-in did not complete. The old entry is unchanged.")
        return 1
    return _accept_relogin(provider, label, old_id, old_priority, new[0])


TOKEN_KEYS = ("input", "output", "cache_read", "cache_write", "requests")
TOKEN_BUCKET = 900         # seconds per bucket, as written by the session tracker


def _token_rows(provider: str) -> tuple:
    """([(label, profile, model, bucket_start, [in, out, cache_read, cache_write, requests])], counting_since).

    Written by the session tracker after every API call through the pool: per account, profile and model
    from tracker 1.3.0 on; 1.1.0 buckets (account only) read as profile "?" and model "?"."""
    data = _load_json(_root() / "account-pool-tokens.json", {}) or {}
    out = []

    def take(slots, label, profile, model):
        for k, v in (slots or {}).items():
            try:
                vals = [int(x) for x in list(v)[:5]]
                out.append((label, profile, model, float(k), vals + [0] * (5 - len(vals))))
            except (TypeError, ValueError):
                continue

    for label, profiles in ((data.get("counts") or {}).get(provider) or {}).items():
        for profile, models in (profiles or {}).items():
            for model, slots in (models or {}).items():
                take(slots, label, profile, model)
    for label, slots in ((data.get("buckets") or {}).get(provider) or {}).items():
        take(slots, label, "?", "?")
    return out, data.get("since")


def _token_buckets(provider: str) -> tuple:
    """({label: {bucket_start: [in, out, cache_read, cache_write, requests]}}, counting_since or None)."""
    rows, since = _token_rows(provider)
    out = {}
    for label, _profile, _model, start, v in rows:
        acc = out.setdefault(label, {}).setdefault(start, [0, 0, 0, 0, 0])
        for i in range(5):
            acc[i] += v[i]
    return out, since


def _token_sum(rows: dict, since: float, until: float = None) -> dict:
    """Totals of {bucket_start: [in, out, cache_read, cache_write, requests]} from `since` (to `until`)."""
    acc = [0, 0, 0, 0, 0]
    for start, v in rows.items():
        if start >= since and (until is None or start < until):
            for i in range(5):
                acc[i] += v[i] if i < len(v) else 0
    out = dict(zip(TOKEN_KEYS, acc))
    out["total"] = sum(acc[:4])
    return out


_PRICES = {}


def _model_price(provider: str, model: str):
    """API list price per million tokens (input, output, cache read, cache write) for a model, or None.

    From Hermes' bundled price snapshot, else its models.dev disk cache. Never a network request."""
    key = (provider, model)
    if key in _PRICES:
        return _PRICES[key]
    api = {"openai-codex": "openai"}.get(provider, provider)
    bare = str(model or "").split("/")[-1]
    price = None
    if bare and bare != "?":
        try:
            from agent.usage_pricing import _lookup_official_docs_pricing, resolve_billing_route
            e = _lookup_official_docs_pricing(resolve_billing_route(bare, provider=api))
            if e and e.input_cost_per_million is not None and e.output_cost_per_million is not None:
                inp = float(e.input_cost_per_million)
                cr, cw = e.cache_read_cost_per_million, e.cache_write_cost_per_million
                price = (inp, float(e.output_cost_per_million), float(cr) if cr is not None else inp,
                         float(cw) if cw is not None else inp)
        except Exception:
            price = None
        if price is None:
            try:
                from agent.models_dev import _load_disk_cache
                cost = ((((_load_disk_cache() or {}).get(api) or {}).get("models") or {}).get(bare) or {}).get("cost") or {}
                if cost.get("input") is not None and cost.get("output") is not None:
                    inp = float(cost["input"])
                    price = (inp, float(cost["output"]), float(cost.get("cache_read", inp)),
                             float(cost.get("cache_write", inp)))
            except Exception:
                price = None
    _PRICES[key] = price
    return price


def _token_group(provider: str, rows: list, since: float, until: float = None, by: str = "label") -> dict:
    """Token totals of the buckets in [since, until), grouped by "label", "profile", "model" or "all".

    Each value: input, output, cache_read, cache_write, requests, total, cost (USD at API list prices,
    for the tokens whose model has a known price), unpriced (tokens without a price), model (largest)."""
    idx = {"label": 0, "profile": 1, "model": 2}
    groups = {}
    for row in rows:
        start, v = row[3], row[4]
        if start < since or (until is not None and start >= until):
            continue
        key = "all" if by == "all" else row[idx[by]]
        g = groups.setdefault(key, {"v": [0, 0, 0, 0, 0], "cost": 0.0, "unpriced": 0, "models": defaultdict(int),
                                    "labels": set()})
        g["labels"].add(row[0])
        for i in range(5):
            g["v"][i] += v[i]
        price = _model_price(provider, row[2])
        if price:
            g["cost"] += sum(v[i] * price[i] for i in range(4)) / 1e6
        else:
            g["unpriced"] += sum(v[:4])
        g["models"][row[2]] += sum(v[:4])
    out = {}
    for key, g in groups.items():
        d = dict(zip(TOKEN_KEYS, g["v"]))
        d.update(total=sum(g["v"][:4]), cost=round(g["cost"], 4), unpriced=g["unpriced"],
                 model=max(g["models"], key=g["models"].get) if g["models"] else None, accounts=len(g["labels"]))
        out[key] = d
    return out


def _empty_tokens() -> dict:
    return dict(dict.fromkeys(TOKEN_KEYS, 0), total=0, cost=0.0, unpriced=0, model=None, accounts=0)


def _fmt_tokens(n) -> str:
    n = float(n or 0)
    for unit, size in (("B", 1e9), ("M", 1e6), ("k", 1e3)):
        if n >= size:
            return f"{n / size:.1f}{unit}"
    return f"{n:.0f}"


def _fmt_cost(t) -> str:
    """API list price of a token group: "$12.34", "$12.34+" when part of it has no known price, "-" when none."""
    if not t or not t.get("requests"):
        return "-"
    if t.get("cost", 0) <= 0 and t.get("unpriced"):
        return "-"
    return f"${t['cost']:,.2f}" + ("+" if t.get("unpriced") else "")


def _report_data(provider: str, hours: float) -> dict:
    """Load per account from the usage history. Keys: snapshots, span_h, start, accounts (label, used,
    share, peak, hot_min; heaviest first), total, busiest [(hour, used)], full_min, advice."""
    since_ts = time.time() - hours * 3600
    hist = _read_history(provider, since_ts)
    rows, counting = _token_rows(provider)
    tokens = {k: t for k, t in _token_group(provider, rows, since_ts).items() if t["requests"]}
    tokens_total = _token_group(provider, rows, since_ts, by="all").get("all") or _empty_tokens()

    def ranked(by):
        return [dict(t, name=k) for k, t in sorted(_token_group(provider, rows, since_ts, by=by).items(),
                                                     key=lambda kv: -kv[1]["total"])]
    out = {"hours": hours, "snapshots": len(hist), "window": _load_window(provider), "accounts": [], "total": 0.0,
           "busiest": [], "full_min": 0.0, "span_h": 0.0, "start": None, "advice": "",
           "tokens_total": tokens_total, "tokens_since": counting,
           "by_profile": ranked("profile"), "by_model": ranked("model")}
    if len(hist) < 2:
        return out
    series = defaultdict(list)                    # the 5-hour window: load and peak
    head = defaultdict(list)                      # the headline (the fuller limit): time without headroom
    for rec in hist:
        for label, util in _window_usage(rec).items():
            series[label].append((rec["ts"], util))
        for label, util in _pool_usage(rec).items():
            head[label].append((rec["ts"], float(util)))
    burn = defaultdict(float)
    hot = defaultdict(float)                      # minutes at/above 90%
    peak = defaultdict(float)
    hourly = defaultdict(float)
    for label, pts in series.items():
        for (t1, u1), (t2, u2) in zip(pts, pts[1:]):
            gap = t2 - t1
            if gap > 1200:                         # timer was off: skip the hole
                continue
            if u2 > u1:
                burn[label] += u2 - u1
                hourly[time.localtime(t2).tm_hour] += u2 - u1
        peak[label] = max(u for _, u in pts)
    for label, pts in head.items():
        for (t1, u1), (t2, _u2) in zip(pts, pts[1:]):
            if t2 - t1 <= 1200 and u1 >= 90:
                hot[label] += (t2 - t1) / 60
    full_min = 0.0
    for r1, r2 in zip(hist, hist[1:]):
        if r2["ts"] - r1["ts"] <= 1200 and _pool_usage(r1) and all(u >= 90 for u in _pool_usage(r1).values()):
            full_min += (r2["ts"] - r1["ts"]) / 60
    span = (hist[-1]["ts"] - hist[0]["ts"]) / 3600
    total = sum(burn.values())
    if span < 2 or total < 30:
        advice = "Too little data for recommendations yet: needs at least 2 hours and some real load."
    elif full_min > 0:
        advice = "The pool ran out of headroom. Consider adding an account."
    elif max(burn.values()) / total > 0.5 and len(series) > 2:
        advice = "One account carried most of the load; check `who` for long sessions pinned to it."
    else:
        advice = ""
    out.update(
        span_h=span, start=hist[0]["ts"], total=total, full_min=full_min, advice=advice,
        busiest=sorted(hourly.items(), key=lambda kv: -kv[1])[:3],
        accounts=[{"label": label, "used": burn[label], "share": burn[label] / total * 100 if total else 0,
                   "peak": peak[label], "hot_min": hot[label], "tokens": tokens.get(label)}
                  for label in sorted(series, key=lambda l: -burn[l])]
        + [{"label": label, "used": 0.0, "share": 0.0, "peak": 0.0, "hot_min": 0.0, "tokens": tokens[label]}
           for label in sorted(set(tokens) - set(series), key=lambda l: -tokens[l]["total"])])
    return out


# ── when every account will be at the threshold, at the last hour's pace ─────

def _forecast(provider: str, now: float = None, threshold: float = 90) -> dict:
    """Forecast from the balance timer's history; no provider call.

    Pace = the usage-window percent the pool used in the last hour (sum of every account's increases).
    The simulation spends it minute by minute on the least-used account below the threshold (what balance
    and fill_first do), resets an account when its window resets, and stops when none is left below the
    threshold or after one window length. Assumes accounts of the same plan, so percents add up.
    Keys: status (no-data / idle / ok), pace (percent of one window per hour), full_at, back_at,
    horizon_h, accounts, threshold, text."""
    now = now or time.time()
    win_s = getattr(providers.get(provider), "window_seconds", None) or 5 * 3600
    out = {"status": "no-data", "pace": 0.0, "full_at": None, "back_at": None, "horizon_h": win_s / 3600,
           "accounts": 0, "threshold": threshold, "text": "Not enough usage history for a forecast yet."}
    if not _has_usage(provider):
        out["text"] = _no_usage_text(provider)
        return out
    hist = _read_history(provider, now - 3600 - 600, tail=400_000)
    if len(hist) < 3 or now - hist[-1]["ts"] > 1200 or hist[-1]["ts"] - hist[0]["ts"] < 1500:
        return out
    series = defaultdict(list)
    for rec in hist:
        for label, util in _window_usage(rec).items():
            series[label].append((rec["ts"], float(util)))
    burn = 0.0
    for pts in series.values():
        for (t1, u1), (t2, u2) in zip(pts, pts[1:]):
            if t2 - t1 <= 1200 and u2 > u1:
                burn += u2 - u1
    minutes = (hist[-1]["ts"] - hist[0]["ts"]) / 60
    rate = burn / minutes                                   # percent of one window per minute, whole pool
    last = hist[-1]
    accs = []
    for e in _entries(provider):
        if getattr(e, "last_status", None) == "dead" or e.label not in (last.get("usage") or {}):
            continue
        u, reset = float(last["usage"][e.label]), (last.get("reset") or {}).get(e.label)
        w = (last.get("win") or {}).get(e.label)
        if w and u < threshold:          # the fuller limit (the week) still has room: the 5-hour window fills
            u, reset = float(w[0]), w[1]
        if reset and reset <= now:
            u, reset = 0.0, reset + win_s
        accs.append([u, reset or now + win_s])
    out.update(status="idle" if rate <= 0 else "ok", pace=round(rate * 60, 1), accounts=len(accs))
    w = _load_window(provider)
    if not accs:
        out.update(status="no-data", text="No account in rotation with a known usage.")
        return out
    if rate <= 0:
        out["text"] = "No load in the last hour."
        return out
    pace = f"At the last hour's pace ({rate * 60:.0f}% of one {w} window per hour)"
    for m in range(1, int(win_s // 60) + 1):
        t = now + m * 60
        for a in accs:
            if a[1] <= t:
                a[0], a[1] = 0.0, a[1] + win_s
        usable = [a for a in accs if a[0] < threshold]
        if not usable:
            back = min(a[1] for a in accs)
            out.update(full_at=t, back_at=back,
                       text=f"{pace}, every account is at {threshold:.0f}% or more around {_hhmm(t)}, "
                            f"until about {_hhmm(back)} when the first one resets.")
            return out
        min(usable, key=lambda a: a[0])[0] += rate
    out["text"] = f"{pace}, the {len(accs)} accounts last beyond the next {win_s / 3600:.0f} hours."
    return out


def _chart_data(provider: str, days: int = 7) -> dict:
    """Load per local hour for the last `days` days (today last): quota used (sum of usage-window percent
    increases, from the balance timer's history) and tokens through Hermes (from the session tracker)."""
    import bisect
    now = time.time()
    lt = time.localtime(now)
    starts = [time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday - d, 0, 0, 0, 0, 0, -1)) for d in range(days - 1, -1, -1)]
    used = [[0.0] * 24 for _ in starts]
    tok = [[0] * 24 for _ in starts]
    req = [[0] * 24 for _ in starts]

    def cell(ts):
        i = bisect.bisect_right(starts, ts) - 1
        return (i, time.localtime(ts).tm_hour) if 0 <= i < len(starts) and ts <= now + 60 else (None, None)

    series = defaultdict(list)
    for rec in _read_history(provider, starts[0] - 1200):
        for label, util in _window_usage(rec).items():
            series[label].append((rec["ts"], float(util)))
    for pts in series.values():
        for (t1, u1), (t2, u2) in zip(pts, pts[1:]):
            if t2 - t1 <= 1200 and u2 > u1:
                i, hr = cell(t2)
                if i is not None:
                    used[i][hr] += u2 - u1
    rows, _ = _token_rows(provider)
    for _label, _profile, _model, start, v in rows:
        i, hr = cell(start)
        if i is not None:
            tok[i][hr] += sum(v[:4])
            req[i][hr] += v[4]
    return {"window": _load_window(provider), "has_usage": _has_usage(provider), "days": [
        {"start": st, "date": time.strftime("%m-%d", time.localtime(st)), "dow": time.strftime("%a", time.localtime(st)),
         "used": [round(x, 1) for x in used[i]], "tokens": tok[i], "requests": req[i]}
        for i, st in enumerate(starts)]}


def _print_chart(provider: str) -> None:
    data = _chart_data(provider)
    shades = "░▒▓█"
    blocks = [("used", f"quota used ({data['window']}-window percent)")] if data["has_usage"] else []
    blocks.append(("tokens", "tokens through Hermes"))
    for key, title in blocks:
        top = max((x for d in data["days"] for x in d[key]), default=0)
        _p(f"  Load by hour, last {len(data['days'])} days: {title}. "
           + (f"Darkest = {_fmt_tokens(top) if key == 'tokens' else f'{top:.0f}'} in one hour." if top else "None yet."))
        _p(f"  {'':10s} " + " ".join(f"{h:02d}" for h in range(0, 24, 3)))
        for d in data["days"]:
            line = "".join("·" if not x else shades[min(3, int(x / top * 4)) if top else 0] for x in d[key])
            _p(f"  {d['dow']} {d['date']}  {line}")


def _cmd_report(args) -> int:
    provider = _norm(args.provider)
    hours = float(args.hours or 24)
    if getattr(args, "chart", False):
        _p(f"[{provider}] load by hour (local time; one row per day, one column per hour)")
        _print_chart(provider)
        return 0
    if not _has_usage(provider):
        _p(f"[{provider}] report needs usage history. {_no_usage_text(provider)}")
        return 0
    data = _report_data(provider, hours)
    n = data["snapshots"]
    if n < 2 and _no_accounts(provider):
        return 0
    if n < 2:
        _p(f"[{provider}] Not enough history yet ({n} snapshot{'' if n == 1 else 's'}). "
              f"The balance timer records one every 5 minutes.")
        return 0
    _p(f"[{provider}] usage report: last {hours:.0f}h ({n} snapshots, {data['span_h']:.1f}h covered, "
          f"from {time.strftime('%m-%d %H:%M', time.localtime(data['start']))})")
    w = data["window"]
    _p(f"  'used' adds up {w}-window percent: 100 = one full {w} window.")
    _p(f"  {'account':34s} {'used':>6s} {'share':>6s} {'peak':>5s}  {'time >= 90%':>11s}  {'tokens':>8s} {'API $':>9s}")
    for a in data["accounts"]:
        tok = _fmt_tokens(a["tokens"]["total"]) if a.get("tokens") else "-"
        _p(f"  {a['label']:34s} {a['used']:6.0f} {a['share']:5.0f}% {a['peak']:4.0f}%  {a['hot_min']:8.0f} min  {tok:>7s} "
           f"{_fmt_cost(a.get('tokens')):>9s}")
    tt = data["tokens_total"]
    _p(f"  {'total':34s} {data['total']:6.0f}{'':29s}{_fmt_tokens(tt['total']) if tt['requests'] else '-':>7s} "
       f"{_fmt_cost(tt):>9s}")
    if tt["requests"]:
        since = data.get("tokens_since")
        _p(f"  Tokens through Hermes: {_fmt_tokens(tt['input'])} input, {_fmt_tokens(tt['output'])} output, "
           f"{_fmt_tokens(tt['cache_read'])} cache read, {_fmt_tokens(tt['cache_write'])} cache write")
        _p(f"  {tt['requests']} requests"
           + (f", counted since {time.strftime('%m-%d %H:%M', time.localtime(since))}." if since and since > data['start'] else "."))
        _p("  API $ = these tokens at the provider's API list prices (a subscription is billed flat)."
           + (" '+': some tokens have no known price." if tt.get("unpriced") else ""))
        for key, title in (("by_profile", "By profile (bot)"), ("by_model", "By model")):
            groups = [g for g in data[key] if g["requests"]]
            if not groups:
                continue
            _p(f"  {title:32s} {'tokens':>7s} {'requests':>9s} {'API $':>9s} {'share':>6s}")
            for g in groups:
                name = "(older tracker, no name)" if g["name"] == "?" else g["name"]
                share = g["total"] / tt["total"] * 100 if tt["total"] else 0
                _p(f"    {name:30s} {_fmt_tokens(g['total']):>7s} {g['requests']:>9d} {_fmt_cost(g):>9s} {share:5.0f}%")
    else:
        _p("  Tokens: none counted yet. The session tracker counts them from each session's first API call.")
    if data["busiest"]:
        _p("  Busiest hours: " + ", ".join(f"{h:02d}:00-{(h + 1) % 24:02d}:00 ({v:.0f})" for h, v in data["busiest"]))
    _p(f"  Time with EVERY account >= 90%: {data['full_min']:.0f} min")
    fc = _forecast(provider)
    if fc["status"] != "no-data":
        _p(f"  Forecast: {fc['text']}")
    if data["advice"]:
        _p(("  (" + data["advice"] + ")") if data["advice"].startswith("Too little") else "  -> " + data["advice"])
    _p(f"  Load by hour for the last 7 days: hermes account {provider} report --chart")
    return 0


def _who_data(provider: str, minutes: float) -> dict:
    """Sessions seen in the last `minutes`, grouped by account (pool order first, then any other label)."""
    data = _load_json(_root() / "account-pool-sessions.json", {})
    cutoff = time.time() - minutes * 60
    rows = [r for r in (data.get("sessions") or {}).values()
            if r.get("provider") == provider and r.get("last_seen", 0) >= cutoff]
    by_acc = defaultdict(list)
    for r in rows:
        by_acc[r.get("account", "?")].append(r)
    labels = [e.label for e in _entries(provider)]
    accounts = [{"label": label, "sessions": sorted(by_acc.get(label, []), key=lambda r: -r.get("last_seen", 0))}
                for label in labels + sorted(set(by_acc) - set(labels))]
    return {"recorded": bool(data), "minutes": minutes, "count": len(rows), "accounts": accounts}


# ── tokens per session (task) ───────────────────────────────────────────────

def _session_rows(provider: str) -> tuple:
    """([(profile, session, model, bucket start, [in, out, cache read, cache write, requests])], counted since)
    from the tracker's per-session buckets (tracker 1.5.0 and later)."""
    data = _load_json(_root() / "account-pool-tokens.json", {}) or {}
    out = []
    for profile, sessions in ((data.get("sessions") or {}).get(provider) or {}).items():
        for sid, models in (sessions or {}).items():
            for model, slots in (models or {}).items():
                for slot, v in (slots or {}).items():
                    try:
                        out.append((profile, sid, model, int(slot), [int(x) for x in v[:5]]))
                    except (TypeError, ValueError):
                        continue
    return out, data.get("sessions_since")


def _session_meta(keys) -> dict:
    """{(profile, session): {title, source, started, ended}} from each profile's Hermes session database
    (state.db, read-only). Missing databases or rows are skipped."""
    import sqlite3
    homes = dict(_profile_homes())
    wanted = defaultdict(set)
    for profile, sid in keys:
        wanted[profile].add(sid)
    out = {}
    for profile, ids in wanted.items():
        db = homes.get(profile, _root() / "profiles" / profile) / "state.db"
        if not db.exists():
            continue
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
            try:
                ids = sorted(ids)
                for i in range(0, len(ids), 500):
                    part = ids[i:i + 500]
                    q = f"select id, source, title, started_at, ended_at from sessions where id in ({','.join('?' * len(part))})"
                    for sid, source, title, started, ended in con.execute(q, part):
                        out[(profile, sid)] = {"title": title, "source": source, "started": started, "ended": ended}
            finally:
                con.close()
        except Exception:
            continue
    return out


def _sessions_data(provider: str, hours: float, top: int = 15) -> dict:
    """The sessions with the most tokens in the last `hours`, by API price then tokens. Each: profile, session,
    title, source, platform, task, accounts, models, tokens (as in _token_group), first and last bucket."""
    now = time.time()
    since = now - hours * 3600
    rows, counted = _session_rows(provider)
    groups = {}
    for profile, sid, model, start, v in rows:
        if start < since:
            continue
        g = groups.setdefault((profile, sid), {"v": [0, 0, 0, 0, 0], "cost": 0.0, "unpriced": 0,
                                                "models": defaultdict(int), "first": start, "last": start})
        for i in range(5):
            g["v"][i] += v[i]
        price = _model_price(provider, model)
        if price:
            g["cost"] += sum(v[i] * price[i] for i in range(4)) / 1e6
        else:
            g["unpriced"] += sum(v[:4])
        g["models"][model] += sum(v[:4])
        g["first"], g["last"] = min(g["first"], start), max(g["last"], start)
    total = dict(dict.fromkeys(TOKEN_KEYS, 0), total=0, cost=0.0, unpriced=0)
    for g in groups.values():
        for i, k in enumerate(TOKEN_KEYS):
            total[k] += g["v"][i]
        total["total"] += sum(g["v"][:4])
        total["cost"] += g["cost"]
        total["unpriced"] += g["unpriced"]
    total["cost"] = round(total["cost"], 4)
    ranked = sorted(groups.items(), key=lambda kv: (-kv[1]["cost"], -sum(kv[1]["v"][:4])))
    shown = ranked[:top]
    meta = _session_meta(k for k, _ in shown)
    recs = (_load_json(_root() / "account-pool-sessions.json", {}) or {}).get("sessions") or {}
    out = []
    for (profile, sid), g in shown:
        m = meta.get((profile, sid)) or {}
        r = recs.get(f"{profile}:{sid}") or {}
        d = dict(zip(TOKEN_KEYS, g["v"]))
        d.update(total=sum(g["v"][:4]), cost=round(g["cost"], 4), unpriced=g["unpriced"])
        out.append({
            "profile": profile, "session": sid, "title": m.get("title") or f"{m.get('source') or 'session'} {sid}",
            "named": bool(m.get("title")), "source": m.get("source") or r.get("platform") or "?",
            "platform": r.get("platform") or "", "task": r.get("task"),
            "accounts": [x for x in (r.get("previous_account"), r.get("account")) if x],
            "models": sorted(g["models"], key=lambda k: -g["models"][k]), "tokens": d,
            "first": g["first"], "last": g["last"] + TOKEN_BUCKET, "ended": m.get("ended"),
        })
    return {"hours": hours, "since": counted, "count": len(groups), "total": total, "sessions": out,
            "rest": {"count": max(0, len(groups) - len(shown)),
                     "total": sum(sum(g["v"][:4]) for _, g in ranked[top:]),
                     "cost": round(sum(g["cost"] for _, g in ranked[top:]), 4)}}


def _cmd_sessions(args) -> int:
    provider = _norm(args.provider)
    if _no_accounts(provider):
        return 0
    hours = float(args.hours or 24)
    data = _sessions_data(provider, hours)
    if not data["since"]:
        _p(f"[{provider}] no tokens per session yet. They are counted from a session's first API call; "
           f"running bots start counting when they restart (doctor names them).")
        return 0
    since = data["since"]
    _p(f"[{provider}] sessions by API price, last {hours:g} h ({data['count']} session{'' if data['count'] == 1 else 's'}"
       + (f"; counted per session since {time.strftime('%m-%d %H:%M', time.localtime(since))}" if since > time.time() - hours * 3600 else "")
       + ")")
    if not data["sessions"]:
        _p("  None in this period.")
        return 0
    _p(f"  {'profile':20s} {'source':8s} {'tokens':>7s} {'requests':>8s} {'API $':>9s}  title")
    for r in data["sessions"]:
        t = r["tokens"]
        title = r["title"] if len(r["title"]) <= 60 else r["title"][:59] + "…"
        _p(f"  {r['profile'][:20]:20s} {r['source'][:8]:8s} {_fmt_tokens(t['total']):>7s} {t['requests']:>8d} "
           f"{_fmt_cost(t):>9s}  {title}" + (f" ({r['task']})" if r.get("task") else ""))
    rest = data["rest"]
    if rest["count"]:
        _p(f"  {rest['count']} more: {_fmt_tokens(rest['total'])} tokens, ${rest['cost']:,.2f}.")
    tt = data["total"]
    _p(f"  Total: {_fmt_tokens(tt['total'])} tokens in {tt['requests']} requests, {_fmt_cost(tt)} at API list prices.")
    _p("  Tokens count only the time in this period; the title comes from Hermes' session list.")
    return 0


def _cmd_log(args) -> int:
    provider = _norm(args.provider)
    hours = float(args.hours or 24)
    recs = _read_activity(provider, time.time() - hours * 3600)
    _p(f"[{provider}] activity, last {hours:g} h: {len(recs)} event{'' if len(recs) == 1 else 's'}"
       + (" (newest last)" if recs else ""))
    for r in recs[-300:]:
        _p(f"  {time.strftime('%m-%d %H:%M', time.localtime(r['ts']))}  {r.get('by', '?'):5s}  {r.get('kind', ''):10s}  {r.get('text', '')}")
    if len(recs) > 300:
        _p(f"  ({len(recs) - 300} older events not shown; use a shorter --hours)")
    if not recs:
        _p("  Nothing recorded. Balance changes, park, unpark, schedules, strategy and alert settings are logged.")
    return 0


def _cmd_who(args) -> int:
    provider = _norm(args.provider)
    minutes = float(args.minutes or 30)
    data = _who_data(provider, minutes)
    if not data["recorded"]:
        _p("No sessions recorded yet. The tracker records a session after its next API call.")
    _p(f"[{provider}] sessions active in the last {minutes:.0f} min: {data['count']}")
    limits = _load_json(_limits_path(), {}) or {}
    for acc in data["accounts"]:
        sess = acc["sessions"]
        wk = _week_of(provider, acc["label"], limits)
        mark = "" if sess else " (idle)"
        if wk and wk["pct"] is not None:
            mark = f"{mark:7s}  week {wk['pct']:.0f}%, resets {_hhmm(wk['reset'])}"
        _p(f"  {acc['label']:34s}" + mark)
        for r in sess:
            ago = (time.time() - r["last_seen"]) / 60
            moved = f"  (moved from {r['previous_account']})" if r.get("previous_account") else ""
            _p(f"      {r.get('profile', '?'):20s} {r.get('platform') or '-':9s} "
                  f"{(r.get('session_id') or '?')[:22]:22s} {r.get('model') or '':18s} {ago:3.0f}m ago{moved}")
    return 0


def _cmd_notify(args) -> int:
    sub = (args.target or "status").lower()
    cfg = _config()
    if sub == "status":
        tgt = _telegram_target(cfg)
        _p("Alert channels:")
        _p(f"  desktop  : {'on' if cfg['notify'].get('desktop') else 'off'}"
              + ("" if _desktop_channel()[0] else f" ({_desktop_channel()[1]} not available)"))
        via = cfg["notify"].get("telegram_via") or "default"
        where = _telegram_where(tgt, _telegram_home_set(cfg) if tgt == "telegram" else None)
        _p(f"  telegram : {where.replace('<provider>', _norm(args.provider))}"
              + (f", sent with the bot of profile '{via}'" if tgt else ""))
        _p(f"  alert when every account is above {cfg.get('alert_all_above', 80)}%, "
              f"when an account's weekly limit reaches {cfg.get('alert_week_above', 90)}%, "
              f"and when an account needs sign-in (DEAD).")
        ab = cfg["alert_bot"]
        _p(f"  bot alerts: {'on' if ab.get('on') else 'off'}"
           + (f" (a bot's last hour >= ${float(ab.get('usd', 15)):g} at API prices or >= {ab.get('requests', 300)} requests, "
              f"and {float(ab.get('factor', 3)):g}x its usual hour; twice the floor until it has 3 active hours; "
              f"once per bot per {float(ab.get('cooldown_h', 6)):g} h)" if ab.get("on") else ""))
        at = _daily_at(cfg)
        last = (_load_json(_state_path(), {}) or {}).get(f"daily:{_norm(args.provider)}")
        _p(f"  daily summary: {f'{at[0]:02d}:{at[1]:02d}, the first balance run after it' if at else 'off'}"
           + (f" (last sent {last})" if at and last else ""))
        _p(f"Settings: {_config_path()}  (created with defaults on first change)")
        _p("Change: hermes account <provider> notify desktop-on|desktop-off|telegram-on|telegram-off")
        _p("        hermes account <provider> notify telegram-via=<profile>   (which bot sends)")
        _p("        hermes account <provider> notify telegram-to=<chat id>|home   (which chat gets them)")
        _p("        hermes account <provider> notify daily=08:00|daily-off|summary   (summary: send it now)")
        _p("        hermes account <provider> notify bots-on|bots-off|bots=<USD per hour>")
        return 0
    if sub == "test":
        sent = _notify("Hermes account-pool: test", "Alerts from `hermes account` reach this channel.")
        _p(f"Test alert delivered to: {', '.join(sent) or 'no channel'}")
        if "telegram" not in sent and _telegram_target(cfg) == "telegram" and _telegram_home_set(cfg) is False:
            _p("Telegram: the bot has no home channel yet. Fix: "
               + TELEGRAM_HOME_HINT.replace("<provider>", _norm(args.provider)))
        return 0 if sent else 1
    if sub == "summary":
        title, body = _summary(_norm(args.provider))
        sent = _notify(title, body, icon="dialog-information")
        _p(title)
        _p(body)
        _p(f"Delivered to: {', '.join(sent) or 'no channel'}")
        return 0 if sent else 1
    if sub.startswith("daily=") or sub == "daily-off":
        user = _load_json(_config_path(), {})
        if sub == "daily-off":
            user.setdefault("notify", {})["daily"] = None
            _atomic_json(_config_path(), user)
            _p("Daily summary off.")
            return 0
        m = re.fullmatch(r"(\d{1,2})[:.](\d{2})", sub.split("=", 1)[1].strip())
        if not m or int(m[1]) > 23 or int(m[2]) > 59:
            _p("daily= takes a time of day, e.g. daily=08:00")
            return 2
        at = f"{int(m[1]):02d}:{int(m[2]):02d}"
        user.setdefault("notify", {})["daily"] = at
        _atomic_json(_config_path(), user)
        now = datetime.now()
        if (now.hour, now.minute) >= (int(m[1]), int(m[2])):     # past today's time: start tomorrow
            state = _load_json(_state_path(), {}) or {}
            for p in set(_pool_providers()) | {_norm(args.provider)}:
                state[f"daily:{p}"] = now.strftime("%Y-%m-%d")
            _atomic_json(_state_path(), state)
        _p(f"Daily summary on: at {at}, sent by the first balance run after it"
           + (", first one tomorrow." if (now.hour, now.minute) >= (int(m[1]), int(m[2])) else ", first one today."))
        _p(f"Preview it now: hermes account {_norm(args.provider)} notify summary")
        if not _timer_active():
            _p("WARNING: the balance timer is not active, so no summary will be sent.")
        return 0
    if sub in ("bots-on", "bots-off") or sub.startswith("bots="):
        user = _load_json(_config_path(), {})
        ab = user.setdefault("alert_bot", {})
        if sub.startswith("bots="):
            m = re.fullmatch(r"\$?(\d+(?:\.\d+)?)", sub.split("=", 1)[1].strip())
            if not m or not 0 < float(m[1]) <= 10000:
                _p("bots= takes US dollars per hour at API prices, e.g. bots=15")
                return 2
            ab.update(on=True, usd=float(m[1]))
        else:
            ab["on"] = sub == "bots-on"
        _atomic_json(_config_path(), user)
        cur = _config()["alert_bot"]
        _p(f"Bot alerts on: when a bot's last hour reaches ${float(cur['usd']):g} at API prices or {cur['requests']} requests, "
           f"and {float(cur['factor']):g}x its usual hour." if cur["on"] else "Bot alerts off.")
        return 0
    if sub.startswith("telegram-to="):
        to = sub.split("=", 1)[1].strip()
        if to.lower().startswith("telegram:"):
            to = to.split(":", 1)[1]
        if to.lower() not in ("home", "auto") and not re.fullmatch(r"-?\d+(:\d+)?", to):
            _p("telegram-to takes a Telegram chat id (a number; groups start with -) or home (the bot's home channel).")
            return 2
        user = _load_json(_config_path(), {})
        user.setdefault("notify", {})["telegram"] = "auto" if to.lower() in ("home", "auto") else f"telegram:{to}"
        _atomic_json(_config_path(), user)
        _p(f"Telegram alerts go to {'the bot' + chr(39) + 's home channel' if to.lower() in ('home', 'auto') else 'chat ' + to}.")
        return 0
    if sub.startswith("telegram-via="):
        via = sub.split("=", 1)[1].strip() or "default"
        if via != "default" and not (_root() / "profiles" / via).is_dir():
            _p(f"No profile named '{via}'.")
            return 2
        user = _load_json(_config_path(), {})
        user.setdefault("notify", {})["telegram_via"] = via
        _atomic_json(_config_path(), user)
        _p(f"Telegram alerts are now sent with the bot of profile '{via}'.")
        return 0
    toggles = {"desktop-on": ("desktop", True), "desktop-off": ("desktop", False),
               "telegram-on": ("telegram", "auto"), "telegram-off": ("telegram", None)}
    if sub not in toggles:
        _p("notify accepts: status, test, summary, desktop-on, desktop-off, telegram-on, telegram-off, "
           "telegram-to=<chat id>|home, telegram-via=<profile>, daily=<HH:MM>, daily-off, bots-on, bots-off, "
           "bots=<USD per hour>")
        return 2
    user = _load_json(_config_path(), {})
    key, val = toggles[sub]
    user.setdefault("notify", {})[key] = val
    _atomic_json(_config_path(), user)
    _p(f"{key} alerts {'on' if val else 'off'}.")
    return 0


def _schedule_rows(provider: str) -> list[dict]:
    """Park schedules with their state now: in_window, parked (by the schedule or by hand), next start."""
    now = time.time()
    labels = {e.label.lower() for e in _entries(provider)}
    parked = {(p.get("label") or "").lower(): p for p in _read_parked() if p["_provider"] == provider}
    out = []
    for s in _schedules(provider):
        win = _schedule_window(s, now)
        nxt = _schedule_window(s, now, ahead=True)
        p = parked.get(s["label"].lower())
        out.append({"label": s["label"], "id": s.get("id"), "every": _every_text(s), "days": s.get("days"),
                    "from": s.get("from"), "to": s.get("to"), "in_window": bool(win), "end": win[1] if win else None,
                    "next": nxt[0] if nxt else None, "found": s["label"].lower() in labels or p is not None,
                    "parked": bool(p), "parked_by_schedule": bool(p and p.get("_by") == "schedule"),
                    "until": p.get("_until") if p else None})
    return out


def _cmd_schedule(args) -> int:
    provider = _norm(args.provider)
    every = getattr(args, "every", None)
    if not args.target:
        if every:
            _p(f"Which account? Usage: hermes account {provider} schedule <target> --every \"mon-fri 09:00-17:00\"")
            return 2
        rows = _schedule_rows(provider)
        if not rows:
            _p(f"[{provider}] no park schedules. Add one: "
               f"hermes account {provider} schedule <target> --every \"mon-fri 09:00-17:00\"")
            return 0
        _p(f"[{provider}] park schedules: the balance timer parks the account when a window starts and returns it "
           f"when it ends.")
        for r in rows:
            if not r["found"]:
                state = "not in the pool"
            elif r["in_window"] and r["parked"]:
                state = f"parked now, back {_hhmm(r['until'])}" if r["until"] else "parked now (by hand, no return time)"
            elif r["in_window"]:
                state = "in its window but in rotation (unparked by hand, or parking was refused)"
            else:
                state = "next " + time.strftime("%a %m-%d %H:%M", time.localtime(r["next"])) if r["next"] else "-"
            _p(f"  {r['label']:34s} {r['every']:28s} {state}")
        _p(f"Remove: hermes account {provider} unschedule <target>")
        if not _timer_active():
            _p("WARNING: the balance timer is not active, so schedules are not applied.")
        return 0
    if not every:
        _p(f"Add --every, e.g. hermes account {provider} schedule {args.target} --every \"mon-fri 09:00-17:00\". "
           f"Remove a schedule: hermes account {provider} unschedule {args.target}")
        return 2
    spec = _parse_every(every)
    pool = _pool(provider)
    index, matched, error = pool.resolve_target(args.target)
    if matched is None:
        item = _find_parked(provider, args.target)
        if not item:
            raise SystemExit(f"{error} See: hermes account {provider} list")
        label, cid = item.get("label"), item.get("id")
    else:
        label, cid = matched.label, matched.id
    user = _load_json(_config_path(), {})
    mine = [s for s in ((user.get("schedules") or {}).get(provider) or []) if (s.get("label") or "").lower() != label.lower()]
    mine.append(dict(spec, label=label, id=cid))
    user.setdefault("schedules", {})[provider] = mine
    _atomic_json(_config_path(), user)
    s = mine[-1]
    _p(f"Schedule saved [{provider}]: {label} is parked {_every_text(s)}.")
    if _schedule_window(s, time.time()):
        _p("The current window has started: the next balance run (within 5 minutes) parks it.")
    else:
        nxt = _schedule_window(s, time.time(), ahead=True)
        if nxt:
            _p(f"Next: {time.strftime('%a %m-%d %H:%M', time.localtime(nxt[0]))}.")
    _p("Unparking it by hand inside a window keeps it in rotation until the next window.")
    if not _timer_active():
        _p("WARNING: the balance timer is not active, so the schedule will NOT be applied.")
    _p(f"Undo: hermes account {provider} unschedule {label}")
    return 0


def _cmd_unschedule(args) -> int:
    provider = _norm(args.provider)
    raw = str(args.target).strip().lower()
    user = _load_json(_config_path(), {})
    mine = (user.get("schedules") or {}).get(provider) or []
    hits = [s for s in mine if (s.get("label") or "").lower() == raw or (s.get("id") or "").lower() == raw]
    if not hits:
        names = ", ".join(s.get("label", "?") for s in mine) or "(none)"
        raise SystemExit(f'No park schedule for "{args.target}". Schedules: {names}')
    user["schedules"][provider] = [s for s in mine if s not in hits]
    _atomic_json(_config_path(), user)
    label = hits[0].get("label")
    _p(f"Schedule removed [{provider}]: {label}.")
    p = _find_parked(provider, label)
    if p and p.get("_by") == "schedule":
        _p(f"It stays parked until {_hhmm(p.get('_until'))}. Return it now: hermes account {provider} unpark {label}")
    return 0


def _oauth_provider(provider: str) -> bool:
    try:
        from hermes_cli.auth_commands import _OAUTH_ADD_SPECS
        return provider in _OAUTH_ADD_SPECS
    except Exception:
        return provider in ("anthropic", "openai-codex")


def _find_parked(provider: str, target: str):
    t = str(target).lower()
    return next((p for p in _read_parked() if p["_provider"] == provider
                 and t in (str(p.get("id", "")).lower(), str(p.get("label") or "").lower())), None)


def _tty() -> bool:
    try:
        return sys.stdin.isatty()
    except (AttributeError, ValueError, OSError):
        return False


def _confirm(question: str, yes: bool) -> bool:
    """yes/no prompt. Without a terminal (cron, the gateway, an agent's shell) it answers no at once
    instead of waiting for input nobody can give."""
    if yes:
        return True
    if not _tty():
        _p(f"{question} [y/N] no terminal to answer, so no. Add --yes to confirm without a prompt.")
        return False
    try:
        return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def _in_root() -> bool:
    try:
        from hermes_constants import get_hermes_home
        return Path(get_hermes_home()).resolve() == _root().resolve()
    except Exception:
        return False


def _add_key_in_process(provider: str, label: str):
    """Ask for the key here (masked, clean Ctrl+C) and hand it to Hermes' own `auth add`.

    The key never goes on a command line (other processes could read it there).
    Returns 0 on success, 1 on failure, None when cancelled.
    """
    from types import SimpleNamespace
    try:
        from hermes_cli.secret_prompt import masked_secret_prompt
        key = masked_secret_prompt("Paste the API key (hidden): ").strip()
    except (KeyboardInterrupt, EOFError):
        _p("Cancelled. Nothing was added.")
        return None
    if not key:
        _p("No API key given.")
        return 1
    try:
        from hermes_cli.auth_commands import auth_add_command
        auth_add_command(SimpleNamespace(provider=provider, auth_type="api-key", api_key=key, label=label))
        return 0
    except SystemExit as x:
        if x.code not in (None, 0):
            _p(x.code if isinstance(x.code, str) else f"hermes auth add failed ({x.code}).")
            return 1
        return 0
    except KeyboardInterrupt:
        _p("\nCancelled. Nothing was added.")
        return None


def _add_check(provider: str, label: str) -> None:
    """SystemExit when the label is already in rotation or parked."""
    if _find_parked(provider, label):
        raise SystemExit(f"{label} is parked. Return it with: hermes account {provider} unpark {label}")
    if any((e.label or "").lower() == label.lower() for e in _pool(provider).entries()):
        raise SystemExit(f"{label} is already in rotation. To sign it in again: "
                         f"hermes account {provider} relogin {label}")


def _accept_added(provider: str, label: str, fresh, verify: bool) -> int:
    """Keep a fresh sign-in only if it is the account it claims to be and not a duplicate, then balance."""
    pool = _pool(provider)

    def discard(msg: str) -> int:
        idx, _, _ = pool.resolve_target(fresh.id)
        if idx is not None:
            pool.remove_index(idx)
        _p(msg)
        return 1

    if verify:
        ident = _identity(provider, fresh)
        if ident and "@" in ident:
            if ident.lower() != label.lower():
                same = next((e for e in pool.entries() if e.id != fresh.id
                             and (e.label or "").lower() == ident.lower()), None)
                hint = f" ({ident} is already in the pool as id={same.id})" if same else ""
                return discard(f"Signed in as {ident}, not {label}{hint}. The sign-in was discarded.\n"
                               f"Retry in a browser signed in as {label} (its own Chrome profile or a private window).")
            for e in pool.entries():
                if e.id == fresh.id:
                    continue
                if (e.label or "").lower() == ident.lower() or (
                        _oauth(e) and not _token_expired(e) and (_identity(provider, e) or "").lower() == ident.lower()):
                    return discard(f"{ident} is already in the pool as '{e.label}' (id={e.id}). "
                                   f"The duplicate sign-in was discarded.")
            _p(f"Verified: {ident}")
        else:
            _p(f"Could not verify the email ({ident or 'no answer'}). Kept as '{label}'; "
                  f"check it later with: hermes account {provider} check")

    _p(f"Added {label} (id={fresh.id}) to {provider}.")
    _log(provider, "add", f"Added {label}.")
    if _has_usage(provider):
        from types import SimpleNamespace
        with _capture() as out:
            try:
                _cmd_balance(SimpleNamespace(provider=provider, threshold=90.0, dry_run=False))
            except SystemExit:
                pass
        order = next((l.strip()[2:] for l in out.getvalue().splitlines() if l.strip().startswith("- order:")), None)
        _p("Balanced now: " + order[len("order: "):] if order else "Balanced now (order unchanged).")
    return 0


def _cmd_add(args) -> int:
    provider = _norm(args.provider)
    label = str(args.target).strip()
    _add_check(provider, label)
    entries = _pool(provider).entries()

    use_key = bool(args.key) or not _oauth_provider(provider)
    method = "key" if use_key else _signin_method(provider, args)
    if _signin_needs_tty(provider, "add", label, key=use_key, method=method):
        return 1
    verify = providers.get(provider).has_identity and not use_key
    _p(f"Add {label} to {provider}")
    if use_key:
        _p("  You will be asked for the API key (input is hidden).")
    else:
        _signin_steps(provider, label, method)
        _p("  The account is kept only if the sign-in really is that account and not a duplicate."
              if verify else
              f"  NOTE: {provider} has no identity adapter, so the account cannot be verified.")
    if not _confirm("Continue?", args.yes):
        _p("Cancelled. Nothing changed.")
        return 1

    before = {e.id for e in entries}
    if use_key and _in_root():
        rc = _add_key_in_process(provider, label)
    else:
        cmd = ([_hermes_bin(), "auth", "add", provider, "--type", "api-key", "--label", label] if use_key
               else _signin_cmd(provider, label, method))
        rc = _signin(cmd, provider, before)
    if rc is None:
        return 130
    new = [e for e in _pool(provider).entries() if e.id not in before]
    if rc != 0 or not new:
        _p("Sign-in did not complete. Nothing was added." if not use_key else "Nothing was added.")
        return 1
    return _accept_added(provider, label, new[0], verify)


def _cmd_remove(args) -> int:
    provider = _norm(args.provider)
    pool = _pool(provider)
    index, matched, error = pool.resolve_target(args.target)
    if matched is None or index is None:
        raise SystemExit(f"{error} See: hermes account {provider} list")
    parked = _find_parked(provider, matched.id)
    label = matched.label
    others = [e for e in _rotation(provider, pool) if e.id != matched.id and getattr(e, "last_status", None) != "dead"]
    if not others and not parked:
        raise SystemExit(f"Refused: {label} is the last working {provider} account. "
                         f"Add another one first: hermes account {provider} add <email>")
    _p(f"Remove {'PARKED account ' if parked else ''}{label} (id={matched.id}) from {provider}.")
    _p("Its login is deleted; to use it again you must sign in again (add).")
    if not parked:
        _p(f"To take it out of rotation for a while instead: hermes account {provider} park {label}")
    if not _confirm("Delete it?", args.yes):
        _p("Cancelled. Nothing changed.")
        return 1
    if _in_root():
        # In-process (no second Hermes start-up, no PATH lookup): what `hermes auth remove` runs.
        import contextlib
        from types import SimpleNamespace
        from hermes_cli.auth_commands import auth_remove_command
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                auth_remove_command(SimpleNamespace(provider=provider, target=matched.id))
        except SystemExit as x:
            _p(x.code if isinstance(x.code, str) else "hermes auth remove failed.")
            return 1
        except Exception as x:  # noqa: BLE001 - report it like the subprocess path would
            _p(f"hermes auth remove failed: {x}")
            return 1
        _forget_park(provider, matched.id)
        _p(f"Removed {label}.")
        return 0
    r = subprocess.run([_hermes_bin(), "auth", "remove", provider, matched.id], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", env=_hermes_env(), **_quiet())
    if r.returncode != 0:
        _p((r.stderr or r.stdout).strip() or "hermes auth remove failed.")
        return 1
    _forget_park(provider, matched.id)
    _p(f"Removed {label}.")
    return 0


def _forget_park(provider: str, entry_id: str) -> None:
    items = _read_parked()
    rest = [p for p in items if not (p["_provider"] == provider and p["id"] == entry_id)]
    if len(rest) != len(items):
        _write_parked(rest)


# ── setup: what a plugin install leaves out ─────────────────────────────────

UNIT_NAME = "hermes-account-balance"


def _unit_dir() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd" / "user"


def _systemctl(*args: str) -> None:
    """`systemctl --user <args>`; RuntimeError with its message on failure."""
    r = subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=60)
    if r.returncode:
        raise RuntimeError((r.stderr or r.stdout).strip() or f"systemctl --user {' '.join(args)}: exit {r.returncode}")


def _run_hermes(profile: str, *args: str) -> None:
    """`hermes [-p <profile>] <args>` against the shared root; RuntimeError with its last line on failure."""
    cmd = [_hermes_bin()] + ([] if profile == "default" else ["-p", profile]) + list(args)
    r = subprocess.run(cmd, env=_hermes_env(), capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=300, stdin=subprocess.DEVNULL, **_quiet())
    if r.returncode:
        lines = [ln for ln in (r.stderr + "\n" + r.stdout).splitlines() if ln.strip()]
        raise RuntimeError(lines[-1] if lines else f"exit code {r.returncode}")


def _plugin_lists(home: Path) -> tuple:
    """(plugins.enabled, plugins.disabled) of one profile's config.yaml."""
    plugins = _read_yaml(home / "config.yaml").get("plugins")
    plugins = plugins if isinstance(plugins, dict) else {}

    def names(v):
        return [str(x) for x in v] if isinstance(v, list) else []
    return names(plugins.get("enabled")), names(plugins.get("disabled"))


def _set_enabled(home: Path, name: str, on: bool) -> None:
    """Add or remove one name in plugins.enabled, read fresh so another change in between is kept."""
    enabled = _plugin_lists(home)[0]
    new = (enabled + [name]) if on else [n for n in enabled if n != name]
    if new != enabled:
        _set_config_value(home, "plugins.enabled", json.dumps(new))


ALL = "all"          # `hermes account all balance`: every provider with accounts, what the timer runs


def _timer_lines() -> dict:
    """{provider or "all": its ExecStart line} of the installed balance service, in order (empty without the
    unit file). Lines are kept as written, so options added by hand (--threshold 85) survive a rewrite.
    On Windows and macOS: the command lines of balance.cmd or balance.sh, without the log redirect."""
    if WINDOWS:
        return winsys.read_lines(_root())
    if MACOS:
        return macsys.read_lines(_root())
    try:
        text = (_unit_dir() / f"{UNIT_NAME}.service").read_text(encoding="utf-8")
    except OSError:
        return {}
    return {m.group(1): m.group(0) for m in re.finditer(r"^ExecStart=.*?\baccount\s+(\S+)\s+balance\b.*$", text, re.M)}


def _timer_follows_pool() -> bool:
    """True when the timer runs `hermes account all balance`: every provider with accounts, new ones included."""
    return ALL in _timer_lines()


def _timer_providers() -> list:
    """The providers the balance timer covers now. With `all` that is every provider with accounts."""
    lines = _timer_lines()
    return _pool_providers() if ALL in lines else list(lines)


def _timer_opts(lines: dict) -> str:
    """Options written by hand after `balance` (--threshold 85) on the first ExecStart line, to carry over."""
    for line in lines.values():
        return re.sub(r"^.*?\bbalance\b", "", line).strip()
    return ""


def _timer_description(provs: list) -> str:
    what = "every provider's" if provs == [ALL] else " ".join(provs)
    return f"Hermes account pool: balance {what} accounts by live usage"


def _default_root() -> bool:
    """True when the shared root is Hermes' default home, so the timer needs no HERMES_HOME."""
    default = (Path(os.environ["LOCALAPPDATA"]) / "hermes" if WINDOWS and os.environ.get("LOCALAPPDATA")
               else Path.home() / ".hermes")
    try:
        return _root().resolve() == default.resolve()
    except OSError:
        return False


# OnStartupSec counts from the start of the user's systemd (the login), so the first run comes 2 minutes after
# you sign in. No Persistent=: it only applies to OnCalendar=, and next to OnBootSec= it made systemd skip
# every run after a login more than 2 minutes after boot (account-pool 4.0.1 and older, see _heal_timer_file).
TIMER_UNIT = ("[Unit]\nDescription=Run hermes account balance every 5 minutes\n\n[Timer]\nOnStartupSec=2min\n"
              "OnUnitActiveSec=5min\n\n[Install]\nWantedBy=timers.target\n")


def _timer_file_stale(text: str = None) -> bool:
    """True for a timer file as account-pool 4.0.1 and older wrote it (OnBootSec= + Persistent=true). After a
    login more than 2 minutes after boot, systemd loads the last run from Persistent's stamp, counts the boot
    trigger as used, and OnUnitActiveSec= has no run in this session to count from: no next run, ever.
    A file with OnCalendar= (where Persistent= belongs) is left alone."""
    if WINDOWS or MACOS:
        return False
    if text is None:
        try:
            text = (_unit_dir() / f"{UNIT_NAME}.timer").read_text(encoding="utf-8")
        except OSError:
            return False
    return (bool(re.search(r"^Persistent=(?:true|yes|1|on)\s*$", text, re.M | re.I))
            and not re.search(r"^OnCalendar=", text, re.M))


def _heal_timer_file() -> bool:
    """Rewrite a stale timer file (see _timer_file_stale): drop Persistent=, OnBootSec= becomes OnStartupSec=.
    Every other line stays, so a hand-changed interval survives. True when the file changed."""
    path = _unit_dir() / f"{UNIT_NAME}.timer"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    if not _timer_file_stale(text):
        return False
    new = re.sub(r"^Persistent=.*\n?", "", text, flags=re.M)
    new = re.sub(r"^OnBootSec=", "OnStartupSec=", new, flags=re.M)
    if not re.search(r"^On(?:Startup|Boot|Active)Sec=", new, re.M):
        new = new.replace("[Timer]\n", "[Timer]\nOnStartupSec=2min\n", 1)
    path.write_text(new, encoding="utf-8")
    return True


def _heal_timer_live() -> None:
    """From a timer run (Linux): repair a stale timer file once and reload systemd, so the next late login
    still gets its runs. A failure is printed to the timer's log and never stops the balance."""
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        if _heal_timer_file():
            _systemctl("daemon-reload")
            _p(f"{stamp} timer: updated {UNIT_NAME}.timer, so it also runs after a login more than 2 minutes "
               f"after boot (OnStartupSec=, no Persistent=)")
    except Exception as x:  # noqa: BLE001  (the balance itself must go on)
        _p(f"{stamp} timer: could not update {UNIT_NAME}.timer: {x}. Fix: hermes account <provider> setup --timer")


def _timer_stuck(info: dict = None) -> bool:
    """Linux: the timer is active, not running, and systemd has no next run for it, so it never runs again by
    itself (a stale timer file after a late login). _timer_info sets it as "stuck"."""
    if WINDOWS or MACOS:
        return False
    return bool((info if info is not None else _timer_info()).get("stuck"))


def _write_timer(provs: list) -> None:
    """Write the balance service and, when missing, its 5-minute timer. provs == ["all"]: one ExecStart that
    balances every provider with accounts; otherwise one ExecStart per provider, run in order. Hand-added
    options are kept. An existing timer file keeps its lines (its interval may have been changed by hand); one
    from 4.0.1 or older is repaired (_heal_timer_file).
    On Windows and macOS: balance.cmd and balance.vbs, or balance.sh, in <Hermes home>/account-pool-timer (the
    task or LaunchAgent is registered by _timer_on)."""
    if WINDOWS or MACOS:
        keep = _timer_lines()
        opts = _timer_opts(keep)
        opts = f" {opts}" if opts else ""
        system, write = (winsys, winsys.write_files) if WINDOWS else (macsys, macsys.write_script)
        lines = [keep.get(p) or system.command(_hermes_bin(), p, opts) for p in provs]
        write(_root(), lines, None if _default_root() else str(_root()), _timer_description(provs))
        return
    d = _unit_dir()
    d.mkdir(parents=True, exist_ok=True)
    root = _root()
    keep = _timer_lines()
    opts = _timer_opts(keep)
    opts = f" {opts}" if opts else ""
    env = "" if root.resolve() == (Path.home() / ".hermes").resolve() else f"Environment=HERMES_HOME={root}\n"
    execs = "".join((keep.get(p) or f"ExecStart={_hermes_bin()} account {p} balance{opts}") + "\n" for p in provs)
    what = "every provider's" if provs == [ALL] else " ".join(provs)
    (d / f"{UNIT_NAME}.service").write_text(
        f"[Unit]\nDescription=Hermes account pool: balance {what} accounts by live usage\n\n"
        f"[Service]\nType=oneshot\n{env}{execs}TimeoutStartSec={600 if provs == [ALL] else 120 * len(provs)}\n")
    timer = d / f"{UNIT_NAME}.timer"
    if not timer.exists():
        timer.write_text(TIMER_UNIT, encoding="utf-8")
    else:
        _heal_timer_file()


def _timer_on(provs: list) -> None:
    _write_timer(provs)
    if WINDOWS:
        winsys.install_task(_root(), _timer_description(provs))
        try:
            winsys.start_task()                         # first run now, in the background
        except RuntimeError:
            pass                                        # the task runs within 5 minutes anyway
        return
    if MACOS:
        macsys.install(_root())                         # RunAtLoad: first run now, in the background
        return
    _systemctl("daemon-reload")
    _systemctl("enable", "--now", f"{UNIT_NAME}.timer")
    _systemctl("start", "--no-block", f"{UNIT_NAME}.service")       # first run now, in the background


def _timer_drop(provider: str, provs: list) -> None:
    if provs == [ALL]:
        provs = _pool_providers()
    rest = [p for p in provs if p != provider]
    if WINDOWS:
        if rest:
            _write_timer(rest)                          # the task runs balance.cmd, which now has these lines
        else:
            winsys.delete_task()
            winsys.remove_files(_root())
        return
    if MACOS:
        if rest:
            _write_timer(rest)
        else:
            macsys.remove(_root())
        return
    if rest:
        _write_timer(rest)
        _systemctl("daemon-reload")
        return
    try:
        _systemctl("disable", "--now", f"{UNIT_NAME}.timer")
    except RuntimeError:
        pass                                    # already off: the files still go
    for suffix in ("service", "timer"):
        (_unit_dir() / f"{UNIT_NAME}.{suffix}").unlink(missing_ok=True)
    _systemctl("daemon-reload")


def _is_dir_link(path: Path) -> bool:
    """A symlink, or on Windows a directory junction (what _link_tracker makes without Developer Mode)."""
    return path.is_symlink() or (WINDOWS and winsys.is_junction(path))


def _link_tracker(link: Path, target: Path) -> None:
    """Link the tracker folder into a profile. On Windows a symlink needs Developer Mode or admin rights,
    so it falls back to a directory junction, which any user may create."""
    link.parent.mkdir(parents=True, exist_ok=True)
    if _is_dir_link(link) and not link.exists():   # dangling link from an older install
        _unlink_link(link)
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        if not WINDOWS:
            raise
        winsys.junction(link, target)


def _retire_tracker(home: Path, remove_tree: bool) -> None:
    """Take the retired account-pool-tracker plugin out of one profile. In a named profile it is a link to
    the default profile's copy: drop the link and the plugins.enabled entry here (never follow the link).
    In the default profile Hermes removes the plugin itself (`hermes plugins remove`)."""
    path = home / "plugins" / "account-pool-tracker"
    if remove_tree and path.exists() and not _is_dir_link(path):
        _run_hermes("default", "plugins", "remove", "account-pool-tracker")
    elif _is_dir_link(path):
        _unlink_link(path)
    if "account-pool-tracker" in _plugin_lists(home)[0]:
        _set_enabled(home, "account-pool-tracker", False)


def _unlink_link(link: Path) -> None:
    if WINDOWS:
        winsys.unlink_dir_link(link)
    else:
        link.unlink()


def _timer_where() -> str:
    """Where the timer lives, for setup's plan."""
    if WINDOWS:
        return f'a Task Scheduler task "{winsys.TASK_NAME}" ({winsys.task_dir(_root())})'
    if MACOS:
        return f"a launchd agent ({macsys.plist_path()})"
    return f"systemd user units in {_unit_dir()}"


def _timer_system() -> str:
    return "Task Scheduler" if WINDOWS else "launchd" if MACOS else "systemd"


def _timer_available() -> bool:
    return WINDOWS or MACOS or bool(shutil.which("systemctl"))


def _timer_log_hint() -> str:
    if WINDOWS:
        return f"the log {winsys.log_path(_root())}"
    if MACOS:
        return f"the log {macsys.log_path(_root())}"
    return "journalctl --user -u hermes-account-balance.service -n 20"


def _cmd_setup(args) -> int:
    """Set up what `hermes plugins install` leaves out (install.sh does the same after copying the plugins):
    the Accounts page backend and account-pool's session tracker in every profile; with --timer the balance timer,
    with --strategy fill_first. --undo takes the profile and timer parts back. Shows the plan first."""
    provider = _norm(args.provider)
    undo, want_timer, want_strategy = (bool(getattr(args, k, False)) for k in ("undo", "timer", "strategy"))
    if undo and (want_timer or want_strategy):
        _p("--undo cannot be combined with --timer or --strategy.")
        return 2
    root = _root()
    homes = _profile_homes()
    named = homes[1:]
    home_of = dict(homes)
    lists = {name: _plugin_lists(home) for name, home in homes}
    old_tracker = root / "plugins" / "account-pool-tracker"
    status, changes = [], []

    def change(text, fn):
        changes.append((text, fn))

    if undo:
        linked = [n for n, h in named if _is_dir_link(h / "plugins" / "account-pool")
                  and (h / "plugins" / "account-pool").resolve() == PLUGIN_DIR]
        for n in linked:
            link = home_of[n] / "plugins" / "account-pool"
            change(f"remove account-pool's session tracking from {n} (the link {link})",
                   lambda link=link: _unlink_link(link))
        for n in [n for n, h in named if _is_dir_link(h / "plugins" / "account-pool-tracker")]:
            link = home_of[n] / "plugins" / "account-pool-tracker"
            change(f"remove the retired account-pool-tracker from {n} (plugins.enabled and the link {link})",
                   lambda n=n, link=link: (_set_enabled(home_of[n], "account-pool-tracker", False), _unlink_link(link)))
        listed = [n for n, _ in named if "account-pool" in lists[n][0]]
        for n in listed:
            change(f"unlist account-pool from plugins.enabled of {n}",
                   lambda n=n: _set_enabled(home_of[n], "account-pool", False))
        follows, provs = _timer_follows_pool(), _timer_providers()
        if follows or provider in provs:
            rest = [p for p in provs if p != provider]
            gone = (f'remove the balance timer (the Task Scheduler task "{winsys.TASK_NAME}" and '
                    f'{winsys.task_dir(root)})' if WINDOWS else
                    f"remove the balance timer (the launchd agent {macsys.plist_path()})" if MACOS else
                    f"remove the balance timer ({_unit_dir()}/{UNIT_NAME}.service and .timer)")
            if follows:
                change(f"take {provider} out of the balance timer: it then runs {', '.join(rest)} only, one line each, "
                       f"and no longer picks up providers you add later" if rest else gone,
                       lambda: _timer_drop(provider, [ALL]))
            else:
                change(f"take {provider} out of the balance timer (it keeps running {', '.join(rest)})" if rest else gone,
                       lambda: _timer_drop(provider, provs))
        status.append(("Session tracking", f"linked into {len(linked)} profile(s)"))
        status.append(("Accounts page", f"listed in {len(listed)} profile(s)"))
        status.append(("Balance timer", (f"runs every provider with accounts ({', '.join(provs) or 'none yet'})" if follows else
                                         f"runs {', '.join(provs)}") if (follows or provs) else "not installed"))
    else:
        # Accounts page: Hermes Desktop mounts the backend only for profiles that list the plugin
        off = [n for n, _ in named if "account-pool" in lists[n][1]]
        unlisted = [n for n, _ in named if "account-pool" not in lists[n][0] and n not in off]
        if named:
            status.append(("Accounts page", f"backend listed in {len(named) - len(unlisted) - len(off)} of {len(named)} "
                           f"other profile(s)" + (f"; skipped, in plugins.disabled: {', '.join(off)}" if off else "")))
        for n in unlisted:
            change(f"list account-pool in plugins.enabled of {n} (Hermes Desktop serves the page's backend from there; "
                   f"the profile gets no command and no tools)", lambda n=n: _set_enabled(home_of[n], "account-pool", True))
        # session tracking: account-pool's own hook. A profile loads plugins from its own plugins folder,
        # so the one copy in the default profile is linked into every other profile.
        todo = 0
        for n, h in named:
            link = h / "plugins" / "account-pool"
            need_link = not link.exists() and n not in off     # a profile that disabled it is left alone
            if need_link:
                change(f"link account-pool into {n} ({link} -> {PLUGIN_DIR}), so its session tracking runs there",
                       lambda link=link: _link_tracker(link, PLUGIN_DIR))
            todo += bool(need_link or n in unlisted or n in off)
        status.append(("Session tracking", f"{tracker.VERSION}, active in {len(homes) - todo} of {len(homes)} profile(s)"
                       + (f"; not in {', '.join(off)} (account-pool is in plugins.disabled there)" if off else "")))
        # the retired account-pool-tracker plugin (before 4.0): its hook would count every call twice
        stale = [n for n, h in named if _is_dir_link(h / "plugins" / "account-pool-tracker")
                 or (h / "plugins" / "account-pool-tracker").exists() or "account-pool-tracker" in lists[n][0]]
        for n in stale:
            change(f"remove the retired account-pool-tracker from {n} (its link and plugins.enabled entry)",
                   lambda n=n: _retire_tracker(home_of[n], False))
        if (old_tracker / "plugin.yaml").is_file() or "account-pool-tracker" in lists["default"][0]:
            change("remove the retired account-pool-tracker plugin from the default profile "
                   "(hermes plugins remove account-pool-tracker): account-pool counts sessions itself now",
                   lambda: _retire_tracker(root, True))
        # balance timer (opt-in: a background job every 5 minutes)
        lines, active = _timer_lines(), _timer_active()
        follows, provs = ALL in lines, _timer_providers()
        now = ", ".join(provs) or "none yet"
        state = (f"runs every provider with accounts (now: {now}), {'active' if active else 'NOT active'}" if follows else
                 f"runs {', '.join(provs)}, {'active' if active else 'NOT active'}" if lines else
                 "active, but not from this setup (no unit file found)" if active else "not installed")
        broken = bool(lines) and (_timer_file_stale() or (active and _timer_stuck()))
        if broken and not want_timer:
            state += "; it can stop after a late login, add --timer to repair it"
        if want_timer and not _timer_available():
            status.append(("Balance timer", "systemd not found: run `hermes account all balance` every few "
                           "minutes some other way (cron)"))
        elif want_timer and not follows and provider not in lines:
            pool_now = ", ".join(sorted(set(_pool_providers()) | {provider}))
            change((f"switch the balance timer from {', '.join(lines)} to every provider with accounts (now: {pool_now}; "
                    f"providers you add later are included by themselves): every 5 minutes runs hermes account all balance")
                   if lines else
                   (f"install the balance timer: {_timer_where()}, every 5 minutes runs "
                    f"hermes account all balance (every provider with accounts, now: {pool_now}; providers you add "
                    f"later are included by themselves)"),
                   lambda: _timer_on([ALL]))
        elif want_timer and not active:
            change("start the balance timer (" + ("Task Scheduler" if WINDOWS else "launchd" if MACOS else "systemctl --user enable --now")
                   + ")", lambda: _timer_on(list(lines)))
        elif want_timer and broken:
            change("repair the balance timer: first run 2 minutes after login (OnStartupSec=, no Persistent=), "
                   "then every run as before; it starts one run now", lambda: _timer_on(list(lines)))
        if not want_timer and not follows and provider not in lines:
            state += f"; add --timer to balance {provider} (and every other provider with accounts) every 5 minutes"
        status.append(("Balance timer", state))
        # rotation strategy: Hermes' setting, written only on request
        rows = _strategies(provider)
        bad = [n for n, v in rows if v and v.strip().lower() != "fill_first"]
        if want_strategy and bad:
            change(f"set credential_pool_strategies.{provider}: fill_first in {', '.join(bad)} (balance needs it)",
                   lambda: [_set_strategy(home_of[n], provider, "fill_first") for n in bad])
        status.append(("Rotation", f"fill_first in all {len(rows)} profile(s)" if not bad else
                       f"not fill_first in {', '.join(bad)}" + ("" if want_strategy else "; add --strategy to set it")))

    _p(f"[{provider}] {'Undo setup' if undo else 'Setup'}: the default profile and {len(named)} other profile(s) in {root}")
    for name, text in status:
        _p(f"  {name:16s} {text}")
    if not changes:
        _p("Nothing to change." + ("" if undo else f" Check the whole setup with: hermes account {provider} doctor"))
        return 0
    _p("Changes:")
    for text, _ in changes:
        _p(f"  - {text}")
    if not _confirm("Apply these changes?", getattr(args, "yes", False)):
        _p("Nothing changed.")
        return 1
    failed = 0
    for text, fn in changes:
        try:
            fn()
            _p(f"  done: {text}")
            _log(provider, "setup", text[0].upper() + text[1:] + ".")
        except Exception as x:  # noqa: BLE001  (report each step, keep going)
            failed += 1
            _p(f"  FAILED: {text}: {x}")
    if undo:
        _p("Kept: account-pool in the default profile (remove it with `hermes plugins remove account-pool`), "
           "the accounts, parked accounts, settings and data files, and credential_pool_strategies.")
        parked = [it.get("label") or it.get("id") for it in _read_parked() if it.get("_provider") == provider]
        if parked:
            _p(f"{len(parked)} {provider} account(s) are parked and stay out of rotation: {', '.join(map(str, parked))}. "
               f"Unpark them before you remove the plugin: without it, Hermes keeps an open-ended park up to "
               f"{PARK_HOLD // 86400} days.")
    else:
        _p("Running sessions pick up the session tracking when they start again (/reset); the gateway after "
           "`hermes gateway restart`; Hermes Desktop after a restart (also needed for the Accounts page in newly "
           "listed profiles).")
    return 1 if failed else 0


# ── wake: start an account's 5-hour window, email masking ───────────────────

WAKE_GUARD = 3600   # the timer wakes an account at most once an hour (a wake whose window has not shown yet)
WAKE_SLACK = 150    # Codex reports an idle window as a full one that resets 5 h after the reading
MODELS_MAX_AGE = 6 * 3600   # the page reads a provider's model list at most this often


def _wake_cfg(provider: str) -> dict:
    """{"auto": the balance timer wakes idle accounts, "model": "" = the adapter's choice}."""
    w = ((_config().get("wake") or {}).get(provider)) or {}
    return {"auto": bool(w.get("auto")), "model": str(w.get("model") or "")}


def _window_idle(win, ts=None):
    """True when the short (5-hour) window is not running, so the next request starts it.
    win = (percent, reset, seconds); ts = when it was read. None when unknown."""
    if not win:
        return None
    pct, reset, length = (tuple(win) + (None, None, None))[:3]
    now = time.time()
    if not reset or reset <= now:
        return True                       # Anthropic: no reset time; or the window has ended since
    return bool(length and float(pct or 0) <= 0 and reset - (ts or now) >= float(length) - WAKE_SLACK)


def _wake_model_name(provider: str) -> str:
    """The model `wake` sends to: the one set with model=<id>, or the adapter's default."""
    return _wake_cfg(provider)["model"] or providers.get(provider).wake_model or "the smallest model the account offers"


def _wake_model_text(provider: str) -> str:
    return _wake_model_name(provider) + ("" if _wake_cfg(provider)["model"] else " (default)")


def _saved_models(provider: str):
    """{"ts", "ids"} of the last live model list, or None (no network)."""
    saved = (_load_json(_state_path(), {}) or {}).get(f"models:{provider}")
    return saved if isinstance(saved, dict) and isinstance(saved.get("ids"), list) and saved["ids"] else None


def _wake_models(provider: str, max_age: float = 0) -> dict:
    """The models a wake can go to: {"models": [ids], "source", "ts", "error"}.

    source: "live" (the account's own list), "fallback" (Hermes' built-in list: the account's could
    not be read), "saved" (the last live list, kept in the state file). Read through a signed-in
    account in rotation; listing models uses no quota. A saved live list younger than max_age is
    returned without a request, so opening the page's Wake dialog is not a provider call each time."""
    ad = providers.get(provider)
    key = f"models:{provider}"
    saved = _saved_models(provider)
    if saved and max_age and time.time() - float(saved.get("ts") or 0) < max_age:
        return {"models": saved["ids"], "source": "saved", "ts": saved.get("ts"), "error": ""}
    error, fallback = "", None
    if not ad.has_models:
        error = f"the plugin cannot read {provider}'s model list"
    else:
        pool = _pool(provider)
        cands = [e for e in _rotation(provider, pool)
                 if _entry_state(e) == "active" and (_oauth(e) or not ad.oauth_only)]
        if not cands:
            error = "no signed-in account in rotation to read it with"
        for e in cands[:2]:                     # a second account when the first one's sign-in fails
            try:
                got = ad.models(_refresh_if_expired(provider, pool, e))
            except Exception as x:  # noqa: BLE001  (the page falls back to typing the id)
                error = f"{type(x).__name__}: {str(x)[:120]}"
                continue
            if not got:
                error = "the provider returned no model list"
                continue
            ids, source = list(got[0]), got[1]
            if source == "live":
                cur = _load_json(_state_path(), {}) or {}     # re-read: the daily summary writes here too
                cur[key] = {"ts": round(time.time()), "ids": ids}
                _atomic_json(_state_path(), cur)
                return {"models": ids, "source": "live", "ts": cur[key]["ts"], "error": ""}
            fallback, error = ids, "the account's own list could not be read"
            break
    if saved:
        return {"models": saved["ids"], "source": "saved", "ts": saved.get("ts"), "error": error}
    if fallback:
        return {"models": fallback, "source": "fallback", "ts": None, "error": error}
    return {"models": [], "source": "", "ts": None, "error": error}


def _wake(provider: str, pool, entries, *, dry=False, auto=False, forced=False) -> list:
    """Send one tiny request through each account in `entries` whose 5-hour window is not running.

    auto: the balance timer; it uses the usage this run read, says nothing about accounts it leaves
    alone and wakes an account at most once per WAKE_GUARD. Otherwise the usage is read live first.
    forced: named accounts, woken when their usage is unknown too (a running window is still left alone).
    Returns one line per account."""
    ad = providers.get(provider)
    model = _wake_cfg(provider)["model"] or None
    state = _load_json(_state_path(), {}) or {}
    out, done = [], {}
    for e in entries:
        label, st = e.label, _entry_state(e)
        if st != "active":
            if not auto:
                out.append(f"skip {label}: " + ("needs a new sign-in" if st == "DEAD"
                                                 else f"{st.lower()}, its window is running"))
            continue
        if ad.oauth_only and not _oauth(e):
            if not auto:
                out.append(f"skip {label}: an API key has no usage window")
            continue
        if not auto:
            if not dry:
                e = _refresh_if_expired(provider, pool, e)
            _usage_full(provider, e)
        win = _WINDOW.get((provider, label))
        idle = _window_idle(win)
        if idle is False:
            if not auto:
                out.append(f"skip {label}: window running, resets {_hhmm(win[1])}")
            continue
        if idle is None and not forced:
            if not auto:
                out.append(f"skip {label}: usage unknown ({_usage_reason(provider) or 'no reading'}), not woken")
            continue
        key = f"wake:{provider}:{e.id}"
        if auto and time.time() - float((state.get(key) or {}).get("ts", 0) or 0) < WAKE_GUARD:
            continue
        if dry:
            out.append(f"would wake {label}")
            continue
        length = float((win[2] if win and len(win) > 2 and win[2] else 0) or ad.short_window_seconds or 18000)
        try:
            used = ad.wake(e, model) or model or ad.wake_model
            done[key] = {"ts": round(time.time()), "ok": True, "model": used}
            out.append(f"woke {label} ({used}): its {length / 3600:g}-hour window starts now, "
                       f"resets about {_hhmm(time.time() + length)}")
        except Exception as x:  # noqa: BLE001  (one account must not stop the others)
            done[key] = {"ts": round(time.time()), "ok": False, "note": str(x)[:160]}
            out.append(f"wake failed for {label}: {str(x)[:200] or type(x).__name__}")
    if done:
        cur = _load_json(_state_path(), {}) or {}        # re-read: the daily summary writes here too
        cur.update(done)
        _atomic_json(_state_path(), cur)
    return out


def _window_snapshot(provider: str) -> dict:
    """label -> {"ts", "pct", "reset", "idle"} of the 5-hour window, from the newest history (no network)."""
    length = providers.get(provider).short_window_seconds
    out = {}
    for rec in _recent_snapshots(provider):              # newest first
        for label, pct in (rec.get("usage") or {}).items():
            if label in out:
                continue
            w = (rec.get("win") or {}).get(label) or [pct, (rec.get("reset") or {}).get(label)]
            out[label] = {"ts": rec.get("ts"), "pct": w[0], "reset": w[1],
                          "idle": _window_idle((w[0], w[1], length), ts=rec.get("ts"))}
    return out


def _wake_last(provider: str) -> dict:
    """account id -> {"ts", "ok", "model"|"note"} of its last wake."""
    pre = f"wake:{provider}:"
    return {k[len(pre):]: v for k, v in (_load_json(_state_path(), {}) or {}).items()
            if k.startswith(pre) and isinstance(v, dict)}


def _wake_status(provider: str) -> int:
    ad = providers.get(provider)
    cfg = _wake_cfg(provider)
    _p(f"[{provider}] wake: one tiny request starts an account's 5-hour window now, so it resets 5 hours later")
    if not ad.has_wake:
        _p(f"  not available for {provider}. Providers with wake: {', '.join(providers.with_wake())}.")
        return 0
    _p(f"  automatic: {'on' if cfg['auto'] else 'off'}"
       + (" (the balance timer wakes an account in rotation whose window is not running)" if cfg["auto"] else ""))
    if cfg["auto"] and not _timer_active():
        _p("  WARNING: the balance timer is not active, so nothing wakes automatically.")
    _p(f"  model    : {_wake_model_text(provider)}")
    snap, last = _window_snapshot(provider), _wake_last(provider)
    entries = _rotation(provider)
    if entries:
        newest = max((v["ts"] for v in snap.values() if v.get("ts")), default=None)
        _p("  in rotation" + (f" (windows from the balance run at {_hhmm(newest)}):" if newest else
                               " (no usage history yet: the balance timer writes it):"))
        for pos, e in enumerate(entries, 1):
            w = snap.get(e.label)
            text = ("unknown" if not w or w["idle"] is None else "not running" if w["idle"]
                    else f"running, resets {_hhmm(w['reset'])}")
            lw = last.get(e.id)
            note = (f"woken {_hhmm(lw['ts'])}" if lw.get("ok") else f"wake failed {_hhmm(lw['ts'])}: {lw.get('note', '')}"
                    ) if lw else ""
            _p(f"  {pos:>3} {e.label:34s} {text:24s} {note}".rstrip())
    _p(f"Wake now: hermes account {provider} wake [<target>[,<target>...]] [--dry-run]")
    _p(f"Change:   hermes account {provider} wake auto-on|auto-off|model=<id>|model=default")
    _p(f"Models:   hermes account {provider} wake models")
    return 0


def _wake_models_cmd(provider: str) -> int:
    ad = providers.get(provider)
    if not ad.has_wake:
        raise SystemExit(f"[{provider}] wake is not available for {provider}. "
                         f"Providers with wake: {', '.join(providers.with_wake())}.")
    got = _wake_models(provider)
    ids, set_to = got["models"], _wake_cfg(provider)["model"]
    where = {"live": "the account's own list, read now",
             "fallback": "Hermes' built-in list: " + got["error"],
             "saved": f"saved {_hhmm(got['ts'])}, the live list could not be read: {got['error']}"}.get(got["source"])
    if not ids:
        _p(f"[{provider}] no model list: {got['error'] or 'not available'}.")
        _p(f"The wake goes to {_wake_model_text(provider)}. Set another: hermes account {provider} wake model=<id>")
        return 1
    _p(f"[{provider}] models for the wake request ({where}):")
    for m in ids:
        mark = "  (set)" if m == set_to else "  (default)" if not set_to and m == ad.default_model(ids) else ""
        _p(f"  {m}{mark}")
    _p(f"Now: {_wake_model_text(provider)}. Set: hermes account {provider} wake model=<id>|model=default")
    return 0


def _wake_setting(provider: str, raw: str) -> int:
    ad = providers.get(provider)
    sub = raw.lower()
    if not ad.has_wake:
        raise SystemExit(f"[{provider}] wake is not available for {provider}. "
                         f"Providers with wake: {', '.join(providers.with_wake())}.")
    user = _load_json(_config_path(), {})
    w = user.setdefault("wake", {}).setdefault(provider, {})
    if sub in ("auto-on", "auto-off"):
        w["auto"] = sub == "auto-on"
        _atomic_json(_config_path(), user)
        if w["auto"]:
            _p(f"Automatic wake on [{provider}]: the balance timer wakes an account in rotation whose 5-hour window "
               f"is not running, with one tiny request to {_wake_model_name(provider)}. At most about 5 a day per account.")
            if not _timer_active():
                _p(f"WARNING: the balance timer is not active, so nothing wakes yet. Fix: hermes account {provider} setup --timer")
        else:
            _p(f"Automatic wake off [{provider}]. Wake by hand: hermes account {provider} wake")
        return 0
    value = raw.split("=", 1)[1].strip()
    if not value or value.lower() == "default":
        w.pop("model", None)
    elif not re.fullmatch(r"[A-Za-z0-9._:/-]{2,80}", value):
        _p("model= takes a model id, e.g. model=claude-haiku-4-5, or model=default")
        return 2
    else:
        w["model"] = value
    _atomic_json(_config_path(), user)
    _p(f"Wake model [{provider}]: {_wake_model_text(provider)}.")
    known = _saved_models(provider) or {}
    if w.get("model") and known and w["model"] not in known["ids"]:
        _p(f"Note: {w['model']} is not in the account's model list (read {_hhmm(known.get('ts'))}). "
           f"If the wake fails, pick one from: hermes account {provider} wake models")
    return 0


def _cmd_wake(args) -> int:
    provider = _norm(args.provider)
    ad = providers.get(provider)
    raw = (args.target or "").strip()
    sub = raw.lower()
    if sub == "status":
        return _wake_status(provider)
    if sub == "models":
        return _wake_models_cmd(provider)
    if sub in ("auto-on", "auto-off") or sub.startswith("model="):
        if args.dry_run:
            _p("--dry-run applies to waking, not to settings.")
            return 2
        return _wake_setting(provider, raw)
    if not ad.has_wake:
        raise SystemExit(f"[{provider}] wake is not available for {provider}: the plugin cannot send a request "
                         f"for it. Providers with wake: {', '.join(providers.with_wake())}.")
    if _no_accounts(provider):
        return 0
    pool = _pool(provider)
    if raw:
        picked = []
        for t in [x.strip() for x in raw.split(",") if x.strip()]:
            _, matched, error = pool.resolve_target(t)
            item = _find_parked(provider, t) or (matched is not None and _find_parked(provider, matched.id))
            if item:
                raise SystemExit(f"{item.get('label', t)} is parked: wake works on accounts in rotation. Unpark it first.")
            if matched is None:
                raise SystemExit(f"{error} See: hermes account {provider} list")
            if all(x.id != matched.id for x in picked):
                picked.append(matched)
    else:
        picked = _rotation(provider, pool)
    dry = bool(args.dry_run)
    lines = _wake(provider, pool, picked, dry=dry, forced=bool(raw))
    woke = sum(1 for x in lines if x.startswith(("woke ", "would wake ")))
    failed = sum(1 for x in lines if x.startswith("wake failed"))
    _p(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [{provider}] wake{' (dry run)' if dry else ''}: "
       f"{woke} {'to wake' if dry else 'woken'}, {failed} failed, {len(lines) - woke - failed} left alone.")
    for line in lines:
        _p("  - " + line)
        if not dry and line.startswith(("woke ", "wake failed")):
            _log(provider, "wake", line)
    if not dry and woke:
        _p("The next balance run (within 5 minutes) reads the new reset times.")
    return 1 if failed else 0


# ── reset: spend a limit reset the provider gave an account ─────────────────

def _reset_mode(provider: str) -> str:
    """"redeem" (the plugin can spend it), "page" (only on the provider's own page) or "" (none known)."""
    ad = providers.get(provider)
    return "redeem" if ad.has_redeem else "page" if ad.reset_url else ""


def _reset_list(provider: str) -> int:
    ad = providers.get(provider)
    pool = _pool(provider)
    _p(f"[{provider}] limit resets")
    parked = _parked_ids(provider)
    for e in sorted(pool.entries(), key=lambda e: (e.id in parked, e.priority)):
        state = "PARKED" if e.id in parked else _entry_state(e)
        u = _usage_full(provider, e) if state != "DEAD" and not _token_expired(e) else None
        count = ad.last_resets if u and e.label not in _CACHED else None
        text = "" if not ad.has_redeem else "  resets n/a" if count is None else f"  {count} reset(s) saved"
        _p(f"  {e.label:34s} {state:8s} " + (f"{u[0]:4.0f}%" if u else "  n/a") + text)
    if ad.has_redeem:
        _p(f"Use one: hermes account {provider} reset <target>")
    else:
        _p(f"Whether an account has a reset shows only at {ad.reset_url} (signed in as that account).")
        _p(f"After using one there: hermes account {provider} reset <target>  (puts the account back in rotation)")
    return 0


def _cmd_reset(args) -> int:
    """Spend one saved limit reset of an account (openai-codex, through Hermes' own redeem function), or for a
    provider that offers it only on its page (anthropic) say where, and put the account back once it is done."""
    provider = _norm(args.provider)
    ad, mode, force = providers.get(provider), _reset_mode(provider), bool(getattr(args, "force", False))
    if not mode:
        raise SystemExit(f"[{provider}] no limit resets are known for this provider.")
    if _no_accounts(provider):
        return 0
    if not args.target:
        return _reset_list(provider)
    pool = _pool(provider)
    _, entry, error = pool.resolve_target(args.target)
    if entry is None:
        raise SystemExit(f"{error} See: hermes account {provider} list")
    if ad.oauth_only and not _oauth(entry):
        raise SystemExit(f"{entry.label} is an API key: it has no usage limit to reset.")
    if getattr(entry, "last_status", None) == "dead":
        raise SystemExit(f"{entry.label} needs a new sign-in first: hermes account {provider} relogin {entry.label}")
    item = _find_parked(provider, entry.id)
    entry = _fresh_parked(provider, pool, item, entry) if item else _refresh_if_expired(provider, pool, entry)
    u = _usage_full(provider, entry) if entry is not None else None
    if not u or entry.label in _CACHED:
        raise SystemExit(f"Live usage could not be read ({_usage_reason(provider) or 'token refresh failed'}), "
                         "so nothing was changed. Try again in a few minutes.")
    detail = f" ({u[2]})" if u[2] else ""
    _p(f"[{provider}] {entry.label}: {u[0]:.0f}% used{detail}")
    if mode == "redeem":
        count = ad.last_resets
        if not count:
            _p("It has no saved reset, so there is nothing to use.")
            return 1
        if u[0] < 100 and not force:
            _p(f"Not used: the limit is not reached, so most of the reset would be wasted. It has {count} saved. "
               "Use it anyway: --force")
            return 1
        if not _confirm(f"Use 1 of {count} saved reset(s) of {entry.label}? It cannot be undone.",
                        getattr(args, "yes", False)):
            _p("Nothing changed.")
            return 1
        ok, message = ad.redeem(entry, force)
        if not ok:
            _p(f"Reset not used: {message}")
            return 1
        _p(f"Limit reset used for {entry.label}: {message}")
        pool = _pool(provider)                          # Hermes wrote to the pool on its own copy
        if item:
            _hold(pool, entry.id, _hold_until(item))    # it stays parked
            _p("It is parked and stays parked.")
            return 0
        after = _find_entry(pool, entry.id)
        if after is not None and _entry_state(after) in ("BENCHED", "LIMITED"):
            pool.reset_status(after.id)
        _p("It is back in rotation; the next balance run sorts it by its new usage.")
        return 0
    if u[0] >= 90:
        _p(f"{provider} offers limit resets only on its own page, when the account has one:")
        _p(f"  1. Sign in as {entry.label} at {ad.reset_url}")
        _p("  2. Under Limit resets choose Reset for free. It cannot be undone.")
        _p(f"  3. Run this again: hermes account {provider} reset {entry.label}")
        return 1
    if not item and _entry_state(entry) in ("BENCHED", "LIMITED"):
        pool.reset_status(entry.id)
        _p(f"Back in rotation: {entry.label}, its limit is no longer reached.")
        return 0
    _p("It is parked and stays parked." if item else "Its limit is not reached and it is in rotation: nothing to do.")
    return 0


def _cmd_privacy(args) -> int:
    sub = (args.target or "status").strip().lower()
    if sub in ("on", "off"):
        user = _load_json(_config_path(), {})
        user["mask_emails"] = sub == "on"
        _atomic_json(_config_path(), user)
        if sub == "on":
            _p("Email masking on: the Accounts page, alerts and the output of hermes account show emails as "
               "al•••e@e•••.com, for every provider. Targets still take the full email, the list number or the id.")
        else:
            _p("Email masking off: emails are shown in full.")
        return 0
    if sub != "status":
        _p("privacy accepts: status, on, off")
        return 2
    _p(f"Email masking: {'on' if _private() else 'off'} (every provider: the Accounts page, alerts and this command)")
    _p(f"Change: hermes account {_norm(args.provider)} privacy on|off")
    return 0


# ── registration ─────────────────────────────────────────────────────────────

ACTIONS = [
    ("list", "", "Accounts in rotation and parked accounts"),
    ("check", "", "Health: dead, rate-limited, wrong label, duplicate, real email"),
    ("usage", "", "Live usage per account, parked included (usage adapter needed)"),
    ("who", "[--minutes N]", "Which session is on which account (default: last 30 min)"),
    ("report", "[--hours N] [--chart]", "Load and tokens per account, bot and model; --chart: by hour, 7 days"),
    ("sessions", "[--hours N]", "The sessions (tasks) with the most tokens, with their API price"),
    ("log", "[--hours N]", "What the timer, the command and the page changed (default: 24 h)"),
    ("add", "<email> [--key] [--yes]", "Sign in a new account, verified, no duplicates (--key: API key)"),
    ("remove", "<target> [--yes]", "Delete an account's login (also works for parked accounts)"),
    ("park", "<target> [--until T]", "Take an account out of rotation; T = 17:00, +2h, 90m"),
    ("unpark", "<target>", "Return a parked account to rotation"),
    ("schedule", "[<target> --every SPEC]", 'Park on a weekly schedule; SPEC = "mon-fri 09:00-17:00"'),
    ("unschedule", "<target>", "Remove an account's park schedule"),
    ("relogin", "<target> [--device] [--yes]", "Sign an account in again, verified, same label and position"),
    ("balance", "[--dry-run] [--threshold N]", "Order by usage, bench >= N% (90), auto-recover, alerts"),
    ("strategy", "[<name>] [--only P,...]", "Hermes' rotation strategy per profile; set it (balance needs fill_first)"),
    ("doctor", "", "Check the whole setup: strategy, timer, files, pools, alerts"),
    ("setup", "[--timer] [--strategy] [--undo]", "Profiles, session tracker and (--timer) the balance timer; shows the plan first"),
    ("notify", "[status|test|summary|...]", "Alert channels (desktop, Telegram) and the daily summary"),
    ("wake", "[<target>|status|models|...]", "Start the 5-hour window of idle accounts now (one tiny request)"),
    ("reset", "[<target>] [--force] [--yes]", "Use a saved limit reset (openai-codex), or say where to (anthropic)"),
    ("privacy", "[on|off|status]", "Mask emails in the page, alerts and output (al•••e@e•••.com)"),
    ("help", "", "Show this help"),
]

HELP = "\n".join([
    "Manage accounts in the Hermes credential pool.",
    "",
    "Usage:",
    "  hermes account <provider> <action> [target] [options]",
    "",
    "Actions:",
    *[f"  {a:10s} {arg:28s} {d}" for a, arg, d in ACTIONS],
    "",
    "Targets: account label (email), list number, or id. unpark accepts label or id.",
    "openai-codex add/relogin sign in through the browser on this computer; --device: with a device code.",
    "wake: an idle account's 5-hour window starts with its first request; wake sends that request now, so the",
    "  window resets sooner. wake auto-on: the balance timer does it whenever a window is not running.",
    "hermes account all balance: balance every provider with accounts (what the timer runs).",
    "",
    "Examples:",
    "  hermes account anthropic add carol@example.com",
    "  hermes account anthropic usage",
    "  hermes account anthropic who",
    "  hermes account anthropic park alice@example.com --until 17:00",
    "  hermes account anthropic relogin bob@example.com",
    "  hermes account anthropic report --hours 72",
    "  hermes account anthropic sessions --hours 1",
    "  hermes account anthropic log",
    "  hermes account anthropic schedule alice@example.com --every \"mon-fri 09:00-17:00\"",
    "  hermes account anthropic notify daily=08:00",
    "  hermes account anthropic strategy",
    "  hermes account anthropic doctor",
    "  hermes account anthropic setup --timer",
    "  hermes account anthropic notify test",
    "  hermes account anthropic wake",
    "  hermes account anthropic wake auto-on",
    "  hermes account anthropic privacy on",
    "",
    "Every provider in the credential pool: list, check, add, remove, park, unpark, schedule, relogin, who, sessions,",
    "  log, doctor, alerts, timed parks and refresh recovery.",
    f"Usage adapter (usage, report, forecast, balance ordering, real email): {', '.join(providers.with_usage())}.",
])


def _print_help(_args=None) -> int:
    _p(HELP)
    return 0


HANDLERS = {"add": _cmd_add, "remove": _cmd_remove, "list": _cmd_list, "check": _cmd_check, "usage": _cmd_usage, "who": _cmd_who,
            "report": _cmd_report, "park": _cmd_park, "unpark": _cmd_unpark, "relogin": _cmd_relogin,
            "balance": _cmd_balance, "doctor": _cmd_doctor, "notify": _cmd_notify, "schedule": _cmd_schedule,
            "unschedule": _cmd_unschedule, "strategy": _cmd_strategy, "sessions": _cmd_sessions, "log": _cmd_log,
            "setup": _cmd_setup, "wake": _cmd_wake, "reset": _cmd_reset, "privacy": _cmd_privacy}
NEEDS_TARGET = {"park", "unpark", "relogin", "add", "remove", "unschedule"}
OPTIONAL_TARGET = {"notify", "schedule", "strategy", "wake", "privacy", "reset"}
OPTIONS = {"threshold": ("--threshold", {"balance"}), "dry_run": ("--dry-run", {"balance", "wake"}),
           "until": ("--until", {"park"}), "hours": ("--hours", {"report", "sessions", "log"}),
           "minutes": ("--minutes", {"who"}), "yes": ("--yes", {"relogin", "add", "remove", "strategy", "setup", "reset"}),
           "key": ("--key", {"add"}), "every": ("--every", {"schedule"}), "chart": ("--chart", {"report"}),
           "only": ("--only", {"strategy"}), "timer": ("--timer", {"setup"}), "strategy": ("--strategy", {"setup"}),
           "undo": ("--undo", {"setup"}), "force": ("--force", {"reset"})}


def _dispatch(args) -> int:
    provider = (args.provider or "").strip()
    action = (args.action or "").strip().lower()
    if not provider or provider.lower() in ("help", "-h"):
        return _print_help()
    if not action or action == "help":
        if not action:
            _p(f"Missing action for provider '{provider}'.\n")
        _print_help()
        return 0 if action == "help" else 2
    if action not in HANDLERS:
        import difflib
        close = difflib.get_close_matches(action, list(HANDLERS), n=1, cutoff=0.5)
        hint = f" Did you mean: {close[0]}?" if close else ""
        _p(f"'{action}' is not an action.{hint}\nActions: {', '.join(HANDLERS)}, help")
        return 2
    if action in NEEDS_TARGET and not args.target:
        _p(f"Missing target. Usage: hermes account {provider} {action} <email|id>")
        return 2
    if action not in NEEDS_TARGET | OPTIONAL_TARGET and args.target:
        _p(f"'{action}' takes no target (got '{args.target}').")
        return 2
    for attr, (flag, allowed) in OPTIONS.items():
        val = getattr(args, attr, None)
        if val not in (None, False) and action not in allowed:
            _p(f"{flag} only applies to: {', '.join(sorted(allowed))}")
            return 2
    if args.threshold is None:
        args.threshold = 90.0
    elif not 1 <= args.threshold <= 100:
        _p("--threshold must be between 1 and 100 (percent).")
        return 2
    if args.hours is not None and args.hours <= 0:
        _p("--hours must be greater than 0.")
        return 2
    if args.minutes is not None and args.minutes <= 0:
        _p("--minutes must be greater than 0.")
        return 2
    if provider.lower() == ALL:
        if action != "balance":
            _p(f"'{ALL}' works with balance only: hermes account {ALL} balance (every provider with accounts). "
               f"For {action}, name the provider: hermes account <provider> {action}")
            return 2
        return _cmd_balance_all(args)
    if not _known_provider(_norm(provider)):
        _p(f"Unknown provider '{args.provider}'. Providers in your pool: {', '.join(_pool_providers()) or 'none'}. "
              f"All providers: hermes auth list")
        return 2
    logged = action in LOG_LINES and args.target and not (action == "notify" and args.target.lower() in ("status", "test", "summary"))
    prev = getattr(_OUT, "rec", None)
    if logged:
        _OUT.rec = []
    try:
        return HANDLERS[action](args)
    except KeyboardInterrupt:
        _p("\nCancelled (Ctrl+C).")
        return 130
    finally:
        if logged:
            lines, _OUT.rec = _OUT.rec, prev
            for line in lines:
                if re.match(LOG_LINES[action], line):
                    _log(_norm(provider), action, line)


def _setup(parser) -> None:
    import argparse
    parser.formatter_class = argparse.RawDescriptionHelpFormatter
    parser.usage = "hermes account <provider> <action> [target] [options]"
    parser.description = HELP.replace("%", "%%")
    parser.add_argument("provider", nargs="?", help=argparse.SUPPRESS)
    parser.add_argument("action", nargs="?", help=argparse.SUPPRESS)
    parser.add_argument("target", nargs="?", help=argparse.SUPPRESS)
    parser.add_argument("--threshold", type=float, default=None, help="balance: bench at/above this usage %%")
    parser.add_argument("--dry-run", action="store_true", help="balance, wake: show changes without applying them")
    parser.add_argument("--until", default=None, help="park: return automatically (17:00, +2h, 90m)")
    parser.add_argument("--hours", type=float, default=None, help="report, sessions, log: period in hours (default 24)")
    parser.add_argument("--minutes", type=float, default=None, help="who: activity window (default 30)")
    parser.add_argument("--yes", action="store_true", help="add/remove/relogin/strategy/setup/reset: skip the confirmation prompt")
    parser.add_argument("--key", action="store_true", help="add: add an API key instead of a sign-in")
    parser.add_argument("--device", action="store_true",
                        help="add/relogin (openai-codex): sign in with a device code instead of the browser")
    parser.add_argument("--every", default=None, help='schedule: days and hours, e.g. "mon-fri 09:00-17:00"')
    parser.add_argument("--chart", action="store_true", help="report: load by hour for the last 7 days")
    parser.add_argument("--only", default=None, help="strategy: only these profiles (comma-separated)")
    parser.add_argument("--timer", action="store_true", help="setup: install the balance timer (every 5 minutes)")
    parser.add_argument("--strategy", action="store_true", help="setup: set fill_first in every profile")
    parser.add_argument("--force", action="store_true", help="reset: use it although the limit is not reached")
    parser.add_argument("--undo", action="store_true", help="setup: take the profile and timer changes back")
    parser.set_defaults(func=_dispatch)


def _in_profile() -> bool:
    """True when this process runs a named profile (HERMES_HOME=<root>/profiles/<name>)."""
    return _home().parent.name == "profiles"


def register(ctx) -> None:
    # Session tracking runs in every profile that loads the plugin: `setup` (and install.sh) link it into
    # each profile and list it in plugins.enabled, which also lets Hermes Desktop mount the Accounts page
    # backend whichever profile it runs. The `account` command lives in the default profile only.
    ctx.register_hook("post_api_request", tracker.on_api_request)
    if _in_profile():
        return
    ctx.register_cli_command(
        name="account",
        help="Manage credential-pool accounts: hermes account <provider> <action>",
        setup_fn=_setup,
        handler_fn=None,
        description=HELP,
    )
