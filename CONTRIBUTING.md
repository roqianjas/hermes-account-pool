# Contributing

Bug reports, fixes and adapters for more providers are welcome. This page covers the repository layout, the adapter interface, the rules for handling tokens, the Hermes Desktop page, how to test without touching your real pool, and what a pull request needs.

## Repository layout

| Path | Content |
|---|---|
| `plugins/account-pool/__init__.py` | The `hermes account` command: argument parsing, every action, balance, alerts, history |
| `plugins/account-pool/providers.py` | Provider adapters: usage, identity, wake and its model list, the page's sign-in methods |
| `plugins/account-pool/tracker.py` | The session tracker: the `post_api_request` hook behind `who`, `sessions` and the token counts. Registered in every profile |
| `plugins/account-pool/signin.py` | **Add account** and **Sign in again** on the page: runs `hermes auth add` and relays its link, code and prompts |
| `plugins/account-pool/winsys.py` | The Windows parts: the Task Scheduler task (`balance.cmd`, `balance.vbs`, task XML), Windows notifications, directory junctions. Every call to a Windows tool goes through `winsys.run()`, so tests can replace it |
| `plugins/account-pool/macsys.py` | The macOS parts: the launchd agent (`balance.sh`, plist), notifications, process arguments. Every call to a macOS tool goes through `macsys.run()`, so tests can replace it |
| `plugins/account-pool/plugin.yaml` | Plugin metadata and version |
| `plugins/account-pool/desktop/plugin.js` | The Accounts page in Hermes Desktop (one ES module, no build step) |
| `plugins/account-pool/dashboard/plugin_api.py` | The page's backend: FastAPI routes under `/api/plugins/account-pool/` |
| `plugins/account-pool/dashboard/manifest.json` | Tells Hermes to mount `plugin_api.py`; `dist/index.js` is a stub for the browser dashboard |
| `tests/api_sandbox.py`, `tests/profile_backend.py`, `tests/tokens_sandbox.py`, `tests/features_sandbox.py`, `tests/insights_sandbox.py`, `tests/setup_sandbox.py`, `tests/codex_sandbox.py`, `tests/wake_privacy_sandbox.py`, `tests/parked_usage_sandbox.py`, `tests/weekly_sandbox.py`, `tests/ui/` | Backend tests in a sandbox (actions and the page's sign-ins, Codex browser and device code included, run through Hermes' real `hermes auth add` with `tests/hermes_auth_add.py`; backend launched under a profile; token counting; the tracker check, tokens per session, bot alerts, the activity log and the forecast; tokens per bot and model, API prices, the hour chart, the daily summary and park schedules; `setup`, the terminal's Codex sign-in and the refusals without a terminal; Codex identity, usage, park in Hermes' pool, the parked-token refresh through Hermes and balance; the timer's `all balance` and the daily summary of an idle provider; `wake` and automatic wake for both providers, email masking in the output, alerts and routes; parked accounts in the history; weekly limits, their alert and the numbers that stay in 5-hour-window percent), and the page in jsdom |
| `tests/windows_sandbox.py` | The Windows code on any system: `core.WINDOWS` switched on, `winsys.run` replaced by a stand-in Task Scheduler that keeps the task XML. With `HAP_REAL_WINDOWS=1` on Windows it uses the real Task Scheduler and waits for the task's first run |
| `tests/macos_sandbox.py` | The macOS code and `reset` on any system, with a stand-in launchd. With `HAP_REAL_MACOS=1` on a Mac it also loads a real agent under a throwaway label |
| `tests/run_all.py` | Runs every sandbox test, each in its own throwaway Hermes home, on Linux, macOS or Windows |
| `.github/workflows/tests.yml` | Installs Hermes on a Windows and a Linux runner and runs the tests, `install.ps1` and `uninstall.ps1` (started by hand) |
| `tests/ui/fixture_api.py`, `tests/ui/screenshots.mjs` | A backend that answers from `tests/ui/fixtures.json`, and the script that takes `docs/screenshots/` from a Hermes Desktop running it |
| `install.sh`, `uninstall.sh`, `install.ps1`, `uninstall.ps1` | Install and remove from a git checkout, on Linux (bash) and Windows (PowerShell). The install scripts copy the plugin and run `hermes account <provider> setup --yes`; the systemd units or the Task Scheduler task are written by `setup` (`_write_timer`, `_timer_on`) |
| `docs/make_doc.py` | Generates `docs/hermes-account-pool.pdf` (Indonesian guide) |

## Adding a provider adapter

The core plugin already works for every provider in the Hermes credential pool. An adapter adds the parts that need the provider's own API. Built in: `anthropic` and `openai-codex`. Both are good templates for providers with several limits: they report the most constraining one (the 5-hour window or the week), put the breakdown in `detail`, and set `last_window` and `last_week` so the core keeps the short window for load and wake and the week for its own alert.

```python
class MyProvider(Adapter):
    name = "my-provider"        # Hermes provider id, as shown by `hermes auth list`
    window = "daily"            # shown in output: "[my-provider] daily usage"
    window_short = "1d"         # used in the bench reason
    oauth_only = True           # False if API-key entries can read usage too

    def usage(self, entry):
        """Return (percent_used, resets_at_epoch[, detail]), or None.
        Several limits: return the most constraining one, e.g. (78.0, reset, "5h 0% · week 78%")."""

    def identity(self, entry):
        """Return the real account email/name, or None."""

    # Sign-in from the Accounts page (optional): the methods `hermes auth add <provider>` offers,
    # default first. "code" (paste the code shown after authorizing), "browser" (the provider sends
    # the browser back to Hermes) or "device" (enter a code on the provider's page).
    signin_methods = ("code",)

    # Wake (optional): start the account's short window with one tiny request.
    short_window_seconds = 5 * 3600
    wake_model = "my-small-model"   # "" when wake() picks one itself

    def wake(self, entry, model=None):
        """Send one request with a one-word answer through the account. Return the model used;
        raise ValueError with a short reason (rate-limited, 401, model not accepted) when it failed."""

    def models(self, entry):
        """(ids, "live") from the account's own model list, or (ids, "fallback") when only a built-in
        list is known; None when nothing can be read. Leave out models that would not start the
        short window. Listing must not use quota."""

    def default_model(self, ids=()):
        """The model a wake goes to when none is set; ids is the list above (default: wake_model)."""

    # usage() also sets self.last_window = (percent, reset_epoch, window_seconds) of the short window,
    # None when unknown: the core uses it to tell a window that is not running, and keeps it next to the
    # headline in the history so load, pace and the hour chart stay in short-window percent.
    # A weekly limit (optional): self.last_week = (percent, reset_epoch) of the account-wide week, and
    # self.last_models = ((name, percent, reset_epoch), ...) for limits on one model family ("Opus week").
    # Reset both at the start of usage(). The week shows in usage, who and the page, and raises the weekly
    # alert; the model limits are shown only. Return the fuller of the window and the week as the headline.


ADAPTERS = {a.name: a for a in (Anthropic(), OpenAICodex(), MyProvider())}
```

An adapter never stores, refreshes or exchanges a token. It reads `entry.access_token` to call the provider's API; when that token has expired, the core asks Hermes to refresh it (`CredentialPool.try_refresh_matching`) before it calls `usage`, `models` or `wake`, and Hermes saves the new pair. Logins come only from `hermes auth add`.

Implement only what the provider allows. Methods you leave out stay off: `has_usage`, `has_identity`, `has_web_signin`, `has_wake` and `has_models` are detected automatically.

| You implement | Unlocks |
|---|---|
| `usage` | `usage`, `report`, usage-based `balance`, the "every account above N%" alert |
| `last_week` / `last_models` set in `usage` | The weekly limit: the `week N%` tag on the page, `who`, the `Weekly limit` line of the daily summary and the weekly alert (`alert_week_above`), from `account-pool-limits.json` |
| `identity` | real-email column in `check`, verification in `add` and `relogin` |
| `signin_methods` | **Add account** and **Sign in again** on the Accounts page. The page's backend runs `hermes auth add <provider> --type oauth --label <email>` (`signin.py`) and relays the link and code it prints, so the provider needs an OAuth login in Hermes. `signin.py` recognises the link, the device page and the prompts by their text; a provider whose `hermes auth add` prints them differently needs a pattern there and a case in `tests/hermes_auth_add.py` |
| `wake` (with `last_window` set in `usage`) | `wake`, automatic wake in `balance`, **Wake** on the page. A window counts as not running when `reset` is `None` or past, or when it is at 0% with a full `window_seconds` left (how Codex reports an untouched window) |
| `models` (and `default_model` when the default depends on the list) | `wake models` and the model list in the Wake dialog; without it the dialog shows a text field |

When a request fails, set `self.last_error = self.explain(err, entry)` before returning `None`, and reset it to `""` at the start of `usage`. `explain()` turns the exception into the reason `usage` prints (`usage endpoint rate-limited, ...`, `sign-in rejected (401)`, `usage endpoint HTTP 500`, `usage endpoint unreachable (...)`). Rate-limited, unreachable and HTTP 5xx reasons count as temporary: the core then falls back to the last value the timer recorded.

## Rules

1. **Never print or log tokens.** `entry.access_token` only goes into the request header.
2. **Return `None` on any failure** (network error, unexpected JSON, 4xx). The core then skips the feature for that account instead of reordering the pool on bad data.
3. **Never refresh, store or cache a token.** Refresh tokens may be single use, and only Hermes may spend them: it refreshes through its pool and writes the new pair back at once. An adapter that refreshed by itself would sign the account out of Hermes.
4. **Send a real client `User-Agent`.** Python's default (`Python-urllib/3.x`) can be rate-limited much sooner than the provider's own clients. On Anthropic's usage endpoint the same token got HTTP 429 with the default and 200 with `claude-code/2.1.0` in the same second. Copy the headers Hermes itself uses for that endpoint when there is one (see `agent/account_usage.py` in Hermes).
5. **Use the standard library only** (`urllib`, `json`), or Hermes' own clients (the Anthropic wake uses Hermes' `build_anthropic_client`, so its headers and identity follow Hermes). Plugins run inside the Hermes venv; do not add dependencies.
6. **Undocumented endpoints are allowed, but say so** in a comment. `doctor` reports FAIL when `usage` stops answering.
7. **Keep requests few.** `balance` runs every 5 minutes for every account. Do not add extra calls per run, and never loop over the usage endpoint while testing: it rate-limits.
8. **A wake is a model request.** Keep it to one short answer, only for a window that is not running, and only when the user asked (`wake`, **Wake**, or `wake auto-on`).

## The Hermes Desktop page

The page and the command share one code base. `plugin_api.py` loads `__init__.py` and calls the same functions: the `_cmd_*` handlers for actions (their output is captured per thread with `_capture()`, so the page shows exactly what the command prints), and data functions such as `_report_data`, `_who_data` and `_relogin_target` for the views. When you add a command or change its output, keep the page in step.

Rules for the page:

1. **No tokens in responses, and none in the backend.** Return labels, ids, states and numbers. A sign-in in progress is a `hermes auth add` process (`signin.py`); `_FLOWS` keeps that process, the label and the link's `state`, never a verifier or a token.
2. **No provider request on a GET.** Views read files only (pool, park list, history, sessions). Buttons that call the provider go through a POST and a rate limit: `LIVE_MIN_GAP` for live usage, `NET_MIN_GAP` for balance, check and wake.
3. **One action at a time.** POST routes that change the pool run inside `_exclusive()`, which also points `HERMES_HOME` at the default root, so every profile sees the shared pool.
4. **The command stays in the default profile.** `setup` lists `account-pool` in every profile's `plugins.enabled`, because Hermes Desktop mounts the page's routes only for plugins enabled in the profile it runs. `setup` also links the plugin into each profile's `plugins/`, so the session tracker runs there. `register()` adds the tracker hook everywhere and returns before the command in a profile (`_in_profile()`); keep anything else you add to `register()` behind that check.
5. **Plain ESM in `plugin.js`.** Import only from `@hermes/plugin-sdk`, `react` and `react/jsx-runtime`, write elements with the file's `h()` (React's `createElement` imported as `rh`; never call `rh` yourself), and style with the desktop's `--ui-*` variables so themes keep working. An identifier that is not imported is a runtime `ReferenceError`; `tests/ui/run.mjs` catches it.
6. **Use the SDK's controls.** `Select`, `Switch`, `Input`, `Button` and `SegmentedControl` follow the theme. A native `<select>` opens a list that Chromium draws in system colors, white on a dark theme. Reach SDK exports that older Hermes versions lack through `import * as sdk`, with a fallback, so a missing export cannot stop the page from loading. Use `MTip` instead of `Tip` for labels with line breaks: the desktop's tooltip collapses them.
7. **Email masking happens in `h()`.** With masking on, `h()` masks emails in string children and in the props listed in `MASKED_PROPS` (`title`, `description`, `label`, `text`, ...), and `notify()` masks toasts. Data keeps the real labels, so actions still send the real target. A new component that shows text from another prop name needs that name in `MASKED_PROPS`. The rule is the same as `_mask_email()` in `__init__.py`; change both together.

To try a change in Hermes Desktop, copy the plugin to `~/.hermes/plugins/account-pool/`. Changes to `plugin.js` load with Ctrl+K, `Reload desktop plugins`; changes to `plugin_api.py` or `__init__.py` need a Hermes Desktop restart.

## Testing without touching your real pool

Create the sandbox **outside `~/.hermes`**. Hermes treats any `HERMES_HOME` under `~/.hermes` as part of your real install. When the sandbox has no accounts for a provider, it then falls back to *reading* `~/.hermes/auth.json`, and a `usage` or `balance` run could spend a real single-use refresh token and sign that account out. A sandbox elsewhere is a separate data root. Do not isolate by changing `HOME` either: Hermes then installs a fresh runtime of several hundred MB.

```bash
SB=$(mktemp -d -p "${XDG_CACHE_HOME:-$HOME/.cache}" hap-sandbox.XXXX)
mkdir -p "$SB/plugins"
cp ~/.hermes/config.yaml "$SB/"
cp -a plugins/account-pool "$SB/plugins/"
export HERMES_HOME=$SB          # first command prepares a runtime inside $SB (about a minute)
hermes plugins enable account-pool
hermes account anthropic list   # must show 0 accounts: proof the sandbox is isolated
hermes auth add my-provider --type api-key --api-key FAKE-1 --label key-one
hermes auth add my-provider --type api-key --api-key FAKE-2 --label key-two
hermes account my-provider list
hermes account my-provider park key-one --until +1m
hermes account my-provider balance --dry-run
hermes account my-provider doctor
unset HERMES_HOME; rm -rf "$SB"
```

Usage needs a real account, so test `usage` and `balance --dry-run` with one, a few times at most, and say in the pull request which account type you tested (for example Pro, Team, or API key).

The page has these tests, none needing a real account:

```bash
# backend: fake API-key accounts and page sign-ins, in a sandbox. The sign-ins run Hermes' own
# `hermes auth add` code with the provider calls replaced (tests/hermes_auth_add.py); no port is bound
SB=$(mktemp -d -p "${XDG_CACHE_HOME:-$HOME/.cache}" hap-sandbox.XXXX)
HERMES_HOME=$SB ~/.hermes/hermes-agent/venv/bin/python tests/api_sandbox.py
rm -rf "$SB"

# backend launched under a profile, as Hermes Desktop does (own sandbox)
SB=$(mktemp -d -p "${XDG_CACHE_HOME:-$HOME/.cache}" hap-sandbox.XXXX)
HERMES_HOME=$SB ~/.hermes/hermes-agent/venv/bin/python tests/profile_backend.py
rm -rf "$SB"

# token counting: the session tracker's hook, report, page backend (own sandbox)
SB=$(mktemp -d -p "${XDG_CACHE_HOME:-$HOME/.cache}" hap-sandbox.XXXX)
HERMES_HOME=$SB ~/.hermes/hermes-agent/venv/bin/python tests/tokens_sandbox.py
rm -rf "$SB"

# tokens per bot and model, prices, chart, daily summary, schedules (own sandbox; nothing is sent)
SB=$(mktemp -d -p "${XDG_CACHE_HOME:-$HOME/.cache}" hap-sandbox.XXXX)
HERMES_HOME=$SB ~/.hermes/hermes-agent/venv/bin/python tests/features_sandbox.py
rm -rf "$SB"

# session tracking check, sessions, bot alerts, activity log, forecast (own sandbox; nothing is sent)
SB=$(mktemp -d -p "${XDG_CACHE_HOME:-$HOME/.cache}" hap-sandbox.XXXX)
HERMES_HOME=$SB ~/.hermes/hermes-agent/venv/bin/python tests/insights_sandbox.py
rm -rf "$SB"

# setup (links, the update from 3.x), setup --undo and the refusals without a terminal (own sandbox;
# systemctl and `hermes plugins remove` are replaced by recorders, the units go to $SB/xdg)
SB=$(mktemp -d -p "${XDG_CACHE_HOME:-$HOME/.cache}" hap-sandbox.XXXX)
HERMES_HOME=$SB ~/.hermes/hermes-agent/venv/bin/python tests/setup_sandbox.py
rm -rf "$SB"

# openai-codex: identity, check, usage, park/unpark in Hermes' pool, the parked-token refresh
# through Hermes, balance, doctor,
# `all balance` over two providers and the daily summary of an idle provider
# (own sandbox; fake ChatGPT tokens and a fake usage endpoint, nothing reaches OpenAI)
SB=$(mktemp -d -p "${XDG_CACHE_HOME:-$HOME/.cache}" hap-sandbox.XXXX)
HERMES_HOME=$SB ~/.hermes/hermes-agent/venv/bin/python tests/codex_sandbox.py
rm -rf "$SB"

# wake (both providers, automatic wake in balance, the model list, the routes) and email masking
# (own sandbox; fake usage, a fake Hermes Anthropic client and a fake Codex endpoint, nothing is sent)
SB=$(mktemp -d -p "${XDG_CACHE_HOME:-$HOME/.cache}" hap-sandbox.XXXX)
HERMES_HOME=$SB ~/.hermes/hermes-agent/venv/bin/python tests/wake_privacy_sandbox.py
rm -rf "$SB"

# parked accounts: the move from the 3.x park file, the timer reads them, the history marks them,
# the pool's numbers leave them out, Hermes' early release is parked again
SB=$(mktemp -d -p "${XDG_CACHE_HOME:-$HOME/.cache}" hap-sandbox.XXXX)
HERMES_HOME=$SB ~/.hermes/hermes-agent/venv/bin/python tests/parked_usage_sandbox.py
rm -rf "$SB"

# weekly limits: the Anthropic answer with and without a week, the headline, bench, the limits file,
# the weekly alert, who, the summary, the page; load, pace and chart stay in 5-hour-window percent
SB=$(mktemp -d -p "${XDG_CACHE_HOME:-$HOME/.cache}" hap-sandbox.XXXX)
HERMES_HOME=$SB ~/.hermes/hermes-agent/venv/bin/python tests/weekly_sandbox.py
rm -rf "$SB"

# the Windows code: Task Scheduler task, balance.cmd/.vbs, notifications, junctions, doctor
# (own sandbox; a stand-in Task Scheduler, so it runs on Linux too)
SB=$(mktemp -d -p "${XDG_CACHE_HOME:-$HOME/.cache}" hap-sandbox.XXXX)
HERMES_HOME=$SB ~/.hermes/hermes-agent/venv/bin/python tests/windows_sandbox.py
rm -rf "$SB"

# the page in jsdom, every tab, dialog and button, answered from tests/ui/fixtures.json
node tests/ui/run.mjs
```

All sandbox tests in one go, each in its own sandbox, on any system:

```bash
~/.hermes/hermes-agent/venv/bin/python tests/run_all.py                 # Linux and macOS
& "$env:LOCALAPPDATA\hermes\hermes-agent\venv\Scripts\python.exe" tests\run_all.py   # Windows, PowerShell
```

On Windows, `$env:HAP_REAL_WINDOWS = "1"` before `tests\run_all.py windows_sandbox` uses the real Task Scheduler: it registers the task **Hermes Account Balance** for the sandbox, waits for its first run and deletes it again. Do that only when you have no real timer installed, because the task name is the same.

`tests/ui/run.mjs` borrows React, jsdom and Testing Library from the `node_modules` of your Hermes Agent checkout (`~/.hermes/hermes-agent`, or set `HERMES_AGENT_DIR`). All of them print one line per check and exit 1 on a failure.

Windows-specific code must keep working when tested on Linux: route every Windows tool through `winsys.run()` (or a function the test can replace), check `WINDOWS` rather than `os.name` in the core, and read and write text files with `encoding="utf-8"`, because Windows' default encoding is the local code page.

Testing `install.sh`, `setup --timer` or `uninstall.sh` in a sandbox needs care: `HERMES_HOME` isolates the plugins and configs, but systemd user services do not follow it. Set `XDG_CONFIG_HOME=$SB/xdg` so the unit files go into the sandbox, and run `install.sh --no-timer` and `uninstall.sh` only as a copy without its `systemctl` lines, or they start, stop or disable your real timer. Do not run `hermes plugins enable` or `hermes account ... add` in an empty `HERMES_HOME`: Hermes' first-run bootstrap waits there. Copy a `config.yaml` in first, as `tests/setup_sandbox.py` does.

Screenshots for `docs/screenshots/` come from a second Hermes Desktop with its own `HERMES_HOME`, profile directory and debugging port, showing the fixtures through `tests/ui/fixture_api.py`. The steps are at the top of `tests/ui/screenshots.mjs`. Never take them from your own Hermes: they would show your accounts.

A quick static check before committing:

```bash
~/.hermes/hermes-agent/venv/bin/python -m py_compile plugins/account-pool/*.py plugins/account-pool/dashboard/*.py
node --input-type=module --check < plugins/account-pool/desktop/plugin.js
python3 -m pyflakes plugins/        # if pyflakes is installed
```

## Documentation

- `README.md` is the English reference. Update it for every user-visible change.
- `docs/hermes-account-pool.pdf` is the Indonesian guide. Edit `docs/make_doc.py`, then regenerate it (needs `reportlab` and the DejaVu fonts, `fonts-dejavu-core` on Debian and Ubuntu):

  ```bash
  python3 docs/make_doc.py      # writes docs/hermes-account-pool.pdf
  ```

- Example output in the docs is based on real runs, with accounts renamed to `alice@example.com`, `bob@example.com` and so on.

## Pull request checklist

- [ ] Version bumped in `plugins/account-pool/plugin.yaml` and in `docs/make_doc.py`, with an entry in `CHANGELOG.md`.
- [ ] README and the PDF updated for user-visible changes.
- [ ] Tested in a sandbox outside `~/.hermes`; real-account tests named in the description.
- [ ] For changes to the page or its backend: `tests/api_sandbox.py` and `tests/ui/run.mjs` pass, and the page was checked in Hermes Desktop. Visible changes: new screenshots with `tests/ui/screenshots.mjs`.
- [ ] Commands that ask (`[y/N]`) or read input still stop at once without a terminal (catalog rule 12); `tests/setup_sandbox.py` checks it.
- [ ] No real emails, tokens, hostnames or home paths in code, docs or the PDF (`git grep -nI '@' -- ':!*.pdf'` is a good start).
- [ ] No state files: `.gitignore` excludes `*.json`, `*.jsonl` and `.env` (except the page's `manifest.json` and the UI test fixtures); keep it that way.
