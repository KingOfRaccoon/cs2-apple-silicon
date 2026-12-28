"""`cs2kit governor` - compile, install, inspect, and stop native `cs2_governor`.

`scripts/cs2_governor.c` is a small macOS CoreAudio/process-priority daemon
that keeps `cs2.exe` and critical Wine threads on performance cores while
blocking Bluetooth HFP mic-hijack (which drops stereo A2DP to 16 kHz mono).
It requires no third-party libraries - only macOS Command Line Tools (`clang`).
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from cs2kit.util import (
    EXIT_FAIL,
    EXIT_OK,
    Proc,
    emit_error,
    repo_root,
    run,
    which,
)


class GovernorError(RuntimeError):
    pass


def default_source() -> Path:
    return repo_root() / "scripts" / "cs2_governor.c"


def configured_binary() -> Optional[Path]:
    """Resolve the governor binary path consistently with `play` and `doctor`.

    An explicit empty `CS2KIT_GOVERNOR=""` disables the governor (`None`).
    """
    override = os.environ.get("CS2KIT_GOVERNOR")
    if override is not None:
        return Path(override).expanduser() if override else None
    return Path.home() / ".local" / "bin" / "cs2_governor"


def _resolve_target(dest: Optional[str]) -> Path:
    if dest is not None:
        if not dest.strip():
            raise GovernorError("governor destination path must not be empty")
        return Path(dest).expanduser()
    resolved = configured_binary()
    if resolved is None:
        raise GovernorError("CS2KIT_GOVERNOR is empty (disabled); pass --dest to install")
    return resolved


def running_pids() -> List[int]:
    proc = run(["pgrep", "-u", str(os.getuid()), "-x", "cs2_governor"], timeout=5)
    if proc.code == 1:
        return []
    if not proc.ok:
        detail = proc.err or proc.out or f"exit {proc.code}"
        raise GovernorError(f"failed to query cs2_governor processes: {detail}")
    return [int(tok) for tok in proc.out.split() if tok.isdigit()]


def status(dest: Optional[str] = None, source: Optional[str] = None) -> Dict[str, Any]:
    if dest is not None:
        binary: Optional[Path] = _resolve_target(dest)
    else:
        binary = configured_binary()
    src = Path(source).expanduser() if source else default_source()
    pids = running_pids()
    installed = bool(binary and binary.is_file() and os.access(binary, os.X_OK))
    return {
        "binary": str(binary) if binary is not None else None,
        "installed": installed,
        "running": bool(pids),
        "pids": pids,
        "source": str(src),
        "source_exists": src.is_file(),
    }


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def stop_running(wait_timeout: float = 2.0) -> List[int]:
    pids = running_pids()
    stopped: List[int] = []
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
            stopped.append(pid)
        except ProcessLookupError:
            continue
        except OSError as exc:
            raise GovernorError(f"failed to stop cs2_governor pid {pid}: {exc}") from exc

    if stopped and wait_timeout > 0:
        deadline = time.monotonic() + wait_timeout
        remaining = list(stopped)
        while remaining and time.monotonic() < deadline:
            remaining = [pid for pid in remaining if _pid_alive(pid)]
            if remaining:
                time.sleep(0.05)
        if remaining:
            raise GovernorError(
                f"cs2_governor did not exit within {wait_timeout:.1f}s "
                f"(pid {', '.join(str(p) for p in remaining)})"
            )
    return stopped


def start_daemon(binary: Path) -> int:
    pids = running_pids()
    if pids:
        return pids[0]
    proc = subprocess.Popen(
        [str(binary)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    time.sleep(0.05)
    rc = proc.poll()
    if rc is not None:
        raise GovernorError(f"cs2_governor exited immediately after start (exit {rc})")
    return proc.pid


def install(
    dest: Optional[str] = None,
    source: Optional[str] = None,
    start: bool = False,
) -> Dict[str, Any]:
    src = Path(source).expanduser() if source else default_source()
    if not src.is_file():
        raise GovernorError(f"governor source not found: {src}")

    compiler = which("clang")
    if not compiler:
        raise GovernorError("clang not found - install Command Line Tools (`xcode-select --install`)")

    target = _resolve_target(str(dest) if dest is not None else None)
    if target.is_symlink():
        raise GovernorError(f"refusing to overwrite symlink: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)

    fd, tmp_name = tempfile.mkstemp(prefix=".cs2_governor.tmp.", dir=str(target.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)
    replaced = False
    try:
        cmd = [
            compiler,
            "-O2",
            "-Wall",
            "-Wextra",
            "-framework",
            "CoreAudio",
            "-framework",
            "CoreFoundation",
            "-o",
            str(tmp_path),
            str(src),
        ]
        res: Proc = run(cmd, timeout=120)
        if not res.ok:
            detail = res.err or res.out or f"exit {res.code}"
            raise GovernorError(f"failed to compile cs2_governor: {detail}")
        os.chmod(tmp_path, 0o755)
        os.replace(tmp_path, target)
        replaced = True
    finally:
        if not replaced:
            try:
                tmp_path.unlink()
            except OSError:
                pass

    started_pid: Optional[int] = None
    if start:
        stop_running()
        started_pid = start_daemon(target)

    info = status(dest=str(target), source=str(src))
    if started_pid is not None:
        info["started_pid"] = started_pid
    return info


def cmd_governor(args) -> int:
    action = getattr(args, "action", None) or "status"
    try:
        if action == "status":
            data = status(dest=getattr(args, "dest", None))
            if args.json:
                print(json.dumps(data, indent=2, sort_keys=True))
            else:
                if data["binary"] is None:
                    state = "disabled (CS2KIT_GOVERNOR is empty)"
                elif data["running"]:
                    state = f"running (pid {', '.join(str(p) for p in data['pids'])})"
                elif data["installed"]:
                    state = "installed, not running"
                else:
                    state = "not installed"
                suffix = f" ({data['binary']})" if data["binary"] else ""
                print(f"cs2_governor: {state}{suffix}")
            return EXIT_OK

        if action == "install":
            data = install(dest=args.dest, source=args.source, start=args.start)
            if args.json:
                print(json.dumps(data, indent=2, sort_keys=True))
            else:
                extra = f", started (pid {data['started_pid']})" if data.get("started_pid") else ""
                print(f"installed cs2_governor at {data['binary']}{extra}")
            return EXIT_OK

        if action == "stop":
            stopped = stop_running()
            data = {"stopped": stopped}
            if args.json:
                print(json.dumps(data, indent=2, sort_keys=True))
            else:
                print(f"stopped cs2_governor ({', '.join(str(p) for p in stopped)})" if stopped
                      else "cs2_governor is not running")
            return EXIT_OK
    except (GovernorError, OSError) as exc:
        return emit_error("governor", str(exc), EXIT_FAIL, args.json)
    return EXIT_OK


def register(subparsers) -> None:
    parser = subparsers.add_parser(
        "governor",
        help="compile, install, inspect, and stop native cs2_governor",
        description="Build and manage the optional macOS process-priority and Bluetooth A2DP governor.",
    )
    parser.add_argument("--json", action="store_true", default=False)
    parser.set_defaults(func=cmd_governor, action="status")
    sub = parser.add_subparsers(dest="action")

    p_status = sub.add_parser("status", help="report install path and running state")
    p_status.add_argument("--dest", help="binary path (default: ~/.local/bin/cs2_governor)")
    p_status.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p_status.set_defaults(func=cmd_governor, action="status")

    p_install = sub.add_parser("install", help="compile scripts/cs2_governor.c and install it")
    p_install.add_argument("--source", help="path to cs2_governor.c (default: scripts/cs2_governor.c)")
    p_install.add_argument("--dest", help="install path (default: ~/.local/bin/cs2_governor)")
    p_install.add_argument("--start", action="store_true", help="start (or restart) the daemon after installing")
    p_install.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p_install.set_defaults(func=cmd_governor, action="install")

    p_stop = sub.add_parser("stop", help="stop any running cs2_governor daemon")
    p_stop.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p_stop.set_defaults(func=cmd_governor, action="stop")
