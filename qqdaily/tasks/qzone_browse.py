"""QQ 空间好友动态浏览与 AI 盲盒签探测任务模块（P2）。

实测说明：
  - 本任务通过 Edge CDP 真实加载并滚动浏览空间好友动态（目标 >= 10 条）；
  - 腾讯 QQ 等级加速 task_id="36"（浏览十条空间好友动态+0.5天）与
    task_id="34"（h5.tu.qq.com AI 盲盒签并发布至空间）依赖手 Q 原生上报与 JSBridge，
    模块绝不伪造等级加速结果，亦不强行发布垃圾动态。
"""

from __future__ import annotations

import time
from typing import Any

from ..auth import UA
from .base import BaseTask, TaskContext, TaskResult, elapsed_ms
from .vip_diamond import MOBILE_QQ_UA, _has_done_today, _record_done_today

MQZONE_INDEX_URL = "https://h5.qzone.qq.com/mqzone/index"
BLIND_BOX_STATUS = "requires_mobile_qq_jsbridge"
LEVEL_NOTE = (
    "已浏览空间动态；腾讯等级加速 task_id=36 及 AI 盲盒签(task_id=34) "
    "强依赖手Q客户端原生上报/JSBridge"
)

_COUNT_MOBILE_FEEDS_JS = (
    "document.querySelectorAll('.feed, .f-single, [class*=\"feed-item\"], article, li').length"
)
_COUNT_PC_FEEDS_JS = "document.querySelectorAll('li.f-single').length"


def _set_ua_safe(browser: Any, user_agent: str) -> None:
    conn = getattr(browser, "conn", None)
    send = getattr(conn, "send", None)
    if callable(send):
        try:
            send("Network.setUserAgentOverride", {"userAgent": user_agent})
        except Exception:
            pass


class QzoneBrowseTask(BaseTask):
    """空间好友动态浏览与 AI 盲盒签受限标识任务。"""

    key = "qzone_browse"
    name = "浏览动态与盲盒"
    icon = "👀"
    phase = "P2"
    implemented = True
    needs_browser = True
    risk_note = (
        "通过 Edge 浏览空间动态（目标 >= 10 条）；"
        "腾讯等级 task_id=36 及 AI 盲盒签(task_id=34) 可能仍需手机 QQ 客户端内完成。"
    )

    def run(self, ctx: TaskContext) -> TaskResult:
        t0 = time.monotonic()

        if ctx.is_cancelled():
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message="任务已被用户取消",
                duration_ms=elapsed_ms(t0),
            )

        if not ctx.force and _has_done_today(ctx.store, ctx.uin, self.key):
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message="今日空间动态浏览任务已完成，跳过重复执行",
                duration_ms=elapsed_ms(t0),
            )

        if ctx.dry_run:
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message="[Dry-Run] 将打开 QQ 空间滚动浏览好友动态（目标 >= 10 条，盲盒签仅作原生受限标注）",
                details={
                    "blind_box": BLIND_BOX_STATUS,
                    "level_note": LEVEL_NOTE,
                },
                duration_ms=elapsed_ms(t0),
            )

        mobile_count = 0
        pc_count = 0
        channel_used = "mqzone"

        try:
            browser = ctx.get_browser()
            _set_ua_safe(browser, MOBILE_QQ_UA)
            try:
                browser.navigate(MQZONE_INDEX_URL, settle_seconds=2.5, timeout=15.0)
                for _ in range(5):
                    if ctx.is_cancelled():
                        break
                    browser.eval_js("window.scrollBy(0, 700)")
                    time.sleep(0.6)
                mobile_count = int(browser.eval_js(_COUNT_MOBILE_FEEDS_JS) or 0)

                if mobile_count < 10 and not ctx.is_cancelled():
                    channel_used = "mqzone+pc"
                    _set_ua_safe(browser, UA)
                    browser.navigate(
                        f"https://user.qzone.qq.com/{ctx.uin}",
                        settle_seconds=2.5,
                        timeout=15.0,
                    )
                    for _ in range(6):
                        if ctx.is_cancelled():
                            break
                        browser.eval_js("window.scrollBy(0, 800)")
                        time.sleep(0.5)
                    pc_count = int(browser.eval_js(_COUNT_PC_FEEDS_JS) or 0)
            finally:
                _set_ua_safe(browser, UA)
        except Exception as exc:
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="failed",
                message=f"浏览 QQ 空间动态失败: {exc}",
                details={"blind_box": BLIND_BOX_STATUS, "level_note": LEVEL_NOTE},
                duration_ms=elapsed_ms(t0),
            )

        browsed_count = max(mobile_count, pc_count)
        details: dict[str, Any] = {
            "browsed_count": browsed_count,
            "mobile_count": mobile_count,
            "pc_count": pc_count,
            "channel": channel_used,
            "blind_box": BLIND_BOX_STATUS,
            "level_note": LEVEL_NOTE,
        }

        if browsed_count <= 0:
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="failed",
                message="未能加载到有效空间动态条目，未写入今日完成标记",
                details=details,
                duration_ms=elapsed_ms(t0),
            )

        _record_done_today(ctx.store, ctx.uin, self.key, details)
        return TaskResult(
            task_key=self.key,
            task_name=self.name,
            status="success",
            message=(
                f"已浏览 {browsed_count} 条空间动态（若未计入等级加速，需手机 QQ 客户端内浏览；"
                "AI 盲盒签需手Q JSBridge）"
            ),
            details=details,
            duration_ms=elapsed_ms(t0),
        )
