#!/usr/bin/env python3
"""Install the loopback PWM bridge as a per-user launchd socket service.

The bridge itself is generic; the private config (source .asc, token, label and
port) is supplied by the caller and never written into this repository.

    python3 -m ltspice_mcp.viewer.pwm_install \
        --config ~/Documents/project/private/pwm_bridge.json

macOS does not grant a launchd process access to the user's Documents folder.
The installer therefore creates a small self-contained copy under
``~/Library/Application Support/SpiceViewPWM`` containing the Python package,
the source .asc and its local symbol/model companions.  Re-run the installer
after changing the schematic.

The LaunchAgent creates the loopback listening socket up front, then starts the
Python process only when the page posts a run request.  Set ``run_at_load`` in
the config to true if you want the service resident at login instead.
"""
from __future__ import annotations

import argparse
import json
import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

DEFAULT_LABEL = "com.spiceview.pwm"
BUNDLE = Path.home() / "Library" / "Application Support" / "SpiceViewPWM"
COMPANION_SUFFIXES = {".asy", ".lib", ".model", ".inc"}


def _config(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not data.get("asc") or not data.get("source_ref") or not data.get("token"):
        raise SystemExit("config must contain asc, source_ref and token")
    data.setdefault("port", 8765)
    data.setdefault("socket_name", "Pwm")
    data.setdefault("idle_seconds", 25)
    return data


def _copy_package(root: Path, app_dir: Path) -> None:
    src = root / "ltspice_mcp"
    if not src.is_dir():
        raise SystemExit("repository has no ltspice_mcp package: %s" % src)
    if app_dir.exists():
        shutil.rmtree(app_dir)
    shutil.copytree(src, app_dir / "ltspice_mcp",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))


def _copy_sim(source: Path, sim_dir: Path) -> Path:
    if not source.is_file():
        raise SystemExit("source .asc not found: %s" % source)
    if sim_dir.exists():
        shutil.rmtree(sim_dir)
    sim_dir.mkdir(parents=True)
    target = sim_dir / source.name
    shutil.copy2(source, target)
    for child in source.parent.rglob("*"):
        if not child.is_file() or child.suffix.lower() not in COMPANION_SUFFIXES:
            continue
        relative = child.relative_to(source.parent)
        dest = sim_dir / relative
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(child, dest)
    return target


def _private_config(config: dict, asc: Path, path: Path) -> None:
    data = dict(config)
    data["asc"] = str(asc)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    path.chmod(0o600)


def _plist(label: str, config_path: Path, config: dict, python: str, root: Path) -> dict:
    log_dir = Path.home() / "Library" / "Logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    return {
        "Label": label,
        "ProgramArguments": [
            python,
            "-m",
            "ltspice_mcp.viewer.pwm_bridge",
            "--config",
            str(config_path),
        ],
        "WorkingDirectory": str(root),
        "EnvironmentVariables": {
            "PYTHONPATH": str(root),
            "PYTHONUNBUFFERED": "1",
        },
        "Sockets": {
            str(config["socket_name"]): {
                "SockNodeName": "127.0.0.1",
                "SockServiceName": str(config["port"]),
                "SockType": "stream",
                "SockFamily": "IPv4",
            }
        },
        "RunAtLoad": bool(config.get("run_at_load", False)),
        "ThrottleInterval": 10,
        "StandardOutPath": str(log_dir / "SpiceViewPWM.log"),
        "StandardErrorPath": str(log_dir / "SpiceViewPWM.log"),
    }


def _uid() -> int:
    return os.getuid()


def _bootout(label: str) -> None:
    subprocess.run(["launchctl", "bootout", "gui/%d/%s" % (_uid(), label)],
                   capture_output=True, text=True)


def install(args) -> int:
    config_path = args.config.expanduser().resolve()
    config = _config(config_path)
    root = args.root.expanduser().resolve()
    source = Path(config["asc"]).expanduser().resolve()

    bundle = BUNDLE if not args.bundle else args.bundle.expanduser().resolve()
    app_dir = bundle / "app"
    sim_dir = bundle / "sim"
    _copy_package(root, app_dir)
    copied_asc = _copy_sim(source, sim_dir)
    private_config = bundle / "pwm_bridge.json"
    _private_config(config, copied_asc, private_config)

    plist_path = Path.home() / "Library" / "LaunchAgents" / (args.label + ".plist")
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    plist = _plist(args.label, private_config, config, args.python, app_dir)
    if args.dry_run:
        print(plistlib.dumps(plist, sort_keys=True).decode())
        return 0
    _bootout(args.label)
    plist_path.write_bytes(plistlib.dumps(plist, sort_keys=True))
    proc = subprocess.run(["launchctl", "bootstrap", "gui/%d" % _uid(), str(plist_path)],
                          capture_output=True, text=True)
    if proc.returncode != 0:
        raise SystemExit("launchctl bootstrap failed: %s" % (proc.stderr.strip() or proc.stdout.strip()))
    print("installed:", args.label)
    print("bundle:", bundle)
    print("plist:", plist_path)
    print("socket: 127.0.0.1:%s (%s)" % (config["port"], config["socket_name"]))
    return 0


def uninstall(args) -> int:
    _bootout(args.label)
    plist_path = Path.home() / "Library" / "LaunchAgents" / (args.label + ".plist")
    if plist_path.exists():
        plist_path.unlink()
    print("removed:", args.label)
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Install the SpiceView PWM launchd bridge")
    ap.add_argument("--config", required=True, type=Path)
    ap.add_argument("--label", default=DEFAULT_LABEL)
    ap.add_argument("--python", default=sys.executable,
                    help="absolute Python used by launchd (default: this interpreter)")
    ap.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2],
                    help="repository root containing ltspice_mcp")
    ap.add_argument("--bundle", type=Path, help="self-contained service directory")
    ap.add_argument("--dry-run", action="store_true", help="print the plist only")
    ap.add_argument("--uninstall", action="store_true", help="remove the LaunchAgent")
    args = ap.parse_args(argv)
    if args.uninstall:
        return uninstall(args)
    return install(args)


if __name__ == "__main__":
    raise SystemExit(main())
