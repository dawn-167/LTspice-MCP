#!/usr/bin/env python3
"""通用 MCP stdio 探针：启动第三方 LTspice MCP，握手、列工具、可选调用。

用法:
  python3 probe_mcp.py --cwd <dir> --cmd "uv run ltspice-mcp" --list
  python3 probe_mcp.py --cwd <dir> --cmd "uv run ltspice-mcp" --call simulate_netlist --args '{"netlist_path":"/tmp/x.cir"}'
"""
import argparse, json, os, subprocess, sys, time, threading, queue

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cwd", default=".")
    ap.add_argument("--cmd", required=True)
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--schema", default=None)
    ap.add_argument("--call", default=None)
    ap.add_argument("--args", default="{}")
    ap.add_argument("--timeout", type=float, default=90)
    ap.add_argument("--env", action="append", default=[])
    a = ap.parse_args()

    env = dict(os.environ)
    for kv in a.env:
        k, _, v = kv.partition("=")
        env[k] = v
    p = subprocess.Popen(a.cmd, shell=True, cwd=a.cwd, env=env,
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True, bufsize=1)
    q, err = queue.Queue(), []
    def rd():
        for line in p.stdout:
            q.put(line)
    def re():
        for line in p.stderr:
            err.append(line.rstrip())
    threading.Thread(target=rd, daemon=True).start()
    threading.Thread(target=re, daemon=True).start()

    def send(obj):
        p.stdin.write(json.dumps(obj) + "\n"); p.stdin.flush()

    def wait_id(mid, timeout):
        t0 = time.time()
        while time.time() - t0 < timeout:
            try:
                line = q.get(timeout=1)
            except queue.Empty:
                if p.poll() is not None:
                    return {"__error__": "server exited rc=%s" % p.returncode}
                continue
            try:
                m = json.loads(line)
            except Exception:
                continue
            if m.get("id") == mid:
                return m
        return {"__error__": "timeout"}

    t0 = time.time()
    send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
          "params": {"protocolVersion": "2024-11-05",
                     "capabilities": {}, "clientInfo": {"name": "probe", "version": "0"}}})
    init = wait_id(1, 30)
    print("INIT %.1fs %s" % (time.time() - t0, json.dumps(init.get("result", init), ensure_ascii=False)[:400]))
    send({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})

    if a.list:
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        r = wait_id(2, 30)
        tools = r.get("result", {}).get("tools", [])
        print("TOOLS %d" % len(tools))
        for t in tools:
            props = (t.get("inputSchema") or {}).get("properties") or {}
            req = (t.get("inputSchema") or {}).get("required") or []
            print(" - %-36s req=%s" % (t.get("name"), req))

    if a.schema:
        send({"jsonrpc": "2.0", "id": 4, "method": "tools/list", "params": {}})
        r = wait_id(4, 30)
        for t in r.get("result", {}).get("tools", []):
            if t.get("name") == a.schema:
                print(json.dumps(t.get("inputSchema"), ensure_ascii=False, indent=1)[:4000])

    if a.call:
        t1 = time.time()
        send({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
              "params": {"name": a.call, "arguments": json.loads(a.args)}})
        r = wait_id(3, a.timeout)
        print("CALL %s %.1fs" % (a.call, time.time() - t1))
        print(json.dumps(r.get("result", r), ensure_ascii=False)[:3000])

    p.terminate()
    try:
        p.wait(5)
    except Exception:
        p.kill()
    if err:
        print("STDERR tail:", " | ".join(err[-5:])[:600])

if __name__ == "__main__":
    main()
