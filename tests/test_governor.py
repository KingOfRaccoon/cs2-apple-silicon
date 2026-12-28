"""Tests for `cs2kit governor` (build, install, status, stop)."""
from __future__ import annotations

import json
import os
import shutil
import stat
import sys
from pathlib import Path

import pytest

from cs2kit import cli, governor
from cs2kit.util import EXIT_FAIL, EXIT_OK


def test_governor_status_not_installed(tmp_path, monkeypatch, capsys):
    dest = tmp_path / "cs2_governor"
    monkeypatch.setenv("CS2KIT_GOVERNOR", str(dest))
    monkeypatch.setattr(governor, "running_pids", lambda: [])
    rc = cli.main(["governor", "status", "--json"])
    assert rc == EXIT_OK
    data = json.loads(capsys.readouterr().out)
    assert data["installed"] is False
    assert data["running"] is False
    assert data["pids"] == []
    assert Path(data["binary"]) == dest


def test_governor_parent_json_flag_preserved_for_subcommand(tmp_path, monkeypatch, capsys):
    dest = tmp_path / "cs2_governor"
    monkeypatch.setenv("CS2KIT_GOVERNOR", str(dest))
    monkeypatch.setattr(governor, "running_pids", lambda: [])
    rc = cli.main(["governor", "--json", "status"])
    assert rc == EXIT_OK
    data = json.loads(capsys.readouterr().out)
    assert Path(data["binary"]) == dest


def test_governor_empty_env_disables_default_and_blocks_install_without_dest(monkeypatch, capsys):
    monkeypatch.setenv("CS2KIT_GOVERNOR", "")
    monkeypatch.setattr(governor, "running_pids", lambda: [])
    rc = cli.main(["governor", "status", "--json"])
    assert rc == EXIT_OK
    data = json.loads(capsys.readouterr().out)
    assert data["binary"] is None
    assert data["installed"] is False

    monkeypatch.setattr(governor, "which", lambda name: "/usr/bin/clang" if name == "clang" else None)
    rc_install = cli.main(["governor", "install", "--json"])
    assert rc_install == EXIT_FAIL
    err = json.loads(capsys.readouterr().out)
    assert err["ok"] is False
    assert "CS2KIT_GOVERNOR" in err["detail"]


def test_governor_install_rejects_missing_source(tmp_path, capsys):
    rc = cli.main([
        "governor", "install",
        "--source", str(tmp_path / "missing.c"),
        "--dest", str(tmp_path / "cs2_governor"),
        "--json",
    ])
    assert rc == EXIT_FAIL
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] is False
    assert "source" in data["detail"].lower()


def test_governor_install_rejects_missing_clang(tmp_path, monkeypatch, capsys):
    src = tmp_path / "cs2_governor.c"
    src.write_text("int main(void) { return 0; }\n", encoding="utf-8")
    monkeypatch.setattr(governor, "which", lambda name: None)
    rc = cli.main([
        "governor", "install",
        "--source", str(src),
        "--dest", str(tmp_path / "cs2_governor"),
        "--json",
    ])
    assert rc == EXIT_FAIL
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] is False
    assert "clang" in data["detail"].lower()


def test_governor_install_refuses_symlink_destination(tmp_path, monkeypatch, capsys):
    src = tmp_path / "cs2_governor.c"
    src.write_text("int main(void) { return 0; }\n", encoding="utf-8")
    outside = tmp_path / "retained"
    outside.write_text("keep", encoding="utf-8")
    dest = tmp_path / "cs2_governor"
    dest.symlink_to(outside)
    monkeypatch.setattr(governor, "which", lambda name: "/usr/bin/clang" if name == "clang" else None)
    rc = cli.main(["governor", "install", "--source", str(src), "--dest", str(dest), "--json"])
    assert rc == EXIT_FAIL
    assert outside.read_text(encoding="utf-8") == "keep"


def test_governor_install_cleans_temp_file_on_compile_failure(tmp_path, monkeypatch, capsys):
    src = tmp_path / "cs2_governor.c"
    src.write_text("bad c\n", encoding="utf-8")
    dest = tmp_path / "bin" / "cs2_governor"
    monkeypatch.setattr(governor, "which", lambda name: "/usr/bin/clang" if name == "clang" else None)
    monkeypatch.setattr(governor, "run", lambda cmd, timeout=120: governor.Proc(1, "", "syntax error"))
    rc = cli.main(["governor", "install", "--source", str(src), "--dest", str(dest), "--json"])
    assert rc == EXIT_FAIL
    assert not dest.exists()
    assert list(dest.parent.iterdir()) == []


def test_governor_install_compiles_atomically_with_expected_flags(tmp_path, monkeypatch, capsys):
    src = tmp_path / "cs2_governor.c"
    src.write_text("int main(void) { return 0; }\n", encoding="utf-8")
    dest = tmp_path / "bin" / "cs2_governor"
    calls = []

    def fake_run(cmd, timeout=120):
        calls.append(cmd)
        out_idx = cmd.index("-o") + 1
        out_path = Path(cmd[out_idx])
        assert out_path != dest
        assert out_path.parent == dest.parent
        out_path.write_bytes(b"#!/bin/sh\nexit 0\n")
        return governor.Proc(0, "", "")

    monkeypatch.setattr(governor, "which", lambda name: "/usr/bin/clang" if name == "clang" else None)
    monkeypatch.setattr(governor, "run", fake_run)
    monkeypatch.setattr(governor, "running_pids", lambda: [])

    rc = cli.main([
        "governor", "install",
        "--source", str(src),
        "--dest", str(dest),
        "--json",
    ])
    assert rc == EXIT_OK
    data = json.loads(capsys.readouterr().out)
    assert data["installed"] is True
    assert Path(data["binary"]) == dest
    assert dest.is_file()
    assert bool(dest.stat().st_mode & stat.S_IXUSR)
    assert calls and calls[0][0] == "/usr/bin/clang"
    assert "-O2" in calls[0]
    assert "CoreAudio" in calls[0]
    assert "CoreFoundation" in calls[0]
    assert [p.name for p in dest.parent.iterdir()] == ["cs2_governor"]


def test_governor_install_start_waits_for_old_daemon_exit_before_spawning(tmp_path, monkeypatch, capsys):
    src = tmp_path / "cs2_governor.c"
    src.write_text("int main(void) { return 0; }\n", encoding="utf-8")
    dest = tmp_path / "cs2_governor"
    state = {"alive": {4242: 2}, "spawned": None}

    def fake_run(cmd, timeout=120):
        out_path = Path(cmd[cmd.index("-o") + 1])
        out_path.write_bytes(b"#!/bin/sh\nexit 0\n")
        return governor.Proc(0, "", "")

    def fake_pids():
        if state["spawned"] is not None:
            return [state["spawned"]]
        return [pid for pid, ticks in state["alive"].items() if ticks > 0]

    def fake_kill(pid, sig):
        if sig == 0:
            if state["alive"].get(pid, 0) <= 0:
                raise ProcessLookupError
            state["alive"][pid] -= 1
            return
        state["alive"][pid] = min(state["alive"].get(pid, 0), 1)

    class FakeProc:
        pid = 9999
        def poll(self):
            return None

    def fake_popen(cmd, **kw):
        assert state["alive"][4242] == 0, "spawned new daemon before old pid exited"
        state["spawned"] = FakeProc.pid
        return FakeProc()

    monkeypatch.setattr(governor, "which", lambda name: "/usr/bin/clang" if name == "clang" else None)
    monkeypatch.setattr(governor, "run", fake_run)
    monkeypatch.setattr(governor, "running_pids", fake_pids)
    monkeypatch.setattr(governor.os, "kill", fake_kill)
    monkeypatch.setattr(governor.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(governor.time, "sleep", lambda _: None)

    rc = cli.main(["governor", "install", "--source", str(src), "--dest", str(dest), "--start", "--json"])
    assert rc == EXIT_OK
    data = json.loads(capsys.readouterr().out)
    assert data["started_pid"] == 9999
    assert data["pids"] == [9999]


def test_governor_running_pids_scopes_to_uid_and_surfaces_pgrep_error(monkeypatch):
    seen = []

    def fake_run(cmd, timeout=5):
        seen.append(cmd)
        return governor.Proc(0, "101\n102\n", "")

    monkeypatch.setattr(governor, "run", fake_run)
    assert governor.running_pids() == [101, 102]
    assert seen[0] == ["pgrep", "-u", str(os.getuid()), "-x", "cs2_governor"]

    monkeypatch.setattr(governor, "run", lambda cmd, timeout=5: governor.Proc(127, "", "not found"))
    with pytest.raises(governor.GovernorError):
        governor.running_pids()


def test_governor_stop_signals_running_pids(monkeypatch, capsys):
    sent = []
    monkeypatch.setattr(governor, "running_pids", lambda: [4242, 4243])
    monkeypatch.setattr(governor.os, "kill", lambda pid, sig: sent.append((pid, sig)))
    monkeypatch.setattr(governor, "_pid_alive", lambda pid: False)
    rc = cli.main(["governor", "stop", "--json"])
    assert rc == EXIT_OK
    data = json.loads(capsys.readouterr().out)
    assert data["stopped"] == [4242, 4243]
    assert [pid for pid, _ in sent] == [4242, 4243]


@pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("clang"),
                    reason="requires macOS clang")
def test_governor_real_source_compiles_on_macos(tmp_path):
    dest = tmp_path / "cs2_governor"
    result = governor.install(dest=str(dest), start=False)
    assert result["installed"] is True
    assert dest.is_file()
    assert os.access(dest, os.X_OK)
