"""T-004 - fetch and stage a Wine engine that can actually run CS2.

Three engines were measured on 2026-08-24 and only one does all three jobs:
render Steam's UI, pass Steam's client/helper websocket check, and export the
`winemac.drv` API that DXMT needs to create a Metal view. Encoding that here
means a user never has to rediscover it - `cs2kit engine list` says which build
to take and why the others fail.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import urllib.request
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from typing import Dict, List, Optional

from cs2kit.archive import UnsafeArchive, unpack
from cs2kit.util import EXIT_OK, emit_error, run, state_dir, wineprefix

#: Wrapper dylibs the Sikarugir/CrossOver engines link against. Without them
#: `wineserver` aborts with `Library not loaded: @rpath/libinotify.0.dylib`.
DYLIB_BUNDLE = {
    "url": "https://github.com/Sikarugir-App/Wrapper/releases/download/v1.0/Template-1.0.11.tar.xz",
    "sha256": "9fa15479e7ff6abd99c1d07be285fb95f41fc6991586502427152b1f7d6ccb8a",
    "member_dir": "Contents/Frameworks",
}

DYLIB_BUNDLE_11 = {
    "url": "https://github.com/Sikarugir-App/Wrapper/releases/download/v1.0/Template-1.0.27.tar.xz",
    "sha256": "dd0778f7b553d63df9b0f4e2cda3f3c6c005aabb75588c84d604afe80cdedbb9",
    "member_dir": "Contents/Frameworks",
}


@dataclass
class Engine:
    name: str
    version: str
    url: str
    sha256: Optional[str]
    verdict: str                       # "recommended" | "experimental" | "broken" | "unsupported"
    why: str
    needs_dylibs: bool = False
    bundle_dir: str = "wswine.bundle"  # directory inside the archive holding bin/ and lib/
    dylib_bundle: Optional[Dict[str, str]] = None

    def as_dict(self) -> Dict[str, object]:
        return {"name": self.name, "version": self.version, "verdict": self.verdict,
                "why": self.why, "url": self.url, "sha256": self.sha256}


ENGINES: Dict[str, Engine] = {
    "sikarugir-10": Engine(
        name="sikarugir-10", version="wine-10.0 (Sikarugir)",
        url="https://github.com/Sikarugir-App/Engines/releases/download/v1.0/WS12WineSikarugir10.0_6.tar.xz",
        sha256="9da7ee0cbf386522f3a9906943726d9c3c125dbbd9ab120e3cde80e88d6091b2",
        verdict="recommended", needs_dylibs=True,
        why="renders Steam, passes its websocket check, exports winemac.drv for DXMT v0.80, "
            "and wins Workshop 3240880604 VProf cleanly (Avg=119.9, P1=99.2 @ 120Hz XDR; "
            "Avg=188.4, P1=100.5 @ 144Hz AOC; 0 excluded frames, 0 QueuePresentAndWait stalls)"),
    "sikarugir-10-8": Engine(
        name="sikarugir-10-8", version="wine-10.0_8 (Sikarugir)",
        url="https://github.com/Sikarugir-App/Engines/releases/download/v1.0/WS12WineSikarugir10.0_8.tar.xz",
        sha256="2a6bcf2a3bf13cddf825599b6bc1e3659cbf71e1282c6d77141a92f6ac8d4c68",
        verdict="experimental", needs_dylibs=True,
        why="regresses on DXMT v0.80 swapchain pacing: 8 CSwapChainBase::QueuePresentAndWait() "
            "stalls, 990 excluded frames, and 1s max P95=191.68 ms vs 19.61 ms on 10.0_6"),
    "sikarugir-11": Engine(
        name="sikarugir-11", version="wine-11.0_1 (Sikarugir)",
        url="https://github.com/Sikarugir-App/Engines/releases/download/v1.0/WS12WineSikarugir11.0_1.tar.xz",
        sha256="67e29fb3d74f363af39c69ba11f9b13a79812c5db07cf4748672658e4a200a0e",
        verdict="broken", needs_dylibs=True, dylib_bundle=DYLIB_BUNDLE_11,
        why="aborts at wineboot ('run_wineboot failed to start wineboot 1'): ntdll.so gates "
            "execution on Sikarugir.app wrapper environment and calls _exit(1) when invoked standalone"),
    "crossover-24": Engine(
        name="crossover-24", version="wine-9.0 (SikarugirCX 24.0.7)",
        url="https://github.com/Sikarugir-App/Engines/releases/download/v1.0/WS12WineCX24.0.7_7.tar.xz",
        sha256="203f9e9fd6c2cc77e6525d798a434ced326145db34a356355e05659d3445fd1c",
        verdict="broken", needs_dylibs=True,
        why="renders Steam and runs DXMT, but its Wine 9.0 base makes the client reject the helper's "
            "loopback websocket - 'Unexpected transport error (0x3008)', login impossible"),
    "gcenx-11": Engine(
        name="gcenx-11", version="wine-11.15 (staging)",
        url="https://github.com/Gcenx/macOS_Wine_builds/releases/download/11.15/wine-staging-11.15-osx64.tar.xz",
        sha256="a8c50d0e14fb7982a21506287e1e41e1990fe77c74fa2a32da7dbcf7b21de1e2",
        verdict="broken", bundle_dir="Wine Staging.app/Contents/Resources/wine",
        why="exports no winemac.drv symbols, so DXMT fails with 'Failed to create metal view'; "
            "Steam's window also renders black"),
}

@dataclass
class LocalEngine:
    name: str
    version: str
    source_dir: str
    verdict: str
    why: str
    bundle_dir: str = "wswine.bundle"

    def as_dict(self) -> Dict[str, object]:
        return {
            "name": self.name,
            "version": self.version,
            "verdict": self.verdict,
            "why": self.why,
            "source_dir": self.source_dir,
            "available": Path(self.source_dir).is_dir(),
        }


DEFAULT_CROSSOVER_ROOT = "/Applications/CrossOver.app/Contents/SharedSupport/CrossOver"

LOCAL_ENGINES: Dict[str, LocalEngine] = {
    "crossover-26": LocalEngine(
        name="crossover-26",
        version="wine-11.0 (CrossOver 26+ LGPL local)",
        source_dir=DEFAULT_CROSSOVER_ROOT,
        verdict="recommended",
        why="stages pure-FOSS LGPL Wine 11.0 (wine-11.0-8726+) and FOSS dylibs from CrossOver 26+ "
            "(excluding proprietary cxcompatdb.so, cx*.exe, and apple_gptk), exports _macdrv_functions "
            "for DXMT v0.80 / main-0df8610, and leads GPU/Present latency on Workshop 3240880604 at 144Hz "
            "(Avg=175.7, P1=99.9, Present_RenderDevice Avg=0.47 ms vs 0.73 ms on Wine 10) "
            "and 120Hz Retina (Avg=119.8, P1=101.0, Present Avg=2.75 ms, 0 excluded frames)",
    ),
}

RECOMMENDED = "sikarugir-10"


class EngineError(RuntimeError):
    pass


class _HTTPSRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.startswith("https://"):
            raise EngineError("download redirected away from HTTPS")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def engines_dir() -> Path:
    return Path(state_dir()) / "engines"


def _fetch(url: str, tmp: Path, progress=None) -> None:
    """Download with curl first, urllib second.

    Why curl leads: a Python installed from python.org ships no CA bundle, so
    `urllib` dies with `CERTIFICATE_VERIFY_FAILED` on a perfectly good machine -
    which is exactly what happened the first time `cs2kit setup` was run on a
    clean path. `curl` is on every Mac and uses the system trust store."""
    from cs2kit.util import which as _which

    if not str(url).startswith("https://"):
        raise EngineError("downloads require HTTPS")
    curl = _which("curl")
    if curl:
        proc = run([curl, "-fL", "--proto", "=https", "--proto-redir", "=https",
                    "--retry", "3", "--connect-timeout", "30",
                    "-o", str(tmp), url], timeout=3600)
        if proc.ok and tmp.exists() and tmp.stat().st_size:
            return
    opener = urllib.request.build_opener(_HTTPSRedirect())
    with opener.open(url, timeout=120) as src, open(tmp, "wb") as out:
        while True:
            chunk = src.read(1 << 20)
            if not chunk:
                break
            out.write(chunk)
            if progress:
                progress(out.tell())


def download(url: str, dest: Path, sha256: Optional[str] = None,
             progress=None) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_symlink():
        raise EngineError("refusing a symbolic-link download destination")
    if not dest.exists():
        with tempfile.NamedTemporaryFile(prefix=".download-", dir=str(dest.parent), delete=False) as file:
            tmp = Path(file.name)
        try:
            _fetch(url, tmp, progress)
            if sha256 and sha256_of(tmp) != sha256:
                raise EngineError(f"{dest.name}: downloaded sha256 does not match the recorded {sha256}")
            tmp.replace(dest)
        finally:
            tmp.unlink(missing_ok=True)
    digest = sha256_of(dest)
    if sha256 and digest != sha256:
        dest.unlink(missing_ok=True)
        raise EngineError(f"{dest.name}: sha256 {digest} does not match the recorded {sha256}")
    return dest


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def extract(archive: Path, dest: Path) -> Path:
    try:
        return unpack(archive, dest)
    except UnsafeArchive as exc:
        raise EngineError(str(exc)) from exc


def stage_dylibs(engine_root: Path, source: Path) -> List[str]:
    """Copy the wrapper's dylibs next to the engine.

    The Sikarugir engines resolve `@rpath` against `<bundle>/lib`; without these
    `wineserver` aborts before Wine ever starts."""
    lib = Path(engine_root) / "lib"
    lib.mkdir(parents=True, exist_ok=True)
    copied = []
    for dylib in sorted(Path(source).rglob("*.dylib")):
        target = lib / dylib.name
        if not target.exists():
            shutil.copy2(dylib, target)
        copied.append(dylib.name)
    if not copied:
        raise EngineError(f"{source}: no .dylib files found to stage")
    return copied


def find_bundle(root: Path, engine: Engine) -> Optional[Path]:
    candidate = Path(root) / engine.bundle_dir
    if (candidate / "bin" / "wine").is_file():
        return candidate
    for path in Path(root).rglob("bin/wine"):
        return path.parent.parent
    return None


def _copy_entry(src: Path, dest: Path) -> None:
    if src.is_symlink():
        os.symlink(os.readlink(src), dest)
    elif src.is_dir():
        shutil.copytree(src, dest, symlinks=True)
    else:
        shutil.copy2(src, dest)


def _is_proprietary_cx_wine_file(name: str) -> bool:
    low = name.lower()
    return low == "cxcompatdb.so" or (low.startswith("cx") and low.endswith(".exe"))


def _locate_crossover_binary(src: Path, name: str) -> Optional[Path]:
    for subdir in ("CrossOver-Hosted Application", "bin"):
        candidate = src / subdir / name
        if candidate.is_file():
            return candidate
    return None


def stage_crossover_wine(source: Optional[Path] = None, dest: Optional[Path] = None,
                         name: str = "crossover-26", log=print) -> Dict[str, object]:
    """Stage LGPL Wine 11 and FOSS dylibs from a local CrossOver 26+ bundle."""
    local_spec = LOCAL_ENGINES.get(name)
    default_source = local_spec.source_dir if local_spec else DEFAULT_CROSSOVER_ROOT
    default_version = local_spec.version if local_spec else "wine-11.0 (CrossOver 26+ LGPL local)"
    src = Path(source or os.environ.get("CS2KIT_CROSSOVER_ROOT") or default_source).expanduser()

    wineloader = _locate_crossover_binary(src, "wineloader")
    wineserver = _locate_crossover_binary(src, "wineserver")
    winemac = src / "lib" / "wine" / "x86_64-unix" / "winemac.so"
    lib64_src = src / "lib64"
    wine_lib_src = src / "lib" / "wine"
    share_wine_src = src / "share" / "wine"

    missing = []
    if not wineloader:
        missing.append("wineloader")
    if not wineserver:
        missing.append("wineserver")
    if not winemac.is_file():
        missing.append("lib/wine/x86_64-unix/winemac.so")
    if not lib64_src.is_dir():
        missing.append("lib64/")
    if not wine_lib_src.is_dir():
        missing.append("lib/wine/")
    if not (share_wine_src / "wine.inf").is_file():
        missing.append("share/wine/wine.inf")
    if missing:
        raise EngineError(
            f"{src}: incomplete CrossOver Wine source (missing {', '.join(missing)}). "
            "Install CrossOver 26+ or pass --source <SharedSupport/CrossOver>."
        )

    root = Path(dest or (engines_dir() / name))
    root.mkdir(parents=True, exist_ok=True)
    bundle = root / (local_spec.bundle_dir if local_spec else "wswine.bundle")
    if bundle.exists():
        shutil.rmtree(bundle)

    bin_dir = bundle / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    wine_bin = bin_dir / "wine"
    shutil.copy2(wineloader, wine_bin)
    wine_bin.chmod(0o755)
    (bin_dir / "wineloader").symlink_to("wine")
    server_bin = bin_dir / "wineserver"
    shutil.copy2(wineserver, server_bin)
    server_bin.chmod(0o755)

    lib64_dest = bundle / "lib64"
    lib64_dest.mkdir(parents=True, exist_ok=True)
    for item in sorted(lib64_src.iterdir()):
        if item.name == "apple_gptk":
            continue
        _copy_entry(item, lib64_dest / item.name)

    lib_dest = bundle / "lib"
    lib_dest.mkdir(parents=True, exist_ok=True)
    dylib_count = 0
    for dylib in sorted(lib64_dest.glob("*.dylib")):
        (lib_dest / dylib.name).symlink_to(Path("..") / "lib64" / dylib.name)
        dylib_count += 1
    shutil.copytree(
        wine_lib_src,
        lib_dest / "wine",
        symlinks=True,
        ignore=lambda _dir, names: [name for name in names if _is_proprietary_cx_wine_file(name)],
    )

    share_dest = bundle / "share" / "wine"
    share_dest.mkdir(parents=True, exist_ok=True)
    for item in sorted(share_wine_src.iterdir()):
        target = share_dest / item.name
        if item.name in ("gecko", "mono"):
            target.symlink_to(item.resolve())
        else:
            _copy_entry(item, target)

    from cs2kit import bottle
    bottle.ensure_wine_game_bundle(bundle)

    proc = run([str(wine_bin), "--version"], timeout=30)
    detected_version = proc.out.splitlines()[0].strip() if (proc.ok and proc.out.strip()) else default_version
    log(f"staged {detected_version} from {src} ({dylib_count} dylib links) -> {bundle}")

    record: Dict[str, object] = {
        "engine": name,
        "wine_root": str(bundle),
        "version": detected_version,
        "sha256": None,
        "source": str(src),
        "dylibs": dylib_count,
    }
    (root / "cs2kit-engine.json").write_text(json.dumps(record, indent=2) + "\n")
    return record


def install(name: str = RECOMMENDED, dest: Optional[Path] = None,
            keep_archive: bool = True, log=print,
            source: Optional[Path] = None) -> Dict[str, object]:
    """Download, verify, extract and stage an engine. Returns its wine root."""
    if name in LOCAL_ENGINES:
        spec = LOCAL_ENGINES[name]
        if spec.verdict == "broken":
            log(f"warning: {name} is recorded as BROKEN - {spec.why}")
        return stage_crossover_wine(source=source, dest=dest, name=name, log=log)
    engine = ENGINES.get(name)
    if engine is None:
        known = ", ".join(sorted([*ENGINES, *LOCAL_ENGINES]))
        raise EngineError(f"unknown engine {name!r} (known: {known})")
    try:
        import_module("lzma")
    except ImportError as exc:
        raise EngineError(
            "Wine archives need Python's lzma module for XZ decompression. "
            "Install Python 3.9+ with lzma support from https://www.python.org/downloads/macos/ "
            "and rerun with ./bin/cs2kit.") from exc
    if engine.verdict == "broken":
        log(f"warning: {name} is recorded as BROKEN - {engine.why}")
    root = Path(dest or (engines_dir() / name))
    archive = engines_dir() / Path(engine.url).name
    log(f"fetching {engine.url}")
    download(engine.url, archive, engine.sha256)
    log(f"sha256 {sha256_of(archive)}")
    extract(archive, root)
    bundle = find_bundle(root, engine)
    if bundle is None:
        raise EngineError(f"{root}: no bin/wine found after extracting {archive.name}")
    staged: List[str] = []
    if engine.needs_dylibs:
        dylib_cfg = engine.dylib_bundle or DYLIB_BUNDLE
        wrapper_name = Path(dylib_cfg["url"]).name
        wrapper = engines_dir() / wrapper_name
        log(f"fetching wrapper dylibs {dylib_cfg['url']}")
        download(dylib_cfg["url"], wrapper, dylib_cfg["sha256"])
        wdir_name = "wrapper" if dylib_cfg == DYLIB_BUNDLE else f"wrapper-{wrapper_name.split('.tar')[0]}"
        wdir = engines_dir() / wdir_name
        extract(wrapper, wdir)
        staged = stage_dylibs(bundle, wdir)
        log(f"staged {len(staged)} dylib(s) into {bundle / 'lib'}")
    from cs2kit import bottle
    bottle.ensure_wine_game_bundle(bundle)
    if not keep_archive:
        archive.unlink(missing_ok=True)
    record = {"engine": name, "wine_root": str(bundle), "version": engine.version,
              "sha256": sha256_of(archive) if archive.exists() else None, "dylibs": len(staged)}
    (root / "cs2kit-engine.json").write_text(json.dumps(record, indent=2) + "\n")
    return record


def installed_wine_root(name: str) -> Optional[Path]:
    """Return the installed bundle directory for `name`, or None if missing."""
    engine_dir = engines_dir() / name
    meta = engine_dir / "cs2kit-engine.json"
    if meta.is_file():
        try:
            data = json.loads(meta.read_text())
            root = Path(data.get("wine_root", ""))
            if (root / "bin" / "wine").is_file() and (root / "lib" / "wine").is_dir():
                return root
        except (OSError, ValueError):
            pass
    spec = ENGINES.get(name) or LOCAL_ENGINES.get(name)
    bundle_dir = spec.bundle_dir if spec else "wswine.bundle"
    candidate = engine_dir / bundle_dir
    if (candidate / "bin" / "wine").is_file() and (candidate / "lib" / "wine").is_dir():
        return candidate
    return None


def use(name: str, prefix: Optional[Path] = None, dxmt_source: Optional[Path] = None,
        rebuild_app: bool = True, log=print) -> Dict[str, object]:
    """Switch a bottle cleanly to an installed Wine engine + builtin DXMT."""
    wine_root = installed_wine_root(name)
    if name not in ENGINES and name not in LOCAL_ENGINES and wine_root is None:
        known = ", ".join(sorted([*ENGINES, *LOCAL_ENGINES]))
        raise EngineError(f"unknown engine {name!r} (known: {known})")
    if wine_root is None:
        raise EngineError(f"engine {name!r} is not installed - run: cs2kit engine install {name}")

    from cs2kit import app as app_mod, bottle, config, recipe as recipe_mod, setup as setup_mod, stop as stop_mod

    target_prefix = Path(prefix or wineprefix()).expanduser()
    if bottle.exists(target_prefix):
        stop_mod.stop(target_prefix, log=lambda _msg: None)

    dxmt_dir = Path(dxmt_source).expanduser() if dxmt_source else setup_mod.install_dxmt(log=log)
    bottle.ensure_wine_game_bundle(wine_root)
    rec = recipe_mod.load_default()
    bottle.create(rec, prefix=target_prefix, dxmt_source=dxmt_dir, wine=wine_root)

    active_record = config.active()
    active_name = active_record.get("name")
    env_script_updated: Optional[Path] = None
    if active_name:
        try:
            active_rec = recipe_mod.resolve(str(active_name))
            env_path = config.env_script_path(active_rec.name)
            env_path.parent.mkdir(parents=True, exist_ok=True)
            env_path.write_text(config.render_env_script(active_rec))
            env_script_updated = env_path
        except (recipe_mod.RecipeError, OSError):
            pass

    app_rebuilt = False
    app_dest = app_mod.default_dest()
    if rebuild_app and app_dest.exists():
        app_mod.build_app(
            app_dest,
            wine_root,
            prefix=target_prefix,
            profile=str(active_name or "balanced-1080p"),
        )
        app_rebuilt = True

    return {
        "engine": name,
        "wine_root": str(wine_root),
        "prefix": str(target_prefix),
        "dxmt": str(dxmt_dir),
        "env_script": str(env_script_updated) if env_script_updated else None,
        "app_rebuilt": app_rebuilt,
    }


# --- CLI ---------------------------------------------------------------------
def cmd_list(args) -> int:
    if args.json:
        payload = [e.as_dict() for e in ENGINES.values()] + [e.as_dict() for e in LOCAL_ENGINES.values()]
        print(json.dumps(payload, indent=2))
        return EXIT_OK
    for engine in ENGINES.values():
        mark = "*" if engine.name == RECOMMENDED else " "
        print(f" {mark} {engine.name:<14} {engine.verdict:<12} {engine.version}")
        print(f"     {engine.why}")
    for local in LOCAL_ENGINES.values():
        mark = "*" if local.name == RECOMMENDED else " "
        avail = "available" if Path(local.source_dir).is_dir() else "missing"
        print(f" {mark} {local.name:<14} {local.verdict:<12} {local.version} [local: {avail}]")
        print(f"     {local.why}")
    print("\n* = recommended. Install with: cs2kit engine install")
    return EXIT_OK


def cmd_install(args) -> int:
    try:
        record = install(
            args.name,
            Path(args.dest) if args.dest else None,
            source=Path(args.source) if getattr(args, "source", None) else None,
        )
    except (EngineError, OSError) as exc:
        return emit_error("engine install", str(exc), json_mode=args.json)
    if args.json:
        print(json.dumps(record, indent=2))
        return EXIT_OK
    print(f"Installed {record['engine']} -> {record['wine_root']}")
    print(f"  version  {record['version']}")
    print(f"  sha256   {record['sha256']}")
    print("\nNext:")
    print(f'  export PATH="{record["wine_root"]}/bin:$PATH"')
    print("  cs2kit bottle create --dxmt <extracted DXMT release>")
    return EXIT_OK


def cmd_use(args) -> int:
    try:
        record = use(
            args.name,
            prefix=Path(args.prefix) if args.prefix else None,
            dxmt_source=Path(args.dxmt) if args.dxmt else None,
            rebuild_app=not args.no_app,
            log=(lambda _msg: None) if args.json else print,
        )
    except (EngineError, OSError, RuntimeError) as exc:
        return emit_error("engine use", str(exc), json_mode=args.json)
    if args.json:
        print(json.dumps(record, indent=2))
        return EXIT_OK
    print(f"Switched {record['prefix']} -> {record['engine']}")
    print(f"  wine     {record['wine_root']}")
    print(f"  dxmt     {record['dxmt']}")
    if record["env_script"]:
        print(f"  env      {record['env_script']}")
    if record["app_rebuilt"]:
        print("  app      rebuilt launcher")
    return EXIT_OK


def register(subparsers) -> None:
    parser = subparsers.add_parser(
        "engine", help="fetch a Wine engine that can run CS2 (T-004)",
        description="Only one measured engine renders Steam, passes its websocket check and gives "
                    "DXMT a Metal view. This command fetches it and stages its dylibs.")
    sub = parser.add_subparsers(dest="engine_cmd")

    lst = sub.add_parser("list", help="show known engines and why they pass or fail")
    lst.add_argument("--json", action="store_true")
    lst.set_defaults(func=cmd_list)

    ins = sub.add_parser("install", help="download, verify, extract and stage an engine")
    ins.add_argument("name", nargs="?", default=RECOMMENDED, choices=sorted([*ENGINES, *LOCAL_ENGINES]))
    ins.add_argument("--dest", help="where to install (default: ~/.cs2kit/engines/<name>)")
    ins.add_argument("--source", help="local CrossOver bundle root for local engines (e.g. crossover-26)")
    ins.add_argument("--json", action="store_true")
    ins.set_defaults(func=cmd_install)

    sw = sub.add_parser("use", help="switch a bottle and launcher to an installed engine")
    sw.add_argument("name", help="known engine name or locally staged ~/.cs2kit/engines/<name>")
    sw.add_argument("--prefix", help="WINEPREFIX to switch (default: $WINEPREFIX or ~/CS2/prefix)")
    sw.add_argument("--dxmt", help="directory of an extracted DXMT release (default: reuse/install ~/CS2/dxmt)")
    sw.add_argument("--no-app", action="store_true", help="skip rebuilding an existing CS2Kit.app launcher")
    sw.add_argument("--json", action="store_true")
    sw.set_defaults(func=cmd_use)

    parser.set_defaults(func=cmd_list, json=False)
