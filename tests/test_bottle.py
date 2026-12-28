import argparse

import pytest

from cs2kit import bottle, recipe as recipe_mod
from cs2kit.util import EXIT_FAIL, EXIT_NOT_READY, FAIL, PASS, WARN, Proc


class FakeRunner(bottle.WineRunner):
    """Records wine invocations and answers `reg query` from an in-memory registry."""

    def __init__(self, prefix, registry=None, **kw):
        super().__init__(prefix=prefix, **kw)
        self.wine = "/fake/wine"
        self.registry = dict(registry or {})

    def __call__(self, *args, timeout=180.0):
        self.log.append(["wine", *args])
        if args[:2] == ("reg", "add"):
            key, name, value = args[2], args[4], args[8]
            self.registry[(key, name)] = value
            return Proc(0, "", "")
        if args[:2] == ("reg", "query"):
            key, name = args[2], args[4]
            if (key, name) not in self.registry:
                return Proc(1, "", "not found")
            return Proc(0, f"{key}\n    {name}    REG_SZ    {self.registry[(key, name)]}", "")
        return Proc(0, "", "")


def rec(sandbox):
    return recipe_mod.load_default()


def test_desired_registry_sets_windows_versions_and_no_dxmt_overrides(sandbox):
    """The shipped recipe uses DXMT's builtin build, so the registry must carry
    the Windows versions and NOT a d3d11/dxgi override."""
    triples = bottle.desired_registry(rec(sandbox))
    flat = {(k.split("Wine")[-1], n): v for k, n, v in triples}
    assert flat[("", "Version")] == "win10"
    assert flat[(r"\AppDefaults\cs2.exe", "Version")] == "win8"
    assert not [key for key in flat if "DllOverrides" in key[0]]


def test_create_writes_state_and_registry(sandbox):
    runner = FakeRunner(sandbox.prefix)
    bottle.create(rec(sandbox), prefix=sandbox.prefix, runner=runner)
    assert ["wine", "wineboot", "--init"] == runner.log[0]
    state = bottle.read_state(sandbox.prefix)
    assert state["recipe_name"] == "cs2-default"
    assert state["recipe_hash"] == rec(sandbox).hash()
    assert runner.registry[(bottle.WINE_KEY, "Version")] == "win10"


def test_create_refuses_an_invalid_recipe(sandbox):
    bad = recipe_mod.loads("schema: 1\nkind: bottle\nname: bad\ndxmt:\n  build: prefix\n")
    with pytest.raises(recipe_mod.RecipeError):
        bottle.create(bad, prefix=sandbox.prefix, runner=FakeRunner(sandbox.prefix))


def test_dry_run_touches_nothing(sandbox):
    bottle.create(rec(sandbox), prefix=sandbox.prefix, dry_run=True,
                  runner=FakeRunner(sandbox.prefix, dry_run=True))
    assert not bottle.state_file(sandbox.prefix).exists()


def test_diff_finds_drift_and_repair_fixes_it(sandbox):
    recipe = rec(sandbox)
    runner = FakeRunner(sandbox.prefix)
    bottle.create(recipe, prefix=sandbox.prefix, runner=runner)
    assert bottle.diff(recipe, sandbox.prefix, runner) == {}

    runner.registry[(bottle.WINE_KEY + r"\AppDefaults\cs2.exe", "Version")] = "win10"
    drift = bottle.diff(recipe, sandbox.prefix, runner)
    assert r"Wine\AppDefaults\cs2.exe\Version" in drift        # the audio fix was lost
    assert drift[r"Wine\AppDefaults\cs2.exe\Version"]["actual"] == "win10"

    result = bottle.repair(recipe, sandbox.prefix, runner)
    assert result["fixed"] == [r"Wine\AppDefaults\cs2.exe\Version"]
    assert bottle.diff(recipe, sandbox.prefix, runner) == {}


def fake_release(tmp_path):
    """The layout of a real dxmt-vX-builtin.tar.gz."""
    source = tmp_path / "dxmt"
    (source / "x86_64-unix").mkdir(parents=True)
    (source / "x86_64-windows").mkdir(parents=True)
    (source / "i386-windows").mkdir(parents=True)
    (source / "x86_64-unix" / "winemetal.so").write_bytes(b"so")
    for name in ("winemetal.dll", "d3d11.dll", "dxgi.dll", "d3d10core.dll"):
        (source / "x86_64-windows" / name).write_bytes(b"dll64")
        (source / "i386-windows" / name).write_bytes(b"dll32")
    return source


def fake_wine(tmp_path):
    root = tmp_path / "wine"
    for abi in ("x86_64-unix", "x86_64-windows", "i386-windows"):
        (root / "lib" / "wine" / abi).mkdir(parents=True)
    (root / "bin").mkdir()
    return root


def test_install_dxmt_rejects_a_directory_that_is_not_a_release(sandbox, tmp_path):
    source = tmp_path / "dxmt"
    (source / "x64").mkdir(parents=True)
    (source / "x64" / "d3d11.dll").write_bytes(b"dll")
    with pytest.raises(bottle.BottleError) as exc:
        bottle.install_dxmt(rec(sandbox), source, sandbox.prefix, wine=fake_wine(tmp_path))
    assert "x86_64-unix" in str(exc.value)


def test_builtin_build_installs_into_the_wine_tree(sandbox, tmp_path):
    """The published release is the builtin build: the DLLs belong to Wine, and
    only winemetal.dll is additionally placed in the prefix (DXMT wiki)."""
    source, wine = fake_release(tmp_path), fake_wine(tmp_path)
    copied = bottle.install_dxmt(rec(sandbox), source, sandbox.prefix, wine=wine)
    assert (wine / "lib" / "wine" / "x86_64-unix" / "winemetal.so").is_file()
    assert (wine / "lib" / "wine" / "x86_64-windows" / "d3d11.dll").is_file()
    assert (wine / "lib" / "wine" / "i386-windows" / "dxgi.dll").is_file()
    system32 = sandbox.prefix / "drive_c" / "windows" / "system32"
    assert (system32 / "winemetal.dll").is_file()
    assert not (system32 / "d3d11.dll").exists()   # would shadow the builtin
    assert len(copied) == 10


def test_builtin_build_without_a_wine_tree_is_an_error(sandbox, tmp_path, monkeypatch):
    monkeypatch.setattr(bottle, "which", lambda name: None)
    with pytest.raises(bottle.BottleError) as exc:
        bottle.install_dxmt(rec(sandbox), fake_release(tmp_path), sandbox.prefix)
    assert "--wine-root" in str(exc.value)


def test_prefix_build_installs_into_system32(sandbox, tmp_path):
    source, wine = fake_release(tmp_path), fake_wine(tmp_path)
    prefix_recipe = recipe_mod.loads(
        rec(sandbox).dumps().replace("build: builtin", "build: prefix").replace(
            "  dll_overrides: {}", '  dll_overrides:\n    d3d11: "native,builtin"\n'
                                   '    dxgi: "native,builtin"'))
    bottle.install_dxmt(prefix_recipe, source, sandbox.prefix, wine=wine)
    system32 = sandbox.prefix / "drive_c" / "windows" / "system32"
    syswow64 = sandbox.prefix / "drive_c" / "windows" / "syswow64"
    assert (system32 / "d3d11.dll").is_file() and (syswow64 / "dxgi.dll").is_file()
    # winemetal.so can only be loaded by Wine's unix side, so it stays in the tree
    assert (wine / "lib" / "wine" / "x86_64-unix" / "winemetal.so").is_file()


def test_wine_root_resolution_order(sandbox, tmp_path, monkeypatch):
    """The launcher app runs without the engine on PATH, so `which wine` cannot be
    the only source - the bottle records what it was built with."""
    root = fake_wine(tmp_path)
    (root / "bin" / "wine").write_text("#!/bin/sh\n")

    monkeypatch.setattr(bottle, "which", lambda name: None)
    assert bottle.wine_root() is None                      # nothing known yet

    monkeypatch.setattr(bottle, "which", lambda name: str(root / "bin" / "wine"))
    assert bottle.wine_root() == root                      # from PATH

    recorded = fake_wine(tmp_path / "recorded")
    from cs2kit.util import write_json
    write_json(bottle.state_file(sandbox.prefix), {"wine_root": str(recorded)})
    assert bottle.wine_root() == recorded                  # the bottle wins over PATH

    assert bottle.wine_root(str(root)) == root             # explicit wins over both
    assert bottle.wine_root(str(tmp_path / "nope")) is None


def test_drift_check_states(sandbox):
    check = bottle.drift_check(prefix=sandbox.prefix)
    assert check.status == FAIL and check.fix == "cs2kit bottle create"

    (sandbox.prefix / "system.reg").write_text("WINE REGISTRY")
    assert bottle.drift_check(prefix=sandbox.prefix).status == WARN  # not built by cs2kit

    bottle.create(rec(sandbox), prefix=sandbox.prefix, runner=FakeRunner(sandbox.prefix))
    assert bottle.drift_check(prefix=sandbox.prefix).status == PASS


def test_cmd_diff_exit_codes(sandbox, monkeypatch, capsys):
    monkeypatch.setattr(bottle, "which", lambda name: None)  # no wine on this machine
    args = argparse.Namespace(recipe=None, prefix=str(sandbox.prefix), json=False, dry_run=False)
    assert bottle.cmd_diff(args) == EXIT_NOT_READY          # no prefix yet
    (sandbox.prefix / "system.reg").write_text("WINE REGISTRY")
    assert bottle.cmd_diff(args) == EXIT_FAIL               # unreadable registry is drift
    assert "expected" in capsys.readouterr().out


def test_link_library_maps_a_drive_and_refuses_nonsense(sandbox, tmp_path):
    (sandbox.prefix / "dosdevices").mkdir(parents=True)
    (sandbox.steam / "steamapps").mkdir(exist_ok=True)
    result = bottle.link_library(sandbox.prefix, sandbox.steam, "s")
    link = sandbox.prefix / "dosdevices" / "s:"
    assert link.is_symlink() and link.resolve() == sandbox.steam.resolve()
    assert result["steamapps"] == "S:\\steamapps"

    # re-mapping is idempotent, not an error
    bottle.link_library(sandbox.prefix, sandbox.steam, "s")

    for bad_letter in ("c", "zz", "1"):
        with pytest.raises(bottle.BottleError):
            bottle.link_library(sandbox.prefix, sandbox.steam, bad_letter)
    with pytest.raises(bottle.BottleError):
        bottle.link_library(sandbox.prefix, tmp_path / "nope", "t")
    plain = tmp_path / "not-a-library"
    plain.mkdir()
    with pytest.raises(bottle.BottleError) as exc:
        bottle.link_library(sandbox.prefix, plain, "t")
    assert "steamapps" in str(exc.value)


def test_dxmt_install_backs_up_the_wine_dlls_it_replaces(sandbox, tmp_path):
    """Without a backup, "is DXMT the problem?" needs a fresh Wine download."""
    source, wine = fake_release(tmp_path), fake_wine(tmp_path)
    original = wine / "lib" / "wine" / "x86_64-windows" / "d3d11.dll"
    original.write_bytes(b"WINE-OWN-D3D11")

    bottle.install_dxmt(rec(sandbox), source, sandbox.prefix, wine=wine)
    assert original.read_bytes() == b"dll64"                      # DXMT is in place
    slot = wine / bottle.BACKUP_DIR / "x86_64-windows" / "d3d11.dll"
    assert slot.read_bytes() == b"WINE-OWN-D3D11"                 # Wine's own is safe

    # a second install must not overwrite the backup with DXMT's own copy
    bottle.install_dxmt(rec(sandbox), source, sandbox.prefix, wine=wine)
    assert slot.read_bytes() == b"WINE-OWN-D3D11"

    restored = bottle.restore_wine_dlls(wine)
    assert original.read_bytes() == b"WINE-OWN-D3D11"
    assert str(original) in restored


def test_restore_without_a_backup_explains_itself(sandbox, tmp_path):
    with pytest.raises(bottle.BottleError) as exc:
        bottle.restore_wine_dlls(fake_wine(tmp_path))
    assert "re-extract the Wine tarball" in str(exc.value)


def test_link_steamapps_refuses_the_macos_library_by_default(sandbox):
    (sandbox.prefix / "drive_c" / "Program Files (x86)" / "Steam").mkdir(parents=True)
    (sandbox.steam / "steamapps" / "common").mkdir(parents=True, exist_ok=True)
    with pytest.raises(bottle.BottleError) as exc:
        bottle.link_steamapps(sandbox.prefix, sandbox.steam / "steamapps")
    assert "macOS Steam will delete" in str(exc.value)
    # explicit opt-in still works, for someone who knows what they are doing
    bottle.link_steamapps(sandbox.prefix, sandbox.steam / "steamapps", allow_macos_library=True)


def test_link_steamapps_defaults_to_a_bottle_only_library(sandbox, monkeypatch, tmp_path):
    monkeypatch.setenv("CS2KIT_LIBRARY", str(tmp_path / "lib"))
    (sandbox.prefix / "drive_c" / "Program Files (x86)" / "Steam").mkdir(parents=True)
    result = bottle.link_steamapps(sandbox.prefix)
    assert result["target"] == str(tmp_path / "lib" / "steamapps")
    assert (tmp_path / "lib" / "steamapps" / "libraryfolder.vdf").is_file()


def test_migrate_moves_the_game_and_its_manifest_out(sandbox, monkeypatch, tmp_path):
    monkeypatch.setenv("CS2KIT_LIBRARY", str(tmp_path / "lib"))
    game = sandbox.steam / "steamapps" / "common" / "Counter-Strike Global Offensive"
    (game / "game").mkdir(parents=True)
    (sandbox.steam / "steamapps" / "appmanifest_730.acf").write_text('"AppState" { }')
    result = bottle.migrate_macos_install()
    assert len(result["moved"]) == 2
    assert (tmp_path / "lib" / "steamapps" / "common" / game.name / "game").is_dir()
    assert not game.exists()
    assert not (sandbox.steam / "steamapps" / "appmanifest_730.acf").exists()
    # idempotent: a second run finds nothing to do
    assert bottle.migrate_macos_install()["moved"] == []


def test_library_conflict_flags_crossover_symlink_and_allows_real_dir(sandbox, tmp_path):
    steam_dir = sandbox.prefix / "drive_c" / "Program Files (x86)" / "Steam"
    steam_dir.mkdir(parents=True)
    cx_target = tmp_path / "CrossOver" / "Bottles" / "Counter-Strike 2" / "drive_c" / "Program Files (x86)" / "Steam" / "steamapps"
    cx_target.mkdir(parents=True)
    link = steam_dir / "steamapps"
    link.symlink_to(cx_target)
    assert bottle.library_conflict(sandbox.prefix) == str(cx_target.resolve())

    link.unlink()
    link.mkdir()
    assert bottle.library_conflict(sandbox.prefix) is None


def test_create_binds_explicit_wine_and_places_builtin_dxmt_before_wineboot(sandbox, tmp_path, monkeypatch):
    from pathlib import Path

    from cs2kit.util import Proc, write_json

    old_wine = fake_wine(tmp_path / "old-wine")
    (old_wine / "bin" / "wine").write_text("#!/bin/sh\nexit 1\n")
    write_json(bottle.state_file(sandbox.prefix), {"wine_root": str(old_wine)})

    new_wine = fake_wine(tmp_path / "new-wine")
    (new_wine / "bin" / "wine").write_text("#!/bin/sh\nexit 0\n")
    dxmt = fake_release(tmp_path)

    observed = []

    def fake_run(cmd, timeout=180.0, env=None):
        dxmt_placed = (new_wine / "lib" / "wine" / "x86_64-windows" / "d3d11.dll").is_file()
        observed.append((cmd[0], cmd[1:], dxmt_placed))
        if cmd[1:3] == ["wineboot", "--init"]:
            # Simulate wineboot writing a stock file into system32 before post-boot copy.
            sys32 = sandbox.prefix / "drive_c" / "windows" / "system32"
            sys32.mkdir(parents=True, exist_ok=True)
            (sys32 / "winemetal.dll").write_bytes(b"stock-wine")
        return Proc(0, "", "")

    monkeypatch.setattr(bottle, "run", fake_run)
    res = bottle.create(rec(sandbox), prefix=sandbox.prefix, dxmt_source=dxmt, wine=new_wine)

    assert observed[0][0] == str(new_wine / "bin" / "wine")
    assert observed[0][1] == ["wineboot", "--init"]
    assert observed[0][2] is True
    assert Path(res["state"]["wine_root"]) == new_wine
    assert (sandbox.prefix / "drive_c" / "windows" / "system32" / "winemetal.dll").read_bytes() == b"dll64"


def test_wine_runtime_env_prefers_lib64_and_create_disables_services(sandbox, tmp_path):
    wine = fake_wine(tmp_path / "wine11")
    (wine / "lib64").mkdir()
    runtime = bottle.wine_runtime_env(wine, "/usr/bin")
    assert runtime["DYLD_FALLBACK_LIBRARY_PATH"] == f"{wine / 'lib64'}:{wine / 'lib'}"
    assert runtime["WINELOADER"] == str(wine / "bin" / "wine")
    assert runtime["WINESERVER"] == str(wine / "bin" / "wineserver")
    assert runtime["WINEDLLPATH"] == str(wine / "lib" / "wine")

    runner = FakeRunner(sandbox.prefix)
    bottle.create(rec(sandbox), prefix=sandbox.prefix, runner=runner)
    for svc in bottle.DISABLED_SERVICES:
        assert runner.registry[(f"{bottle.SERVICES_KEY}\\{svc}", "Start")] == "4"
    assert runner.registry[(bottle.STEAM_VALVE_KEY, "GPUAccelWebViewsV3")] == "0"


def test_detect_dxmt_version_reads_embedded_tag_and_falls_back(sandbox, tmp_path):
    tagged = tmp_path / "dxmt-v080"
    (tagged / "x86_64-windows").mkdir(parents=True)
    (tagged / "x86_64-windows" / "d3d11.dll").write_bytes(b"prefix\x00DXMT D3D\x00v0.80\x00suffix")
    assert bottle.detect_dxmt_version(tagged) == "v0.80"

    nightly = tmp_path / "dxmt-main"
    (nightly / "x86_64-windows").mkdir(parents=True)
    (nightly / "x86_64-windows" / "d3d11.dll").write_bytes(b"prefix\x00DXMT D3D\x000df86108\x00suffix")
    assert bottle.detect_dxmt_version(nightly) == "main-0df86108"

    clang_lto = tmp_path / "dxmt-clang-lto"
    (clang_lto / "x86_64-windows").mkdir(parents=True)
    (clang_lto / "x86_64-windows" / "d3d11.dll").write_bytes(b"prefix\x00DXMT D3D\x00 FL_\x00 \x000df8610\x00suffix")
    assert bottle.detect_dxmt_version(clang_lto) == "main-0df8610"

    fallback = fake_release(tmp_path)
    assert bottle.detect_dxmt_version(fallback) is None
    res = bottle.create(
        rec(sandbox), prefix=sandbox.prefix, dxmt_source=fallback,
        wine=fake_wine(tmp_path), runner=FakeRunner(sandbox.prefix),
    )
    assert res["state"]["dxmt_version"] == "v0.80"


def test_ensure_wine_game_bundle_builds_unmodified_loader_and_updates_wineloader(sandbox, tmp_path, monkeypatch):
    from pathlib import Path

    monkeypatch.delenv("CS2KIT_GAME_MODE", raising=False)
    wine = fake_wine(tmp_path / "wine-game")
    (wine / "lib" / "wine" / "x86_64-unix").mkdir(parents=True, exist_ok=True)
    (wine / "lib64").mkdir(exist_ok=True)
    (wine / "share" / "wine").mkdir(parents=True, exist_ok=True)
    raw_bytes = b"SIGNED_WINE_LOADER_BYTES"
    (wine / "bin" / "wine").write_bytes(raw_bytes)

    assert bottle.wine_loader_bin(wine) == wine / "bin" / "wine"
    bundled = bottle.ensure_wine_game_bundle(wine)
    assert bundled == wine / "CS2KitWine.app" / "Contents" / "MacOS" / "wine"
    assert bundled.is_file()
    assert bundled.read_bytes() == raw_bytes

    plist = (wine / "CS2KitWine.app" / "Contents" / "Info.plist").read_text()
    assert "<key>LSSupportsGameMode</key><true/>" in plist
    assert "<key>GCSupportsGameMode</key><true/>" in plist
    assert "public.app-category.action-games" in plist
    assert "NSMicrophoneUsageDescription" in plist
    assert "LSUIElement" not in plist

    contents = wine / "CS2KitWine.app" / "Contents"
    assert (contents / "lib").is_symlink() and (contents / "lib").readlink() == Path("..") / ".." / "lib"
    assert (contents / "lib64").is_symlink() and (contents / "lib64").readlink() == Path("..") / ".." / "lib64"
    assert (contents / "share").is_symlink() and (contents / "share").readlink() == Path("..") / ".." / "share"

    # Voice-safe default uses bin/wine and omits CS2KIT_GAME_LOADER even when CS2KitWine.app exists.
    assert bottle.wine_loader_bin(wine) == wine / "bin" / "wine"
    default_env = bottle.wine_runtime_env(wine)
    assert default_env["WINELOADER"] == str(wine / "bin" / "wine")
    assert "CS2KIT_GAME_LOADER" not in default_env

    # Opt-in via parameter or CS2KIT_GAME_MODE=1 activates CS2KitWine.app + CS2KIT_GAME_LOADER.
    assert bottle.wine_loader_bin(wine, game_mode=True) == bundled
    gm_env = bottle.wine_runtime_env(wine, game_mode=True)
    assert gm_env["WINELOADER"] == str(bundled)
    assert gm_env["CS2KIT_GAME_LOADER"] == str(bundled)
    monkeypatch.setenv("CS2KIT_GAME_MODE", "1")
    assert bottle.wine_loader_bin(wine) == bundled
    assert bottle.wine_runtime_env(wine)["CS2KIT_GAME_LOADER"] == str(bundled)
    monkeypatch.delenv("CS2KIT_GAME_MODE", raising=False)
    assert bottle._wine_root_from_binary(bundled) == wine

    # Explicit game_mode=False still writes disabled plist metadata when requested.
    bottle.ensure_wine_game_bundle(wine, game_mode=False)
    off_plist = (wine / "CS2KitWine.app" / "Contents" / "Info.plist").read_text()
    assert "<key>LSSupportsGameMode</key><false/>" in off_plist
    assert "<key>GCSupportsGameMode</key><false/>" in off_plist
    assert "public.app-category.utilities" in off_plist


def test_builtin_install_syncs_stale_system32_graphics_dlls(sandbox, tmp_path):
    source, wine = fake_release(tmp_path), fake_wine(tmp_path)
    system32 = sandbox.prefix / "drive_c" / "windows" / "system32"
    syswow64 = sandbox.prefix / "drive_c" / "windows" / "syswow64"
    system32.mkdir(parents=True, exist_ok=True)
    syswow64.mkdir(parents=True, exist_ok=True)
    for name in ("d3d11.dll", "dxgi.dll", "d3d10core.dll"):
        (system32 / name).write_bytes(b"OLD-V080-DLL")
    (syswow64 / "d3d11.dll").write_bytes(b"OLD-V080-DLL32")

    copied = bottle.install_dxmt(rec(sandbox), source, sandbox.prefix, wine=wine)
    assert len(copied) == 10
    assert (system32 / "winemetal.dll").read_bytes() == b"dll64"
    for name in ("d3d11.dll", "dxgi.dll", "d3d10core.dll"):
        assert (system32 / name).read_bytes() == b"dll64"
    assert (syswow64 / "d3d11.dll").read_bytes() == b"dll32"

    # On an already-booted prefix, missing DXMT DLLs in system32/syswow64 are also restored.
    (sandbox.prefix / "system.reg").write_text("WINE REGISTRY")
    (system32 / "d3d11.dll").unlink()
    assert not (syswow64 / "dxgi.dll").exists()
    bottle.install_dxmt(rec(sandbox), source, sandbox.prefix, wine=wine)
    assert (system32 / "d3d11.dll").read_bytes() == b"dll64"
    assert (syswow64 / "dxgi.dll").read_bytes() == b"dll32"


def test_patch_adhoc_wine_info_plist_updates_adhoc_and_skips_hardened(tmp_path, monkeypatch):
    import struct
    from cs2kit.util import Proc

    def make_macho(plist_bytes: bytes, slot_size: int = 960) -> bytes:
        assert len(plist_bytes) <= slot_size
        foff = 32 + 72 + 80
        seg = bytearray(72)
        struct.pack_into("<II16s", seg, 0, 0x19, 72 + 80, b"__TEXT")
        struct.pack_into("<I", seg, 64, 1)
        sect = bytearray(80)
        struct.pack_into("<16s16sQQI", sect, 0, b"__info_plist", b"__TEXT", 0x100000000 + foff, slot_size, foff)
        hdr = struct.pack("<IIIIIIII", 0xFEEDFACF, 0x01000007, 3, 2, 1, 72 + 80, 0, 0)
        return hdr + bytes(seg) + bytes(sect) + plist_bytes.ljust(slot_size, b"\n")

    wine = fake_wine(tmp_path / "wine-adhoc")
    (wine / "lib" / "wine" / "x86_64-unix").mkdir(parents=True, exist_ok=True)
    raw = make_macho(b"<plist><dict><key>CFBundleIdentifier</key><string>org.winehq.wine</string>"
                     b"<key>LSUIElement</key><string>1</string></dict></plist>")
    (wine / "bin" / "wine").write_bytes(raw)

    calls = []

    def fake_run(cmd, timeout=10, **_kw):
        calls.append(cmd)
        if cmd[1:2] == ["-dv"]:
            return Proc(0, "", "Signature=adhoc\nTeamIdentifier=not set\nflags=0x2(adhoc)\n")
        return Proc(0, "", "")

    monkeypatch.setattr(bottle, "which", lambda name: "/usr/bin/codesign" if name == "codesign" else None)
    monkeypatch.setattr(bottle, "run", fake_run)
    bundled = bottle.ensure_wine_game_bundle(wine)
    patched = bundled.read_bytes()
    assert len(patched) == len(raw)
    assert b"LSUIElement" not in patched
    assert b"org.cs2kit.winehost" in patched
    assert b"<key>LSSupportsGameMode</key><true/>" in patched
    assert any(c[:3] == ["/usr/bin/codesign", "--force", "--sign"] for c in calls)

    # Hardened Runtime / TeamID binary must never be modified or re-signed.
    calls.clear()
    hardened = fake_wine(tmp_path / "wine-hardened")
    (hardened / "lib" / "wine" / "x86_64-unix").mkdir(parents=True, exist_ok=True)
    (hardened / "bin" / "wine").write_bytes(raw)

    def fake_run_hardened(cmd, timeout=10, **_kw):
        calls.append(cmd)
        return Proc(0, "", "flags=0x10000(runtime)\nTeamIdentifier=9C6B7X7Z8E\n")

    monkeypatch.setattr(bottle, "run", fake_run_hardened)
    bundled_h = bottle.ensure_wine_game_bundle(hardened)
    assert bundled_h.read_bytes() == raw
    assert not any(c[:3] == ["/usr/bin/codesign", "--force", "--sign"] for c in calls)


def test_ensure_wine_game_bundle_uses_adhoc_preloader_when_bin_lacks_plist(tmp_path, monkeypatch):
    import struct
    from cs2kit.util import Proc

    def make_macho(plist_bytes: bytes, slot_size: int = 960) -> bytes:
        foff = 32 + 72 + 80
        seg = bytearray(72)
        struct.pack_into("<II16s", seg, 0, 0x19, 72 + 80, b"__TEXT")
        struct.pack_into("<I", seg, 64, 1)
        sect = bytearray(80)
        struct.pack_into("<16s16sQQI", sect, 0, b"__info_plist", b"__TEXT", 0x100000000 + foff, slot_size, foff)
        hdr = struct.pack("<IIIIIIII", 0xFEEDFACF, 0x01000007, 3, 2, 1, 72 + 80, 0, 0)
        return hdr + bytes(seg) + bytes(sect) + plist_bytes.ljust(slot_size, b"\n")

    wine = fake_wine(tmp_path / "wine11-l2")
    unix_dir = wine / "lib" / "wine" / "x86_64-unix"
    unix_dir.mkdir(parents=True, exist_ok=True)
    # bin/wine is tools/wine/wine (no embedded __info_plist), preloader lives in x86_64-unix/wine
    (wine / "bin" / "wine").write_bytes(b"wrapper-no-plist")
    preloader_raw = make_macho(b"<plist><dict><key>CFBundleIdentifier</key><string>org.winehq.wine</string>"
                               b"<key>LSUIElement</key><string>1</string></dict></plist>")
    (unix_dir / "wine").write_bytes(preloader_raw)
    (unix_dir / "ntdll.so").write_bytes(b"ntdll")

    monkeypatch.setattr(bottle, "which", lambda name: "/usr/bin/codesign" if name == "codesign" else None)
    monkeypatch.setattr(
        bottle,
        "run",
        lambda cmd, timeout=10, **_kw: Proc(0, "", "Signature=adhoc\nflags=0x2(adhoc)\n")
        if cmd[1:2] == ["-dv"]
        else Proc(0, "", ""),
    )

    bundled = bottle.ensure_wine_game_bundle(wine)
    assert bundled is not None
    assert b"org.cs2kit.winehost" in bundled.read_bytes()
    assert b"LSUIElement" not in bundled.read_bytes()
    ntdll_link = bundled.parent / "ntdll.so"
    assert ntdll_link.is_symlink()
    assert str(ntdll_link.readlink()) == "../../../lib/wine/x86_64-unix/ntdll.so"


def test_create_and_repair_set_steam_cef_registry_dwords(sandbox):
    runner = FakeRunner(sandbox.prefix)
    bottle.create(rec(sandbox), prefix=sandbox.prefix, runner=runner)
    for key in ("GPUAccelWebViewsV3", "GPUAccelWebViews", "H264HWAccel", "SmoothScrollWebViews"):
        assert runner.registry[(bottle.STEAM_VALVE_KEY, key)] == "0"

    runner.registry[(bottle.STEAM_VALVE_KEY, "H264HWAccel")] = "1"
    runner.registry[(bottle.STEAM_VALVE_KEY, "SmoothScrollWebViews")] = "1"
    bottle.repair(rec(sandbox), prefix=sandbox.prefix, runner=runner)
    assert runner.registry[(bottle.STEAM_VALVE_KEY, "H264HWAccel")] == "0"
    assert runner.registry[(bottle.STEAM_VALVE_KEY, "SmoothScrollWebViews")] == "0"


def test_patch_steam_localconfig_updates_and_preserves_file():
    sample = (
        '"UserLocalConfigStore"\n'
        '{\n'
        '\t"system"\n'
        '\t{\n'
        '\t\t"EnableGameOverlay"\t\t"1"\n'
        '\t\t"PushToTalkKey"\t\t"0"\n'
        '\t}\n'
        '\t"Software"\n'
        '\t{\n'
        '\t\t"Valve"\n'
        '\t\t{\n'
        '\t\t\t"Steam"\n'
        '\t\t\t{\n'
        '\t\t\t\t"apps"\n'
        '\t\t\t\t{\n'
        '\t\t\t\t\t"730"\n'
        '\t\t\t\t\t{\n'
        '\t\t\t\t\t\t"LaunchOptions"\t\t"-novid -console"\n'
        '\t\t\t\t\t\t"EnableGameOverlay"\t\t"1"\n'
        '\t\t\t\t\t}\n'
        '\t\t\t\t}\n'
        '\t\t\t}\n'
        '\t\t}\n'
        '\t}\n'
        '\t"WebStorage"\n'
        '\t{\n'
        '\t\t"LibraryLowPerfMode"\t\t"0"\n'
        '\t\t"SteamVoiceSettings_1"\t\t"{\\"inputGain\\":0.86,\\"nested\\":\\"a}b\\"}"\n'
        '\t}\n'
        '}\n'
    )
    patched, changed = bottle.patch_steam_localconfig(sample, disable_overlay=True)
    assert set(changed) == {
        "system.EnableGameOverlay",
        "apps.730.EnableGameOverlay",
        "WebStorage.LibraryLowPerfMode",
        "WebStorage.LibraryLowBandwidthMode",
        "WebStorage.LibraryDisableCommunityContent",
    }
    assert '"SteamVoiceSettings_1"\t\t"{\\"inputGain\\":0.86,\\"nested\\":\\"a}b\\"}"' in patched
    assert '"LaunchOptions"\t\t"-novid -console"' in patched
    assert '"PushToTalkKey"\t\t"0"' in patched

    # Idempotent on second pass
    again, changed_again = bottle.patch_steam_localconfig(patched, disable_overlay=True)
    assert changed_again == []
    assert again == patched

    # Creates missing system and WebStorage blocks cleanly
    minimal = '"UserLocalConfigStore"\n{\n\t"Broadcast"\n\t{\n\t\t"Permissions"\t\t"1"\n\t}\n}\n'
    patched_min, changed_min = bottle.patch_steam_localconfig(minimal, disable_overlay=True)
    assert "system.EnableGameOverlay" in changed_min
    assert "WebStorage.LibraryLowPerfMode" in changed_min
    again_min, changed_min_again = bottle.patch_steam_localconfig(patched_min, disable_overlay=True)
    assert changed_min_again == []
    assert again_min == patched_min


def test_apply_steam_localconfig_respects_running_steam_and_repair(sandbox, monkeypatch):
    from cs2kit import play

    cfg = (sandbox.prefix / "drive_c" / "Program Files (x86)" / "Steam" /
           "userdata" / "251419532" / "config" / "localconfig.vdf")
    cfg.parent.mkdir(parents=True)
    original = '"UserLocalConfigStore"\n{\n\t"system"\n\t{\n\t\t"EnableGameOverlay"\t\t"1"\n\t}\n}\n'
    cfg.write_text(original, encoding="utf-8")

    monkeypatch.setattr(play, "steam_running", lambda *a: True)
    skipped = bottle.apply_steam_localconfig(sandbox.prefix)
    assert skipped["skipped_reason"] and not skipped["updated"]
    assert cfg.read_text(encoding="utf-8") == original

    monkeypatch.setattr(play, "steam_running", lambda *a: False)
    runner = FakeRunner(sandbox.prefix)
    bottle.create(rec(sandbox), prefix=sandbox.prefix, runner=runner)
    result = bottle.repair(rec(sandbox), prefix=sandbox.prefix, runner=runner)
    assert str(cfg) in result["steam_localconfig"]["updated"]
    assert cfg.with_name("localconfig.vdf.cs2kit-backup").is_file()
    updated_text = cfg.read_text(encoding="utf-8")
    assert '"EnableGameOverlay"\t\t"0"' in updated_text
    assert '"LibraryLowPerfMode"\t\t"1"' in updated_text
    assert '"LibraryLowBandwidthMode"\t\t"1"' in updated_text
    assert '"LibraryDisableCommunityContent"\t\t"1"' in updated_text


