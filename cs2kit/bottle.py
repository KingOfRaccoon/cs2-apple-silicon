"""T-006 / T-025 - build, inspect and repair the Wine prefix from the recipe.

`create` is the acceptance test for the whole recipe idea: a fresh bottle built
only from `profiles/bottle-recipe.yaml` must reach the CS2 main menu with no
manual step. `diff` is what makes that claim durable - it reports drift between
what the recipe says and what the prefix actually contains, which is also the
bottle-drift check `cs2kit doctor` runs (T-024).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import struct
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from cs2kit import probe, recipe as recipe_mod
from cs2kit.util import (EXIT_FAIL, EXIT_OK, FAIL, PASS, SKIP, WARN, Check,
                         Proc, emit_error, repo_root, run, state_dir, steam_root, which, wineprefix, write_json)

WINE_KEY = r"HKEY_CURRENT_USER\Software\Wine"
SERVICES_KEY = r"HKEY_LOCAL_MACHINE\System\CurrentControlSet\Services"
STEAM_VALVE_KEY = r"HKEY_CURRENT_USER\Software\Valve\Steam"
STEAM_REG_DWORDS = (
    ("GPUAccelWebViewsV3", 0),
    ("GPUAccelWebViews", 0),
    ("H264HWAccel", 0),
    ("SmoothScrollWebViews", 0),
)
STEAM_REG_CHECK_KEYS = ("GPUAccelWebViewsV3", "GPUAccelWebViews", "H264HWAccel")
STEAM_LOCALCONFIG_WEBSTORAGE = (
    ("LibraryLowPerfMode", "1"),
    ("LibraryLowBandwidthMode", "1"),
    ("LibraryDisableCommunityContent", "1"),
)
DISABLED_SERVICES = ("BITS", "Spooler", "wuauserv", "wineusb")
WINE_HOST_APP_NAME = "CS2KitWine.app"
_LSREGISTER = "/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"

def _wine_host_plist(game_mode: bool = True) -> str:
    """Build outer Info.plist for CS2KitWine.app (used when Game Mode is opted in)."""
    category = "public.app-category.action-games" if game_mode else "public.app-category.utilities"
    flag = "<true/>" if game_mode else "<false/>"
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key><string>Counter-Strike 2</string>
  <key>CFBundleDisplayName</key><string>Counter-Strike 2</string>
  <key>CFBundleIdentifier</key><string>org.cs2kit.winehost</string>
  <key>CFBundleVersion</key><string>1.0</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleExecutable</key><string>wine</string>
  <key>CFBundleIconFile</key><string>cs2kit</string>
  <key>LSMinimumSystemVersion</key><string>13.0</string>
  <key>LSApplicationCategoryType</key><string>{category}</string>
  <key>LSSupportsGameMode</key>{flag}
  <key>GCSupportsGameMode</key>{flag}
  <key>NSHighResolutionCapable</key><true/>
  <key>NSAppSleepDisabled</key><true/>
  <key>NSMicrophoneUsageDescription</key><string>Counter-Strike 2 voice chat microphone access.</string>
  <key>NSPrincipalClass</key><string>WineApplication</string>
</dict>
</plist>
"""


def _wine_host_embedded_plist(game_mode: bool = True) -> bytes:
    """Build embedded Mach-O __info_plist for CS2KitWine.app loader binaries."""
    category = b"public.app-category.action-games" if game_mode else b"public.app-category.utilities"
    flag = b"<true/>" if game_mode else b"<false/>"
    return (
        b'<?xml version="1.0" encoding="UTF-8"?>\n'
        b'<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
        b'"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
        b'<plist version="1.0"><dict>'
        b'<key>CFBundleExecutable</key><string>wine</string>'
        b'<key>CFBundleIdentifier</key><string>org.cs2kit.winehost</string>'
        b'<key>CFBundleName</key><string>Counter-Strike 2</string>'
        b'<key>CFBundlePackageType</key><string>APPL</string>'
        b'<key>CFBundleShortVersionString</key><string>1.0</string>'
        b'<key>CFBundleVersion</key><string>1.0</string>'
        b'<key>LSApplicationCategoryType</key><string>' + category + b'</string>'
        b'<key>LSSupportsGameMode</key>' + flag +
        b'<key>GCSupportsGameMode</key>' + flag +
        b'<key>NSAppSleepDisabled</key><true/>'
        b'<key>NSHighResolutionCapable</key><true/>'
        b'<key>NSPrincipalClass</key><string>WineApplication</string>'
        b'<key>NSMicrophoneUsageDescription</key><string>Counter-Strike 2 voice chat.</string>'
        b'</dict></plist>\n'
    )


WINE_HOST_PLIST = _wine_host_plist(True)
_WINE_HOST_EMBEDDED_PLIST = _wine_host_embedded_plist(True)


def game_mode_enabled() -> bool:
    """Return True only when macOS Game Mode is explicitly opted in (CS2KIT_GAME_MODE=1)."""
    return os.environ.get("CS2KIT_GAME_MODE", "").strip().lower() in ("1", "true", "yes", "on")


def wine_loader_bin(wine_root: Path, *, game_mode: Optional[bool] = None) -> Path:
    """Return CS2KitWine.app wineloader only when Game Mode is enabled, else bin/wine."""
    root = Path(wine_root)
    use_game_mode = game_mode_enabled() if game_mode is None else bool(game_mode)
    bundled = root / WINE_HOST_APP_NAME / "Contents" / "MacOS" / "wine"
    if use_game_mode and bundled.is_file():
        return bundled
    return root / "bin" / "wine"


def _wine_root_from_binary(wine_bin: Path) -> Path:
    p = Path(wine_bin)
    if (len(p.parts) >= 4 and p.parent.name == "MacOS"
            and p.parents[1].name == "Contents" and p.parents[2].name == WINE_HOST_APP_NAME):
        return p.parents[3]
    return p.parent.parent


def _replace_symlink(link_path: Path, target: Path) -> None:
    if link_path.is_symlink() or link_path.is_file():
        link_path.unlink()
    elif link_path.is_dir():
        shutil.rmtree(link_path)
    link_path.symlink_to(target)


def _find_macho64_info_plist(data: bytes) -> Optional[Tuple[int, int]]:
    """Locate the file offset and size of (__TEXT,__info_plist) in a 64-bit Mach-O."""
    if len(data) < 32:
        return None
    magic, _cputype, _cpusub, _filetype, ncmds, sizeofcmds, _flags, _reserved = struct.unpack_from("<IIIIIIII", data, 0)
    if magic != 0xFEEDFACF or 32 + sizeofcmds > len(data):
        return None
    offset = 32
    end = 32 + sizeofcmds
    for _ in range(ncmds):
        if offset + 8 > end:
            return None
        cmd, cmdsize = struct.unpack_from("<II", data, offset)
        if cmdsize < 8 or offset + cmdsize > end:
            return None
        if cmd == 0x19 and cmdsize >= 72:  # LC_SEGMENT_64
            segname = data[offset + 8:offset + 24].split(b"\x00", 1)[0]
            if segname == b"__TEXT":
                nsects = struct.unpack_from("<I", data, offset + 64)[0]
                sect_off = offset + 72
                for _ in range(nsects):
                    if sect_off + 80 > offset + cmdsize:
                        break
                    sectname = data[sect_off:sect_off + 16].split(b"\x00", 1)[0]
                    if sectname == b"__info_plist":
                        _addr, size, foff = struct.unpack_from("<QQI", data, sect_off + 32)
                        if foff + size <= len(data) and size > 0:
                            return foff, size
                        return None
                    sect_off += 80
        offset += cmdsize
    return None


def _is_adhoc_or_unsigned(wine_bin: Path) -> bool:
    """Return True only when the binary is unsigned or ad-hoc signed without Hardened Runtime."""
    codesign = which("codesign")
    if not codesign:
        return False
    proc = run([codesign, "-dv", str(wine_bin)], timeout=10)
    info = f"{proc.out}\n{proc.err}"
    if "code object is not signed at all" in info:
        return True
    if not proc.ok:
        return False
    if "flags=0x10000(runtime)" in info or "(runtime)" in info:
        return False
    for line in info.splitlines():
        if line.startswith("TeamIdentifier=") and line != "TeamIdentifier=not set":
            return False
    return "Signature=adhoc" in info or "flags=0x2(adhoc)" in info


def _patch_adhoc_wine_info_plist(wine_bin: Path, *, game_mode: bool = True) -> bool:
    """Strip embedded LSUIElement=1 from ad-hoc Mach-O loaders inside CS2KitWine.app.

    Upstream Wine/Sikarugir loaders bake `LSUIElement=1` and `org.winehq.wine`
    into `(__TEXT,__info_plist)`, which overrides the outer bundle Info.plist.
    Developer-ID and Hardened Runtime binaries (e.g. CrossOver) are never
    altered.
    """
    try:
        raw = wine_bin.read_bytes()
    except OSError:
        return False
    loc = _find_macho64_info_plist(raw)
    if not loc:
        return False
    foff, size = loc
    current = raw[foff:foff + size]
    if b"LSUIElement" not in current and b"org.winehq.wine" not in current:
        return False
    embedded = _wine_host_embedded_plist(game_mode)
    if len(embedded) > size:
        return False
    if not _is_adhoc_or_unsigned(wine_bin):
        return False

    codesign = which("codesign")
    if not codesign:
        return False
    patched = bytearray(raw)
    patched[foff:foff + size] = embedded + b"\n" * (size - len(embedded))
    try:
        wine_bin.write_bytes(bytes(patched))
        res = run([codesign, "--force", "--sign", "-", "--identifier", "org.cs2kit.winehost", str(wine_bin)],
                  timeout=10)
        if not res.ok:
            wine_bin.write_bytes(raw)
            return False
    except OSError:
        try:
            wine_bin.write_bytes(raw)
        except OSError:
            pass
        return False
    return True


def _select_game_bundle_loader(root: Path) -> Tuple[Path, bool]:
    """Pick the preloader binary for CS2KitWine.app on ad-hoc Wine 11 builds.

    Wine 11 separates `bin/wine` (`tools/wine/wine` with a 4 GB `__PAGEZERO`,
    unable to map `0x7ffe0000` directly) from `lib/wine/x86_64-unix/wine`
    (`loader/wine` with `WINE_RESERVE` and embedded `__info_plist`). Use the
    ad-hoc preloader + sibling `ntdll.so` symlink when `bin/wine` has no
    embedded plist, while leaving Developer-ID/Hardened CrossOver untouched.
    """
    src_wine = root / "bin" / "wine"
    unix_dir = root / "lib" / "wine" / "x86_64-unix"
    unix_preloader = unix_dir / "wine"
    unix_ntdll = unix_dir / "ntdll.so"
    if not unix_preloader.is_file() or not unix_ntdll.is_file():
        return src_wine, False
    try:
        bin_raw = src_wine.read_bytes()
    except OSError:
        return src_wine, False
    if _find_macho64_info_plist(bin_raw) is not None:
        return src_wine, False
    if not _is_adhoc_or_unsigned(unix_preloader):
        return src_wine, False
    return unix_preloader, True


def ensure_wine_game_bundle(wine_root: Path, *, game_mode: bool = True) -> Optional[Path]:
    """Wrap <wine_root>/bin/wine inside CS2KitWine.app for explicit opt-in macOS Game Mode."""
    root = Path(wine_root)
    src_wine = root / "bin" / "wine"
    if not src_wine.is_file() or not (root / "lib" / "wine").is_dir():
        return None
    loader_src, needs_ntdll_link = _select_game_bundle_loader(root)

    app_dir = root / WINE_HOST_APP_NAME
    contents = app_dir / "Contents"
    macos = contents / "MacOS"
    resources = contents / "Resources"
    macos.mkdir(parents=True, exist_ok=True)
    resources.mkdir(parents=True, exist_ok=True)

    dst_wine = macos / "wine"
    if dst_wine.exists() or dst_wine.is_symlink():
        dst_wine.unlink()
    # Preserve Developer ID / Hardened Runtime signatures verbatim; only patch
    # embedded LSUIElement=1 on ad-hoc Mach-O loaders while controlling Game Mode opt-in.
    shutil.copy2(loader_src, dst_wine)
    dst_wine.chmod(0o755)
    _patch_adhoc_wine_info_plist(dst_wine, game_mode=game_mode)

    ntdll_link = macos / "ntdll.so"
    if needs_ntdll_link:
        _replace_symlink(ntdll_link, Path("..") / ".." / ".." / "lib" / "wine" / "x86_64-unix" / "ntdll.so")
    elif ntdll_link.exists() or ntdll_link.is_symlink():
        ntdll_link.unlink()

    wineloader_link = macos / "wineloader"
    if wineloader_link.exists() or wineloader_link.is_symlink():
        wineloader_link.unlink()
    wineloader_link.symlink_to("wine")

    (contents / "Info.plist").write_text(_wine_host_plist(game_mode))
    (contents / "PkgInfo").write_text("APPL????")

    icon = repo_root() / "assets" / "cs2kit.icns"
    if icon.is_file():
        shutil.copy2(icon, resources / "cs2kit.icns")

    _replace_symlink(contents / "lib", Path("..") / ".." / "lib")
    for sub in ("lib64", "share"):
        if (root / sub).exists():
            _replace_symlink(contents / sub, Path("..") / ".." / sub)

    if not os.environ.get("PYTEST_CURRENT_TEST") and Path(_LSREGISTER).is_file():
        engines_dir = Path(state_dir()) / "engines"
        if engines_dir.is_dir():
            for sibling_app in sorted(engines_dir.glob(f"*/wswine.bundle/{WINE_HOST_APP_NAME}")):
                if sibling_app.resolve() != app_dir.resolve():
                    run([_LSREGISTER, "-u", str(sibling_app)], timeout=10)
        run([_LSREGISTER, "-u", str(app_dir)], timeout=10)
        run([_LSREGISTER, "-f", str(app_dir)], timeout=10)
    return dst_wine


def wine_runtime_env(wine_root: Path, base_path: Optional[str] = None,
                     *, game_mode: Optional[bool] = None) -> Dict[str, str]:
    """Runtime loader and DLL search environment for a Wine tree."""
    root = Path(wine_root)
    use_game_mode = game_mode_enabled() if game_mode is None else bool(game_mode)
    dyld_dirs = [str(root / "lib64"), str(root / "lib")] if (root / "lib64").is_dir() else [str(root / "lib")]
    env = {
        "DYLD_FALLBACK_LIBRARY_PATH": ":".join(dyld_dirs),
        "CX_ROOT": str(root),
        "WINELOADER": str(wine_loader_bin(root, game_mode=use_game_mode)),
        "WINESERVER": str(root / "bin" / "wineserver"),
        "WINEDLLPATH": str(root / "lib" / "wine"),
        "PATH": f"{root / 'bin'}:{base_path}" if base_path else str(root / "bin"),
    }
    bundled = root / WINE_HOST_APP_NAME / "Contents" / "MacOS" / "wine"
    if use_game_mode and bundled.is_file():
        env["CS2KIT_GAME_LOADER"] = str(bundled)
    return env

#: The one true install line. `brew install --cask gcenx/wine/wine-crossover` is
#: DEAD - the cask was deleted from the tap on 2026-04-16 and had shipped Wine
#: 8.0.1 anyway - and Homebrew's own wine casks are disabled on 2026-09-01 for
#: failing Gatekeeper. A tarball has neither problem and needs no admin rights.
INSTALL_HINT = "cs2kit engine install sikarugir-10"


class BottleError(RuntimeError):
    pass


@dataclass
class WineRunner:
    """Every wine invocation goes through here so it can be logged, dry-run and
    tested without Wine installed."""

    prefix: Path
    env: Dict[str, str] = field(default_factory=dict)
    dry_run: bool = False
    log: List[List[str]] = field(default_factory=list)
    wine: Optional[str] = None

    def __post_init__(self) -> None:
        self.prefix = Path(self.prefix)
        if not self.wine:
            try:
                root = wine_root(prefix=self.prefix)
            except TypeError:
                root = wine_root()
            if root and (root / "bin" / "wine").is_file():
                self.wine = str(root / "bin" / "wine")
            else:
                self.wine = which("wine")

    def available(self) -> bool:
        return bool(self.wine)

    def _env(self) -> Dict[str, str]:
        env = {"WINEPREFIX": str(self.prefix), "WINEDEBUG": "-all"}
        env.update({k: str(v) for k, v in self.env.items()})
        env["WINEPREFIX"] = str(self.prefix)
        if self.wine:
            root = _wine_root_from_binary(Path(self.wine))
            env.update(wine_runtime_env(root, os.environ.get("PATH", "")))
        return env

    def __call__(self, *args: str, timeout: float = 180.0) -> Proc:
        cmd = [self.wine or "wine", *args]
        self.log.append(cmd)
        if self.dry_run:
            return Proc(0, "", "")
        if not self.wine:
            raise BottleError(
                "wine is not installed - T-004. The Homebrew cask this project used to name was "
                "deleted upstream on 2026-04-16; install the tarball instead:\n  " + INSTALL_HINT)
        return run(cmd, timeout=timeout, env=self._env())

    # --- registry -----------------------------------------------------------
    def reg_add(self, key: str, name: str, value: str, timeout: float = 60.0) -> Proc:
        return self("reg", "add", key, "/v", name, "/t", "REG_SZ", "/d", value, "/f",
                    timeout=timeout)

    def reg_add_dword(self, key: str, name: str, value: int, timeout: float = 60.0) -> Proc:
        return self("reg", "add", key, "/v", name, "/t", "REG_DWORD", "/d", str(int(value)), "/f",
                    timeout=timeout)

    def reg_query(self, key: str, name: str) -> Optional[str]:
        proc = self("reg", "query", key, "/v", name, timeout=60.0)
        if self.dry_run or not proc.ok:
            return None
        for line in proc.out.splitlines():
            parts = line.split(None, 2)
            if len(parts) == 3 and parts[0].lower() == name.lower():
                return parts[2].strip()
            if len(parts) == 2 and parts[0].lower() == name.lower() and parts[1].upper() == "REG_SZ":
                return ""
        return None


def link_library(prefix: Path, target: Path, letter: str = "s") -> Dict[str, Any]:
    """Expose a macOS Steam library to the in-bottle Windows Steam client (T-008).

    This is how the 58 GB content depot already on disk gets reused instead of
    re-downloaded: Wine drives are just symlinks in `dosdevices`, so pointing one
    at the macOS Steam directory lets the Windows client add it as a library
    folder and fetch only the missing ~4.99 GB win64 depot."""
    prefix, target = Path(prefix), Path(target).expanduser()
    letter = letter.rstrip(":").lower()
    if len(letter) != 1 or not letter.isalpha():
        raise BottleError(f"drive letter must be a single letter, got {letter!r}")
    if letter in ("c", "z"):
        raise BottleError(f"{letter}: is Wine's own drive - pick another letter")
    if not target.is_dir():
        raise BottleError(f"{target} does not exist - point --path at the directory that "
                          "CONTAINS steamapps (usually ~/Library/Application Support/Steam)")
    if not (target / "steamapps").is_dir():
        raise BottleError(f"{target} has no steamapps/ - that is not a Steam library folder")
    dosdevices = prefix / "dosdevices"
    if not dosdevices.is_dir():
        raise BottleError(f"{prefix} is not a Wine prefix - run `cs2kit bottle create` first")
    link = dosdevices / f"{letter}:"
    if link.is_symlink() or link.exists():
        link.unlink()
    link.symlink_to(target)
    return {"letter": f"{letter.upper()}:", "target": str(target), "link": str(link),
            "windows_path": f"{letter.upper()}:\\", "steamapps": f"{letter.upper()}:\\steamapps"}


def state_file(prefix: Path) -> Path:
    return Path(prefix) / ".cs2kit" / "state.json"


def read_state(prefix: Optional[Path] = None) -> Dict[str, Any]:
    path = state_file(prefix or wineprefix())
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def exists(prefix: Optional[Path] = None) -> bool:
    return (Path(prefix or wineprefix()) / "system.reg").is_file()


# --- the recipe -> prefix mapping -------------------------------------------
def desired_registry(rec: recipe_mod.Recipe) -> List[Tuple[str, str, str]]:
    """(key, value-name, value) triples the recipe demands, in apply order."""
    out: List[Tuple[str, str, str]] = [(WINE_KEY, "Version", rec.windows_version)]
    for dll, mode in sorted(rec.dll_overrides.items()):
        out.append((WINE_KEY + r"\DllOverrides", dll, mode))
    for exe, settings in sorted(rec.app_defaults.items()):
        base = WINE_KEY + r"\AppDefaults" + "\\" + exe
        if settings.get("windows_version"):
            out.append((base, "Version", str(settings["windows_version"])))
        for dll, mode in sorted((settings.get("dll_overrides") or {}).items()):
            out.append((base + r"\DllOverrides", dll, str(mode)))
    return out


def wine_root(explicit: Optional[str] = None, prefix: Optional[Path] = None) -> Optional[Path]:
    """The Wine *installation* (the directory holding `bin/` and `lib/wine/`).

    DXMT's published build installs into this tree, not into the prefix, so
    CS2Kit has to know where Wine itself lives - not merely that `wine` is on
    PATH. A Gcenx tarball puts it at
    `<app>/Contents/Resources/wine`; a Homebrew cask or a source build puts it
    somewhere else entirely, which is why this is derived, never assumed."""
    def ok(path: Optional[Path]) -> Optional[Path]:
        if not path:
            return None
        path = Path(path).resolve()
        # A colon in a recorded path would add extra executable-search entries
        # when the selected installation's bin directory is added to PATH.
        if os.pathsep in str(path) or any(c in str(path) for c in "\r\n\0"):
            return None
        return path if (path / "lib" / "wine").is_dir() else None

    if explicit:
        return ok(Path(explicit).expanduser())
    # 1. what this bottle was built with. The launcher app runs without the engine
    #    on PATH, so `which wine` alone is not enough - that is what made the app
    #    fail to start Steam on 2026-08-25.
    recorded = read_state(prefix).get("wine_root")
    found = ok(Path(recorded)) if recorded else None
    if found:
        return found
    # 2. whatever is on PATH
    binary = which("wine")
    if binary:
        found = ok(Path(binary).resolve().parent.parent)
        if found:
            return found
    # 3. an engine installed by `cs2kit engine install`
    engines = Path(os.environ.get("CS2KIT_HOME", Path.home() / ".cs2kit")) / "engines"
    for meta in sorted(engines.glob("*/cs2kit-engine.json")):
        try:
            data = json.loads(meta.read_text())
            rec = ok(Path(data.get("wine_root", "")))
            if rec:
                return rec
        except Exception:
            pass
    for candidate in sorted(engines.glob("*/*/lib/wine")) + sorted(engines.glob("*/lib/wine")):
        root = candidate.parent.parent if candidate.parent.name == "lib" else candidate.parent
        res = ok(root)
        if res:
            return res
    return None


#: DXMT ships one directory per Wine ABI; these are the ones a 64-bit CS2 plus a
#: 32-bit Steam client need.
DXMT_ARCH_DIRS = {
    "x86_64-unix": Path("lib") / "wine" / "x86_64-unix",
    "x86_64-windows": Path("lib") / "wine" / "x86_64-windows",
    "i386-windows": Path("lib") / "wine" / "i386-windows",
}


#: Where the Wine DLLs that DXMT replaces are kept, so the swap is reversible.
BACKUP_DIR = Path("lib") / "wine" / ".cs2kit-original"


def backup_path(dest: Path) -> Optional[Path]:
    """The backup slot for a file DXMT is about to overwrite in the Wine tree."""
    parts = dest.parts
    if "wine" not in parts or dest.parent.parent.name != "wine":
        return None                      # not <wine-root>/lib/wine/<abi>/<file>
    root = dest.parent.parent.parent.parent   # .../lib/wine/<abi>/x -> wine root
    return root / BACKUP_DIR / dest.parent.name / dest.name


def backup(dest: Path) -> Optional[Path]:
    """Copy Wine's own DLL aside before DXMT replaces it - once, never twice.

    Installing DXMT's builtin build *overwrites* Wine's `d3d11.dll`/`dxgi.dll`.
    Without this, "is DXMT the problem?" cannot be answered without
    re-downloading the Wine tarball - which is exactly the position CS2Kit's
    author ended up in on 2026-08-24 when Steam's window came up black."""
    slot = backup_path(dest)
    if slot is None or not dest.is_file() or slot.exists():
        return None
    slot.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(dest, slot)
    return slot


def restore_wine_dlls(wine: Optional[Path] = None, dry_run: bool = False) -> List[str]:
    """Put Wine's original DLLs back - the other half of the A/B lever."""
    wine = Path(wine or wine_root() or "")
    backups = wine / BACKUP_DIR
    if not backups.is_dir():
        raise BottleError(
            f"no CS2Kit backup of Wine's own DLLs under {backups} - either DXMT was never installed "
            "by cs2kit, or it was installed before backups existed; re-extract the Wine tarball")
    restored: List[str] = []
    for slot in sorted(backups.rglob("*")):
        if not slot.is_file():
            continue
        dest = wine / "lib" / "wine" / slot.parent.name / slot.name
        restored.append(str(dest))
        if not dry_run:
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(slot, dest)
    return restored


def detect_dxmt_version(source: Optional[Path]) -> Optional[str]:
    """Read DXMT's embedded version tag from x86_64-windows/d3d11.dll."""
    if not source:
        return None
    src = Path(source)
    candidates = [src / "x86_64-windows" / "d3d11.dll"]
    if not candidates[0].is_file() and src.is_dir():
        candidates = [
            p for p in sorted(src.rglob("d3d11.dll"))
            if p.parent.name == "x86_64-windows"
        ]
    dll = next((p for p in candidates if p.is_file()), None)
    if not dll:
        return None
    try:
        blob = dll.read_bytes()
    except OSError:
        return None
    m = re.search(rb"DXMT D3D\x00+(?: FL_\x00+ \x00+)?([0-9A-Za-z._+-]{3,64})\x00", blob)
    if not m:
        return None
    ver = m.group(1).decode("ascii", errors="ignore")
    if re.fullmatch(r"[0-9a-f]{7,40}", ver):
        return f"main-{ver[:8]}"
    return ver


def install_dxmt(rec: recipe_mod.Recipe, source: Path, prefix: Path,
                 wine: Optional[Path] = None, dry_run: bool = False) -> List[str]:
    """Place DXMT's unmodified binaries. We never patch them - we copy them.

    Where they go depends on how DXMT was built, and getting it wrong fails
    silently (Wine just loads something else):

    * `builtin` - the published `dxmt-vX-builtin.tar.gz`: every file goes into
      the *Wine tree* under `lib/wine/<abi>/`, and `winemetal.dll` additionally
      into the prefix's `system32`. DLL overrides must stay off.
    * `prefix` - a `-Dwine_builtin_dll=false` build: the Direct3D DLLs go into
      the prefix's `system32` and the overrides must be on. `winemetal.so` still
      belongs in the Wine tree, because only Wine's unix side can load it.
    """
    source, prefix = Path(source), Path(prefix)
    if not source.is_dir():
        raise BottleError(f"DXMT source directory not found: {source}")
    build = rec.dxmt_build
    wanted = set(rec.dxmt_files or ["d3d11.dll", "dxgi.dll", "winemetal.dll", "winemetal.so"])

    # {abi: {filename: path}} from the extracted release
    available: Dict[str, Dict[str, Path]] = {abi: {} for abi in DXMT_ARCH_DIRS}
    for path in sorted(source.rglob("*")):
        if not path.is_file():
            continue
        abi = path.parent.name
        if abi in available and path.name in wanted | set(rec.dxmt_prefix_files):
            available[abi][path.name] = path
    if not any(available.values()):
        raise BottleError(
            f"{source}: no x86_64-unix/x86_64-windows/i386-windows directory with DXMT files - "
            "extract the release archive and pass the directory that contains them (T-004)")

    missing = sorted(wanted - set(available["x86_64-unix"]) - set(available["x86_64-windows"]))
    if missing:
        raise BottleError(f"{source}: DXMT archive is missing {', '.join(missing)}")

    if build == "builtin":
        wine = wine or wine_root(rec.wine_root)
        if not wine:
            raise BottleError(
                "dxmt.build is 'builtin', which installs into the Wine tree, but the Wine "
                "installation could not be located - pass --wine-root <dir containing bin/ and "
                "lib/wine/> or set wine.root in the recipe (T-004)")

    copied: List[str] = []

    def place(src: Path, dest: Path) -> None:
        copied.append(str(dest))
        if dry_run:
            return
        dest.parent.mkdir(parents=True, exist_ok=True)
        backup(dest)
        shutil.copy2(src, dest)

    system32 = prefix / "drive_c" / "windows" / "system32"
    for abi, rel in DXMT_ARCH_DIRS.items():
        for name, src in sorted(available[abi].items()):
            windows_dll = abi.endswith("windows") and name.lower().endswith(".dll")
            if build == "prefix" and windows_dll and name != "winemetal.dll":
                if abi == "x86_64-windows":
                    place(src, system32 / name)
                else:
                    place(src, prefix / "drive_c" / "windows" / "syswow64" / name)
                continue
            if wine:
                place(src, Path(wine) / rel / name)
    for name in rec.dxmt_prefix_files or (["winemetal.dll"] if build == "builtin" else []):
        src = available["x86_64-windows"].get(name)
        if src:
            place(src, system32 / name)
    if build == "builtin" and not dry_run and wine:
        booted = exists(prefix)
        syswow64 = prefix / "drive_c" / "windows" / "syswow64"
        for sys_dir, abi in ((system32, "x86_64-windows"), (syswow64, "i386-windows")):
            names = set(available[abi]) | {"d3d11.dll", "dxgi.dll", "d3d10core.dll"}
            for dll_name in sorted(names):
                if not dll_name.lower().endswith(".dll"):
                    continue
                prefix_dll = sys_dir / dll_name
                tree_dll = Path(wine) / "lib" / "wine" / abi / dll_name
                if tree_dll.is_file():
                    if prefix_dll.is_file():
                        if prefix_dll.read_bytes() != tree_dll.read_bytes():
                            shutil.copy2(tree_dll, prefix_dll)
                    elif booted and sys_dir.is_dir():
                        shutil.copy2(tree_dll, prefix_dll)
                elif prefix_dll.is_file():
                    prefix_dll.unlink()
    return copied


def create(rec: recipe_mod.Recipe, prefix: Optional[Path] = None,
           dxmt_source: Optional[Path] = None, dry_run: bool = False,
           runner: Optional[WineRunner] = None,
           wine: Optional[Path] = None) -> Dict[str, Any]:
    rec.require_valid()
    prefix = Path(prefix or wineprefix())
    wine_path = Path(wine) if wine else wine_root(rec.wine_root, prefix=prefix)
    if runner is None:
        explicit_wine = (
            str(wine_path / "bin" / "wine")
            if (wine is not None and wine_path and (wine_path / "bin" / "wine").is_file())
            else None
        )
        runner = WineRunner(prefix=prefix, env=rec.env, dry_run=dry_run, wine=explicit_wine)
    if not dry_run and not runner.available():
        raise BottleError("wine is not installed - T-004 first")

    dxmt_copied: List[str] = []
    if dxmt_source and rec.dxmt_build == "builtin":
        dxmt_copied = install_dxmt(rec, Path(dxmt_source), prefix, wine=wine_path, dry_run=dry_run)

    prefix.mkdir(parents=True, exist_ok=True)
    boot = runner("wineboot", "--init", timeout=600.0)
    if not boot.ok and not dry_run:
        raise BottleError(f"wineboot --init failed: {boot.err or boot.out}")

    for key, name, value in desired_registry(rec):
        proc = runner.reg_add(key, name, value)
        if not proc.ok and not dry_run:
            raise BottleError(f"reg add {key} {name} failed: {proc.err or proc.out}")
    for service in DISABLED_SERVICES:
        runner.reg_add_dword(f"{SERVICES_KEY}\\{service}", "Start", 4)
    for name, value in STEAM_REG_DWORDS:
        runner.reg_add_dword(STEAM_VALVE_KEY, name, value)

    if dxmt_source:
        if rec.dxmt_build == "builtin":
            if not dry_run:
                system32 = prefix / "drive_c" / "windows" / "system32"
                system32.mkdir(parents=True, exist_ok=True)
                for name in rec.dxmt_prefix_files or ["winemetal.dll"]:
                    src = Path(dxmt_source) / "x86_64-windows" / name
                    if not src.is_file():
                        matches = [
                            p for p in sorted(Path(dxmt_source).rglob(name))
                            if p.parent.name == "x86_64-windows"
                        ]
                        src = matches[0] if matches else src
                    if src.is_file():
                        shutil.copy2(src, system32 / name)
                if wine_path:
                    syswow64 = prefix / "drive_c" / "windows" / "syswow64"
                    for sys_dir, abi in ((system32, "x86_64-windows"), (syswow64, "i386-windows")):
                        if not sys_dir.is_dir():
                            continue
                        src_abi_dir = Path(dxmt_source) / abi
                        if not src_abi_dir.is_dir():
                            continue
                        for src_dll in sorted(src_abi_dir.glob("*.dll")):
                            tree_dll = Path(wine_path) / "lib" / "wine" / abi / src_dll.name
                            if tree_dll.is_file():
                                dst_dll = sys_dir / src_dll.name
                                if not dst_dll.is_file() or dst_dll.read_bytes() != tree_dll.read_bytes():
                                    shutil.copy2(tree_dll, dst_dll)
        else:
            dxmt_copied = install_dxmt(rec, Path(dxmt_source), prefix, wine=wine_path, dry_run=dry_run)

    state = {
        "recipe_name": rec.name,
        "recipe_hash": rec.hash(),
        "recipe_source": rec.source,
        "dxmt_version": (detect_dxmt_version(Path(dxmt_source)) or rec.dxmt.get("release"))
        if dxmt_source else read_state(prefix).get("dxmt_version"),
        "dxmt_build": rec.dxmt_build,
        "dxmt_files": dxmt_copied,
        "wine_root": str(wine_path) if wine_path else None,
        "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "env": rec.env,
        "launch_options": rec.launch_options,
    }
    if not dry_run:
        write_json(state_file(prefix), state)
    return {"prefix": str(prefix), "state": state, "commands": runner.log,
            "dxmt_copied": dxmt_copied, "dry_run": dry_run}


def diff(rec: recipe_mod.Recipe, prefix: Optional[Path] = None,
         runner: Optional[WineRunner] = None) -> Dict[str, Dict[str, Any]]:
    """Registry drift only - the values CS2Kit is entitled to set."""
    prefix = Path(prefix or wineprefix())
    runner = runner or WineRunner(prefix=prefix, env=rec.env)
    drift: Dict[str, Dict[str, Any]] = {}
    if not runner.available():
        # Without wine every value is unreadable, which is drift by definition -
        # and reporting it beats pretending the prefix is fine (T-004).
        return {key.replace(WINE_KEY, "Wine") + "\\" + name: {"expected": value, "actual": None}
                for key, name, value in desired_registry(rec)}
    for key, name, value in desired_registry(rec):
        actual = runner.reg_query(key, name)
        if actual != value:
            short = key.replace(WINE_KEY, "Wine") + "\\" + name
            drift[short] = {"expected": value, "actual": actual}
    return drift


def repair(rec: recipe_mod.Recipe, prefix: Optional[Path] = None,
           runner: Optional[WineRunner] = None, dry_run: bool = False) -> Dict[str, Any]:
    prefix = Path(prefix or wineprefix())
    runner = runner or WineRunner(prefix=prefix, env=rec.env, dry_run=dry_run)
    drift = diff(rec, prefix, runner)
    fixed: List[str] = []
    for key, name, value in desired_registry(rec):
        short = key.replace(WINE_KEY, "Wine") + "\\" + name
        if short in drift:
            runner.reg_add(key, name, value)
            fixed.append(short)
    if runner.available():
        for service in DISABLED_SERVICES:
            runner.reg_add_dword(f"{SERVICES_KEY}\\{service}", "Start", 4)
        for name, value in STEAM_REG_DWORDS:
            runner.reg_add_dword(STEAM_VALVE_KEY, name, value)
    disable_overlay = not bool((rec.data.get("steam") or {}).get("overlay", False))
    steam_cfg = apply_steam_localconfig(prefix, disable_overlay=disable_overlay, dry_run=dry_run)
    state = read_state(prefix)
    state.update({"recipe_name": rec.name, "recipe_hash": rec.hash(),
                  "repaired": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
    if not dry_run:
        write_json(state_file(prefix), state)
    return {"drift": drift, "fixed": fixed, "commands": runner.log, "steam_localconfig": steam_cfg}


_STEAM_USER_REG_HEADER_RE = re.compile(r"^\[software\\\\valve\\\\steam\](?:\s+\d+)?$", re.IGNORECASE)
_REG_DWORD_RE = re.compile(r'^"([^"]+)"=dword:([0-9a-fA-F]+)$')
_REG_STR_RE = re.compile(r'^"([^"]+)"="((?:\\.|[^"\\])*)"$')
_VDF_IGNORED_RE = re.compile(r"\s+|//[^\r\n]*")
_VDF_TOKEN_RE = re.compile(r'"(?:\\.|[^"\\])*"|[{}]|[^\s{}"]+', re.S)


def read_steam_user_reg(prefix: Path) -> Dict[str, str]:
    """Read scalar values under [Software\\Valve\\Steam] from prefix/user.reg."""
    reg_file = Path(prefix) / "user.reg"
    if not reg_file.is_file():
        return {}
    try:
        raw = reg_file.read_text(encoding="latin-1", errors="ignore")
    except OSError:
        return {}
    values: Dict[str, str] = {}
    in_steam = False
    for line in raw.splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            in_steam = bool(_STEAM_USER_REG_HEADER_RE.match(stripped))
            continue
        if not in_steam or not stripped or stripped.startswith("#"):
            continue
        m_dword = _REG_DWORD_RE.match(stripped)
        if m_dword:
            values[m_dword.group(1).lower()] = str(int(m_dword.group(2), 16))
            continue
        m_str = _REG_STR_RE.match(stripped)
        if m_str:
            values[m_str.group(1).lower()] = m_str.group(2).replace('\\"', '"').replace("\\\\", "\\")
    return values


def steam_localconfig_paths(prefix: Path) -> List[Path]:
    """Return Steam userdata/<account>/config/localconfig.vdf files, preferring real accounts."""
    userdata = Path(prefix) / "drive_c" / "Program Files (x86)" / "Steam" / "userdata"
    if not userdata.is_dir():
        return []
    candidates = sorted(p for p in userdata.glob("*/config/localconfig.vdf") if p.is_file())
    real_accounts = [p for p in candidates if p.parents[1].name != "0"]
    return real_accounts or candidates


def _unquote_vdf(raw: str) -> str:
    if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
        return raw[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return raw


def _scan_vdf(text: str) -> Optional[Tuple[str, Dict[Tuple[str, ...], Tuple[int, int, int]],
                                           Dict[Tuple[Tuple[str, ...], str], List[Tuple[int, int, str]]]]]:
    """Parse a KeyValues file iteratively, retaining source spans for surgical edits."""
    tokens: List[Tuple[str, int, int]] = []
    pos = 1 if text.startswith("\ufeff") else 0
    length = len(text)
    while pos < length:
        skip = _VDF_IGNORED_RE.match(text, pos)
        if skip:
            pos = skip.end()
            continue
        match = _VDF_TOKEN_RE.match(text, pos)
        if match is None:
            return None
        tokens.append((match.group(), pos, match.end()))
        pos = match.end()
    if len(tokens) < 3 or tokens[0][0] in ("{", "}") or tokens[1][0] != "{":
        return None

    root_key = _unquote_vdf(tokens[0][0]).lower()
    stack: List[str] = [root_key]
    open_stack: List[int] = [tokens[1][2]]
    blocks: Dict[Tuple[str, ...], Tuple[int, int, int]] = {}
    scalars: Dict[Tuple[Tuple[str, ...], str], List[Tuple[int, int, str]]] = {}
    i = 2
    while i < len(tokens):
        tok, tok_start, _ = tokens[i]
        if tok == "}":
            if not stack:
                return None
            open_end = open_stack.pop()
            blocks[tuple(stack)] = (open_end, tok_start, len(stack))
            stack.pop()
            i += 1
            if not stack:
                break
            continue
        if tok == "{" or i + 1 >= len(tokens):
            return None
        key = _unquote_vdf(tok).lower()
        nxt_tok, nxt_start, nxt_end = tokens[i + 1]
        if nxt_tok == "{":
            stack.append(key)
            open_stack.append(nxt_end)
            i += 2
        elif nxt_tok == "}":
            return None
        else:
            scalars.setdefault((tuple(stack), key), []).append((nxt_start, nxt_end, _unquote_vdf(nxt_tok)))
            i += 2
    if stack or i != len(tokens):
        return None
    return root_key, blocks, scalars


def _line_insert_offset(text: str, open_end: int, close_start: int) -> int:
    idx = close_start
    while idx > open_end and text[idx - 1] in " \t":
        idx -= 1
    return idx


def patch_steam_localconfig(text: str, disable_overlay: bool = True,
                            appid: str = probe.APPID) -> Tuple[str, List[str]]:
    """Surgically enforce Steam overlay and Library low-perf/low-bandwidth settings."""
    parsed = _scan_vdf(text)
    if parsed is None:
        return text, []
    root_key, blocks, scalars = parsed
    root_path = (root_key,)
    newline = "\r\n" if "\r\n" in text else "\n"

    replacements: List[Tuple[int, int, str]] = []
    section_inserts: Dict[Tuple[str, ...], List[str]] = {}
    missing_sections: List[Tuple[str, List[Tuple[str, str]]]] = []
    changed: List[str] = []

    def ensure_section_keys(section_name: str, items: Tuple[Tuple[str, str], ...]) -> None:
        sec_path = (root_key, section_name.lower())
        if sec_path in blocks:
            for key, desired in items:
                hits = scalars.get((sec_path, key.lower()))
                if hits:
                    if any(val != desired for _, _, val in hits):
                        for start, end, val in hits:
                            if val != desired:
                                replacements.append((start, end, f'"{desired}"'))
                        changed.append(f"{section_name}.{key}")
                else:
                    section_inserts.setdefault(sec_path, []).append(f'\t\t"{key}"\t\t"{desired}"')
                    changed.append(f"{section_name}.{key}")
        else:
            missing_sections.append((section_name, list(items)))
            for key, _ in items:
                changed.append(f"{section_name}.{key}")

    if disable_overlay:
        ensure_section_keys("system", (("EnableGameOverlay", "0"),))
        app_path = (root_key, "software", "valve", "steam", "apps", appid.lower())
        app_hits = scalars.get((app_path, "enablegameoverlay"))
        if app_hits and any(val != "0" for _, _, val in app_hits):
            for start, end, val in app_hits:
                if val != "0":
                    replacements.append((start, end, '"0"'))
            changed.append(f"apps.{appid}.EnableGameOverlay")

    ensure_section_keys("WebStorage", STEAM_LOCALCONFIG_WEBSTORAGE)

    if not changed:
        return text, []

    inserts_by_offset: Dict[int, List[str]] = {}
    for sec_path, lines in section_inserts.items():
        open_end, close_start, depth = blocks[sec_path]
        ins = _line_insert_offset(text, open_end, close_start)
        body = newline.join(lines)
        if ins == open_end:
            snippet = newline + body + newline + ("\t" * (depth - 1))
        else:
            lead = "" if text[:ins].endswith(("\r", "\n")) else newline
            snippet = lead + body + newline
        inserts_by_offset.setdefault(ins, []).append(snippet)

    if missing_sections:
        open_end, close_start, _ = blocks[root_path]
        ins = _line_insert_offset(text, open_end, close_start)
        block_chunks = []
        for section_name, items in missing_sections:
            inner = newline.join(f'\t\t"{k}"\t\t"{v}"' for k, v in items)
            block_chunks.append(f'\t"{section_name}"{newline}\t{{{newline}{inner}{newline}\t}}')
        body = newline.join(block_chunks)
        if ins == open_end:
            snippet = newline + body + newline
        else:
            lead = "" if text[:ins].endswith(("\r", "\n")) else newline
            snippet = lead + body + newline
        inserts_by_offset.setdefault(ins, []).append(snippet)

    for offset, snippets in inserts_by_offset.items():
        replacements.append((offset, offset, "".join(snippets)))

    for start, end, value in sorted(replacements, key=lambda item: (item[0], item[1]), reverse=True):
        text = text[:start] + value + text[end:]
    return text, changed


def apply_steam_localconfig(prefix: Path, disable_overlay: bool = True,
                            dry_run: bool = False) -> Dict[str, Any]:
    """Patch Steam's localconfig.vdf when Steam is closed so edits persist."""
    paths = steam_localconfig_paths(prefix)
    if not paths:
        return {"updated": [], "changes": {}, "skipped_reason": None}
    from cs2kit import play

    if play.steam_running(prefix):
        return {
            "updated": [],
            "changes": {},
            "skipped_reason": "Steam is running in this bottle; quit Steam first so localconfig.vdf edits persist",
        }
    updated: List[str] = []
    changes: Dict[str, List[str]] = {}
    for path in paths:
        try:
            raw = path.read_text(encoding="utf-8", errors="surrogateescape")
        except OSError:
            continue
        patched, changed = patch_steam_localconfig(raw, disable_overlay=disable_overlay)
        if not changed:
            continue
        if not dry_run:
            orig_mode = path.stat().st_mode & 0o777
            backup = path.with_name(path.name + ".cs2kit-backup")
            if not backup.exists():
                shutil.copy2(path, backup)
            fd, tmp_name = tempfile.mkstemp(prefix=".localconfig.vdf.tmp.", dir=str(path.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8", errors="surrogateescape", newline="") as handle:
                    handle.write(patched)
                os.chmod(tmp_name, orig_mode or 0o600)
                os.replace(tmp_name, path)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
        updated.append(str(path))
        changes[str(path)] = changed
    return {"updated": updated, "changes": changes, "skipped_reason": None}


def steam_localconfig_check(prefix: Path, rec: Optional[recipe_mod.Recipe] = None) -> Check:
    """Doctor check for Steam overlay, Library low-perf/low-bandwidth mode, and CEF HW accel."""
    paths = steam_localconfig_paths(prefix)
    if not paths:
        return Check("steam-ui", "Steam UI / overlay", SKIP, "no Steam localconfig.vdf yet", "", "T-007")
    if rec is None:
        try:
            rec = recipe_mod.load_default()
        except recipe_mod.RecipeError:
            rec = None
    disable_overlay = not bool(((rec.data if rec else {}).get("steam") or {}).get("overlay", False))
    issues: List[str] = []
    for path in paths:
        try:
            raw = path.read_text(encoding="utf-8", errors="surrogateescape")
        except OSError as exc:
            issues.append(f"{path.name} unreadable ({exc.strerror or exc})")
            continue
        if _scan_vdf(raw) is None:
            issues.append(f"{path.name} could not be parsed")
            continue
        _, missing = patch_steam_localconfig(raw, disable_overlay=disable_overlay)
        for item in missing:
            if item not in issues:
                issues.append(item)
    reg = read_steam_user_reg(prefix)
    for key in STEAM_REG_CHECK_KEYS:
        val = reg.get(key.lower())
        if val is not None and val != "0":
            issues.append(f"user.reg.{key}={val}")
    if issues:
        return Check(
            "steam-ui",
            "Steam UI / overlay",
            WARN,
            "not tuned: " + ", ".join(issues),
            "quit Steam, then run `cs2kit bottle repair` (or toggle in Steam > Settings > Library & In Game)",
            "T-007",
        )
    summary = ("overlay off, low-perf + low-bandwidth library enabled"
               if disable_overlay else "low-perf + low-bandwidth library enabled")
    return Check("steam-ui", "Steam UI / overlay", PASS, summary, "", "T-007")


def drift_check(rec: Optional[recipe_mod.Recipe] = None,
                prefix: Optional[Path] = None) -> Check:
    """The doctor-facing bottle-drift check (T-024)."""
    prefix = Path(prefix or wineprefix())
    if not exists(prefix):
        return Check(id="bottle", label="Bottle", status=FAIL, detail=f"{prefix} is not a Wine prefix",
                     fix="cs2kit bottle create", task="T-006")
    state = read_state(prefix)
    try:
        rec = rec or recipe_mod.load_default()
    except recipe_mod.RecipeError as exc:
        return Check(id="bottle-recipe", label="Bottle recipe", status=FAIL, detail=str(exc),
                     fix="restore profiles/bottle-recipe.yaml", task="T-025")
    if not state:
        return Check(id="bottle-drift", label="Bottle recipe drift", status=WARN,
                     detail="prefix was not built by cs2kit (no .cs2kit/state.json)",
                     fix="cs2kit bottle repair", task="T-025")
    if state.get("recipe_hash") != rec.hash():
        return Check(id="bottle-drift", label="Bottle recipe drift", status=WARN,
                     detail=f"built from recipe {state.get('recipe_hash')}, current recipe is {rec.hash()}",
                     fix="cs2kit bottle diff && cs2kit bottle repair", task="T-025")
    return Check(id="bottle-drift", label="Bottle recipe drift", status=PASS,
                 detail=f"matches {rec.name} ({rec.hash()})", task="T-025")


# --- CLI ---------------------------------------------------------------------
def _resolve(args) -> recipe_mod.Recipe:
    return recipe_mod.resolve(getattr(args, "recipe", None))


def cmd_create(args) -> int:
    try:
        rec = _resolve(args)
        result = create(rec, prefix=args.prefix, dxmt_source=args.dxmt,
                        dry_run=args.dry_run,
                        wine=Path(args.wine_root) if args.wine_root else None)
    except (recipe_mod.RecipeError, BottleError) as exc:
        return emit_error("bottle create", str(exc), json_mode=args.json)
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
        return EXIT_OK
    print(f"Bottle {'(dry run) ' if args.dry_run else ''}{result['prefix']}")
    print(f"  recipe        {rec.name} ({rec.hash()})")
    print(f"  windows       {rec.windows_version}; cs2.exe -> "
          f"{rec.app_defaults.get('cs2.exe', {}).get('windows_version', 'default')}")
    print(f"  overrides     {', '.join(f'{k}={v}' for k, v in sorted(rec.dll_overrides.items())) or 'none (dxmt build: ' + rec.dxmt_build + ')'}")
    print(f"  wine tree     {result['state'].get('wine_root') or 'not located'}")
    print(f"  env           {', '.join(f'{k}={v}' for k, v in sorted(rec.env.items()))}")
    if result["dxmt_copied"]:
        print(f"  dxmt          {len(result['dxmt_copied'])} file(s) placed")
    else:
        print("  dxmt          NOT installed - pass --dxmt <extracted release dir> (T-004)")
    print(f"  wine calls    {len(result['commands'])}")
    print("\nNext: install the Windows Steam client into this bottle (T-007):")
    print(f"  WINEPREFIX={result['prefix']} wine ~/Downloads/SteamSetup.exe")
    return EXIT_OK


def cmd_diff(args) -> int:
    try:
        rec = _resolve(args)
    except recipe_mod.RecipeError as exc:
        return emit_error("bottle diff", str(exc), json_mode=args.json)
    prefix = Path(args.prefix or wineprefix())
    if not exists(prefix):
        return emit_error("bottle diff", f"{prefix} is not a Wine prefix - run "
                          "`cs2kit bottle create` (T-006)", json_mode=args.json)
    drift = diff(rec, prefix)
    if args.json:
        print(json.dumps({"prefix": str(prefix), "recipe": rec.name, "drift": drift},
                         indent=2, sort_keys=True))
    elif not drift:
        print(f"No drift: {prefix} matches {rec.name} ({rec.hash()})")
    else:
        print(f"{len(drift)} value(s) drifted from {rec.name}:")
        for key, value in sorted(drift.items()):
            print(f"  {key}\n    expected {value['expected']!r}\n    actual   {value['actual']!r}")
        print("\nFix: cs2kit bottle repair")
    return EXIT_FAIL if drift else EXIT_OK


def cmd_repair(args) -> int:
    try:
        rec = _resolve(args)
    except recipe_mod.RecipeError as exc:
        return emit_error("bottle repair", str(exc), json_mode=args.json)
    prefix = Path(args.prefix or wineprefix())
    if not exists(prefix):
        return emit_error("bottle repair", f"{prefix} is not a Wine prefix - run "
                          "`cs2kit bottle create` first", json_mode=args.json)
    result = repair(rec, prefix, dry_run=args.dry_run)
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        steam_cfg = result.get("steam_localconfig") or {}
        if result["fixed"]:
            print(f"Repaired {len(result['fixed'])} value(s):")
            for name in result["fixed"]:
                print(f"  {name}")
        if steam_cfg.get("updated"):
            print(f"Tuned Steam UI settings in {len(steam_cfg['updated'])} localconfig.vdf file(s):")
            for path in steam_cfg["updated"]:
                keys = ", ".join((steam_cfg.get("changes") or {}).get(path, []))
                print(f"  {path} ({keys})")
        if steam_cfg.get("skipped_reason"):
            print(f"Note: {steam_cfg['skipped_reason']}")
        if not result["fixed"] and not steam_cfg.get("updated") and not steam_cfg.get("skipped_reason"):
            print(f"Nothing to repair: {prefix} matches {rec.name}")
    return EXIT_OK


def cmd_restore_wine(args) -> int:
    """The A/B lever: run the stack without DXMT to find out whether DXMT is the
    thing that is broken. `bottle create --dxmt ...` puts it back."""
    try:
        restored = restore_wine_dlls(Path(args.wine_root) if args.wine_root else None,
                                     dry_run=args.dry_run)
    except BottleError as exc:
        return emit_error("bottle restore-wine", str(exc), json_mode=args.json)
    if args.json:
        print(json.dumps({"restored": restored, "dry_run": args.dry_run}, indent=2, sort_keys=True))
        return EXIT_OK
    print(f"Restored {len(restored)} Wine DLL(s){' (dry run)' if args.dry_run else ''}:")
    for path in restored:
        print(f"  {path}")
    print("\nDXMT is now OUT of the picture. Reinstall it with:")
    print("  cs2kit bottle create --dxmt <extracted DXMT release>")
    return EXIT_OK


def dedicated_library() -> Path:
    """A Steam library only the bottle knows about.

    Sharing the macOS Steam library with the bottle looks efficient and is a
    trap: macOS Steam sees appid 730 in its own library, decides the install is
    "out of date" for macOS, and **deletes the Windows binaries** to replace them
    with the macOS build. That happened on 2026-08-25 - `cs2.exe` was removed and
    14 GB of macOS depots were downloaded over it, triggered by nothing more than
    double-clicking a Steam desktop shortcut."""
    return Path(os.environ.get("CS2KIT_LIBRARY", Path.home() / "CS2" / "library"))


def ensure_library(path: Optional[Path] = None) -> Path:
    path = Path(path or dedicated_library())
    (path / "steamapps" / "common").mkdir(parents=True, exist_ok=True)
    marker = path / "steamapps" / "libraryfolder.vdf"
    if not marker.exists():
        marker.write_text('"libraryfolder"\n{\n\t"contentid"\t\t"0"\n'
                          '\t"label"\t\t"CS2Kit bottle library"\n}\n')
    return path


def migrate_macos_install(dest: Optional[Path] = None, dry_run: bool = False) -> Dict[str, Any]:
    """Move an existing CS2 install out of the macOS Steam library.

    A rename on the same volume, so 66 GB moves instantly. The macOS-era
    appmanifest is taken with it: leaving it behind is what lets macOS Steam
    claim the game again."""
    dest = ensure_library(dest)
    source_root = steam_root() / "steamapps"
    game = source_root / "common" / "Counter-Strike Global Offensive"
    manifest = source_root / f"appmanifest_{probe.APPID}.acf"
    moved: List[str] = []
    if not game.is_dir():
        return {"moved": moved, "dest": str(dest), "note": "no CS2 install in the macOS library"}
    target = dest / "steamapps" / "common" / game.name
    if target.exists():
        return {"moved": moved, "dest": str(dest),
                "note": f"{target} already exists - move or delete it first"}
    if not dry_run:
        shutil.move(str(game), str(target))
    moved.append(str(target))
    if manifest.is_file():
        if not dry_run:
            shutil.move(str(manifest), str(dest / "steamapps" / manifest.name))
        moved.append(str(dest / "steamapps" / manifest.name))
    return {"moved": moved, "dest": str(dest), "note": "moved out of the macOS Steam library"}


def library_conflict(prefix: Optional[Path] = None) -> Optional[str]:
    """Is the bottle's library inside the macOS Steam library or CrossOver? That is the trap."""
    prefix = Path(prefix or wineprefix())
    link = prefix / "drive_c" / "Program Files (x86)" / "Steam" / "steamapps"
    try:
        resolved = link.resolve()
    except OSError:
        return None
    resolved_str = str(resolved)
    if link.is_symlink() and "CrossOver/Bottles" in resolved_str:
        return resolved_str
    macos = (steam_root() / "steamapps").resolve()
    if resolved == macos or resolved_str.startswith(str(macos) + os.sep):
        return resolved_str
    return None


def link_steamapps(prefix: Path, target: Optional[Path] = None,
                   allow_macos_library: bool = False) -> Dict[str, Any]:
    """Point the bottle's own library at an existing macOS Steam library.

    Adding a Library Folder through Steam's UI does not survive: the client
    rewrites `libraryfolders.vdf` on every start and the entry disappears, so
    the game shows as "not installed" and Steam offers a fresh 66 GB download.
    Replacing the bottle's `steamapps` with a symlink does survive, because
    Steam simply reads its own default library (measured 2026-08-24, T-008)."""
    prefix = Path(prefix)
    target = Path(target).expanduser() if target else (ensure_library() / "steamapps")
    macos = (steam_root() / "steamapps").resolve()
    if not allow_macos_library and target.resolve() == macos:
        raise BottleError(
            "refusing to share the macOS Steam library with the bottle: macOS Steam will delete "
            "the Windows binaries to 'update' CS2 to the macOS build. Run `cs2kit bottle migrate` "
            "to move the install into a bottle-only library, or pass --allow-macos-library if you "
            "really mean it")
    if not (target / "common").is_dir():
        raise BottleError(f"{target} does not look like a steamapps directory (no common/)")
    steam_dir = prefix / "drive_c" / "Program Files (x86)" / "Steam"
    if not steam_dir.is_dir():
        raise BottleError(f"no Steam client in {prefix} - install it first (T-007)")
    link = steam_dir / "steamapps"
    moved = None
    if link.is_symlink():
        link.unlink()
    elif link.exists():
        moved = link.with_name("steamapps.cs2kit-backup")
        if moved.exists():
            shutil.rmtree(moved)
        link.rename(moved)
    link.symlink_to(target)
    return {"link": str(link), "target": str(target), "moved_aside": str(moved) if moved else None}


def cmd_migrate(args) -> int:
    """Get the game out of the shared library before macOS Steam eats it."""
    try:
        result = migrate_macos_install(Path(args.dest) if args.dest else None, dry_run=args.dry_run)
    except (BottleError, OSError) as exc:
        return emit_error("bottle migrate", str(exc), json_mode=args.json)
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
        return EXIT_OK
    print(result["note"])
    for path in result["moved"]:
        print(f"  -> {path}")
    if result["moved"]:
        print("\nNow point the bottle at it:  cs2kit bottle link-steamapps")
    return EXIT_OK


def cmd_link_steamapps(args) -> int:
    prefix = Path(args.prefix or wineprefix())
    try:
        result = link_steamapps(prefix, Path(args.target) if args.target else None,
                                allow_macos_library=getattr(args, "allow_macos_library", False))
    except BottleError as exc:
        return emit_error("bottle link-steamapps", str(exc), json_mode=args.json)
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
        return EXIT_OK
    print(f"Linked {result['link']}\n    -> {result['target']}")
    if result["moved_aside"]:
        print(f"  (previous directory kept at {result['moved_aside']})")
    print("\nSteam now reads that library as its own, so an existing CS2 install is recognised")
    print("without a re-download. Restart the client for it to take effect.")
    return EXIT_OK


def cmd_library(args) -> int:
    prefix = Path(args.prefix or wineprefix())
    target = Path(args.path).expanduser() if args.path else Path(steam_root())
    try:
        result = link_library(prefix, target, args.letter)
    except BottleError as exc:
        return emit_error("bottle library", str(exc), json_mode=args.json)
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
        return EXIT_OK
    print(f"Mapped {result['letter']} -> {result['target']}")
    print("\nIn the in-bottle Steam client (T-008):")
    print("  Steam > Settings > Storage > the + tile > Add Library Folder > "
          f"{result['windows_path']}")
    print("  Then install appid 730. It should recognise depot 2347770 (58 GB of maps, models and")
    print("  sounds, no OS filter) as present and fetch only depot 2347771 (~4.99 GB of win64 code).")
    print("  Timebox this to 2 h: if Steam insists on re-downloading everything, let it or uninstall")
    print("  the macOS copy first - the fallback always works.")
    return EXIT_OK


def register(subparsers) -> None:
    parser = subparsers.add_parser(
        "bottle", help="create, inspect and repair the Wine prefix (T-006/T-025)",
        description="The recipe is the source of truth. A bottle built only from "
                    "profiles/bottle-recipe.yaml must reach the CS2 main menu unaided.")
    sub = parser.add_subparsers(dest="bottle_cmd")

    for name, help_text, func in (("create", "build a bottle from the recipe", cmd_create),
                                  ("diff", "report drift between recipe and prefix", cmd_diff),
                                  ("repair", "re-apply the recipe to an existing prefix", cmd_repair)):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--recipe", help="profile name or path (default: profiles/bottle-recipe.yaml)")
        p.add_argument("--prefix", help="WINEPREFIX to operate on")
        p.add_argument("--dry-run", action="store_true", help="print what would happen, change nothing")
        p.add_argument("--json", action="store_true", help="machine-readable output")
        if name == "create":
            p.add_argument("--dxmt", help="directory of an extracted DXMT release (T-004)")
            p.add_argument("--wine-root", help="the Wine installation (holds bin/ and lib/wine/); "
                                               "derived from `which wine` when omitted")
        p.set_defaults(func=func)

    mig = sub.add_parser("migrate",
                         help="move an existing CS2 install out of the macOS Steam library")
    mig.add_argument("--dest", help="library to move it into (default: ~/CS2/library)")
    mig.add_argument("--dry-run", action="store_true")
    mig.add_argument("--json", action="store_true")
    mig.set_defaults(func=cmd_migrate)

    rest = sub.add_parser("restore-wine", help="put Wine's own d3d11/dxgi back (undo DXMT)")
    rest.add_argument("--wine-root", help="the Wine installation to restore")
    rest.add_argument("--dry-run", action="store_true")
    rest.add_argument("--json", action="store_true")
    rest.set_defaults(func=cmd_restore_wine)

    lnk = sub.add_parser("link-steamapps",
                         help="reuse an existing macOS Steam library (survives client restarts)")
    lnk.add_argument("--target", help="steamapps directory to link to "
                                      "(default: the bottle-only library, ~/CS2/library/steamapps)")
    lnk.add_argument("--allow-macos-library", action="store_true",
                     help="share the macOS Steam library anyway (macOS Steam will eventually "
                          "delete the Windows binaries - see docs/troubleshooting.md)")
    lnk.add_argument("--prefix", help="WINEPREFIX to operate on")
    lnk.add_argument("--json", action="store_true")
    lnk.set_defaults(func=cmd_link_steamapps)

    lib = sub.add_parser("library", help="map a macOS Steam library into the bottle (T-008)")
    lib.add_argument("--path", help="the directory containing steamapps "
                                    "(default: ~/Library/Application Support/Steam)")
    lib.add_argument("--letter", default="s", help="drive letter to use (default: s)")
    lib.add_argument("--prefix", help="WINEPREFIX to operate on")
    lib.add_argument("--json", action="store_true")
    lib.set_defaults(func=cmd_library)

    parser.set_defaults(func=cmd_diff, recipe=None, prefix=None, dry_run=False, json=False,
                        wine_root=None)
