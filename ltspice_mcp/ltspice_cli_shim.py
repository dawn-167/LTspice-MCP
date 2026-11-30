#!/usr/bin/env python3
"""LTspice CLI 垫片：把 Windows 风格的 LTspice 命令行翻译成 macOS 的 wine 调用。

让只认 "LTSPICE_EXE=某个 exe" 的第三方 MCP（如 SpiceMCP）在这台 Mac 上也能跑。
用法：设为 LTSPICE_EXE，或直接 `ltspice_cli_shim.py -b foo.cir`。
"""
import os, subprocess, sys

WINE = "/Applications/LTspice.app/Contents/SharedSupport/ltspice/LTspice/wine"
EXE = r"C:\Program Files\ADI\LTspice\LTspice.exe"
PREFIX = os.path.expanduser("~/Library/Application Support/LTspice/Bottles/ltspice")


def win_path(p):
    return "Z:" + p.replace("/", "\\") if p.startswith("/") else p


def main():
    args = [win_path(a) for a in sys.argv[1:]]
    env = dict(os.environ, WINEPREFIX=PREFIX)
    return subprocess.call([WINE, EXE] + args, env=env)


if __name__ == "__main__":
    sys.exit(main())
