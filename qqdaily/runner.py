"""任务编排器：负责账号登录、浏览器复用、异常隔离、等级查询与执行历史记录。"""

from __future__ import annotations

import threading
from typing import Any, Callable, Optional

from .auth import QuickLogin
from .browser import EdgeCDPClient
from .store import AppStore
from .tasks import TaskContext, TaskResult, delete_post as run_delete_post, get_task
from .tasks.qq_level import fetch_qq_level as fetch_qq_level_info

# 不依赖 qzone.qq.com 登录态的任务（各自管理独立凭证或其它业务域登录）
_NON_QZONE_TASK_KEYS = frozenset(
    {
        "bodian",
        "music",
        "ti_signin",
        "vip_signin",
        "tencent_video",
        "qun_checkin",
        "welfare",
        "card_like",
        "friend_fire",
    }
)


def _task_requires_qzone_login(
    task: Any,
    *,
    dry_run: bool,
    config: dict[str, Any],
    overrides: dict[str, Any],
) -> bool:
    """判断单个任务在当前运行模式下是否需要预先获取 qzone 登录态。"""
    if not getattr(task, "implemented", False):
        return False

    explicit = getattr(task, "needs_qzone", None)
    if isinstance(explicit, bool):
        if not explicit:
            return False
        return (not dry_run) or bool(getattr(task, "needs_browser", False))

    key = str(getattr(task, "key", "") or "")
    if key in _NON_QZONE_TASK_KEYS:
        return False

    # 加好友仅当白名单为空且关闭官方机器人自动筛选时跳过，无需阻塞在 qzone 登录上
    if key == "add_friend":
        raw_wl = (
            overrides.get("add_friend_whitelist")
            if overrides.get("add_friend_whitelist") is not None
            else config.get("add_friend_whitelist", [])
        )
        if isinstance(raw_wl, str):
            has_target = bool(raw_wl.strip())
        elif isinstance(raw_wl, (list, tuple, set)):
            has_target = any(str(x).strip() for x in raw_wl if x is not None)
        else:
            has_target = False

        use_official = (
            bool(overrides.get("add_friend_use_official_bots"))
            if overrides.get("add_friend_use_official_bots") is not None
            else bool(config.get("add_friend_use_official_bots", True))
        )
        if not has_target and not use_official:
            return False

    return (not dry_run) or bool(getattr(task, "needs_browser", False))


class TaskRunner:
    """统一编排本机 QQ 扫码、登录、等级查询与日常任务执行。"""

    def __init__(
        self,
        store: Optional[AppStore] = None,
        quick_login_cls: Any = QuickLogin,
        browser_cls: Any = EdgeCDPClient,
    ):
        self.store = store or AppStore()
        self.quick_login_cls = quick_login_cls
        self.browser_cls = browser_cls

    def scan_accounts(self) -> list[dict]:
        """扫描本机已登录的 QQ 账号列表。"""
        return self.quick_login_cls().scan_accounts()

    def fetch_qq_level(
        self,
        uin: str,
        *,
        cookies: Optional[list[dict]] = None,
        log_fn: Optional[Callable[[str], None]] = None,
    ) -> dict[str, Any]:
        """查询指定 QQ 的实时等级与每日加速任务列表（委托 qq_level.fetch_qq_level）。"""
        log = log_fn or (lambda _msg: None)
        log(f"正在查询账号 {uin} 的 QQ 等级与每日加速任务状态...")
        info = fetch_qq_level_info(
            str(uin),
            cookies=cookies,
            quick_login_cls=self.quick_login_cls,
        )
        log(
            f"QQ 等级查询完成：LV.{info.get('level')}，"
            f"共 {len(info.get('tasks') or [])} 项加速任务"
        )
        return info

    def _acquire_qzone_cookies(
        self,
        uin: str,
        cookies: Optional[list[dict]] = None,
    ) -> list[dict]:
        if cookies is not None:
            return cookies
        return self.quick_login_cls().login(uin, "qzone")

    def run_tasks(
        self,
        uin: str,
        task_keys: list[str],
        *,
        config: Optional[dict[str, Any]] = None,
        overrides: Optional[dict[str, Any]] = None,
        dry_run: bool = False,
        force: bool = False,
        headless: Optional[bool] = None,
        log_fn: Optional[Callable[[str], None]] = None,
        on_task_start: Optional[Callable[[str], None]] = None,
        on_task_done: Optional[Callable[[TaskResult], None]] = None,
        cancel_event: Optional[threading.Event] = None,
        cookies: Optional[list[dict]] = None,
    ) -> list[TaskResult]:
        """按顺序执行指定任务列表，按需获取 qzone 登录态并隔离单任务异常。"""
        log = log_fn or (lambda msg: None)
        cfg = config if config is not None else self.store.load_config()
        eff_overrides = dict(overrides or {})
        effective_headless = (
            bool(cfg.get("headless", True)) if headless is None else bool(headless)
        )
        tasks = [get_task(key) for key in task_keys]
        if not tasks:
            return []

        already_cancelled = bool(cancel_event and cancel_event.is_set())
        needs_qzone_login = (not already_cancelled) and any(
            _task_requires_qzone_login(
                t, dry_run=dry_run, config=cfg, overrides=eff_overrides
            )
            for t in tasks
        )
        session_cookies: list[dict] = cookies or []
        if needs_qzone_login and not session_cookies:
            log(f"正在为账号 {uin} 获取 QQ 空间快速登录态...")
            session_cookies = self._acquire_qzone_cookies(uin, cookies)
            log("QQ 空间登录态获取成功")

        ctx = TaskContext(
            uin=str(uin),
            cookies=session_cookies,
            store=self.store,
            config=cfg,
            log_fn=log,
            dry_run=dry_run,
            force=force,
            headless=effective_headless,
            cancel_event=cancel_event,
            browser_factory=self.browser_cls,
            overrides=eff_overrides,
        )

        results: list[TaskResult] = []
        try:
            for task in tasks:
                if cancel_event and cancel_event.is_set():
                    res = TaskResult(
                        task_key=task.key,
                        task_name=task.name,
                        status="skipped",
                        message="任务已被用户取消",
                    )
                    results.append(res)
                    if on_task_done:
                        on_task_done(res)
                    continue

                if on_task_start:
                    on_task_start(task.key)
                log(f"开始执行：{task.icon} {task.name}")

                try:
                    res = task.run(ctx)
                except Exception as exc:
                    res = TaskResult(
                        task_key=task.key,
                        task_name=task.name,
                        status="failed",
                        message=f"未捕获异常: {exc}",
                    )

                results.append(res)
                log(f"[{res.status.upper()}] {task.name}: {res.message}")
                if on_task_done:
                    on_task_done(res)
        finally:
            ctx.close_browser()

        if not dry_run and results:
            self.store.append_history(
                {
                    "uin": str(uin),
                    "results": [
                        {
                            "task": r.task_key,
                            "status": r.status,
                            "message": r.message,
                        }
                        for r in results
                    ],
                }
            )
        return results

    def delete_post(
        self,
        uin: str,
        *,
        tid: Optional[str] = None,
        match_text: Optional[str] = None,
        headless: bool = True,
        log_fn: Optional[Callable[[str], None]] = None,
        cookies: Optional[list[dict]] = None,
    ) -> TaskResult:
        """清理指定或最近一条未删除的测试说说。"""
        log = log_fn or (lambda msg: None)
        log(f"正在为账号 {uin} 获取 QQ 空间登录态以清理说说...")
        session_cookies = self._acquire_qzone_cookies(uin, cookies)
        ctx = TaskContext(
            uin=str(uin),
            cookies=session_cookies,
            store=self.store,
            config=self.store.load_config(),
            log_fn=log,
            headless=headless,
            browser_factory=self.browser_cls,
        )
        try:
            return run_delete_post(ctx, tid=tid, match_text=match_text)
        finally:
            ctx.close_browser()
