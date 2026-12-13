"""基于 NapCatQQ / OneBot v11 的好友互动任务：名片赞/自动回赞与好友续火/戳一戳。

设计原则：
  1. 强依赖 OneBot HTTP 接口（推荐 NapCatQQ v4.18.42+）：未配置 OneBot 地址时安全跳过并提示连接方式。
  2. 好友续火严格遵循「仅对显式白名单好友生效」，绝不群发或打扰列表外联系人。
  3. 仅对实际调用成功的 QQ 号写入当日按日幂等，网络异常或权限失败绝不毒化状态。
"""

from __future__ import annotations

import random
import re
import time
from typing import Any, Callable, Optional

from ..desktop_qq import (
    DesktopQQError,
    fetch_napcat_profile_likes,
    send_napcat_friend_poke,
    send_onebot_like,
    send_onebot_private_msg,
)
from ..store import today_str
from .base import BaseTask, TaskContext, TaskResult, elapsed_ms

_UIN_RE = re.compile(r"^[1-9]\d{4,14}$")
DEFAULT_FIRE_MESSAGE = "每日续火 {date}"


def _normalize_target_uins(raw: Any, *, self_uin: str = "") -> list[str]:
    if isinstance(raw, str):
        items = [part for part in re.split(r"[\s,;，；]+", raw) if part]
    elif isinstance(raw, (list, tuple, set)):
        items = [str(part).strip() for part in raw if part is not None]
    else:
        return []

    self_norm = str(self_uin or "").strip()
    valid: list[str] = []
    seen: set[str] = set()
    for s in items:
        s = s.strip()
        if not s or not _UIN_RE.match(s) or (self_norm and s == self_norm):
            continue
        if s not in seen:
            seen.add(s)
            valid.append(s)
    return valid


def _resolve_onebot_endpoint(ctx: TaskContext) -> tuple[str, str]:
    url = str(
        ctx.overrides.get("onebot_http_url")
        if ctx.overrides.get("onebot_http_url") is not None
        else ctx.config.get("onebot_http_url") or ""
    ).strip().rstrip("/")
    tok = str(
        ctx.overrides.get("onebot_access_token")
        if ctx.overrides.get("onebot_access_token") is not None
        else ctx.config.get("onebot_access_token") or ""
    ).strip()
    return url, tok


def _resolve_opt(ctx: TaskContext, key: str, default: Any) -> Any:
    if key in ctx.overrides and ctx.overrides.get(key) is not None:
        return ctx.overrides.get(key)
    if key in ctx.config and ctx.config.get(key) is not None:
        return ctx.config.get(key)
    return default


def _clamp_int(value: Any, *, default: int, low: int, high: int) -> int:
    try:
        v = int(value)
    except (TypeError, ValueError):
        v = default
    return max(low, min(high, v))


class CardLikeTask(BaseTask):
    """👍 好友名片赞 / 自动回赞（基于 NapCat `/get_profile_like` + `/send_like`）。"""

    key = "card_like"
    name = "好友名片赞/回赞"
    icon = "👍"
    phase = "P2"
    implemented = True
    needs_browser = False
    needs_qzone = False
    risk_note = "通过 NapCat `/get_profile_like` 自动回赞及给白名单好友名片点赞（每日每好友最多 10 赞）。"

    def __init__(
        self,
        *,
        like_sender: Callable[..., dict[str, Any]] = send_onebot_like,
        profile_likes_fetcher: Callable[..., list[dict[str, Any]]] = fetch_napcat_profile_likes,
        sleep_fn: Optional[Callable[[float], None]] = None,
    ):
        self._like_sender = like_sender
        self._profile_likes_fetcher = profile_likes_fetcher
        self._sleep = sleep_fn or time.sleep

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

        onebot_url, onebot_token = _resolve_onebot_endpoint(ctx)
        if not onebot_url:
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message="未配置 OneBot/NapCat HTTP 地址，跳过名片赞/回赞（请在「本地 OneBot」构建启动 NapCat）",
                duration_ms=elapsed_ms(t0),
            )

        auto_reply = bool(_resolve_opt(ctx, "card_like_auto_reply", True))
        raw_targets = _resolve_opt(ctx, "card_like_targets", [])
        whitelist = _normalize_target_uins(raw_targets, self_uin=ctx.uin)
        times = _clamp_int(_resolve_opt(ctx, "card_like_times", 10), default=10, low=1, high=10)
        max_friends = _clamp_int(_resolve_opt(ctx, "card_like_max_friends", 10), default=10, low=1, high=20)

        if not auto_reply and not whitelist:
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message="未开启自动回赞且名片赞白名单为空，跳过执行",
                duration_ms=elapsed_ms(t0),
            )

        state = {} if ctx.force else ctx.store.get_task_state_today(ctx.uin, self.key)
        already_liked = {str(x) for x in (state.get("liked_uins") or []) if x}

        if ctx.dry_run:
            pending_wl = [u for u in whitelist if u not in already_liked][:max_friends]
            mode_txt = "自动回赞(get_profile_like) + 白名单点赞" if auto_reply else "仅白名单点赞"
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message=(
                    f"[Dry-Run] 计划通过 NapCat 执行名片赞（{mode_txt}，每人 {times} 赞，"
                    f"白名单待处理 {len(pending_wl)} 人，上限 {max_friends} 人）"
                ),
                details={
                    "auto_reply": auto_reply,
                    "times": times,
                    "max_friends": max_friends,
                    "whitelist": pending_wl,
                },
                duration_ms=elapsed_ms(t0),
            )

        reply_candidates: list[str] = []
        reply_note = ""
        if auto_reply:
            try:
                likers = self._profile_likes_fetcher(onebot_url, access_token=onebot_token, start=0, count=20)
                reply_candidates = _normalize_target_uins(
                    [item.get("user_id") for item in likers if isinstance(item, dict)],
                    self_uin=ctx.uin,
                )
                ctx.log(f"NapCat 名片点赞记录读取成功：发现 {len(reply_candidates)} 位近期点赞好友")
            except Exception as exc:
                reply_note = str(exc)
                ctx.log(f"读取 NapCat 名片回赞列表未完成（将继续执行白名单点赞）: {exc}")

        merged: list[str] = list(dict.fromkeys([*reply_candidates, *whitelist]))
        pending = [u for u in merged if u not in already_liked][:max_friends]

        if not pending:
            msg = (
                "今日名片赞目标已全部完成（或暂无新的回赞记录）"
                if not reply_note
                else f"当前无白名单目标且读取回赞列表失败: {reply_note}"
            )
            status = "failed" if (not merged and reply_note) else "skipped"
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status=status,
                message=msg,
                details={"liked_today": sorted(already_liked), "reply_note": reply_note},
                duration_ms=elapsed_ms(t0),
            )

        succeeded: list[str] = []
        errors: list[str] = []
        for idx, uid in enumerate(pending):
            if ctx.is_cancelled():
                ctx.log("收到停止信号，提前结束名片赞任务")
                break
            if idx > 0:
                self._sleep(random.uniform(0.6, 1.5))
            try:
                self._like_sender(onebot_url, uid, times=times, access_token=onebot_token)
                succeeded.append(uid)
                ctx.log(f"已为好友 {uid} 名片点赞 {times} 次（{len(succeeded)}/{len(pending)}）")
            except Exception as exc:
                errors.append(f"{uid}: {exc}")
                ctx.log(f"为好友 {uid} 名片点赞失败: {exc}")

        if succeeded:
            all_liked = list(dict.fromkeys([*sorted(already_liked), *succeeded]))
            ctx.store.record_task_done(
                ctx.uin,
                self.key,
                {
                    "liked_uins": all_liked,
                    "count": len(all_liked),
                    "times": times,
                },
            )
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="success",
                message=f"已完成 {len(succeeded)} 位好友名片点赞/回赞（每次 {times} 赞）",
                details={
                    "succeeded": succeeded,
                    "liked_total": len(all_liked),
                    "errors": errors,
                    "reply_note": reply_note,
                },
                duration_ms=elapsed_ms(t0),
            )

        return TaskResult(
            task_key=self.key,
            task_name=self.name,
            status="failed",
            message=f"名片赞均失败（{errors[0] if errors else reply_note}）",
            details={"errors": errors, "reply_note": reply_note},
            duration_ms=elapsed_ms(t0),
        )


class FriendFireTask(BaseTask):
    """🔥 好友续火 / 戳一戳（基于 NapCat `/friend_poke` 与 `/send_private_msg`）。"""

    key = "friend_fire"
    name = "好友续火"
    icon = "🔥"
    phase = "P2"
    implemented = True
    needs_browser = False
    needs_qzone = False
    risk_note = "仅对 friend_fire_targets 白名单好友执行每日戳一戳或续火私聊，严禁群发打扰他人。"

    def __init__(
        self,
        *,
        poke_sender: Callable[..., dict[str, Any]] = send_napcat_friend_poke,
        msg_sender: Callable[..., dict[str, Any]] = send_onebot_private_msg,
        sleep_fn: Optional[Callable[[float], None]] = None,
    ):
        self._poke_sender = poke_sender
        self._msg_sender = msg_sender
        self._sleep = sleep_fn or time.sleep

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

        whitelist = _normalize_target_uins(_resolve_opt(ctx, "friend_fire_targets", []), self_uin=ctx.uin)
        if not whitelist:
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message="未配置好友续火白名单（为防打扰好友，请先勾选或填写续火好友 QQ 号）",
                duration_ms=elapsed_ms(t0),
            )

        onebot_url, onebot_token = _resolve_onebot_endpoint(ctx)
        if not onebot_url:
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message="未配置 OneBot/NapCat HTTP 地址，跳过好友续火（请在「本地 OneBot」构建启动 NapCat）",
                duration_ms=elapsed_ms(t0),
            )

        raw_mode = str(_resolve_opt(ctx, "friend_fire_mode", "poke") or "poke").strip().lower()
        mode = raw_mode if raw_mode in ("poke", "message", "both") else "poke"
        raw_msg = str(_resolve_opt(ctx, "friend_fire_message", DEFAULT_FIRE_MESSAGE) or "").strip() or DEFAULT_FIRE_MESSAGE
        rendered_msg = raw_msg.replace("{date}", today_str())
        max_count = _clamp_int(_resolve_opt(ctx, "friend_fire_max_count", 5), default=5, low=1, high=10)

        state = {} if ctx.force else ctx.store.get_task_state_today(ctx.uin, self.key)
        already_fired = {str(x) for x in (state.get("fired_uins") or []) if x}
        pending = [u for u in whitelist if u not in already_fired][:max_count]
        if not pending:
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message="白名单内所有续火好友今日均已完成，跳过重复执行",
                details={"fired_today": sorted(already_fired)},
                duration_ms=elapsed_ms(t0),
            )

        if ctx.dry_run:
            mode_names = {"poke": "戳一戳(静默)", "message": f"私聊「{rendered_msg}」", "both": f"戳一戳 + 私聊「{rendered_msg}」"}
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message=f"[Dry-Run] 计划对 {len(pending)} 位白名单好友执行{mode_names[mode]}",
                details={"targets": pending, "mode": mode, "message_text": rendered_msg},
                duration_ms=elapsed_ms(t0),
            )

        succeeded: list[str] = []
        errors: list[str] = []
        for idx, uid in enumerate(pending):
            if ctx.is_cancelled():
                ctx.log("收到停止信号，提前结束好友续火任务")
                break
            if idx > 0:
                self._sleep(random.uniform(0.8, 2.0))
            try:
                if mode in ("poke", "both"):
                    self._poke_sender(onebot_url, uid, access_token=onebot_token)
                if mode in ("message", "both"):
                    self._msg_sender(onebot_url, uid, rendered_msg, access_token=onebot_token)
                succeeded.append(uid)
                ctx.log(f"好友 {uid} 续火成功（模式={mode}，{len(succeeded)}/{len(pending)}）")
            except (DesktopQQError, Exception) as exc:
                errors.append(f"{uid}: {exc}")
                ctx.log(f"好友 {uid} 续火失败: {exc}")

        if succeeded:
            all_fired = list(dict.fromkeys([*sorted(already_fired), *succeeded]))
            ctx.store.record_task_done(
                ctx.uin,
                self.key,
                {"fired_uins": all_fired, "count": len(all_fired), "mode": mode},
            )
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="success",
                message=f"已完成 {len(succeeded)} 位白名单好友续火（模式={mode}）",
                details={"succeeded": succeeded, "mode": mode, "errors": errors},
                duration_ms=elapsed_ms(t0),
            )

        return TaskResult(
            task_key=self.key,
            task_name=self.name,
            status="failed",
            message=f"好友续火失败（{errors[0] if errors else '未知错误'}）",
            details={"errors": errors, "mode": mode},
            duration_ms=elapsed_ms(t0),
        )
