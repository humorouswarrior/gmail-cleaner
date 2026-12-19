"""The autopilot: systemd user units written to a temporary folder with a recording runner (never the real
system), and one run against the fake Gmail server."""

import json
import subprocess
import time

import pytest

from gmail_cleaner import automation, cli, core, fake, organize
from tests.test_engine import env, template  # noqa: F401  (fixtures)

LINUX = {"platform": "linux", "which": lambda name: "/usr/bin/" + name}


class Runner:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def __call__(self, cmd):
        self.calls.append(cmd)
        if self.fail:
            raise subprocess.CalledProcessError(1, cmd, stderr="Failed to connect to bus")


@pytest.fixture
def units(tmp_path):
    return str(tmp_path / "systemd" / "user")


def test_enable_writes_the_units_and_starts_the_timer(units):
    run = Runner()
    st = automation.enable("daily", "7:30", "You@Example.com", directory=units, runner=run, python="/opt/py env/bin/python", **LINUX)
    service = open(f"{units}/gmail-cleaner-autopilot.service").read()
    timer = open(f"{units}/gmail-cleaner-autopilot.timer").read()
    assert 'ExecStart="/opt/py env/bin/python" -m gmail_cleaner --account you@example.com autopilot\n' in service
    assert "Type=oneshot" in service
    assert "OnCalendar=*-*-* 07:30:00" in timer and "Persistent=true" in timer and "WantedBy=timers.target" in timer
    assert run.calls == [["systemctl", "--user", "daemon-reload"], ["systemctl", "--user", "enable", "--now", "gmail-cleaner-autopilot.timer"]]
    assert st["enabled"] and st["schedule"] == "daily 07:30" and st["account"] == "you@example.com" and st["unit"] == automation.TIMER


def test_weekly_and_tasks(units):
    automation.enable(
        "weekly", "21:05", "you@example.com", tasks=("retention",), directory=units, runner=Runner(), python="/usr/bin/python3", **LINUX
    )
    assert "OnCalendar=Mon *-*-* 21:05:00" in open(f"{units}/gmail-cleaner-autopilot.timer").read()
    assert "autopilot --tasks retention" in open(f"{units}/gmail-cleaner-autopilot.service").read()
    assert automation.status(directory=units, **LINUX)["schedule"] == "weekly (Mondays) 21:05"


def test_disable_stops_and_removes(units):
    automation.enable(account="you@example.com", directory=units, runner=Runner(), **LINUX)
    run = Runner()
    st = automation.disable(directory=units, runner=run, **LINUX)
    assert run.calls == [["systemctl", "--user", "disable", "--now", "gmail-cleaner-autopilot.timer"], ["systemctl", "--user", "daemon-reload"]]
    assert not st["enabled"] and st["schedule"] is None
    import os

    assert not os.listdir(units)


@pytest.mark.parametrize(
    "kw,msg",
    [
        ({"schedule": "monthly"}, "schedule"),
        ({"time": "25:00"}, "HH:MM"),
        ({"tasks": ("sync", "explode")}, "tasks"),
        ({"account": "not-an-email"}, "sign in"),
    ],
)
def test_enable_checks_its_input(units, kw, msg):
    args = {"account": "you@example.com", **kw}
    with pytest.raises(automation.AutomationError, match=msg):
        automation.enable(directory=units, runner=Runner(), **args, **LINUX)


def test_systemd_failure_is_reported(units):
    with pytest.raises(automation.AutomationError, match="Failed to connect to bus"):
        automation.enable(account="you@example.com", directory=units, runner=Runner(fail=True), **LINUX)


def test_unsupported_systems(units):
    st = automation.status(directory=units, platform="darwin")
    assert not st["supported"] and not st["enabled"] and "Linux" in st["reason"]
    with pytest.raises(automation.AutomationError, match="Linux"):
        automation.enable(account="you@example.com", directory=units, runner=Runner(), platform="win32")
    with pytest.raises(automation.AutomationError, match="systemctl"):
        automation.enable(account="you@example.com", directory=units, runner=Runner(), platform="linux", which=lambda n: None)


def test_run_syncs_and_runs_retention(env, units):  # noqa: F811
    mb, g, store = env
    organize.add_rule(g, store, "sender", "deals@megastore.com", "Shopping", retention_days=30, retention_action="trash")
    new = mb.add("deals@megastore.com", "Flash sale", name="MegaStore")  # arrives after the last sync
    acct = core.Account(g, store, fake.ME)
    r = automation.run(acct=acct)
    assert r["ok"] and r["sync"]["added"] >= 1 and new in store.known_ids()
    ret = r["retention"][0]
    assert ret["folder"] == "Shopping" and ret["action"] == "trash" and ret["count"] > 0 and ret["action_id"]
    trashed = [m for m in mb.messages.values() if m["id"] != new and "TRASH" in m["labelIds"]]
    assert len(trashed) >= ret["count"]
    assert all(m["internalDate"] and int(m["internalDate"]) // 1000 < time.time() - 30 * 86400 for m in trashed)
    assert json.loads(store.get_meta("autopilot_last"))["summary"] == r["summary"] and "trashed" in r["summary"]
    assert store.actions(1)[0]["kind"] == "autopilot"
    st = automation.status(store, directory=units, **LINUX)
    assert st["last_run"] == r["at"] and st["last_result"]["ok"]


def test_run_records_errors_and_keeps_going(env):  # noqa: F811
    mb, g, store = env

    class Broken:
        def __getattr__(self, name):
            raise RuntimeError("network down")

    acct = core.Account(Broken(), store, fake.ME)
    r = automation.run(acct=acct)
    assert not r["ok"] and any(e.startswith("sync:") for e in r["errors"]) and any(e.startswith("retention:") for e in r["errors"])
    assert store.actions(1)[0]["kind"] == "autopilot"


def test_cli(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "DEMO_DIR", str(tmp_path / "demo"))
    monkeypatch.setattr(cli, "_DEMO", {})
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    run = Runner()
    monkeypatch.setattr(automation, "_run", run)
    monkeypatch.setattr(automation.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(automation.sys, "platform", "linux")
    try:
        assert cli.main(["--demo", "autopilot", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["ok"]
        assert cli.main(["--demo", "autopilot", "--tasks", "explode"]) == 1
        capsys.readouterr()
        assert cli.main(["--demo", "automation", "on"]) == 1  # not for the demo
        assert cli.main(["--account", "you@example.com", "automation", "on", "--time", "06:15"]) == 0
        assert "daily 06:15" in capsys.readouterr().out
        assert (tmp_path / "xdg" / "systemd" / "user" / "gmail-cleaner-autopilot.timer").exists()
        assert cli.main(["--account", "you@example.com", "automation", "status", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["enabled"]
        assert cli.main(["automation", "off"]) == 0
        assert not (tmp_path / "xdg" / "systemd" / "user" / "gmail-cleaner-autopilot.timer").exists()
        assert [c[2] for c in run.calls] == ["daemon-reload", "enable", "disable", "daemon-reload"]
    finally:
        if "server" in cli._DEMO:
            cli._DEMO["server"].shutdown()
            cli._DEMO["server"].server_close()
