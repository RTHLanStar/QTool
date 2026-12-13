"""QQ 空间每日签到任务（checkinv2 HTTP 直连实现）。"""

from __future__ import annotations

import random
import time
from typing import Any

import requests

from ..auth import UA, cookie_header, g_tk, get_cookie_value
from .base import BaseTask, TaskContext, TaskResult, elapsed_ms

CHECKIN_URL = "https://h5.qzone.qq.com/checkinv2/index"
CHECKIN_REFERER = "https://user.qzone.qq.com/p/h5/checkinv2/pc"


class QzoneCheckinTask(BaseTask):
    """通过 h5.qzone.qq.com/checkinv2 执行 QQ 空间每日签到。"""

    key = "checkin"
    name = "每日打卡（空间签到）"
    icon = "📅"
    phase = "P0"
    implemented = True
    needs_browser = False
    risk_note = "调用 QQ 空间签到接口（幂等），高频重复请求可能触发风控。"

    def run(self, ctx: TaskContext) -> TaskResult:
        t0 = time.monotonic()
        if not ctx.force and ctx.store.has_checked_in_today(ctx.uin):
            acc = ctx.store.get_account_state(ctx.uin)
            rec = next(iter(sorted(acc.get("checkin", {}).items(), reverse=True)), (None, {}))[1]
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message="今日已完成空间签到，跳过重复执行",
                details={"cached": rec},
                duration_ms=elapsed_ms(t0),
            )

        if ctx.dry_run:
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message="[Dry-Run] 跳过真实空间签到请求",
                duration_ms=elapsed_ms(t0),
            )

        p_skey = get_cookie_value(ctx.cookies, "p_skey", "qzone.qq.com")
        if not p_skey:
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="failed",
                message="未获取到 qzone.qq.com 域的 p_skey，无法完成空间签到",
                duration_ms=elapsed_ms(t0),
            )

        gtk = g_tk(p_skey)
        raw_cookie = cookie_header(ctx.cookies, "qzone.qq.com")
        params = {
            "cmd": "signin",
            "t": f"{random.random():.16f}",
            "g_tk": str(gtk),
        }
        data = {
            "uin": str(ctx.uin),
            "format": "json",
            "inCharset": "utf-8",
            "outCharset": "utf-8",
        }
        headers = {
            "Cookie": raw_cookie,
            "User-Agent": UA,
            "Referer": CHECKIN_REFERER,
            "Origin": "https://user.qzone.qq.com",
            "Content-Type": "application/x-www-form-urlencoded",
        }

        try:
            resp = requests.post(
                CHECKIN_URL,
                params=params,
                data=data,
                headers=headers,
                timeout=20.0,
            )
        except requests.RequestException as exc:
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="failed",
                message=f"签到请求异常: {exc}",
                duration_ms=elapsed_ms(t0),
            )

        if resp.status_code != 200:
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="failed",
                message=f"签到接口返回 HTTP {resp.status_code}",
                duration_ms=elapsed_ms(t0),
            )

        try:
            payload: dict[str, Any] = resp.json()
        except ValueError as exc:
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="failed",
                message=f"签到响应非合法 JSON: {exc}",
                duration_ms=elapsed_ms(t0),
            )

        first = (payload.get("data") or [{}])[0]
        if payload.get("ret") != 0 or first.get("Ret") != 0:
            msg = first.get("Msg") or payload.get("msg") or payload.get("message") or "未知错误"
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="failed",
                message=f"空间签到失败（ret={payload.get('ret')}, Ret={first.get('Ret')}）: {msg}",
                details={"ret": payload.get("ret"), "sub_ret": first.get("Ret")},
                duration_ms=elapsed_ms(t0),
            )

        rank = first.get("Rank") or {}
        user_rank = rank.get("UserRank")
        friend_rank = rank.get("UserRankInFrds")
        ctx.store.record_checkin(ctx.uin, user_rank, friend_rank)
        ctx.log(f"空间签到成功：本月第 {user_rank} 次，好友排名第 {friend_rank}")
        return TaskResult(
            task_key=self.key,
            task_name=self.name,
            status="success",
            message=f"签到成功（本月 {user_rank} 次，好友排名 {friend_rank}）",
            details={"user_rank": user_rank, "friend_rank": friend_rank},
            duration_ms=elapsed_ms(t0),
        )
