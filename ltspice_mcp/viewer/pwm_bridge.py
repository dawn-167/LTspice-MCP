#!/usr/bin/env python3
"""Loopback-only bridge for SpiceView's PWM source editor.

The browser is intentionally unable to start LTspice itself.  This helper runs
as a per-user launchd job with socket activation: macOS keeps the listening
socket, starts this process only when the page sends a run request, and lets it
exit after a short idle period.  Nothing is exposed beyond 127.0.0.1.

Config (JSON, kept outside the public repository by the caller):

    {
      "asc": "/absolute/path/to/source.asc",
      "source_ref": "V1",
      "sheet_id": "04",
      "token": "random local token",
      "port": 8765,
      "socket_name": "Pwm",
      "idle_seconds": 25,
      "timeout_s": 180,
      "max_points": 20000,
      "label": "PWM"
    }

Run manually (for diagnostics only):

    python3 -m ltspice_mcp.viewer.pwm_bridge --config /path/config.json

The page posts JSON as text/plain to avoid a CORS preflight.  The token is
checked in constant time; the service never accepts an arbitrary filesystem
path or an arbitrary source reference from the browser.
"""
from __future__ import annotations

import argparse
import ctypes
import gzip
import hmac
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

CONFIG_PATH: Path | None = None
CONFIG: dict = {}
RUN_LOCK = threading.Lock()
IDLE_THREAD_STARTED = False


def _load_config(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    required = ("asc", "source_ref", "token")
    missing = [k for k in required if not data.get(k)]
    if missing:
        raise SystemExit("config missing: " + ", ".join(missing))
    data.setdefault("port", 8765)
    data.setdefault("socket_name", "Pwm")
    data.setdefault("idle_seconds", 25)
    data.setdefault("timeout_s", 180)
    data.setdefault("max_points", 20000)
    data.setdefault("label", "PWM")
    data["asc"] = str(Path(data["asc"]).expanduser().resolve())
    return data


def _activate_socket(name: str):
    """Receive the pre-bound launchd socket, or None when run manually."""
    try:
        libc = ctypes.CDLL(None)
        fds = ctypes.POINTER(ctypes.c_int)()
        count = ctypes.c_size_t()
        rc = libc.launch_activate_socket(name.encode("utf-8"),
                                          ctypes.byref(fds), ctypes.byref(count))
        if rc != 0 or count.value < 1:
            return None
        fd = fds[0]
        sock = socket.socket(fileno=fd)
        sock.setblocking(True)
        return sock
    except Exception:
        return None


def _spice_number(token):
    m = re.fullmatch(r"([+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)([a-zA-Zµ]*)",
                     str(token or "").strip())
    if not m:
        return None
    mul = {
        "t": 1e12, "g": 1e9, "meg": 1e6, "k": 1e3,
        "m": 1e-3, "u": 1e-6, "µ": 1e-6, "n": 1e-9,
        "p": 1e-12, "f": 1e-15,
    }.get((m.group(2) or "").lower(), 1.0)
    try:
        return float(m.group(1)) * mul
    except ValueError:
        return None


def _parse_pulse(value):
    m = re.search(r"\bPULSE\s*\(\s*([^)]*)\)", str(value or ""), re.I)
    if not m:
        return None
    parts = [p for p in re.split(r"[\s,]+", m.group(1).strip()) if p]
    if len(parts) < 7:
        return None
    nums = [_spice_number(p) for p in parts[:7]]
    if any(v is None for v in nums):
        return None
    low, high, delay, rise, fall, width, period = nums
    if period <= 0 or width < 0:
        return None
    return {"low": low, "high": high, "delay": delay, "rise": rise,
            "fall": fall, "width": width, "period": period}


def _format_spice(value):
    """Compact SPICE literal: 0 / 3.3 / 1u / 0.5m / 1m."""
    value = float(value)
    if abs(value) < 1e-15:
        return "0"
    for suffix, scale in (("", 1.0), ("m", 1e-3), ("u", 1e-6),
                          ("n", 1e-9), ("p", 1e-12), ("k", 1e3), ("meg", 1e6)):
        scaled = value / scale
        if 1 <= abs(scaled) < 1000:
            text = f"{scaled:.10g}"
            return text + suffix
    return f"{value:.10g}"


def _default_pulse():
    pulse = {"low": 0.0, "high": 3.3, "delay": 0.0, "rise": 1e-6,
             "fall": 1e-6, "width": 0.5e-3, "period": 1e-3}
    return pulse


def _read_source(path: Path):
    """LTspice schematics can be UTF-8 or Latin-1; preserve the exact encoding."""
    raw = path.read_bytes()
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        enc = "utf-16"
    elif raw[:3] == b"\xef\xbb\xbf":
        enc = "utf-8-sig"
    else:
        try:
            raw.decode("utf-8")
            enc = "utf-8"
        except UnicodeDecodeError:
            enc = "latin-1"
    return raw.decode(enc, "replace"), enc


def _source_pulse(text: str, source_ref: str):
    current = None
    for line in text.splitlines():
        m = re.match(r"\s*SYMATTR\s+InstName\s+([^\s]+)", line, re.I)
        if m:
            current = m.group(1).strip()
            continue
        if current == source_ref:
            pulse = _parse_pulse(line)
            if pulse:
                return pulse
    return None


def _patch_asc(asc_path: Path, source_ref: str, high: float, low: float,
               duty: float, rise: float, fall: float, period: float):
    """Copy/patch only the named voltage source; never mutate the user's .asc."""
    text, encoding = _read_source(asc_path)
    lines = text.splitlines(keepends=True)
    current = None
    old_pulse = None
    replaced = False
    value_re = re.compile(r"(?P<head>\s*SYMATTR\s+Value\s+)PULSE\s*\([^)]*\)",
                          re.I)
    for idx, line in enumerate(lines):
        m = re.match(r"\s*SYMATTR\s+InstName\s+([^\s]+)", line, re.I)
        if m:
            current = m.group(1).strip()
            continue
        if current != source_ref:
            continue
        vm = value_re.search(line)
        if not vm:
            continue
        old_pulse = _parse_pulse(line) or _default_pulse()
        width = max(0.0, min(period, period * duty / 100.0))
        body = "PULSE(%s %s 0 %s %s %s %s)" % (
            _format_spice(low), _format_spice(high), _format_spice(rise),
            _format_spice(fall), _format_spice(width), _format_spice(period),
        )
        newline = vm.group("head") + body + ("\r\n" if line.endswith("\r\n") else "\n")
        lines[idx] = newline
        replaced = True
        break
    if not replaced:
        raise RuntimeError("PWM source was not found in the schematic")
    return "".join(lines), old_pulse, encoding


def _copy_companions(source_dir: Path, work_dir: Path):
    for child in source_dir.rglob("*"):
        if not child.is_file() or child.suffix.lower() not in (".asy", ".lib", ".model", ".inc"):
            continue
        relative = child.relative_to(source_dir)
        dest = work_dir / relative
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(child, dest)


def _run_once(config: dict, duty: float) -> dict:
    src_asc = Path(config["asc"])
    source_ref = str(config["source_ref"])
    if not src_asc.exists():
        raise RuntimeError("configured schematic is missing")
    source_text, _ = _read_source(src_asc)
    original = _source_pulse(source_text, source_ref)
    # Amplitude is owned by the schematic's PULSE source.  The page may inspect
    # it, but the bridge never lets a request override HIGH/LOW.
    pulse = original or _default_pulse()
    high = float(pulse["high"])
    low = float(pulse["low"])
    period = float(config.get("period") or pulse["period"])
    rise = float(config.get("rise") or pulse["rise"])
    fall = float(config.get("fall") or pulse["fall"])
    work_dir = Path(tempfile.mkdtemp(prefix="spiceview_pwm_"))
    try:
        _copy_companions(src_asc.parent, work_dir)
        work_asc = work_dir / src_asc.name
        patched, _, patched_encoding = _patch_asc(src_asc, source_ref, high, low, duty, rise, fall, period)
        work_asc.write_text(patched, encoding=patched_encoding)
        from ltspice_mcp import server as S
        result = S.run_ltspice(str(work_asc), timeout=int(config["timeout_s"]))
        if not result.get("ok"):
            tail = (result.get("log_text") or "").strip()[-1800:]
            raise RuntimeError(("LTspice: %s" % (result.get("error") or "run failed"))
                               + (("\n" + tail) if tail else ""))
        raw_path = Path(result.get("raw") or str(work_asc.with_suffix(".raw")))
        if not raw_path.exists():
            raise RuntimeError("LTspice did not produce a .raw file")
        from ltspice_mcp.viewer import build as viewer_build
        out_dir = work_dir / "viewer"
        built = viewer_build.build(str(work_asc), str(raw_path), str(out_dir),
                                  max_points=int(config["max_points"]),
                                  standalone=False, include_web=False)
        if not built.get("ok"):
            raise RuntimeError("viewer build: %s" % (built.get("error") or "failed"))
        viewer = json.loads((out_dir / "viewer.json").read_text(encoding="utf-8"))
        waves = json.loads((out_dir / "waveforms.json").read_text(encoding="utf-8"))
        pwm_list = viewer.get("pwm") or []
        for item in pwm_list:
            if item.get("ref") == source_ref:
                item["label"] = config.get("label") or item.get("label") or "PWM"
                item["bridge"] = {"url": config.get("url") or "http://127.0.0.1:%s/pwm/run" % config["port"],
                                  "token": "", "sheet": config.get("sheet_id")}
        new_value = "PULSE(%s %s 0 %s %s %s %s)" % (
            _format_spice(low), _format_spice(high), _format_spice(rise),
            _format_spice(fall), _format_spice(period * duty / 100.0),
            _format_spice(period),
        )
        return {
            "ok": True,
            "source": source_ref,
            "source_value": new_value,
            "signals": viewer.get("signals") or [],
            "waves": waves,
            "waveform": viewer.get("waveform") or {},
            "pwm": pwm_list,
            "elapsed_s": result.get("elapsed_s"),
            "measures": result.get("measures") or {},
            "integrity": result.get("integrity") or {},
        }
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


class BridgeServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, address, handler, config, sock=None):
        if sock is None:
            super().__init__(address, handler)
        else:
            self.address_family = sock.family
            self.socket = sock
            self.server_address = sock.getsockname()
            self.server_name = str(self.server_address[0])
            self.server_port = int(self.server_address[1])
            self.RequestHandlerClass = handler
            self._BaseServer__is_shut_down = threading.Event()
            self._BaseServer__shutdown_request = False
        self.config = config
        self.last_used = time.monotonic()
        self.busy = False


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "SpiceViewPWM/1.0"

    def log_message(self, format, *args):
        return

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Cache-Control", "no-store")

    def _json(self, code, doc, gzip_ok=False):
        body = json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if gzip_ok and "gzip" in (self.headers.get("Accept-Encoding") or "").lower() and len(body) > 2048:
            body = gzip.compress(body, compresslevel=5)
            encoded = "gzip"
        else:
            encoded = None
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if encoded:
            self.send_header("Content-Encoding", encoded)
        self._cors()
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        if self.path.split("?", 1)[0] not in ("/health", "/pwm/health"):
            self._json(404, {"ok": False, "error": "not found"})
            return
        self.server.last_used = time.monotonic()
        self._json(200, {"ok": True, "service": "spiceview-pwm", "busy": self.server.busy})

    def do_POST(self):
        if self.path.split("?", 1)[0] not in ("/run", "/pwm/run"):
            self._json(404, {"ok": False, "error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > 1_000_000:
                raise ValueError("invalid request size")
            body = self.rfile.read(length)
            req = json.loads(body.decode("utf-8"))
            token = str(req.get("token") or "")
            if not hmac.compare_digest(token, str(self.server.config["token"])):
                self._json(403, {"ok": False, "error": "bad token"})
                return
            source = str(req.get("source") or "")
            if source != str(self.server.config["source_ref"]):
                self._json(400, {"ok": False, "error": "unknown PWM source"})
                return
            try:
                duty = float(req.get("duty"))
            except (TypeError, ValueError):
                raise ValueError("duty must be a number")
            if not (0 <= duty <= 100):
                raise ValueError("duty must be within 0..100 %")
            if not RUN_LOCK.acquire(blocking=False):
                self._json(409, {"ok": False, "error": "another run is in progress"})
                return
            self.server.busy = True
            try:
                self.server.last_used = time.monotonic()
                result = _run_once(self.server.config, duty)
                self.server.last_used = time.monotonic()
                self._json(200, result, gzip_ok=True)
            except Exception as exc:
                self._json(500, {"ok": False, "error": str(exc)})
            finally:
                self.server.busy = False
                RUN_LOCK.release()
        except Exception as exc:
            self._json(400, {"ok": False, "error": str(exc) or "bad request"})
        finally:
            self.server.last_used = time.monotonic()


def _idle_monitor(server):
    while True:
        time.sleep(1)
        if server.busy:
            continue
        if time.monotonic() - server.last_used > float(server.config["idle_seconds"]):
            try:
                server.shutdown()
            except Exception:
                pass
            return


def main(argv=None):
    ap = argparse.ArgumentParser(description="SpiceView PWM loopback bridge")
    ap.add_argument("--config", required=True, type=Path)
    args = ap.parse_args(argv)
    config = _load_config(args.config)
    sock = _activate_socket(str(config["socket_name"]))
    try:
        server = BridgeServer(("127.0.0.1", int(config["port"])), Handler, config, sock=sock)
    except Exception as exc:
        print("PWM bridge failed to start: %s" % exc, file=sys.stderr)
        return 1
    global CONFIG_PATH, CONFIG
    CONFIG_PATH, CONFIG = args.config, config
    threading.Thread(target=_idle_monitor, args=(server,), daemon=True).start()
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
