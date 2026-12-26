"""Whether Sunshine and Moonlight run is asked for this user alone."""

import os
import subprocess

import pytest

from big_remote_play.utils.system_check import SystemCheck


def test_only_the_version_is_taken_from_the_log_sunshine_prints(monkeypatch) -> None:
    log = "[2026-12-26 01:26:26.134] [0x7f] [info] [misc] drop_elevated_privileges succeeded\n[2026-12-26 01:26:26.180]: Info: Sunshine version: 2026.914.1 commit: 63d35f\n"
    monkeypatch.setattr(SystemCheck, "has_sunshine", lambda _self: True)
    monkeypatch.setattr(subprocess, "run", lambda argv, **_kwargs: subprocess.CompletedProcess(argv, 0, log, ""))
    assert SystemCheck().check_sunshine_runtime() == (True, "2026.914.1")


@pytest.mark.parametrize("owner,running", [(os.getuid(), True), (os.getuid() + 1, False)])
def test_only_this_users_programs_count(monkeypatch, owner, running) -> None:
    def run(argv, **_kwargs):
        if argv[0] == "ps":
            return subprocess.CompletedProcess(argv, 0, "S\n", "")
        users = [argv[index + 1] for index, option in enumerate(argv) if option == "-u"]
        found = not users or str(owner) in users
        return subprocess.CompletedProcess(argv, 0 if found else 1, "4242\n" if found else "", "")

    monkeypatch.setattr(subprocess, "run", run)
    check = SystemCheck()
    assert check.is_sunshine_running() is running
    assert check.is_moonlight_running() is running
