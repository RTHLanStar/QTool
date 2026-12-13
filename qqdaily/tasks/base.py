"""任务抽象基类、上下文对象与 Qzone 响应解析工具。"""

from __future__ import annotations

import json
import re
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Callable, Literal, Optional

from ..browser import EdgeCDPClient
from ..store import AppStore

TaskStatus = Literal["success", "skipped", "failed", "not_implemented"]


@dataclass
class TaskResult:
    """单个日常任务的标准化执行结果。"""

    task_key: str
    task_name: str
    status: TaskStatus
    message: str
    details: dict[str, Any] = field(default_factory=dict)
    duration_ms: int = 0


@dataclass
class TaskContext:
    """跨任务共享的账号上下文、存储、配置与可复用浏览器句柄。"""

    uin: str
    cookies: list[dict]
    store: AppStore
    config: dict[str, Any]
    log_fn: Callable[[str], None] = print
    dry_run: bool = False
    force: bool = False
    headless: bool = True
    cancel_event: Optional[threading.Event] = None
    browser_factory: Optional[Callable[..., EdgeCDPClient]] = None
    overrides: dict[str, Any] = field(default_factory=dict)
    _browser: Optional[EdgeCDPClient] = field(default=None, init=False, repr=False)

    def log(self, message: str) -> None:
        self.log_fn(message)

    def is_cancelled(self) -> bool:
        return bool(self.cancel_event and self.cancel_event.is_set())

    def get_browser(self) -> EdgeCDPClient:
        """惰性启动并复用同一 EdgeCDPClient，且自动注入当前登录态 Cookie。"""
        if self._browser is None:
            factory = self.browser_factory or EdgeCDPClient
            client = factory(headless=self.headless)
            client.start()
            if self.cookies:
                client.set_cookies(self.cookies)
            self._browser = client
        return self._browser

    def close_browser(self) -> None:
        if self._browser is not None:
            try:
                self._browser.close()
            finally:
                self._browser = None


class BaseTask(ABC):
    """日常任务基类。"""

    key: str = ""
    name: str = ""
    icon: str = ""
    phase: str = "P0"
    implemented: bool = True
    needs_browser: bool = False
    risk_note: str = ""

    @abstractmethod
    def run(self, ctx: TaskContext) -> TaskResult:
        """执行任务并返回 TaskResult。"""


def parse_qzone_callback(text: str) -> dict[str, Any]:
    """解析 Qzone 接口返回的 JSON、JSONP 或 frameElement.callback({...}) 响应。"""
    raw = (text or "").strip()
    if not raw:
        return {}

    if raw.startswith("{"):
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass

    decoder = json.JSONDecoder()
    for match in re.finditer(
        r"(?:frameElement\.callback|_Callback|callback)\s*\(\s*\{",
        raw,
        re.IGNORECASE,
    ):
        brace_idx = raw.find("{", match.start())
        if brace_idx >= 0:
            try:
                obj, _ = decoder.raw_decode(raw, brace_idx)
                if isinstance(obj, dict):
                    return obj
            except json.JSONDecodeError:
                continue

    first_brace = raw.find("{")
    while first_brace >= 0:
        try:
            obj, _ = decoder.raw_decode(raw, first_brace)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
        first_brace = raw.find("{", first_brace + 1)

    return {}


def elapsed_ms(start_monotonic: float) -> int:
    return max(0, int((time.monotonic() - start_monotonic) * 1000))
