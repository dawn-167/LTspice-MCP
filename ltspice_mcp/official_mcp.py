#!/usr/bin/env python3
"""官方 LTspice MCP bridge 的 stdio 客户端。

ADI 在 LTspice 26.1 起内置了 MCP server，真正的入口是 LTspice.exe 同目录下的
ltspice-mcp-bridge.exe（stdio，无参数、无环境变量）。Mac 版商店包目前仍是
26.0.2，所以这里把 Windows 版 26.1.1.2 的 payload 单独装进同一个 Wine bottle，
用 bundled wine 把 bridge 拉起来。

用法：
    python3 official_mcp.py list                 # 列工具
    python3 official_mcp.py status               # bridge / LTspice 实例状态
    python3 official_mcp.py call get_schematic_netlist '{"path":"Z:\\\\...\\\\x.asc"}'

库用法：
    from official_mcp import OfficialBridge
    b = OfficialBridge()
    b.start()
    print(b.call("get_active_design_path"))
    b.close()
"""
import json
import os
import subprocess
import threading
import time

WINE = "/Applications/LTspice.app/Contents/SharedSupport/ltspice/LTspice/wine"
PREFIX = os.path.expanduser("~/Library/Application Support/LTspice/Bottles/ltspice")
PAYLOAD = os.path.join(
    PREFIX, "drive_c", "Program Files", "ADI", "LTspice2611"
)
BRIDGE = PAYLOAD + "\\ltspice-mcp-bridge.exe"  # Windows 路径，交给 wine
LOCAL_BRIDGE = os.path.join(PAYLOAD, "ltspice-mcp-bridge.exe")

PROTOCOL = "2025-06-18"


class OfficialBridge:
    def __init__(self, bridge_local=LOCAL_BRIDGE, timeout=120):
        self.bridge_local = bridge_local
        self.timeout = timeout
        self.proc = None
        self._out = {}
        self._id = 0
        self.stderr_tail = ""

    # ---------- 生命周期 ----------
    def start(self):
        if not os.path.exists(self.bridge_local):
            raise FileNotFoundError(self.bridge_local)
        env = dict(os.environ, WINEPREFIX=PREFIX, WINEDEBUG="-all")
        self.proc = subprocess.Popen(
            [WINE, BRIDGE],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=env,
        )
        threading.Thread(target=self._reader, daemon=True).start()
        threading.Thread(target=self._err_reader, daemon=True).start()
        self.request("initialize", {
            "protocolVersion": PROTOCOL,
            "capabilities": {},
            "clientInfo": {"name": "doubao-mainagent", "version": "1.0"},
        }, timeout=30)
        self.notify({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return self

    def close(self):
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.stdin.close()
            except Exception:
                pass
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()

    def __enter__(self):
        return self.start()

    def __exit__(self, *a):
        self.close()

    # ---------- 传输 ----------
    def _reader(self):
        for line in self.proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if "id" in obj:
                self._out[obj["id"]] = obj

    def _err_reader(self):
        for line in self.proc.stderr:
            self.stderr_tail = (self.stderr_tail + line.decode("utf-8", "replace"))[-2000:]

    def _write(self, obj):
        self.proc.stdin.write((json.dumps(obj) + "\n").encode())
        self.proc.stdin.flush()

    def notify(self, obj):
        self._write(obj)

    def request(self, method, params=None, timeout=None):
        self._id += 1
        rid = self._id
        self._write({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
        deadline = time.time() + (timeout or self.timeout)
        while time.time() < deadline:
            if rid in self._out:
                return self._out.pop(rid)
            if self.proc.poll() is not None:
                raise RuntimeError("bridge exited: " + self.stderr_tail[-500:])
            time.sleep(0.05)
        raise TimeoutError("%s timed out after %ss" % (method, timeout or self.timeout))

    # ---------- MCP 语义 ----------
    def list_tools(self):
        res = self.request("tools/list").get("result", {})
        return res.get("tools", [])

    def call(self, name, args=None, timeout=None):
        """返回 (解析后的 payload, is_error)。payload 是 bridge 的 JSON 文本解析结果。"""
        res = self.request("tools/call", {"name": name, "arguments": args or {}},
                           timeout=timeout).get("result", {})
        content = res.get("content") or [{}]
        text = content[0].get("text", "")
        try:
            payload = json.loads(text)
        except ValueError:
            payload = text
        return payload, bool(res.get("isError"))

    def headless(self, timeout=90):
        """确保有一个私有后台 LTspice 实例，返回其 pid/port。"""
        payload, err = self.call("start_headless", timeout=timeout)
        if err:
            raise RuntimeError(payload)
        return payload


def _main(argv):
    import sys
    cmd = argv[1] if len(argv) > 1 else "list"
    with OfficialBridge() as b:
        if cmd == "list":
            for t in b.list_tools():
                title = t.get("annotations", {}).get("title", "")
                print("%-32s %-28s %s" % (t["name"], title, t["description"].split("\n")[0][:110]))
        elif cmd == "status":
            print(json.dumps(b.call("status")[0], ensure_ascii=False, indent=1))
        elif cmd == "headless":
            print(json.dumps(b.headless(), ensure_ascii=False))
        elif cmd == "call":
            name = argv[2]
            args = json.loads(argv[3]) if len(argv) > 3 else {}
            payload, err = b.call(name, args)
            print(json.dumps(payload, ensure_ascii=False, indent=1) if not isinstance(payload, str) else payload)
            return 1 if err else 0
        else:
            print(__doc__)
            return 2
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(_main(sys.argv))
