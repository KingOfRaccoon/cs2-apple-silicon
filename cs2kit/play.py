"""`cs2kit play` - what the launcher app runs.

The app used to bake absolute paths at build time, which broke the moment the
game moved libraries: it reported `cs2.exe not found` at a path that no longer
held the game. Everything here is resolved at launch instead, and every failure
ends in a sentence a player can act on.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from cs2kit import bottle, integrity, probe, recipe as recipe_mod
from cs2kit.util import (EXIT_INTEGRITY, EXIT_NOT_READY, EXIT_OK, FAIL, PASS, WARN, emit_error, run,
                         which, wineprefix)

STEAM_BG_FLAGS = [
    "-no-cef-sandbox",
    "-cef-disable-gpu",
]
STEAM_POST_LOGIN_SETTLE = 2.0


def steam_client(prefix: Path) -> Optional[Path]:
    from cs2kit.launch import steam_exe

    return steam_exe(prefix)


def _pids(name: str) -> List[str]:
    """PIDs by exact process NAME.

    Deliberately not `pgrep -f`: that matches the whole command line, so any shell
    running a command that merely mentions `steam.exe` counts as Steam. That is
    not hypothetical - it made the launcher believe Steam was already running and
    silently skip starting it (measured 2026-08-25)."""
    return [p for p in run(["pgrep", "-ix", name], timeout=10).out.split() if p.isdigit()]


def game_running() -> bool:
    """Is CS2 up?

    Not `pgrep -ix cs2.exe`: when Steam launches the game the process carries its
    full Windows path (`C:\\Program Files (x86)\\Steam\\steamapps\\...\\cs2.exe`),
    so an exact-name match misses it entirely and CS2Kit reports "not running"
    while the game is on screen (measured 2026-08-26)."""
    listing = run(["ps", "-axo", "command="], timeout=15).out.splitlines()
    for line in listing:
        low = line.lower()
        if "cs2.exe" in low and " -lc " not in low and not low.startswith(("bash", "/bin/bash", "sh ")):
            return True
    return False


def steam_ready(prefix: Path, timeout: float = 90.0, min_offset: int = 0) -> bool:
    """Wait until the client has finished logging in after `min_offset` bytes.

    `-applaunch` sent too early is silently dropped, and sent while Steam still
    believes a previous session is alive it logs `WaitingPrevProcess` and does
    nothing. The client writes `Logged On` to its connection log when it is
    actually ready."""
    log = (Path(prefix) / "drive_c" / "Program Files (x86)" / "Steam" / "logs" /
           "connection_log.txt")
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            size = log.stat().st_size
            offset = min_offset if size >= min_offset else 0
            with open(log, "rb") as handle:
                handle.seek(offset)
                chunk = handle.read().decode("utf-8", errors="ignore")
            if "Logged On" in chunk[-8192:]:
                return True
        except OSError:
            pass
        time.sleep(3)
    return False


def _connection_logged_in(log: Path) -> bool:
    """Return True when the tail of connection_log.txt ends in an active login."""
    try:
        with open(log, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - 8192))
            chunk = handle.read().decode("utf-8", errors="ignore")
    except OSError:
        return False
    return chunk.rfind("Logged On") > chunk.rfind("Logged Off")


def steam_running() -> bool:
    """Is the Steam *client* up? `steamservice.exe` and `steamwebhelper.exe` are
    helpers that outlive it and must not be counted."""
    return bool(_pids("steam.exe"))


def clean_stale_steam() -> List[str]:
    """Compatibility hook: process names do not establish prefix ownership.

    Starting a game must never kill another bottle's helpers. Stop a stuck
    bottle explicitly with the prefix-scoped `cs2kit stop` command.
    """
    return []


def diagnose(prefix: Path) -> Optional[str]:
    """The first blocking problem, phrased for someone who just wants to play."""
    if not bottle.exists(prefix):
        return ("No Wine bottle yet. Run `cs2kit setup` in the project folder "
                "(about 10 minutes).")
    if steam_client(prefix) is None:
        return ("The Windows Steam client is not installed in the bottle. "
                "Run `cs2kit setup` to add it.")
    if probe.cs2_exe() is None:
        install = probe.cs2_install_dir()
        where = f" Found game files at {install} but no cs2.exe." if install else ""
        return ("Counter-Strike 2 is not installed in the bottle's Steam library." + where +
                " Open Steam (this app starts it), then install CS2 from your library.")
    return None


def build(prefix: Optional[Path] = None, profile: Optional[str] = None,
          extra: Optional[List[str]] = None) -> Dict[str, Any]:
    """Resolve everything needed to start the game, now, from disk."""
    prefix = Path(prefix or wineprefix())
    try:
        wine_root = bottle.wine_root(prefix=prefix)
    except TypeError:
        wine_root = bottle.wine_root()
    rec = (recipe_mod.resolve(profile) if profile else recipe_mod.load_default()).require_valid()
    env = {"WINEPREFIX": str(prefix), "WINEDEBUG": "-all", "WINEMSYNC": "1"}
    if rec:
        env.update({k: os.path.expandvars(str(v)) for k, v in rec.env.items()})
    if wine_root:
        env.update(bottle.wine_runtime_env(Path(wine_root), os.environ.get("PATH", "")))
    options = list((rec.launch_options if rec else []) or ["-novid", "-nojoy", "-console"])
    options += list(extra or [])
    bad = sorted(set(options) & recipe_mod.FORBIDDEN_LAUNCH_OPTIONS)
    if bad:
        raise recipe_mod.RecipeError(f"refusing to launch with {' '.join(bad)} (docs/architecture.md)")
    exe = probe.cs2_exe()
    return {"prefix": str(prefix), "wine_root": str(wine_root) if wine_root else None,
            "cs2_exe": str(exe) if exe else None, "env": env, "options": options,
            "profile": rec.name if rec else None}


def notify(message: str) -> None:
    """Surface a problem to someone who launched from Finder, not a terminal."""
    text = message.replace('"', "'").replace("\\", "/")
    subprocess.run(["osascript", "-e",
                    f'display dialog "{text}" with title "CS2Kit" buttons {{"OK"}} default button 1'],
                   capture_output=True, timeout=300)


def daemonize(log: Optional[Path] = None, debug_log: bool = False) -> None:
    """Detach from the caller so the work survives it.

    AppleScript's `do shell script` reaps whatever it started, even with
    `nohup ... &` - Steam launched that way logged in and vanished the moment the
    applet returned (measured 2026-08-25). A double fork with `setsid` reparents
    us to launchd, out of its reach."""
    if os.fork() > 0:
        os._exit(0)
    os.setsid()
    if os.fork() > 0:
        os._exit(0)
    if log is not None:
        handle = open(log, "a")
    elif debug_log or os.environ.get("CS2KIT_DEBUG_LOG") == "1":
        target = Path.home() / "CS2" / "cs2kit-app.log"
        target.parent.mkdir(parents=True, exist_ok=True)
        handle = open(target, "a")
    else:
        handle = open(os.devnull, "a")
    fd = handle.fileno()
    os.dup2(fd, 1)
    os.dup2(fd, 2)
    if fd > 2:
        handle.close()


def cmd_play(args) -> int:
    debug_log = bool(getattr(args, "debug_log", False) or os.environ.get("CS2KIT_DEBUG_LOG") == "1")
    if getattr(args, "detach", False) and not args.print_only:
        daemonize(debug_log=debug_log)
    prefix = Path(args.prefix) if args.prefix else wineprefix()

    verdict = integrity.verify()
    if (not args.print_only and verdict.status == WARN and verdict.baseline_buildid and verdict.buildid
            and verdict.baseline_buildid != verdict.buildid):
        # A new buildid means Steam updated the game - legitimate, and the only
        # honest response is to re-arm the guard against the new build. Tampering
        # *within* a build still fails, which is the case T-021 actually guards.
        try:
            new = integrity.create_baseline()
            print(f"cs2kit: CS2 updated {verdict.baseline_buildid} -> {verdict.buildid}; "
                  f"re-baselined {new.count} files")
            verdict = integrity.Verdict(
                status=PASS,
                checked=new.count,
                buildid=verdict.buildid,
                baseline_buildid=new.buildid,
                message=f"re-baselined {new.count} files for build {verdict.buildid}",
            )
        except integrity.IntegrityError as exc:
            print(f"cs2kit: could not re-baseline: {exc}")
    if verdict.status == FAIL and not args.force:
        # Fixing this needs Steam, so open it rather than leaving the player stuck
        # in front of a dialog telling them to use an app that is not running.
        client = steam_client(prefix)
        if client and not steam_running() and not args.print_only:
            _start_steam(prefix, client)
        message = (f"{verdict.message}. In Steam, right-click CS2 > Properties > "
                   "Installed Files > Verify integrity of game files.")
        if getattr(args, "gui", False) and not args.print_only:
            notify(message)
        return emit_error("play", message, EXIT_INTEGRITY, args.json)

    problem = diagnose(prefix)
    if problem and not args.start_steam_anyway:
        # Starting Steam is usually the fix, so do it before complaining about the game.
        client = steam_client(prefix)
        if not args.print_only and client and probe.cs2_exe() is None and not steam_running():
            _start_steam(prefix, client)
        if getattr(args, "gui", False) and not args.print_only:
            notify(problem)
        return emit_error("play", problem, EXIT_NOT_READY, args.json)

    if not args.print_only and getattr(args, "gui", False) and getattr(args, "direct", False):
        return emit_error(
            "play",
            "--direct cannot be used with --gui (direct cs2.exe launch bypasses Steam and triggers VAC session errors)",
            EXIT_NOT_READY,
            args.json,
        )
    try:
        plan = build(prefix, args.profile, args.extra)
    except recipe_mod.RecipeError as exc:
        return emit_error("play", str(exc), EXIT_NOT_READY, args.json)
    if not args.print_only and not args.steam_only and game_running():
        return emit_error(
            "play",
            "cs2.exe is already running; close it before starting a new session",
            EXIT_NOT_READY,
            args.json,
        )
    if not args.print_only:
        ensure_governor()
        cache = plan["env"].get("DXMT_SHADER_CACHE_PATH")
        if cache:
            Path(cache).mkdir(parents=True, exist_ok=True)
    client = steam_client(prefix)
    conn_log = prefix / "drive_c" / "Program Files (x86)" / "Steam" / "logs" / "connection_log.txt"
    try:
        conn_offset = conn_log.stat().st_size if conn_log.is_file() else 0
    except OSError:
        conn_offset = 0
    started_cold = False
    if not args.print_only and client and not steam_running():
        # --print-only promises "print the plan, start nothing" (docs/cli-reference.md),
        # measured 2026-09-16: it used to start a whole Steam client before printing.
        _start_steam(prefix, client, plan["env"], silent=False, debug_log=debug_log)
        started_cold = True

    if not args.print_only and not args.steam_only and not args.direct and client:
        if not started_cold and not _connection_logged_in(conn_log):
            steam_ready(prefix, min_offset=conn_offset)

    if args.steam_only:
        # Hand over to Steam and stop. Pressing Play in Steam is the only launch
        # path that gives the game its proper Steam context: launching cs2.exe
        # ourselves makes VAC report invalid signatures and refuse secure servers,
        # and the game starts with default settings (measured 2026-08-25).
        message = "Steam is open. Press Play on Counter-Strike 2 to start the game."
        if args.json or args.print_only:
            print(json.dumps({**plan, "via": "steam-ui"}, indent=2, sort_keys=True))
        elif getattr(args, "gui", False):
            notify(message)
        else:
            print(message)
        return EXIT_OK

    wine = (str(bottle.wine_loader_bin(Path(plan["wine_root"]))) if plan["wine_root"]
            else (which("wine") or "wine"))

    if args.direct:
        # Direct launch bypasses Steam's own app-launch path. VAC then reports
        # "game files have no signatures or invalid signatures" and refuses every
        # secure server, and the game starts with default settings because Steam
        # never synced the user's config (measured 2026-08-25). Offline use only.
        cmd = [wine, "cs2.exe", *plan["options"]]
        target_dir = Path(plan["cs2_exe"]).parent
    else:
        if client is None:
            return emit_error("play", "no Steam client in the bottle - run `cs2kit setup`",
                              EXIT_NOT_READY, args.json)
        cmd = [wine, str(client), "-no-cef-sandbox", "-cef-disable-gpu", "-applaunch", probe.APPID, *plan["options"]]
        target_dir = client.parent

    if args.json or args.print_only:
        print(json.dumps({**plan, "command": cmd, "via": "direct" if args.direct else "steam"},
                         indent=2, sort_keys=True))
        return EXIT_OK

    env = dict(os.environ)
    env.update(plan["env"])
    env.pop("PYTHONPATH", None)
    env.pop("PYTHONHOME", None)
    for toggle in ("ROSETTA_ADVERTISE_AVX", "DXMT_METALFX_SPATIAL_SWAPCHAIN"):
        if env.get(toggle) == "0":
            env.pop(toggle, None)
    cache = env.get("DXMT_SHADER_CACHE_PATH")
    if cache:
        Path(cache).mkdir(parents=True, exist_ok=True)
    os.chdir(target_dir)
    # Intentional process replacement with an argument array, not a shell.
    os.execve(cmd[0], cmd, env)  # nosec B606
    return EXIT_OK   # pragma: no cover - execve does not return


def governor_bin() -> Optional[Path]:
    override = os.environ.get("CS2KIT_GOVERNOR")
    if override is not None:
        return Path(override) if override else None
    candidate = Path.home() / ".local" / "bin" / "cs2_governor"
    return candidate if (candidate.is_file() and os.access(candidate, os.X_OK)) else None


def ensure_governor() -> Optional[int]:
    """Start native ~/.local/bin/cs2_governor if installed and not already running."""
    import subprocess
    pids = _pids("cs2_governor")
    if pids:
        return pids[0]
    binary = governor_bin()
    if binary is None:
        return None
    proc = subprocess.Popen(
        [str(binary)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return proc.pid


def _clear_wine_tcpip_domain(wine: str, prefix: Path, env: Dict[str, str]) -> None:
    """Keep wineserver warm across boot and clear Tcpip\\Parameters\\Domain.

    Wine's services.exe resets Domain='local' on every cold wineserver boot, causing
    Wine 10 winhttp WPAD DNS queries ('wpad.local') to stall against mDNS/TUN proxies.
    Stdio is redirected to DEVNULL because wineserver/services.exe inherit pipes.
    """
    if not (prefix / "system.reg").is_file():
        return
    wineserver = env.get("WINESERVER") or which("wineserver")
    try:
        if wineserver:
            subprocess.run(
                [wineserver, "-p20"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=env,
                timeout=5.0,
            )
        subprocess.run(
            [wine, "wineboot", "--init"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            timeout=20.0,
        )
        subprocess.run(
            [
                wine,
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
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            timeout=10.0,
        )
    except (OSError, subprocess.SubprocessError):
        return


def _start_steam(prefix: Path, client: Path, env: Optional[Dict[str, str]] = None,
                 silent: bool = False, debug_log: bool = False) -> None:
    clean_stale_steam()
    full = dict(os.environ)
    full.update(env or {"WINEPREFIX": str(prefix), "WINEMSYNC": "1", "WINEDEBUG": "-all"})
    full.pop("PYTHONPATH", None)
    full.pop("PYTHONHOME", None)
    for toggle in ("ROSETTA_ADVERTISE_AVX", "DXMT_METALFX_SPATIAL_SWAPCHAIN"):
        if full.get(toggle) == "0":
            full.pop(toggle, None)
    try:
        wine_root = bottle.wine_root(prefix=prefix)
    except TypeError:
        wine_root = bottle.wine_root()
    if wine_root:
        full.update(bottle.wine_runtime_env(Path(wine_root), full.get("PATH", "")))
    wine = str(bottle.wine_loader_bin(Path(wine_root))) if wine_root else (which("wine") or "wine")
    wine_root_low = str(wine_root).lower() if wine_root else ""
    if not ("crossover" in wine_root_low or "cx26" in wine_root_low):
        _clear_wine_tcpip_domain(wine, prefix, full)
    conn_log = prefix / "drive_c" / "Program Files (x86)" / "Steam" / "logs" / "connection_log.txt"
    try:
        conn_offset = conn_log.stat().st_size if conn_log.is_file() else 0
    except OSError:
        conn_offset = 0
    cmd = [wine, str(client), *STEAM_BG_FLAGS]
    if silent:
        cmd.append("-silent")
    if debug_log or os.environ.get("CS2KIT_DEBUG_LOG") == "1":
        log = Path.home() / "CS2" / "cs2kit-app.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "a") as handle:
            handle.write(f"starting Steam with {wine}\n")
            handle.flush()
            subprocess.Popen(cmd, cwd=str(client.parent),
                             stdout=handle, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                             env=full, start_new_session=True)
    else:
        subprocess.Popen(cmd, cwd=str(client.parent),
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                         env=full, start_new_session=True)
    for _ in range(20):
        time.sleep(2)
        if steam_running():
            if conn_log.is_file():
                if steam_ready(prefix, min_offset=conn_offset):
                    try:
                        settle = max(0.0, float(os.environ.get("CS2KIT_STEAM_SETTLE_SEC", STEAM_POST_LOGIN_SETTLE)))
                    except ValueError:
                        settle = STEAM_POST_LOGIN_SETTLE
                    if settle > 0:
                        time.sleep(settle)
            else:
                time.sleep(10)      # let the client finish logging in before -applaunch
            return


def register(subparsers) -> None:
    parser = subparsers.add_parser(
        "play", help="start CS2 through Steam (what the launcher app runs)",
        description="Resolves the bottle, the engine and the game at launch, verifies the guarded "
                    "binaries, starts Steam if needed, then asks Steam to launch the game.")
    parser.add_argument("--prefix", help="WINEPREFIX to use")
    parser.add_argument("--profile", help="profile whose env and launch options to use")
    parser.add_argument("--print-only", action="store_true", help="print the plan, start nothing")
    parser.add_argument("--force", action="store_true", help="start despite an integrity failure")
    parser.add_argument("--steam-only", action="store_true",
                        help="open Steam and stop - you press Play (the launcher app's default)")
    parser.add_argument("--direct", action="store_true",
                        help="start cs2.exe directly instead of through Steam. VAC then refuses "
                             "secure servers - offline testing only")
    parser.add_argument("--detach", action="store_true",
                        help="double-fork first, so an AppleScript applet cannot reap us")
    parser.add_argument("--gui", action="store_true",
                        help="report problems in a dialog (used by the launcher app)")
    parser.add_argument("--start-steam-anyway", action="store_true",
                        help="skip the readiness checks")
    parser.add_argument("--debug-log", action="store_true",
                        help="write launcher and Steam startup logs to ~/CS2/cs2kit-app.log")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("extra", nargs="*", help="extra launch options")
    parser.set_defaults(func=cmd_play)
