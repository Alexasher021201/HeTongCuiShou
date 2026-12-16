# -*- coding: utf-8 -*-
"""极简 CDP 探针（2026-12-09）

本机没有 playwright，而"前端改完必须真浏览器点一遍"是这个项目的铁律。
所以用标准库直接说 Chrome DevTools Protocol：起一个无头 Chrome，
注入会话 Cookie，导航到页面，跑 JS 断言，并把控制台报错抓回来。

只用文本帧、不分片，够用就行 —— 这不是通用库，是验收工具。

用法：
    python tools/web_probe.py --cookie "htcs_sid=xxx" --url http://127.0.0.1:8771/ ^
        --eval "typeof sendAgent"
    python tools/web_probe.py --cookie ... --script 临时/probe.js

`--script` 里的 JS 在页面加载完成后执行，返回值打印出来（JSON）。
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import socket
import struct
import subprocess
import sys
import time
import urllib.request

CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"


# ---------------------------------------------------------------- WebSocket
class WS:
    """最小 WebSocket 客户端：握手 + 文本帧收发（客户端帧必须掩码）。"""

    def __init__(self, url: str):
        # ws://host:port/path
        rest = url.split("://", 1)[1]
        hostport, _, path = rest.partition("/")
        host, _, port = hostport.partition(":")
        self.s = socket.create_connection((host, int(port or 80)), timeout=30)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (f"GET /{path} HTTP/1.1\r\nHost: {hostport}\r\nUpgrade: websocket\r\n"
               f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
               f"Sec-WebSocket-Version: 13\r\n\r\n")
        self.s.sendall(req.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            buf += self.s.recv(4096)
        if b"101" not in buf.split(b"\r\n")[0]:
            raise RuntimeError("WS 握手失败：" + buf[:120].decode("utf-8", "replace"))
        self.buf = buf.split(b"\r\n\r\n", 1)[1]

    def _recv(self, n: int) -> bytes:
        while len(self.buf) < n:
            chunk = self.s.recv(65536)
            if not chunk:
                raise RuntimeError("连接断了")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def send(self, text: str) -> None:
        data = text.encode("utf-8")
        hdr = bytearray([0x81])
        n = len(data)
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr.append(0x80 | 126)
            hdr += struct.pack(">H", n)
        else:
            hdr.append(0x80 | 127)
            hdr += struct.pack(">Q", n)
        mask = os.urandom(4)
        hdr += mask
        self.s.sendall(bytes(hdr) + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def recv(self) -> str:
        b1, b2 = self._recv(2)
        n = b2 & 0x7F
        if n == 126:
            n = struct.unpack(">H", self._recv(2))[0]
        elif n == 127:
            n = struct.unpack(">Q", self._recv(8))[0]
        return self._recv(n).decode("utf-8", "replace")


class CDP:
    def __init__(self, ws_url: str):
        self.ws = WS(ws_url)
        self._id = 0
        self.events: list[dict] = []

    def call(self, method: str, params: dict | None = None, timeout: float = 30):
        self._id += 1
        mid = self._id
        # 套接字超时要跟着调用超时走：等一个 40 秒的模型回答时，
        # 默认 30 秒的 socket timeout 会先炸，报出来的却是 TimeoutError 堆栈（踩过）。
        try:
            self.ws.s.settimeout(max(float(timeout), 5.0))
        except Exception:
            pass
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        t0 = time.time()
        while time.time() - t0 < timeout:
            msg = json.loads(self.ws.recv())
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"{method} 失败：{msg['error']}")
                return msg.get("result") or {}
            if "method" in msg:
                self.events.append(msg)
        raise TimeoutError(f"{method} 超时")

    def drain(self) -> None:
        """顺手把排队的事件读掉，避免下次 call 时误判。"""
        self.ws.s.settimeout(0.2)
        try:
            while True:
                msg = json.loads(self.ws.recv())
                if "method" in msg:
                    self.events.append(msg)
        except Exception:
            pass
        finally:
            self.ws.s.settimeout(30)


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8771/")
    ap.add_argument("--cookie", default="", help="形如 htcs_sid=xxx")
    ap.add_argument("--eval", dest="expr", default="")
    ap.add_argument("--script", default="", help="JS 文件路径（在页面里执行，返回 JSON）")
    ap.add_argument("--wait", type=float, default=1.5, help="导航后等待秒数")
    ap.add_argument("--shot", default="", help="截图存到这个路径（PNG）")
    ap.add_argument("--sleep-after", type=float, default=0.0,
                    help="脚本跑完后、截图前再等几秒（用于等页面跳转落地）")
    ap.add_argument("--size", default="1440,900", help="视口尺寸 宽,高")
    ap.add_argument("--timeout", type=float, default=120,
                    help="单次 JS 求值的等待上限（跑多轮模型对话时要调大）")
    a = ap.parse_args(argv)

    port = 9333
    prof = os.path.join(os.environ.get("TEMP", "."), "htcs-probe-profile")
    proc = subprocess.Popen([CHROME, "--headless=new", "--disable-gpu", "--no-first-run",
                             f"--window-size={a.size}",
                             f"--remote-debugging-port={port}", f"--user-data-dir={prof}",
                             "about:blank"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        ws_url = ""
        for _ in range(60):
            time.sleep(0.25)
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=2) as r:
                    for t in json.loads(r.read().decode()):
                        if t.get("type") == "page":
                            ws_url = t["webSocketDebuggerUrl"]
                            break
            except Exception:
                continue
            if ws_url:
                break
        if not ws_url:
            print("✗ 连不上 Chrome 调试端口")
            return 2

        c = CDP(ws_url)
        c.call("Runtime.enable")
        c.call("Page.enable")
        if a.cookie:
            name, _, val = a.cookie.partition("=")
            c.call("Network.enable")
            # 域名跟着 URL 走（原来写死 127.0.0.1，测线上域名时 cookie 根本不生效 → 页面被踢回登录）
            from urllib.parse import urlparse as _up
            _host = _up(a.url).hostname or "127.0.0.1"
            c.call("Network.setCookie", {"name": name, "value": val,
                                         "domain": _host, "path": "/",
                                         "secure": a.url.startswith("https")})
        c.call("Page.navigate", {"url": a.url})
        time.sleep(a.wait)

        js = a.expr
        if a.script:
            js = open(a.script, encoding="utf-8").read()
        if js:
            r = c.call("Runtime.evaluate", {"expression": js, "awaitPromise": True,
                                            "returnByValue": True}, timeout=a.timeout)
            res = r.get("result") or {}
            if r.get("exceptionDetails"):
                print("✗ JS 异常：", json.dumps(r["exceptionDetails"], ensure_ascii=False)[:400])
            else:
                print(json.dumps(res.get("value"), ensure_ascii=False, indent=2))

        c.drain()
        if a.sleep_after:
            import time as _t
            _t.sleep(a.sleep_after)
        if a.shot:
            import base64 as _b64
            shot = c.call("Page.captureScreenshot", {"format": "png", "captureBeyondViewport": True},
                          timeout=60)
            with open(a.shot, "wb") as f:
                f.write(_b64.b64decode(shot["data"]))
            print(f"截图已存：{a.shot}")
        errs = []
        for ev in c.events:
            if ev.get("method") == "Runtime.exceptionThrown":
                d = ev["params"].get("exceptionDetails") or {}
                errs.append(str(d.get("text") or "") + " " + str(
                    (d.get("exception") or {}).get("description") or "")[:200])
            elif ev.get("method") == "Runtime.consoleAPICalled" and ev["params"].get("type") == "error":
                errs.append("console.error: " + json.dumps(
                    [x.get("value") or x.get("description") for x in
                     (ev["params"].get("args") or [])], ensure_ascii=False)[:200])
        print("\n控制台异常：", "无" if not errs else "")
        for e in errs:
            print("  ✗", e[:240])
        return 0
    finally:
        try:
            proc.terminate()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
