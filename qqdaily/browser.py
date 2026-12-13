"""Edge + CDP 生产级浏览器封装。

负责独立管理 Edge 调试进程、动态空闲端口、隔离临时 profile、
CDP 会话命令与事件缓冲队列，以及 DOM / 网络 / 输入常用操作。
"""

from __future__ import annotations

import base64
import collections
import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

import websocket

EDGE_CANDIDATES = (
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
)


class CDPError(RuntimeError):
    """CDP 协议调用或浏览器交互异常。"""


def find_edge_binary(explicit_path: Optional[str] = None) -> str:
    """按优先级定位本机 Microsoft Edge 可执行文件。"""
    candidates = [
        explicit_path,
        os.environ.get("QQDAILY_EDGE_PATH"),
        *EDGE_CANDIDATES,
        shutil.which("msedge"),
        shutil.which("msedge.exe"),
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    raise FileNotFoundError(
        "未找到 Microsoft Edge，请安装 Edge 或设置环境变量 QQDAILY_EDGE_PATH"
    )


def find_free_port() -> int:
    """分配一个本机临时可用 TCP 端口。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_http_json(url: str, timeout: float = 30.0) -> dict:
    deadline = time.monotonic() + timeout
    last_err: Optional[Exception] = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2.0) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            last_err = exc
            time.sleep(0.25)
    raise TimeoutError(f"等待 Edge CDP 就绪超时 ({url}): {last_err}")


class CDPConnection:
    """封装单个 CDP WebSocket 连接的请求响应匹配与事件缓冲。"""

    def __init__(self, ws: Any, default_timeout: float = 30.0, max_events: int = 2000):
        self._ws = ws
        self._default_timeout = default_timeout
        self._seq = 0
        self._events: collections.deque[dict] = collections.deque(maxlen=max_events)

    @property
    def events(self) -> list[dict]:
        """返回当前缓冲事件快照。"""
        return list(self._events)

    def clear_events(self) -> None:
        """清空已缓冲的 CDP 事件。"""
        self._events.clear()

    def send(
        self,
        method: str,
        params: Optional[dict] = None,
        timeout: Optional[float] = None,
    ) -> dict:
        """发送 CDP 命令并阻塞等待匹配响应，同时收集期间收到的事件。"""
        self._seq += 1
        mid = self._seq
        payload = json.dumps({"id": mid, "method": method, "params": params or {}})

        effective_timeout = self._default_timeout if timeout is None else timeout
        settimeout = getattr(self._ws, "settimeout", None)
        if callable(settimeout):
            settimeout(effective_timeout)

        self._ws.send(payload)
        deadline = time.monotonic() + effective_timeout
        while True:
            if time.monotonic() > deadline:
                raise TimeoutError(f"CDP 命令超时: {method}")
            raw = self._ws.recv()
            msg = json.loads(raw)
            if msg.get("id") == mid:
                if "error" in msg:
                    raise CDPError(f"{method}: {msg['error']}")
                return msg.get("result", {})
            if "method" in msg:
                self._events.append(msg)

    def drain_events(
        self,
        duration: float = 0.5,
        stop_when: Optional[Callable[[dict], bool]] = None,
        poll_timeout: float = 0.15,
    ) -> list[dict]:
        """在给定时间内消费异步 CDP 事件，可选通过 stop_when 提前结束。"""
        collected: list[dict] = []
        deadline = time.monotonic() + max(0.0, duration)
        gettimeout = getattr(self._ws, "gettimeout", None)
        settimeout = getattr(self._ws, "settimeout", None)
        prev_timeout = gettimeout() if callable(gettimeout) else self._default_timeout

        try:
            while time.monotonic() < deadline:
                remaining = max(0.02, min(poll_timeout, deadline - time.monotonic()))
                if callable(settimeout):
                    settimeout(remaining)
                try:
                    raw = self._ws.recv()
                except Exception:
                    continue
                msg = json.loads(raw)
                if "method" in msg:
                    self._events.append(msg)
                    collected.append(msg)
                    if stop_when and stop_when(msg):
                        break
        finally:
            if callable(settimeout):
                settimeout(prev_timeout)
        return collected

    def close(self) -> None:
        try:
            self._ws.close()
        except Exception:
            pass


class EdgeCDPClient:
    """Microsoft Edge 无头/有头 CDP 会话上下文管理器。"""

    def __init__(
        self,
        *,
        headless: bool = True,
        ignore_cert_errors: bool = False,
        window_size: tuple[int, int] = (1600, 1000),
        edge_path: Optional[str] = None,
        start_timeout: float = 30.0,
        ws_timeout: float = 30.0,
    ):
        self.headless = headless
        self.ignore_cert_errors = ignore_cert_errors
        self.window_size = window_size
        self.edge_path = edge_path
        self.start_timeout = start_timeout
        self.ws_timeout = ws_timeout

        self.port: Optional[int] = None
        self.profile_dir: Optional[str] = None
        self._proc: Optional[subprocess.Popen] = None
        self._conn: Optional[CDPConnection] = None

    def __enter__(self) -> EdgeCDPClient:
        self.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    @property
    def conn(self) -> CDPConnection:
        if self._conn is None:
            raise CDPError("EdgeCDPClient 尚未启动")
        return self._conn

    @property
    def events(self) -> list[dict]:
        return self.conn.events

    def clear_events(self) -> None:
        self.conn.clear_events()

    def start(self) -> None:
        """启动隔离 Edge 进程并建立 CDP 控制通道。"""
        if self._conn is not None:
            return

        binary = find_edge_binary(self.edge_path)
        self.port = find_free_port()
        self.profile_dir = tempfile.mkdtemp(prefix="qqdaily-edge-")

        width, height = self.window_size
        args = [
            binary,
            f"--remote-debugging-port={self.port}",
            f"--user-data-dir={self.profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-gpu",
            "--disable-extensions",
            f"--window-size={width},{height}",
        ]
        if self.headless:
            args.append("--headless=new")
        if self.ignore_cert_errors:
            args.append("--ignore-certificate-errors")
        args.append("about:blank")

        try:
            self._proc = subprocess.Popen(
                args,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            _wait_http_json(
                f"http://127.0.0.1:{self.port}/json/version",
                timeout=self.start_timeout,
            )
            req = urllib.request.Request(
                f"http://127.0.0.1:{self.port}/json/new?about:blank",
                method="PUT",
            )
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                tab = json.loads(resp.read().decode("utf-8"))

            ws = websocket.create_connection(
                tab["webSocketDebuggerUrl"],
                timeout=self.ws_timeout,
            )
            self._conn = CDPConnection(ws, default_timeout=self.ws_timeout)
            self.send("Page.enable")
            self.send("Network.enable")
            self.send("Runtime.enable")
            self.send(
                "Emulation.setDeviceMetricsOverride",
                {
                    "width": width,
                    "height": height,
                    "deviceScaleFactor": 1,
                    "mobile": False,
                },
            )
        except Exception:
            self.close()
            raise

    def send(
        self,
        method: str,
        params: Optional[dict] = None,
        timeout: Optional[float] = None,
    ) -> dict:
        return self.conn.send(method, params, timeout=timeout)

    def drain_events(
        self,
        duration: float = 0.5,
        stop_when: Optional[Callable[[dict], bool]] = None,
    ) -> list[dict]:
        return self.conn.drain_events(duration=duration, stop_when=stop_when)

    def set_cookies(self, cookies: Iterable[dict]) -> None:
        """通过 CDP Network.setCookies 批量注入登录态。"""
        payload = []
        for c in cookies:
            name = c.get("name")
            value = c.get("value")
            if not name or value is None:
                continue
            payload.append(
                {
                    "name": str(name),
                    "value": str(value),
                    "domain": c.get("domain") or ".qq.com",
                    "path": c.get("path") or "/",
                    "secure": bool(c.get("secure", False)),
                }
            )
        if payload:
            self.send("Network.setCookies", {"cookies": payload})

    def eval_js(self, expression: str, await_promise: bool = True) -> Any:
        """在页面上下文中执行 JS 表达式并返回值。"""
        res = self.send(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": await_promise,
            },
        )
        if "exceptionDetails" in res:
            details = res["exceptionDetails"]
            text = details.get("text") or details.get("exception", {}).get("description")
            raise CDPError(f"JS 执行异常: {text}")
        return res.get("result", {}).get("value")

    def wait_for(
        self,
        predicate: Callable[[], Any],
        timeout: float = 15.0,
        interval: float = 0.4,
    ) -> Any:
        """轮询直到 predicate 返回真值，期间持续消费 CDP 事件。"""
        deadline = time.monotonic() + timeout
        last_exc: Optional[Exception] = None
        while time.monotonic() < deadline:
            self.drain_events(duration=0.05)
            try:
                value = predicate()
                if value:
                    return value
            except Exception as exc:
                last_exc = exc
            time.sleep(interval)
        if last_exc:
            raise TimeoutError(f"等待条件超时: {last_exc}") from last_exc
        raise TimeoutError("等待条件超时")

    def wait_for_selector(
        self,
        selector: str,
        timeout: float = 15.0,
        visible: bool = False,
    ) -> bool:
        """等待指定 CSS 选择器出现（可选要求元素可见）。"""
        sel_json = json.dumps(selector)
        if visible:
            expr = (
                f"(() => {{ const el = document.querySelector({sel_json});"
                " if (!el) return false;"
                " const cs = getComputedStyle(el);"
                " const r = el.getBoundingClientRect();"
                " return el.offsetParent !== null && cs.display !== 'none'"
                " && cs.visibility !== 'hidden' && r.width > 0 && r.height > 0; })()"
            )
        else:
            expr = f"Boolean(document.querySelector({sel_json}))"
        return bool(self.wait_for(lambda: self.eval_js(expr), timeout=timeout))

    def navigate(
        self,
        url: str,
        *,
        wait_load: bool = True,
        settle_seconds: float = 2.0,
        timeout: float = 30.0,
    ) -> None:
        """导航至目标 URL，可选等待文档加载完成与异步请求落地。"""
        self.send("Page.navigate", {"url": url})
        if wait_load:
            self.wait_for(
                lambda: self.eval_js(
                    "document.readyState === 'interactive' || document.readyState === 'complete'"
                ),
                timeout=timeout,
                interval=0.3,
            )
        if settle_seconds > 0:
            self.drain_events(duration=settle_seconds)

    def click_point(self, x: float, y: float) -> None:
        """在视口坐标处派发真实鼠标左键点击。"""
        for event_type in ("mousePressed", "mouseReleased"):
            self.send(
                "Input.dispatchMouseEvent",
                {
                    "type": event_type,
                    "x": float(x),
                    "y": float(y),
                    "button": "left",
                    "clickCount": 1,
                },
            )

    def hover_point(self, x: float, y: float) -> None:
        """移动鼠标至视口坐标处以触发悬停菜单。"""
        self.send(
            "Input.dispatchMouseEvent",
            {
                "type": "mouseMoved",
                "x": float(x),
                "y": float(y),
            },
        )

    def insert_text(self, text: str) -> None:
        """向当前聚焦元素插入文本。"""
        self.send("Input.insertText", {"text": text})

    def capture_screenshot(self, path: str | Path, full_page: bool = False) -> Path:
        """截取当前页面 PNG 截图。"""
        params: dict[str, Any] = {"format": "png"}
        if full_page:
            params["captureBeyondViewport"] = True
        result = self.send("Page.captureScreenshot", params)
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(base64.b64decode(result["data"]))
        return target

    def get_response_body(self, request_id: str) -> str:
        """获取指定 CDP 网络请求的响应体文本。"""
        result = self.send("Network.getResponseBody", {"requestId": request_id})
        body = result.get("body", "")
        if result.get("base64Encoded"):
            return base64.b64decode(body).decode("utf-8", errors="replace")
        return body

    def enable_fetch(self, patterns: list[dict]) -> None:
        self.send("Fetch.enable", {"patterns": patterns})

    def disable_fetch(self) -> None:
        self.send("Fetch.disable")

    def close(self) -> None:
        """关闭 WebSocket、结束 Edge 进程并尽力清理临时 profile 目录。"""
        if self._conn is not None:
            self._conn.close()
            self._conn = None

        if self._proc is not None:
            if self._proc.poll() is None:
                try:
                    self._proc.terminate()
                    self._proc.wait(timeout=5.0)
                except Exception:
                    try:
                        self._proc.kill()
                        self._proc.wait(timeout=2.0)
                    except Exception:
                        pass
            self._proc = None

        if self.profile_dir and os.path.isdir(self.profile_dir):
            for _ in range(5):
                shutil.rmtree(self.profile_dir, ignore_errors=True)
                if not os.path.isdir(self.profile_dir):
                    break
                time.sleep(0.2)
            self.profile_dir = None
