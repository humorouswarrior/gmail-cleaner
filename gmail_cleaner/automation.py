"""Autopilot: keep the mailbox tidy on a schedule, optional and off by default.

When it's on, a systemd user timer runs `gmail-cleaner --account EMAIL autopilot` once a day (or week, or hour):
an incremental sync, then the retention rules (archive or trash a folder's old mail, as each rule says). Your
Gmail filters already file new mail as it arrives; the autopilot does the part filters can't. Persistent=true
means a run missed while the computer was off happens at the next start.

Linux with systemd only. The unit files live in ~/.config/systemd/user (gmail-cleaner-autopilot.service and
.timer). Every path and the command runner can be passed in, so the tests never touch the real system.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time

UNIT = "gmail-cleaner-autopilot"
SERVICE = UNIT + ".service"
TIMER = UNIT + ".timer"
SCHEDULES = ("daily", "weekly", "hourly")
TASKS = ("sync", "retention")
META = "autopilot_last"
EMAIL = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
TIME = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


class AutomationError(Exception):
    pass


def unit_dir() -> str:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "systemd", "user")


def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=60)


def supported(platform: str | None = None, which=None) -> tuple[bool, str]:
    """(supported, why not)."""
    which = which or shutil.which
    if not (platform or sys.platform).startswith("linux"):
        return False, "the autopilot needs Linux with systemd (on other systems, schedule `gmail-cleaner autopilot` yourself)"
    if not which("systemctl"):
        return False, "the autopilot needs systemd (systemctl wasn't found)"
    return True, ""


def _q(arg: str) -> str:
    """One ExecStart argument, quoted for systemd when needed."""
    if re.search(r'[\s"\'\\$%;]', arg):
        return '"' + arg.replace("\\", "\\\\").replace('"', '\\"').replace("$", "$$").replace("%", "%%") + '"'
    return arg


def command(account: str, tasks=TASKS, python: str | None = None) -> list[str]:
    cmd = [python or sys.executable, "-m", "gmail_cleaner", "--account", account, "autopilot"]
    if tuple(tasks) != TASKS:
        cmd += ["--tasks", ",".join(tasks)]
    return cmd


def on_calendar(schedule: str, at: str) -> str:
    h, m = (int(x) for x in at.split(":"))
    if schedule == "hourly":
        return "*-*-* *:00:00"
    if schedule == "weekly":
        return f"Mon *-*-* {h:02d}:{m:02d}:00"
    return f"*-*-* {h:02d}:{m:02d}:00"


def describe(schedule: str, at: str) -> str:
    return "hourly" if schedule == "hourly" else f"{schedule} {at}" if schedule == "daily" else f"weekly (Mondays) {at}"


def service_text(account: str, tasks=TASKS, python: str | None = None) -> str:
    env = "".join(
        f"Environment={_q(k + '=' + os.environ[k])}\n" for k in ("GMAIL_CLEANER_CONFIG", "GMAIL_CLEANER_DATA") if os.environ.get(k)
    )  # the same sign-in and cache folders as the app that turned it on
    return (
        "[Unit]\n"
        "Description=gmail-cleaner autopilot: sync, then run the retention rules\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"ExecStart={' '.join(_q(a) for a in command(account, tasks, python))}\n"
        f"{env}"
        "Nice=10\n"
        "TimeoutStartSec=1h\n"
    )


def timer_text(schedule: str, at: str) -> str:
    return (
        f"# schedule: {schedule} {at}\n"
        "[Unit]\n"
        "Description=Run the gmail-cleaner autopilot on a schedule\n\n"
        "[Timer]\n"
        f"OnCalendar={on_calendar(schedule, at)}\n"
        "Persistent=true\n"
        "RandomizedDelaySec=5min\n\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )


def _read(path: str) -> str:
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return ""


def last(store) -> dict | None:
    """The last autopilot result (store meta "autopilot_last"), or None."""
    if store is None:
        return None
    try:
        return json.loads(store.get_meta(META) or "null")
    except ValueError:
        return None


def status(store=None, *, directory: str | None = None, platform: str | None = None, which=None) -> dict:
    """{supported, reason, enabled, schedule ("daily 07:30"), account, last_run, last_result, unit}"""
    ok, why = supported(platform, which)
    d = directory or unit_dir()
    timer, service = _read(os.path.join(d, TIMER)), _read(os.path.join(d, SERVICE))
    m = re.search(r"^# schedule: (\w+) (\S+)$", timer, re.M)
    acct = re.search(r"--account (\S+)", service)
    res = last(store)
    return {
        "supported": ok,
        "reason": why or None,
        "enabled": bool(ok and timer and service),
        "schedule": describe(m.group(1), m.group(2)) if m else None,
        "account": acct.group(1).strip('"') if acct else None,
        "last_run": res.get("at") if res else None,
        "last_result": res,
        "unit": TIMER,
    }


def enable(
    schedule: str = "daily",
    time: str = "07:30",
    account: str | None = None,
    tasks=TASKS,
    *,
    directory: str | None = None,
    runner=None,
    python: str | None = None,
    platform: str | None = None,
    which=None,
) -> dict:
    """Write the service and timer, then `systemctl --user daemon-reload` and `enable --now` the timer."""
    runner = runner or _run
    ok, why = supported(platform, which)
    if not ok:
        raise AutomationError(why)
    if schedule not in SCHEDULES:
        raise AutomationError(f"the schedule is one of: {', '.join(SCHEDULES)}")
    m = TIME.match((time or "").strip())
    if not m:
        raise AutomationError("the time is HH:MM, e.g. 07:30")
    at = f"{int(m.group(1)):02d}:{m.group(2)}"
    tasks = tuple(tasks)
    if not tasks or set(tasks) - set(TASKS):
        raise AutomationError(f"the tasks are some of: {', '.join(TASKS)}")
    if account is None:
        from . import auth

        account = auth.current_email()
    if not account or not EMAIL.match(account):
        raise AutomationError("sign in first: the autopilot runs for one signed-in account")
    d = directory or unit_dir()
    os.makedirs(d, exist_ok=True)
    for name, text in ((SERVICE, service_text(account.lower(), tasks, python)), (TIMER, timer_text(schedule, at))):
        tmp = os.path.join(d, name + ".tmp")
        with open(tmp, "w") as f:
            f.write(text)
        os.replace(tmp, os.path.join(d, name))
    try:
        runner(["systemctl", "--user", "daemon-reload"])
        runner(["systemctl", "--user", "enable", "--now", TIMER])
    except (OSError, subprocess.SubprocessError) as e:
        detail = getattr(e, "stderr", "") or str(e)
        raise AutomationError(f"systemd refused the timer: {detail.strip()[:200]}") from e
    return status(directory=d, platform=platform, which=which)


def disable(*, directory: str | None = None, runner=None, platform: str | None = None, which=None) -> dict:
    """Stop and disable the timer and remove both unit files."""
    runner = runner or _run
    d = directory or unit_dir()
    ok, _ = supported(platform, which)
    if ok:
        try:
            runner(["systemctl", "--user", "disable", "--now", TIMER])
        except (OSError, subprocess.SubprocessError):
            pass  # already stopped, or never enabled
    for name in (TIMER, SERVICE):
        try:
            os.remove(os.path.join(d, name))
        except FileNotFoundError:
            pass
    if ok:
        try:
            runner(["systemctl", "--user", "daemon-reload"])
        except (OSError, subprocess.SubprocessError):
            pass
    return status(directory=d, platform=platform, which=which)


def run(account: str | None = None, *, acct=None, tasks=TASKS, progress=None) -> dict:
    """One autopilot pass: an incremental sync, then the retention rules (for real, not a dry run).
    The result goes to store meta "autopilot_last" and to History as an "autopilot" action."""
    from . import core, organize, sync

    if acct is None:
        acct = core.open_account(account, interactive=False)
    g, store = acct.gmail, acct.store
    t0 = _now()
    res: dict = {"at": t0, "account": acct.me, "tasks": list(tasks), "ok": True, "errors": []}
    if "sync" in tasks:
        try:
            res["sync"] = sync.sync(g, store, progress=progress)
        except Exception as e:  # keep going: retention works on what's cached
            res["errors"].append(f"sync: {e}")
    if "retention" in tasks:
        try:
            ret = organize.run_retention(g, store, dry_run=False)
            res["retention"] = [
                {k: r[k] for k in ("folder", "action", "older_than_days", "count") if k in r} | {"action_id": r.get("action_id")} for r in ret
            ]
        except Exception as e:
            res["errors"].append(f"retention: {e}")
    res["ok"] = not res["errors"]
    res["seconds"] = round(_now() - t0, 1)
    res["summary"] = summary(res)
    store.set_meta(META, json.dumps(res))
    store.log_action("autopilot", acct.me, "autopilot: " + res["summary"], [], None, meta={k: v for k, v in res.items() if k != "summary"})
    return res


def _now() -> float:
    return time.time()


def summary(res: dict) -> str:
    bits = []
    s = res.get("sync")
    if s is not None:
        new = s.get("added", s.get("fetched", 0))
        bits.append(f"synced ({new} new)")
    for r in res.get("retention") or []:
        if r.get("count"):
            verb = "archived" if r["action"] == "archive" else "trashed"
            bits.append(f"{verb} {r['count']} in {r['folder']}")
    if "retention" in res and not any(r.get("count") for r in res["retention"]):
        bits.append("no old mail to tidy")
    bits += res.get("errors") or []
    return "; ".join(bits) or "nothing to do"
