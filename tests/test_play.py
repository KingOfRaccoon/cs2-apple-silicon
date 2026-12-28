
"""`cs2kit play` is what the launcher app runs, so its refusals are the app's UX."""
import argparse
import json

import pytest

from cs2kit import integrity, play, probe
from cs2kit.util import EXIT_INTEGRITY, EXIT_NOT_READY, EXIT_OK, PASS


def args(**kw):
    base = {"prefix": None, "profile": None, "print_only": True, "force": False,
            "direct": False, "detach": False, "gui": False,
            "start_steam_anyway": False, "steam_only": False, "json": False, "extra": []}
    base.update(kw)
    return argparse.Namespace(**base)


def make_bottle(sandbox, with_steam=True):
    (sandbox.prefix / "system.reg").write_text("WINE REGISTRY")
    if with_steam:
        steam = sandbox.prefix / "drive_c" / "Program Files (x86)" / "Steam"
        steam.mkdir(parents=True, exist_ok=True)
        (steam / "Steam.exe").write_bytes(b"MZ")


def test_diagnose_names_the_next_action_at_every_stage(sandbox, monkeypatch):
    monkeypatch.setattr(play, "steam_running", lambda *a: True)
    assert "cs2kit setup" in play.diagnose(sandbox.prefix)          # no bottle

    make_bottle(sandbox, with_steam=False)
    assert "Steam client is not installed" in play.diagnose(sandbox.prefix)

    make_bottle(sandbox)
    msg = play.diagnose(sandbox.prefix)
    assert "not installed in the bottle" in msg and "install CS2" in msg


def test_a_healthy_bottle_diagnoses_clean(sandbox, cs2_tree, monkeypatch):
    make_bottle(sandbox)
    assert play.diagnose(sandbox.prefix) is None


def test_play_refuses_a_modified_game(sandbox, cs2_tree, monkeypatch, capsys):
    make_bottle(sandbox)
    integrity.create_baseline()
    (cs2_tree / "client.dll").write_bytes(b"MZ-tampered")
    assert play.cmd_play(args(json=True)) == EXIT_INTEGRITY
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False and "Verify integrity" in payload["detail"]


def test_play_without_a_game_explains_instead_of_crashing(sandbox, monkeypatch, capsys):
    make_bottle(sandbox)
    monkeypatch.setattr(play, "steam_running", lambda *a: True)
    assert play.cmd_play(args(json=True)) == EXIT_NOT_READY
    assert "install CS2" in json.loads(capsys.readouterr().out)["detail"]


def test_the_plan_is_resolved_from_disk_not_baked(sandbox, cs2_tree, monkeypatch):
    make_bottle(sandbox)
    monkeypatch.setattr(play, "steam_running", lambda *a: True)
    plan = play.build(sandbox.prefix)
    assert plan["cs2_exe"] == str(cs2_tree / "cs2.exe")
    assert plan["env"]["WINEMSYNC"] == "1"
    assert "-vulkan" not in plan["options"]


def test_play_never_accepts_vulkan(sandbox, cs2_tree):
    make_bottle(sandbox)
    with pytest.raises(Exception) as exc:
        play.build(sandbox.prefix, extra=["-vulkan"])
    assert "-vulkan" in str(exc.value)


def test_the_game_is_found_in_a_bottle_only_library(sandbox, tmp_path, monkeypatch):
    """After `bottle migrate` the game is no longer under the macOS Steam root."""
    lib = tmp_path / "cs2-library" / "steamapps" / "common" / "Counter-Strike Global Offensive"
    win64 = lib / "game" / "bin" / "win64"
    win64.mkdir(parents=True)
    (win64 / "cs2.exe").write_bytes(b"MZ")
    (tmp_path / "cs2-library" / "steamapps" / "appmanifest_730.acf").write_text(
        '"AppState" { "installdir" "Counter-Strike Global Offensive" "buildid" "1" }')
    assert probe.cs2_exe() == win64 / "cs2.exe"


@pytest.mark.parametrize("executable", [
    "steam.exe", r"C:\Program Files (x86)\Steam\steam.exe",
    "/bottle/drive_c/Program Files (x86)/Steam/Steam.exe",
])
def test_steam_running_matches_executable_basename(sandbox, monkeypatch, executable):
    from cs2kit.util import Proc

    def fake_run(cmd, **kw):
        if cmd == ["ps", "-axww", "-o", "pid=,comm="]:
            return Proc(0, "4242 " + executable + "\n", "")
        assert cmd == ["ps", "eww", "-p", "4242", "-o", "command="]
        return Proc(0, f"steam.exe WINEPREFIX={sandbox.prefix} PATH=/bin", "")

    monkeypatch.setattr(play, "run", fake_run)
    assert play.steam_running() is True


def test_steam_detection_ignores_helpers_and_shell_arguments(sandbox, monkeypatch):
    from cs2kit.util import Proc

    listing = ("21 /bin/zsh\n22 /bin/bash\n"
               "23 C:\\Steam\\steamservice.exe\n24 C:\\Steam\\steamwebhelper.exe\n"
               "25 /bin/zsh -c wine steam.exe\n26 /tmp/notsteam.exe\ninvalid\n")
    monkeypatch.setattr(play, "run", lambda cmd, **kw: Proc(0, listing, ""))
    assert play.steam_running() is False
    monkeypatch.setattr(play, "run", lambda cmd, **kw: Proc(1, "", "ps failed"))
    assert play.steam_running() is False


@pytest.mark.parametrize("ownership", ["other", "missing", "relative", "unreadable"])
def test_steam_in_another_bottle_cannot_suppress_startup(sandbox, monkeypatch, ownership):
    from cs2kit.util import Proc

    selected = sandbox.root / "selected bottle"
    selected.mkdir()
    owner = {"other": str(sandbox.prefix), "missing": "", "relative": "."}.get(ownership, "")

    def fake_run(cmd, **kw):
        if cmd == ["ps", "-axww", "-o", "pid=,comm="]:
            return Proc(0, "42 C:\\Steam\\steam.exe\n", "")
        assert cmd == ["ps", "eww", "-p", "42", "-o", "command="]
        if ownership == "unreadable":
            return Proc(1, "", "process exited")
        return Proc(0, f"steam.exe WINEPREFIX={owner} PATH=/bin", "")

    monkeypatch.setattr(play, "run", fake_run)
    assert not play.steam_running(selected)


def test_steam_ownership_handles_spaces_aliases_and_multiple_clients(sandbox, monkeypatch):
    from cs2kit.util import Proc

    selected = sandbox.root / "selected bottle"
    selected.mkdir()
    alias = sandbox.root / "bottle-alias"
    alias.symlink_to(selected, target_is_directory=True)

    def fake_run(cmd, **kw):
        if cmd == ["ps", "-axww", "-o", "pid=,comm="]:
            return Proc(0, "41 steam.exe\n42 C:\\Steam\\steam.exe\n", "")
        owner = sandbox.prefix if cmd[3] == "41" else alias
        return Proc(0, f"steam.exe PATH=/bin WINEPREFIX={owner}", "")

    monkeypatch.setattr(play, "run", fake_run)
    assert play.steam_running(selected)


def test_play_starts_selected_bottle_when_only_another_client_runs(
        sandbox, cs2_tree, monkeypatch, capsys):
    from cs2kit.util import Proc

    make_bottle(sandbox)
    integrity.create_baseline()
    selected = sandbox.root / "selected bottle"
    selected.mkdir()
    checked, started = [], []

    def fake_run(cmd, **kw):
        if cmd == ["ps", "-axww", "-o", "pid=,comm="]:
            return Proc(0, "42 C:\\Steam\\steam.exe\n", "")
        checked.append(cmd)
        return Proc(0, f"steam.exe WINEPREFIX={sandbox.prefix} PATH=/bin", "")

    monkeypatch.setattr(play, "run", fake_run)
    monkeypatch.setattr(play, "ensure_governor", lambda: None)
    monkeypatch.setattr(play, "diagnose", lambda prefix: None)
    monkeypatch.setattr(play, "steam_client", lambda prefix: prefix / "Steam.exe")
    monkeypatch.setattr(play, "_start_steam", lambda prefix, *a, **kw: started.append(prefix))
    assert play.cmd_play(args(prefix=str(selected), steam_only=True, print_only=False)) == EXIT_OK
    assert started == [selected]
    assert checked
    assert "Press Play" in capsys.readouterr().out


def test_starting_steam_does_not_kill_unowned_helpers(monkeypatch):
    from cs2kit.util import Proc

    killed = []

    def fake_run(cmd, **kw):
        if cmd[0] == "pgrep" and cmd[-1] == "steam.exe":
            return Proc(1, "", "")                          # client not running
        if cmd[0] == "pgrep":
            return Proc(0, "123", "")                       # a stale helper
        if cmd[0] == "kill":
            killed.extend(cmd[2:])
            return Proc(0, "", "")
        return Proc(1, "", "")

    monkeypatch.setattr(play, "run", fake_run)
    assert play.clean_stale_steam() == []
    assert not killed, "a global name match cannot establish prefix ownership"


def test_a_steam_update_re_baselines_itself(sandbox, cs2_tree, monkeypatch, capsys):
    """A new buildid is an update, not tampering: the guard re-arms silently.
    Non-technical users must never have to run `verify baseline` by hand."""
    make_bottle(sandbox)
    integrity.create_baseline()
    # Steam updates the game: files change AND the buildid moves.
    (cs2_tree / "client.dll").write_bytes(b"MZ-new-build")
    manifest = sandbox.steam / "steamapps" / "appmanifest_730.acf"
    manifest.write_text(manifest.read_text().replace("24828357", "24916958"))
    monkeypatch.setattr(play, "steam_running", lambda *a: True)

    # Exercise a real launch path; previews must never write a new baseline.
    assert play.cmd_play(args(print_only=False, steam_only=True)) == EXIT_OK
    out = capsys.readouterr().out
    assert "re-baselined" in out and "24828357 -> 24916958" in out
    assert integrity.verify().status == PASS


def forbid_play_side_effects(monkeypatch):
    def forbidden(*a, **kw):
        pytest.fail("a print-only invocation performed a launch side effect")

    for name in ("_start_steam", "steam_ready", "daemonize", "notify"):
        monkeypatch.setattr(play, name, forbidden)
    monkeypatch.setattr(play.os, "execve", forbidden)
    monkeypatch.setattr(integrity, "create_baseline", forbidden)


@pytest.mark.parametrize("mode,via", [({}, "steam"), ({"direct": True}, "direct"),
                                    ({"steam_only": True}, "steam-ui")])
def test_print_only_does_not_launch_wait_detach_or_notify(
        sandbox, cs2_tree, monkeypatch, capsys, mode, via):
    make_bottle(sandbox)
    integrity.create_baseline()
    monkeypatch.setattr(play, "steam_running", lambda *a: False)
    forbid_play_side_effects(monkeypatch)

    assert play.cmd_play(args(detach=True, gui=True, **mode)) == EXIT_OK
    assert json.loads(capsys.readouterr().out)["via"] == via


def test_print_only_missing_game_does_not_start_steam(sandbox, monkeypatch, capsys):
    make_bottle(sandbox)
    monkeypatch.setattr(play, "steam_running", lambda *a: False)
    forbid_play_side_effects(monkeypatch)

    assert play.cmd_play(args(json=True, gui=True)) == EXIT_NOT_READY
    assert "install CS2" in json.loads(capsys.readouterr().out)["detail"]


def test_print_only_integrity_failure_does_not_start_steam(
        sandbox, cs2_tree, monkeypatch, capsys):
    make_bottle(sandbox)
    integrity.create_baseline()
    (cs2_tree / "client.dll").write_bytes(b"modified")
    monkeypatch.setattr(play, "steam_running", lambda *a: False)
    forbid_play_side_effects(monkeypatch)

    assert play.cmd_play(args(json=True, gui=True)) == EXIT_INTEGRITY
    detail = json.loads(capsys.readouterr().out)["detail"]
    assert "Verify integrity" in detail and "Steam is opening" not in detail


def test_print_only_after_update_preserves_the_baseline(
        sandbox, cs2_tree, monkeypatch, capsys):
    make_bottle(sandbox)
    integrity.create_baseline()
    before = {p.name: p.read_bytes() for p in (sandbox.home / "integrity").glob("*.json")}
    manifest = sandbox.steam / "steamapps" / "appmanifest_730.acf"
    manifest.write_text(manifest.read_text().replace("24828357", "24916958"))
    (cs2_tree / "client.dll").write_bytes(b"new build")
    forbid_play_side_effects(monkeypatch)

    assert play.cmd_play(args(json=True)) == EXIT_OK
    json.loads(capsys.readouterr().out)  # No re-baseline progress before the JSON.
    after = {p.name: p.read_bytes() for p in (sandbox.home / "integrity").glob("*.json")}
    assert before and before == after
    assert integrity.verify().baseline_buildid == "24828357"


def test_tampering_within_one_build_still_refuses(sandbox, cs2_tree, monkeypatch, capsys):
    make_bottle(sandbox)
    integrity.create_baseline()
    (cs2_tree / "client.dll").write_bytes(b"MZ-tampered")   # same buildid
    monkeypatch.setattr(play, "steam_running", lambda *a: True)
    assert play.cmd_play(args(print_only=True)) == EXIT_INTEGRITY


def test_the_default_launch_goes_through_steam(sandbox, cs2_tree, monkeypatch, capsys):
    """Launching cs2.exe directly makes VAC refuse every secure server:
    "game files have no signatures or invalid signatures" (measured 2026-08-25)."""
    make_bottle(sandbox)
    integrity.create_baseline()
    monkeypatch.setattr(play, "steam_running", lambda *a: True)

    assert play.cmd_play(args(json=True)) == EXIT_OK
    plan = json.loads(capsys.readouterr().out)
    assert plan["via"] == "steam"
    assert "-applaunch" in plan["command"] and "730" in plan["command"]
    assert plan["command"][1].lower().endswith("steam.exe")


def test_direct_launch_is_opt_in_only(sandbox, cs2_tree, monkeypatch, capsys):
    make_bottle(sandbox)
    integrity.create_baseline()
    monkeypatch.setattr(play, "steam_running", lambda *a: True)
    assert play.cmd_play(args(json=True, direct=True)) == EXIT_OK
    plan = json.loads(capsys.readouterr().out)
    assert plan["via"] == "direct" and plan["command"][1] == "cs2.exe"


def test_steam_only_hands_over_instead_of_launching(sandbox, cs2_tree, monkeypatch, capsys):
    """The launcher app opens Steam and stops: pressing Play there is the only
    path that gives CS2 its Steam context (VAC signatures, cloud settings)."""
    make_bottle(sandbox)
    integrity.create_baseline()
    monkeypatch.setattr(play, "steam_running", lambda *a: True)
    assert play.cmd_play(args(steam_only=True, json=False, print_only=False)) == EXIT_OK
    assert "Press Play" in capsys.readouterr().out


def test_game_running_sees_the_windows_path_steam_uses(monkeypatch):
    """Steam starts the game with its full Windows path, so an exact process-name
    match misses it. Our own shell wrappers must not count as the game."""
    from cs2kit.util import Proc

    monkeypatch.setattr(play, "run", lambda cmd, **kw: Proc(
        0, "101 bash\n102 /bin/zsh\n103 /usr/sbin/cupsd\n", ""))
    assert play.game_running() is False, "a shell is not the game"

    monkeypatch.setattr(play, "run", lambda cmd, **kw: Proc(
        0, "101 bash\n205 C:\\Program Files (x86)\\Steam\\steamapps\\common\\Counter-Strike Global "
           "Offensive\\game\\bin\\win64\\cs2.exe\n", ""))
    assert play.game_running() is True


def test_gui_direct_launch_is_rejected_before_exec(sandbox, cs2_tree, monkeypatch, capsys):
    make_bottle(sandbox)
    integrity.create_baseline()
    forbid_play_side_effects(monkeypatch)
    code = play.cmd_play(args(print_only=False, gui=True, direct=True))
    assert code != EXIT_OK
    assert "--direct cannot be used with --gui" in capsys.readouterr().out


def test_steam_ready_honors_min_offset_and_log_rotation(sandbox, monkeypatch):
    log = sandbox.prefix / "drive_c" / "Program Files (x86)" / "Steam" / "logs" / "connection_log.txt"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("[2026-11-14] Logged On\n")
    offset = log.stat().st_size

    ticks = iter([0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 1.0])
    monkeypatch.setattr(play.time, "time", lambda: next(ticks, 1.0))
    monkeypatch.setattr(play.time, "sleep", lambda _s: None)

    assert play.steam_ready(sandbox.prefix, timeout=0.05, min_offset=offset) is False

    with open(log, "a") as handle:
        handle.write("[2026-11-15] Logged On\n")
    assert play.steam_ready(sandbox.prefix, timeout=0.05, min_offset=offset) is True

    # Log rotation / truncation smaller than min_offset resets to 0
    log.write_text("[2026-11-15] Logged On\n")
    assert play.steam_ready(sandbox.prefix, timeout=0.05, min_offset=offset + 500) is True


def test_play_strips_host_python_and_exports_wine_loader_vars(sandbox, cs2_tree, tmp_path, monkeypatch):
    from cs2kit import bottle
    from cs2kit.util import write_json

    make_bottle(sandbox)
    integrity.create_baseline()
    wine_root = tmp_path / "cx-wine"
    for abi in ("x86_64-unix", "x86_64-windows", "i386-windows"):
        (wine_root / "lib" / "wine" / abi).mkdir(parents=True)
    (wine_root / "lib64").mkdir()
    (wine_root / "bin").mkdir()
    (wine_root / "bin" / "wine").write_text("#!/bin/sh\n")
    write_json(bottle.state_file(sandbox.prefix), {"wine_root": str(wine_root)})

    plan = play.build(sandbox.prefix)
    assert plan["env"]["WINELOADER"] == str(wine_root / "bin" / "wine")
    assert plan["env"]["WINESERVER"] == str(wine_root / "bin" / "wineserver")
    assert plan["env"]["DYLD_FALLBACK_LIBRARY_PATH"] == f"{wine_root / 'lib64'}:{wine_root / 'lib'}"
    assert plan["env"]["WINEDLLPATH"] == str(wine_root / "lib" / "wine")

    captured = {}

    def fake_execve(path, argv, env):
        captured["path"] = path
        captured["argv"] = argv
        captured["env"] = env
        raise RuntimeError("execve-reached")

    monkeypatch.setenv("PYTHONPATH", "/host/python/site-packages")
    monkeypatch.setenv("PYTHONHOME", "/host/python")
    monkeypatch.setattr(play, "game_running", lambda: False)
    monkeypatch.setattr(play, "steam_running", lambda *a: True)
    monkeypatch.setattr(play, "ensure_governor", lambda: None)
    monkeypatch.setattr(play.os, "chdir", lambda _p: None)
    monkeypatch.setattr(play.os, "execve", fake_execve)

    with pytest.raises(RuntimeError, match="execve-reached"):
        play.cmd_play(args(print_only=False, direct=True))

    assert "PYTHONPATH" not in captured["env"]
    assert "PYTHONHOME" not in captured["env"]


def test_start_steam_clears_tcpip_domain_before_popen(tmp_path, monkeypatch):
    prefix = tmp_path / "prefix"
    prefix.mkdir()
    (prefix / "system.reg").write_text("WINE REGISTRY Version 2\n")
    client = prefix / "drive_c" / "Program Files (x86)" / "Steam" / "steam.exe"
    client.parent.mkdir(parents=True)
    client.write_text("")

    events = []

    def fake_run(cmd, **kwargs):
        events.append(("run", list(cmd), kwargs.get("stdout"), kwargs.get("stderr")))
        return None

    def fake_popen(cmd, **kwargs):
        events.append(("popen", list(cmd)))
        return None

    monkeypatch.setattr(play, "clean_stale_steam", lambda: events.append(("clean",)))
    monkeypatch.setattr(play.subprocess, "run", fake_run)
    monkeypatch.setattr(play.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(play, "steam_running", lambda *a: True)
    monkeypatch.setattr(play.time, "sleep", lambda _s: None)
    monkeypatch.setattr(play.bottle, "wine_root", lambda **kwargs: None)
    monkeypatch.setattr(
        play,
        "which",
        lambda name: "/opt/wine/bin/wineserver" if name == "wineserver" else "/opt/wine/bin/wine",
    )

    play._start_steam(prefix, client, env={"WINEPREFIX": str(prefix), "WINEMSYNC": "1"})

    assert events[0] == ("clean",)
    assert events[1] == ("run", ["/opt/wine/bin/wineserver", "-p20"], play.subprocess.DEVNULL, play.subprocess.DEVNULL)
    assert events[2] == ("run", ["/opt/wine/bin/wine", "wineboot", "--init"], play.subprocess.DEVNULL, play.subprocess.DEVNULL)
    assert events[3] == (
        "run",
        [
            "/opt/wine/bin/wine",
            "reg",
            "add",
            r"HKEY_LOCAL_MACHINE\System\CurrentControlSet\Services\Tcpip\Parameters",
            "/v",
            "Domain",
            "/t",
            "REG_SZ",
            "/d",
            "",
            "/f",
        ],
        play.subprocess.DEVNULL,
        play.subprocess.DEVNULL,
    )
    assert events[4][0] == "popen"
    assert str(client) in events[4][1]


def test_start_steam_domain_clear_timeout_is_nonfatal(tmp_path, monkeypatch):
    prefix = tmp_path / "prefix"
    prefix.mkdir()
    (prefix / "system.reg").write_text("WINE REGISTRY Version 2\n")
    client = prefix / "drive_c" / "Program Files (x86)" / "Steam" / "steam.exe"
    client.parent.mkdir(parents=True)
    client.write_text("")

    popen_calls = []

    def fake_run(cmd, **kwargs):
        raise play.subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout", 20.0))

    monkeypatch.setattr(play, "clean_stale_steam", lambda: None)
    monkeypatch.setattr(play.subprocess, "run", fake_run)
    monkeypatch.setattr(play.subprocess, "Popen", lambda cmd, **kw: popen_calls.append(list(cmd)))
    monkeypatch.setattr(play, "steam_running", lambda *a: True)
    monkeypatch.setattr(play.time, "sleep", lambda _s: None)
    monkeypatch.setattr(play.bottle, "wine_root", lambda **kwargs: None)
    monkeypatch.setattr(play, "which", lambda _name: "/opt/wine/bin/wine")

    play._start_steam(prefix, client, env={"WINEPREFIX": str(prefix), "WINEMSYNC": "1"})

    assert len(popen_calls) == 1
    assert str(client) in popen_calls[0]


def test_start_steam_skips_domain_clear_for_crossover(tmp_path, monkeypatch):
    prefix = tmp_path / "prefix"
    prefix.mkdir()
    (prefix / "system.reg").write_text("WINE REGISTRY Version 2\n")
    client = prefix / "drive_c" / "Program Files (x86)" / "Steam" / "steam.exe"
    client.parent.mkdir(parents=True)
    client.write_text("")
    cx_root = tmp_path / "crossover-26" / "wswine.bundle"
    (cx_root / "bin").mkdir(parents=True)
    (cx_root / "bin" / "wine").write_text("")

    clear_calls = []
    popen_calls = []

    monkeypatch.setattr(play, "clean_stale_steam", lambda: None)
    monkeypatch.setattr(play, "_clear_wine_tcpip_domain", lambda *a: clear_calls.append(a))
    monkeypatch.setattr(play.subprocess, "Popen", lambda cmd, **kw: popen_calls.append(list(cmd)))
    monkeypatch.setattr(play, "steam_running", lambda *a: True)
    monkeypatch.setattr(play.time, "sleep", lambda _s: None)
    monkeypatch.setattr(play.bottle, "wine_root", lambda **kwargs: cx_root)

    play._start_steam(prefix, client, env={"WINEPREFIX": str(prefix), "WINEMSYNC": "1"})

    assert clear_calls == []
    assert len(popen_calls) == 1


def test_steam_bg_flags_do_not_skip_verification():
    forbidden = {"-noverifyfiles", "-nobootstrapupdate", "-skipinitialbootstrap", "-norepairfiles", "-silent"}
    assert not (forbidden & set(play.STEAM_BG_FLAGS))


def test_ensure_governor_returns_int_pid(monkeypatch):
    monkeypatch.setattr(play, "_pids", lambda name: ["4242"] if name == "cs2_governor" else [])
    pid = play.ensure_governor()
    assert pid == 4242 and isinstance(pid, int)


def test_clear_system_reg_domain_offline_scopes_to_tcpip_parameters(tmp_path):
    reg = tmp_path / "system.reg"
    original = (
        "WINE REGISTRY Version 2\n"
        "[Software\\\\Unrelated]\n"
        '"Domain"="local"\n'
        "[System\\\\ControlSet001\\\\Services\\\\Tcpip\\\\Parameters] 12345\n"
        '"DataBasePath"="C:\\\\windows\\\\system32\\\\drivers\\\\etc"\n'
        '"Domain"="local"\n'
        "[System\\\\ControlSet001\\\\Services\\\\Other]\n"
        '"Domain"="local"\n'
    )
    reg.write_text(original, encoding="latin-1")
    assert play._clear_system_reg_domain_offline(tmp_path) is True
    updated = reg.read_text(encoding="latin-1")
    assert '[Software\\\\Unrelated]\n"Domain"="local"' in updated
    assert '[System\\\\ControlSet001\\\\Services\\\\Tcpip\\\\Parameters] 12345\n"DataBasePath"="C:\\\\windows\\\\system32\\\\drivers\\\\etc"\n"Domain"=""' in updated
    assert '[System\\\\ControlSet001\\\\Services\\\\Other]\n"Domain"="local"' in updated
    assert play._clear_system_reg_domain_offline(tmp_path) is False


def test_cmd_play_scopes_explicit_prefix_and_restores_env(sandbox, tmp_path, monkeypatch, capsys):
    import os

    other = tmp_path / "other-prefix"
    (other / "drive_c" / "Program Files (x86)" / "Steam").mkdir(parents=True)
    (other / "system.reg").write_text("WINE REGISTRY")
    (other / "drive_c" / "Program Files (x86)" / "Steam" / "steam.exe").write_bytes(b"MZ")
    win64 = (other / "drive_c" / "Program Files (x86)" / "Steam" / "steamapps" /
             "common" / "Counter-Strike Global Offensive" / "game" / "bin" / "win64")
    win64.mkdir(parents=True)
    (win64 / "cs2.exe").write_bytes(b"MZ-cs2")
    (win64 / "client.dll").write_bytes(b"MZ-client")

    seen = []
    monkeypatch.delenv("WINEPREFIX", raising=False)
    monkeypatch.setattr(play.integrity, "verify", lambda: seen.append(os.environ.get("WINEPREFIX")) or type(
        "V", (), {"status": PASS, "baseline_buildid": None, "buildid": None, "message": "ok"})())
    monkeypatch.setattr(play, "steam_running", lambda *a: True)

    code = play.cmd_play(args(prefix=str(other), print_only=True, json=True))
    assert code == EXIT_OK
    assert seen == [str(other)]
    assert "WINEPREFIX" not in os.environ
    payload = json.loads(capsys.readouterr().out)
    assert payload["prefix"] == str(other)


def test_cmd_play_stops_when_cold_steam_login_times_out(sandbox, cs2_tree, monkeypatch, capsys):
    make_bottle(sandbox)
    integrity.create_baseline()
    monkeypatch.setattr(play, "game_running", lambda: False)
    monkeypatch.setattr(play, "ensure_governor", lambda: None)
    monkeypatch.setattr(play, "steam_running", lambda *a: False)
    monkeypatch.setattr(play, "clean_stale_steam", lambda: [])
    monkeypatch.setattr(play, "_clear_system_reg_domain_offline", lambda *a: False)
    monkeypatch.setattr(play, "_clear_wine_tcpip_domain", lambda *a: None)
    monkeypatch.setattr(play.subprocess, "Popen", lambda *a, **kw: None)
    monkeypatch.setattr(play.time, "sleep", lambda _s: None)
    monkeypatch.setattr(play.os, "execve", lambda *a, **kw: pytest.fail("must not launch CS2 after Steam timeout"))

    code = play.cmd_play(args(print_only=False, json=True))
    assert code == EXIT_NOT_READY
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False and "did not finish logging in" in payload["detail"]


def test_dedupe_steam_options_drops_existing_localconfig_flags(sandbox, cs2_tree, monkeypatch, capsys):
    make_bottle(sandbox)
    integrity.create_baseline()
    steam_ud = sandbox.prefix / "drive_c" / "Program Files (x86)" / "Steam" / "userdata"
    (steam_ud / "0" / "config").mkdir(parents=True)
    (steam_ud / "0" / "config" / "localconfig.vdf").write_text(
        '"UserLocalConfigStore" { "apps" { "730" { "LaunchOptions" "-fullscreen" } } }')
    real_cfg = steam_ud / "251419532" / "config" / "localconfig.vdf"
    real_cfg.parent.mkdir(parents=True)
    real_cfg.write_text(
        '"UserLocalConfigStore"\n{\n\t"Software"\n\t{\n\t\t"Valve"\n\t\t{\n\t\t\t"Steam"\n\t\t\t{\n'
        '\t\t\t\t"apps"\n\t\t\t\t{\n\t\t\t\t\t"730"\n\t\t\t\t\t{\n'
        '\t\t\t\t\t\t"LaunchOptions"\t\t"-novid -nojoy -console"\n'
        '\t\t\t\t\t}\n\t\t\t\t}\n\t\t\t}\n\t\t}\n\t}\n}\n'
    )
    assert play._steam_app_launch_options(sandbox.prefix) == ["-novid", "-nojoy", "-console"]
    assert play._dedupe_steam_options(
        ["-novid", "-nojoy", "-console", "-w", "1920", "+fps_max", "0"],
        ["-novid", "-nojoy", "-console"],
    ) == ["-w", "1920", "+fps_max", "0"]

    monkeypatch.setattr(play, "steam_running", lambda *a: True)
    assert play.cmd_play(args(json=True, extra=["-w", "1920"])) == EXIT_OK
    out = json.loads(capsys.readouterr().out)
    assert out["command"][-2:] == ["-w", "1920"]
    assert "-novid" not in out["command"]


@pytest.mark.parametrize("user_reg_body,steam_only,expected_silent", [
    ('[Software\\\\Valve\\\\Steam] 1\n"AutoLoginUser"="zvezdakov"\n', False, True),
    ('[Software\\\\Valve\\\\Steam] 1\n"AutoLoginUser"="zvezdakov"\n', True, False),
    ('[Software\\\\Valve\\\\Steam] 1\n"AutoLoginUser"=""\n', False, False),
    (None, False, False),
])
def test_cold_steam_start_uses_silent_only_with_autologin(
        sandbox, cs2_tree, monkeypatch, user_reg_body, steam_only, expected_silent):
    make_bottle(sandbox)
    integrity.create_baseline()
    if user_reg_body is not None:
        (sandbox.prefix / "user.reg").write_text("WINE REGISTRY Version 2\n" + user_reg_body, encoding="latin-1")

    seen_silent = []

    def fake_start(prefix, client, env=None, silent=False, debug_log=False):
        seen_silent.append(silent)
        return True

    monkeypatch.setattr(play, "game_running", lambda: False)
    monkeypatch.setattr(play, "ensure_governor", lambda: None)
    monkeypatch.setattr(play, "steam_running", lambda *a: False)
    monkeypatch.setattr(play, "_start_steam", fake_start)
    monkeypatch.setattr(play.os, "execve", lambda *a, **kw: None)

    assert play.cmd_play(args(print_only=False, steam_only=steam_only)) == EXIT_OK
    assert seen_silent == [expected_silent]

