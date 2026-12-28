
"""Tests for the two commands that remove manual steps: engine and app."""
import argparse
import json
import sys
import tarfile
from pathlib import Path

import pytest

from cs2kit import app as app_mod, engine
from cs2kit.util import EXIT_NOT_READY


def make_engine_archive(tmp_path, name="WS12WineFake.tar.xz"):
    root = tmp_path / "src" / "wswine.bundle"
    (root / "bin").mkdir(parents=True)
    (root / "lib" / "wine" / "x86_64-unix").mkdir(parents=True)
    (root / "bin" / "wine").write_text("#!/bin/sh\n")
    archive = tmp_path / name
    with tarfile.open(archive, "w:xz") as tar:
        tar.add(root, arcname="wswine.bundle")
    return archive


def test_engine_registry_states_which_build_works_and_why():
    assert engine.RECOMMENDED == "sikarugir-10"
    rec = engine.ENGINES[engine.RECOMMENDED]
    assert rec.verdict == "recommended" and rec.needs_dylibs
    # The two we measured as unusable must stay listed, with the reason.
    assert engine.ENGINES["gcenx-11"].verdict == "broken"
    assert "metal view" in engine.ENGINES["gcenx-11"].why
    assert engine.ENGINES["crossover-24"].verdict == "broken"
    assert "0x3008" in engine.ENGINES["crossover-24"].why


def test_checksum_mismatch_deletes_the_download(tmp_path):
    blob = tmp_path / "thing.tar.xz"
    blob.write_bytes(b"not the real archive")
    with pytest.raises(engine.EngineError) as exc:
        engine.download("file:///unused", blob, sha256="0" * 64)
    assert "sha256" in str(exc.value)
    assert not blob.exists(), "a mismatched archive must not be left on disk"


def test_engine_install_reports_missing_lzma_before_downloading(sandbox, monkeypatch):
    monkeypatch.delitem(sys.modules, "lzma", raising=False)
    monkeypatch.setitem(sys.modules, "_lzma", None)
    monkeypatch.setattr(engine, "download", lambda *args: pytest.fail("attempted download"))

    with pytest.raises(engine.EngineError, match=r"lzma.*python\.org"):
        engine.install()


def test_extract_and_find_bundle(tmp_path):
    archive = make_engine_archive(tmp_path)
    dest = tmp_path / "out"
    engine.extract(archive, dest)
    bundle = engine.find_bundle(dest, engine.ENGINES["sikarugir-10"])
    assert bundle is not None and (bundle / "bin" / "wine").is_file()


def test_stage_dylibs_is_required_and_idempotent(tmp_path):
    archive = make_engine_archive(tmp_path)
    dest = tmp_path / "out"
    engine.extract(archive, dest)
    bundle = engine.find_bundle(dest, engine.ENGINES["sikarugir-10"])
    frameworks = tmp_path / "fw"
    frameworks.mkdir()
    with pytest.raises(engine.EngineError):
        engine.stage_dylibs(bundle, frameworks)          # nothing to stage is an error
    (frameworks / "libinotify.0.dylib").write_bytes(b"x")
    (frameworks / "libgnutls.30.dylib").write_bytes(b"y")
    staged = engine.stage_dylibs(bundle, frameworks)
    assert sorted(staged) == ["libgnutls.30.dylib", "libinotify.0.dylib"]
    assert (bundle / "lib" / "libinotify.0.dylib").is_file()
    assert engine.stage_dylibs(bundle, frameworks) == staged   # idempotent


def test_app_bundle_is_double_clickable_and_guarded(sandbox, tmp_path, cs2_tree):
    import plistlib

    wine_root = tmp_path / "wine"
    (wine_root / "bin").mkdir(parents=True)
    dest = tmp_path / "CS2.app"
    result = app_mod.build_app(dest, wine_root, prefix=sandbox.prefix, profile="balanced-1080p")

    assert result["kind"] in ("applet", "script")
    assert result["game_mode"] is False
    assert (dest / "Contents" / "Info.plist").is_file()
    info = plistlib.loads((dest / "Contents" / "Info.plist").read_bytes())
    assert "LSSupportsGameMode" not in info
    assert "GCSupportsGameMode" not in info
    assert info["NSAppSleepDisabled"] is True
    # An applet stores the script compiled; the fallback stores it as text. Either
    # way the launch instructions must be inside the bundle.
    import shutil as _sh
    import subprocess as _sp

    if result["kind"] == "applet" and _sh.which("osadecompile"):
        body = _sp.run(["osadecompile", str(dest)], capture_output=True, text=True,
                       timeout=60).stdout
    else:
        body = (dest / "Contents" / "MacOS" / "cs2kit-launch").read_text()
    # The app delegates to `cs2kit play`: it verifies the guarded binaries (T-021),
    # starts Steam if needed and resolves every path AT LAUNCH. Baking paths in is
    # what produced "cs2.exe not found" after the game changed library.
    assert "cs2kit" in body and "play" in body and "--gui" in body
    # The app must not stay attached: `cs2kit play --detach` double-forks, so
    # AppleScript's `do shell script` cannot reap the game or Steam.
    assert "--detach" in body
    assert "--steam-only" not in body, "the app must pass profile options through Steam"
    assert str(sandbox.prefix) in body
    assert "/steamapps/common/" not in body, "no game path may be baked into the app"
    # Problems are reported by `cs2kit play --gui`, which puts up the dialog itself -
    # the app must not block on one, or LaunchServices refuses the next launch.
    assert "--gui" in body


def test_app_prefers_native_applet_and_preserves_identity(sandbox, tmp_path, monkeypatch):
    import plistlib
    from types import SimpleNamespace

    dest = tmp_path / "CS2Kit.app"
    calls = []

    def compile_app(path, prefix, profile, stop=False):
        assert stop is False
        calls.append((prefix, profile))
        resources = path / "Contents" / "Resources"
        resources.mkdir(parents=True)
        (path / "Contents" / "Info.plist").write_bytes(
            plistlib.dumps({"CFBundleExecutable": "applet"}))
        return "applet"

    def no_script(*args, **kwargs):
        pytest.fail("native applet was replaced with an unlaunchable shell bundle")

    def sign_app(cmd, **kwargs):
        assert cmd == ["/usr/bin/codesign", "--force", "--sign", "-", str(dest)]
        info = plistlib.loads((dest / "Contents" / "Info.plist").read_bytes())
        assert info["CFBundleDisplayName"] == "Counter-Strike 2"
        assert (dest / "Contents" / "Resources" / "applet.icns").is_file()
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(app_mod, "_compile_applet", compile_app)
    monkeypatch.setattr(app_mod, "_write_script_app", no_script)
    monkeypatch.setattr(app_mod.shutil, "which", lambda name: "/usr/bin/codesign")
    monkeypatch.setattr(app_mod.subprocess, "run", sign_app)
    result = app_mod.build_app(dest, tmp_path / "wine", prefix=sandbox.prefix,
                               profile="balanced-1080p", name="Counter-Strike 2")
    assert result["kind"] == "applet"
    assert calls == [(sandbox.prefix, "balanced-1080p")]
    info = plistlib.loads((dest / "Contents" / "Info.plist").read_bytes())
    assert info["CFBundleExecutable"] == "applet"
    assert info["CFBundleIdentifier"] == "org.cs2kit.cs2kit"
    assert info["CFBundleDisplayName"] == "Counter-Strike 2"


def test_app_uses_script_fallback_without_compiler(sandbox, tmp_path, monkeypatch):
    monkeypatch.setattr(app_mod, "_compile_applet", lambda *args, **kw: None)
    dest = tmp_path / "Fallback.app"
    result = app_mod.build_app(dest, tmp_path / "wine", prefix=sandbox.prefix)
    assert result["kind"] == "script"
    body = (dest / "Contents" / "MacOS" / "cs2kit-launch").read_text()
    assert "--steam-only" not in body
    assert "--detach" in body
    assert "--game-mode" not in body


def test_app_bundle_game_mode_opt_in(sandbox, tmp_path):
    import plistlib
    import shutil as _sh
    import subprocess as _sp

    wine_root = tmp_path / "wine"
    (wine_root / "bin").mkdir(parents=True)
    dest = tmp_path / "CS2-GameMode.app"
    result = app_mod.build_app(dest, wine_root, prefix=sandbox.prefix,
                               profile="balanced-1080p", game_mode=True)
    assert result["game_mode"] is True
    info = plistlib.loads((dest / "Contents" / "Info.plist").read_bytes())
    assert info["LSSupportsGameMode"] is True
    assert info["GCSupportsGameMode"] is True
    if result["kind"] == "applet" and _sh.which("osadecompile"):
        body = _sp.run(["osadecompile", str(dest)], capture_output=True, text=True,
                       timeout=60).stdout
    else:
        body = (dest / "Contents" / "MacOS" / "cs2kit-launch").read_text()
    assert "--game-mode" in body


def test_quit_app_runs_only_prefix_scoped_stop(sandbox, tmp_path, monkeypatch, capsys):
    from cs2kit import cli

    monkeypatch.setattr(app_mod, "default_dest", lambda: tmp_path / "CS2Kit.app")
    parser = cli.build_parser()
    args = parser.parse_args(["app", "create", "--stop", "--wine-root", str(tmp_path / "wine"),
                              "--json"])
    assert args.func(args) == 0
    result = json.loads(capsys.readouterr().out)
    dest = tmp_path / "Quit CS2Kit.app"
    assert result["app"] == str(dest)
    assert result["action"] == "stop"
    import shutil
    import subprocess

    if result["kind"] == "applet":
        body = subprocess.run([shutil.which("osadecompile"), str(dest)],
                              capture_output=True, text=True, timeout=60).stdout
    else:
        body = (dest / "Contents" / "MacOS" / "cs2kit-launch").read_text()
    assert "cs2kit stop" in body
    assert str(sandbox.prefix) in body
    assert "cs2kit play" not in body
    assert "--detach" not in body
    assert (tmp_path / "CS2Kit.app").exists() is False, "must not overwrite the play launcher"


@pytest.mark.parametrize("form", ["absolute", "extensionless", "tilde", "relative", "symlink-parent"])
def test_quit_app_preserves_play_launcher_for_equivalent_destinations(
        sandbox, tmp_path, monkeypatch, capsys, form):
    from cs2kit import cli

    play_app = tmp_path / "Applications" / "CS2Kit.app"
    play_app.mkdir(parents=True)
    marker = play_app / "existing-play-launcher"
    marker.write_text("keep the play app")
    monkeypatch.setattr(app_mod, "default_dest", lambda: play_app)
    monkeypatch.setattr(app_mod, "_compile_applet", lambda *a, **kw: None)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    alias = tmp_path / "apps-alias"
    alias.symlink_to(play_app.parent, target_is_directory=True)
    destination = {
        "absolute": str(play_app),
        "extensionless": str(play_app.with_suffix("")),
        "tilde": "~/Applications/CS2Kit",
        "relative": "Applications/CS2Kit",
        "symlink-parent": str(alias / "CS2Kit.app"),
    }[form]
    args = cli.build_parser().parse_args([
        "app", "create", "--stop", "--dest", destination,
        "--wine-root", str(tmp_path / "wine"), "--json"])
    assert args.func(args) == 0
    result = json.loads(capsys.readouterr().out)
    quit_app = play_app.with_name("Quit CS2Kit.app")
    assert result["app"] == str(quit_app)
    assert result["action"] == "stop"
    assert quit_app.is_dir()
    assert marker.read_text() == "keep the play app"


@pytest.mark.parametrize("action", ["play", "stop"])
def test_app_creation_uses_engine_recorded_in_explicit_prefix(
        sandbox, tmp_path, monkeypatch, capsys, action):
    from cs2kit import bottle, cli

    selected = tmp_path / "selected bottle"
    engine_root = tmp_path / "selected engine"
    (engine_root / "lib" / "wine").mkdir(parents=True)
    state = bottle.state_file(selected)
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps({"wine_root": str(engine_root)}))
    monkeypatch.setattr(bottle, "which", lambda name: None)
    monkeypatch.setattr(app_mod, "default_dest", lambda: tmp_path / "CS2Kit.app")
    monkeypatch.setattr(app_mod, "_compile_applet", lambda *a, **kw: None)
    assert bottle.wine_root() is None, "the default bottle has no engine"
    argv = ["app", "create", "--prefix", str(selected), "--json"]
    if action == "stop":
        argv.append("--stop")
    args = cli.build_parser().parse_args(argv)
    assert args.func(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["wine_root"] == str(engine_root.resolve())
    assert result["prefix"] == str(selected.resolve())
    assert result["action"] == action
    assert Path(result["app"]).is_dir()


def test_app_points_at_the_real_game_directory(sandbox, cs2_tree, tmp_path):
    wine_root = tmp_path / "wine"
    (wine_root / "bin").mkdir(parents=True)
    result = app_mod.build_app(tmp_path / "X.app", wine_root, prefix=sandbox.prefix)
    assert result["game_dir"] == str(cs2_tree)


def test_app_create_without_wine_is_not_ready(sandbox, monkeypatch, tmp_path, capsys):
    from cs2kit import bottle

    monkeypatch.setattr(bottle, "which", lambda name: None)
    args = argparse.Namespace(dest=str(tmp_path / "Y.app"), wine_root=None, prefix=None,
                              game_dir=None, profile=None, name="Y", json=True)
    assert app_mod.cmd_create(args) == EXIT_NOT_READY
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False and "engine install" in payload["detail"]


def test_download_prefers_curl_because_urllib_has_no_ca_bundle(tmp_path, monkeypatch):
    """A python.org interpreter has no CA bundle; curl uses the system store."""
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        Path(cmd[cmd.index("-o") + 1]).write_bytes(b"payload")
        from cs2kit.util import Proc
        return Proc(0, "", "")

    def no_urllib(*a, **k):
        raise AssertionError("urllib was used even though curl is available")

    monkeypatch.setattr(engine, "run", fake_run)
    monkeypatch.setattr(engine.urllib.request, "urlopen", no_urllib)
    dest = tmp_path / "thing.tar.xz"
    engine.download("https://example.invalid/thing.tar.xz", dest)
    assert dest.read_bytes() == b"payload"
    assert calls and calls[0][0].endswith("curl")


def test_the_app_installs_where_users_actually_look(monkeypatch, tmp_path):
    """Finder's sidebar "Applications" is /Applications; ~/Applications is invisible."""
    from cs2kit import app as app_mod

    monkeypatch.setattr(app_mod.os, "access", lambda path, mode: str(path) == "/Applications")
    assert str(app_mod.default_dest()).startswith("/Applications/")

    monkeypatch.setattr(app_mod.os, "access", lambda path, mode: False)
    fallback = app_mod.default_dest()
    assert fallback.parent == Path.home() / "Applications"


def test_the_app_carries_an_icon(sandbox, tmp_path):
    from cs2kit import app as app_mod

    wine_root = tmp_path / "wine"
    (wine_root / "bin").mkdir(parents=True)
    dest = tmp_path / "Icon.app"
    app_mod.build_app(dest, wine_root, prefix=sandbox.prefix)
    icons = list((dest / "Contents" / "Resources").glob("*.icns"))
    assert icons, "the app must carry an icon or it shows as a blank page in Finder"


def test_candidate_sikarugir_engines_and_dylib_bundles():
    from cs2kit import engine

    assert "sikarugir-10-8" in engine.ENGINES
    assert "sikarugir-11" in engine.ENGINES
    assert engine.ENGINES["sikarugir-10-8"].needs_dylibs is True
    assert engine.ENGINES["sikarugir-10-8"].dylib_bundle is None
    assert engine.ENGINES["sikarugir-11"].needs_dylibs is True
    assert engine.ENGINES["sikarugir-11"].dylib_bundle == engine.DYLIB_BUNDLE_11
    assert "crossover-26" in engine.LOCAL_ENGINES


def test_stage_crossover_wine_and_missing_source(sandbox, tmp_path):
    cx = tmp_path / "CrossOver"
    hosted = cx / "CrossOver-Hosted Application"
    hosted.mkdir(parents=True)
    (hosted / "wineloader").write_text("#!/bin/sh\necho wine-11.0-8726-g2e2f5fca349\n")
    (hosted / "wineloader").chmod(0o755)
    (hosted / "wineserver").write_text("#!/bin/sh\nexit 0\n")
    (hosted / "wineserver").chmod(0o755)

    wine_unix = cx / "lib" / "wine" / "x86_64-unix"
    wine_unix.mkdir(parents=True)
    (wine_unix / "winemac.so").write_bytes(b"macdrv")
    (wine_unix / "cxcompatdb.so").write_bytes(b"prop-hook")
    wine_win = cx / "lib" / "wine" / "x86_64-windows"
    wine_win.mkdir(parents=True)
    (wine_win / "cxdummy.exe").write_bytes(b"prop-exe")

    lib64 = cx / "lib64"
    (lib64 / "apple_gptk" / "external").mkdir(parents=True)
    (lib64 / "apple_gptk" / "external" / "libd3dshared.dylib").write_bytes(b"prop")
    (lib64 / "libinotify.0.dylib").write_bytes(b"dylib")
    (lib64 / "libinotify.dylib").symlink_to("libinotify.0.dylib")

    share_wine = cx / "share" / "wine"
    (share_wine / "gecko").mkdir(parents=True)
    (share_wine / "gecko" / "test.msi").write_bytes(b"g")
    (share_wine / "mono").mkdir(parents=True)
    (share_wine / "mono" / "test.msi").write_bytes(b"m")
    (share_wine / "wine.inf").write_text("[Version]\n")

    record = engine.install("crossover-26", source=cx, log=lambda m: None)
    bundle = Path(record["wine_root"])
    assert record["engine"] == "crossover-26"
    assert record["version"] == "wine-11.0-8726-g2e2f5fca349"
    assert (bundle / "bin" / "wine").is_file()
    assert (bundle / "CS2KitWine.app" / "Contents" / "MacOS" / "wine").is_file()
    assert (bundle / "bin" / "wineloader").is_symlink() and (bundle / "bin" / "wineloader").readlink() == Path("wine")
    assert (bundle / "bin" / "wineserver").is_file()
    assert (bundle / "lib64" / "libinotify.0.dylib").is_file()
    assert (bundle / "lib64" / "libinotify.dylib").is_symlink()
    assert not (bundle / "lib64" / "apple_gptk").exists()
    assert (bundle / "lib" / "libinotify.0.dylib").is_symlink()
    assert (bundle / "lib" / "libinotify.0.dylib").readlink() == Path("..") / "lib64" / "libinotify.0.dylib"
    assert (bundle / "lib" / "wine" / "x86_64-unix" / "winemac.so").is_file()
    assert not (bundle / "lib" / "wine" / "x86_64-unix" / "cxcompatdb.so").exists()
    assert not (bundle / "lib" / "wine" / "x86_64-windows" / "cxdummy.exe").exists()
    (bundle / "lib" / "wine" / "x86_64-unix" / "winemac.so").write_bytes(b"mutated")
    assert (wine_unix / "winemac.so").read_bytes() == b"macdrv"
    assert (bundle / "share" / "wine" / "gecko").is_symlink()
    assert (bundle / "share" / "wine" / "mono").is_symlink()
    assert (bundle / "share" / "wine" / "wine.inf").is_file()
    assert (bundle.parent / "cs2kit-engine.json").is_file()

    incomplete = tmp_path / "missing-crossover"
    with pytest.raises(engine.EngineError, match="incomplete CrossOver Wine source"):
        engine.install("crossover-26", source=incomplete, log=lambda m: None)


def test_engine_use_switches_bottle_and_installs_dxmt(sandbox, cs2_tree, tmp_path, monkeypatch):
    from cs2kit import bottle, config
    from cs2kit.util import Proc

    wine_root = sandbox.home / "engines" / "crossover-26" / "wswine.bundle"
    for abi in ("x86_64-unix", "x86_64-windows", "i386-windows"):
        (wine_root / "lib" / "wine" / abi).mkdir(parents=True)
    (wine_root / "lib64").mkdir(parents=True)
    (wine_root / "bin").mkdir(parents=True)
    (wine_root / "bin" / "wine").write_text("#!/bin/sh\nexit 0\n")
    (wine_root / "bin" / "wineserver").write_text("#!/bin/sh\nexit 0\n")

    setup_home = tmp_path / "cs2-home"
    dxmt = setup_home / "dxmt" / "v0.80"
    (dxmt / "x86_64-unix").mkdir(parents=True)
    (dxmt / "x86_64-windows").mkdir(parents=True)
    (dxmt / "x86_64-unix" / "winemetal.so").write_bytes(b"so")
    for name in ("winemetal.dll", "d3d11.dll", "dxgi.dll", "d3d10core.dll"):
        (dxmt / "x86_64-windows" / name).write_bytes(b"dll")
    monkeypatch.setenv("CS2KIT_SETUP_HOME", str(setup_home))

    config.apply(config.recipe_mod.resolve("balanced-1080p"))
    app_dest = tmp_path / "CS2Kit.app"
    app_dest.mkdir()
    monkeypatch.setattr(app_mod, "default_dest", lambda: app_dest)
    monkeypatch.setattr(bottle, "run", lambda cmd, **kw: Proc(0, "", ""))

    with pytest.raises(engine.EngineError, match="not installed"):
        engine.use("sikarugir-10", prefix=sandbox.prefix, log=lambda m: None)

    res = engine.use("crossover-26", prefix=sandbox.prefix, log=lambda m: None)
    assert res["engine"] == "crossover-26"
    assert Path(res["wine_root"]).resolve() == wine_root.resolve()
    assert res["app_rebuilt"] is True
    assert bottle.wine_root(prefix=sandbox.prefix) == wine_root.resolve()
    env_script = config.env_script_path("balanced-1080p").read_text()
    assert "WINELOADER=" in env_script and "WINEDLLPATH=" in env_script


def test_wine_runtime_env_sets_game_loader_and_custom_engine_use(sandbox, cs2_tree, tmp_path, monkeypatch):
    from cs2kit import bottle, cli, config, play
    from cs2kit.util import Proc

    wine_root = sandbox.home / "engines" / "level2-cx26-lto" / "wswine.bundle"
    for abi in ("x86_64-unix", "x86_64-windows", "i386-windows"):
        (wine_root / "lib" / "wine" / abi).mkdir(parents=True)
    (wine_root / "lib64").mkdir(parents=True)
    (wine_root / "bin").mkdir(parents=True)
    (wine_root / "bin" / "wine").write_text("#!/bin/sh\nexit 0\n")
    (wine_root / "bin" / "wineserver").write_text("#!/bin/sh\nexit 0\n")

    assert "CS2KIT_GAME_LOADER" not in bottle.wine_runtime_env(wine_root)

    setup_home = tmp_path / "cs2-home"
    dxmt = setup_home / "dxmt" / "main-0df86108-lto"
    (dxmt / "x86_64-unix").mkdir(parents=True)
    (dxmt / "x86_64-windows").mkdir(parents=True)
    (dxmt / "x86_64-unix" / "winemetal.so").write_bytes(b"so")
    for name in ("winemetal.dll", "d3d11.dll", "dxgi.dll", "d3d10core.dll"):
        (dxmt / "x86_64-windows" / name).write_bytes(b"dll")
    monkeypatch.setenv("CS2KIT_SETUP_HOME", str(setup_home))

    config.apply(config.recipe_mod.resolve("balanced-1080p"))
    app_dest = tmp_path / "CS2Kit.app"
    app_dest.mkdir()
    monkeypatch.setattr(app_mod, "default_dest", lambda: app_dest)
    monkeypatch.setattr(bottle, "run", lambda cmd, **kw: Proc(0, "", ""))

    assert cli.main(["engine", "use", "level2-cx26-lto", "--prefix", str(sandbox.prefix), "--dxmt", str(dxmt)]) == 0
    monkeypatch.delenv("CS2KIT_GAME_MODE", raising=False)
    runtime = bottle.wine_runtime_env(wine_root)
    assert "CS2KIT_GAME_LOADER" not in runtime
    assert runtime["WINELOADER"] == str(wine_root / "bin" / "wine")
    assert bottle.wine_runtime_env(wine_root, game_mode=True)["CS2KIT_GAME_LOADER"] == str(wine_root / "CS2KitWine.app" / "Contents" / "MacOS" / "wine")

    steam_exe = sandbox.prefix / "drive_c" / "Program Files (x86)" / "Steam" / "Steam.exe"
    steam_exe.parent.mkdir(parents=True, exist_ok=True)
    steam_exe.write_text("")
    clear_calls = []
    popen_calls = []
    monkeypatch.setattr(play, "clean_stale_steam", lambda: None)
    monkeypatch.setattr(play, "_clear_wine_tcpip_domain", lambda *a: clear_calls.append(a))
    monkeypatch.setattr(play.subprocess, "Popen", lambda cmd, **kw: popen_calls.append(list(cmd)))
    monkeypatch.setattr(play, "steam_running", lambda *a: True)
    monkeypatch.setattr(play.time, "sleep", lambda _s: None)
    monkeypatch.setattr(play.bottle, "wine_root", lambda **kwargs: wine_root)
    play._start_steam(sandbox.prefix, steam_exe, env={"WINELOADER": runtime["WINELOADER"]})
    assert clear_calls == []
    assert len(popen_calls) == 1

