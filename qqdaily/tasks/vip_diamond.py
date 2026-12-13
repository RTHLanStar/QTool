"""QQ 会员签到、黄钻签到与腾讯视频会员打卡任务模块（P2）。

包含 3 个独立的 BaseTask 子类（均经真实环境接口实测验证）：
  1. VipSignTask (key="vip_signin", name="QQ会员签到"):
     - 使用 vip（及可选 ti）登录态查询 club.vip.qq.com/mono/api/sign-in/getVipSignInInfo
       与 club.vip.qq.com/api/getPrivileges；
     - 调用 club.vip.qq.com/qqvip/api/vip-score/ExecAct（SubActId="63460_0ef7a815"）
       执行 QQ 会员每日积分签到（实测 code=0 领取当日签到积分，重复调用返回 code=-4020）。
  2. YellowDiamondTask (key="yellow_diamond", name="黄钻签到"):
     - 使用 qzone 登录态调用 vip.qzone.qq.com/fcg-bin/v2/fcg_mobile_vip_site_checkin
       执行黄钻贵族每日签到（实测 code=0 返回 data.add=2，重复调用返回 code=-10000/subcode=-10135）；
     - 附带只读查询 h5.qzone.qq.com/v2/vip/hz/trpc/growth-basic/Search。
  3. TencentVideoTask (key="tencent_video", name="腾讯视频会员打卡"):
     - 通过 graph 站点快速登录（pt_3rd_aid="101483052"）+ QQ 互联 OAuth 换取
       .video.qq.com 会话 Cookie（vqq_vuserid / vqq_vusession / vqq_openid 等）；
     - 查询 vip.video.qq.com/fcgi-bin/comm_cgi?name=payvip&cmd=1&otype=json 与
       spp_vscore_user_mashup 获取 VIP 与 V 力值状态；
     - 调用现行官方 tRPC 签到接口
       vip.video.qq.com/rpc/trpc.new_task_system.task_system.TaskSystem/CheckIn
       （旧版 hierarchical_task_system 已由服务端下线返回 ret=-10）；
     - 若账号命中风控/未绑定手机号（ret=-110009），如实返回失败及服务端提示，绝不伪造成功或污染幂等。
"""

from __future__ import annotations

import base64
import json
import random
import re
import time
import uuid
from contextlib import nullcontext
from datetime import datetime
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse

import requests

from ..auth import (
    GRAPH_AUTHORIZE_URL,
    QuickLogin,
    QuickLoginError,
    UA,
    cookie_header,
    g_tk,
    get_cookie_value,
)
from ..sites import get_site
from ..store import today_str
from .base import BaseTask, TaskContext, TaskResult, elapsed_ms, parse_qzone_callback

# ------------------------------------------------------------------ constants
MOBILE_QQ_UA = (
    "Mozilla/5.0 (Linux; Android 14; M2102K1AC Build/UKQ1.230804.001; wv) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/121.0.6167.178 "
    "Mobile Safari/537.36 V1_AND_SQ_9.0.60_6200_YYB_D QQ/9.0.60.16560 "
    "NetType/WIFI WebP/0.4.1 Pixel/1080 StatusBarHeight/80 SimpleUISwitch/0 "
    "QQTheme/1000 AppId/537219129"
)

# QQ 会员签到接口
CLUB_VIP_SIGN_INFO_URL = "https://club.vip.qq.com/mono/api/sign-in/getVipSignInInfo"
TI_PROXY_VIP_SIGN_INFO_URL = (
    "https://ti.qq.com/proxy/domain/club.vip.qq.com/mono/api/sign-in/getVipSignInInfo"
)
CLUB_VIP_PRIVILEGES_URL = "https://club.vip.qq.com/api/getPrivileges"
CLUB_VIP_EXEC_ACT_URL = "https://club.vip.qq.com/qqvip/api/vip-score/ExecAct"
CLUB_VIP_SIGN_SUB_ACT_ID = "63460_0ef7a815"

# 黄钻签到接口
YD_CHECKIN_URL = (
    "https://vip.qzone.qq.com/fcg-bin/v2/fcg_mobile_vip_site_checkin"
)
YD_CHECKIN_PROXY_URL = (
    "https://h5.qzone.qq.com/proxy/domain/vip.qzone.qq.com"
    "/fcg-bin/v2/fcg_mobile_vip_site_checkin"
)
YD_GROWTH_SEARCH_URL = (
    "https://h5.qzone.qq.com/v2/vip/hz/trpc/growth-basic/Search"
)

# 腾讯视频 OAuth 与 VIP 打卡接口
VIDEO_DEFAULT_CLIENT_ID = "101483052"
VIDEO_DEFAULT_REDIRECT_URI = (
    "https://access.video.qq.com/user/auth_login"
    "?vappid=11059694&vsecret=fdf61a6be0aad57132bc5cdf78ac30145b6cd2c1470b0cfe"
    "&raw=1&type=qq&appid=101483052"
)
VIDEO_PAYVIP_URL = "https://vip.video.qq.com/fcgi-bin/comm_cgi"
VIDEO_TASK_BASE_URL = (
    "https://vip.video.qq.com/rpc/trpc.new_task_system.task_system.TaskSystem"
)
VIDEO_READ_TASK_URL = f"{VIDEO_TASK_BASE_URL}/ReadTaskList"
VIDEO_CHECKIN_URL = f"{VIDEO_TASK_BASE_URL}/CheckIn"

_SENSITIVE_URL_RE = re.compile(
    r"((?:skey|p_skey|vqq_access_token|vqq_vusession|vqq_refresh_token|vqq_openid|vsecret|code|g_tk|clientkey|pt_local_tk)=)[^&\s)'\"]+",
    re.IGNORECASE,
)


def _sanitize_error(text: Any) -> str:
    """脱敏异常文本中可能出现的敏感查询参数。"""
    return _SENSITIVE_URL_RE.sub(r"\1***", str(text or ""))


def _merge_cookies(*groups: Optional[list[dict]]) -> list[dict]:
    merged: dict[tuple[str, str], dict] = {}
    for group in groups:
        for item in group or []:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            domain = str(item.get("domain") or "").strip().lower()
            merged[(domain, name)] = dict(item)
    return list(merged.values())


def _ensure_site_cookies(
    uin: str,
    existing: Optional[list[dict]],
    site_key: str,
    domain_suffix: str,
    quick_login_cls: Any = QuickLogin,
    port: Optional[int] = None,
) -> list[dict]:
    """确保拥有指定域的 p_skey，缺失时按需登录对应站点。"""
    candidate = list(existing) if existing else []
    if get_cookie_value(candidate, "p_skey", domain_suffix):
        return candidate

    ql = quick_login_cls()
    if port is not None:
        try:
            fresh = ql.login(str(uin), site_key, port=port)
        except TypeError:
            fresh = ql.login(str(uin), site_key)
    else:
        fresh = ql.login(str(uin), site_key)
    return _merge_cookies(candidate, fresh)


def _encode_isomorphism_args(sub_act_id: str) -> str:
    raw = json.dumps([sub_act_id], separators=(",", ":")).encode("utf-8")
    return base64.b64encode(raw).decode("ascii")


def _parse_video_jsonp(text: str) -> dict[str, Any]:
    """解析腾讯视频 QZOutputJson=(...) 或标准 JSON 响应。"""
    raw = (text or "").strip()
    if not raw:
        return {}
    if raw.startswith("{"):
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
    m = re.search(r"QZOutputJson\s*=\s*\((.*)\)\s*;?\s*$", raw, re.S)
    if m:
        try:
            obj = json.loads(m.group(1))
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
    return parse_qzone_callback(raw)


# ------------------------------------------------------------------ store helpers
def _has_done_today(store: Any, uin: str, task_key: str) -> bool:
    if store is None:
        return False

    generic = getattr(store, "has_task_done_today", None)
    if callable(generic):
        return bool(generic(uin, task_key))

    get_acc = getattr(store, "get_account_state", None)
    if callable(get_acc):
        acc = get_acc(uin) or {}
        day = today_str()
        daily = ((acc.get("daily_tasks") or {}).get(task_key) or {}).get(day)
        if isinstance(daily, dict) and daily.get("success"):
            return True
        legacy = (acc.get(task_key) or {}).get(day)
        if isinstance(legacy, dict) and legacy.get("success"):
            return True
    return False


def _get_cached_today(store: Any, uin: str, task_key: str) -> dict[str, Any]:
    if store is None:
        return {}

    getter = getattr(store, "get_task_state_today", None)
    if callable(getter):
        rec = getter(uin, task_key)
        return dict(rec) if isinstance(rec, dict) else {}

    get_acc = getattr(store, "get_account_state", None)
    if callable(get_acc):
        acc = get_acc(uin) or {}
        day = today_str()
        daily = ((acc.get("daily_tasks") or {}).get(task_key) or {}).get(day)
        if isinstance(daily, dict):
            return dict(daily)
        legacy = (acc.get(task_key) or {}).get(day)
        if isinstance(legacy, dict):
            return dict(legacy)
    return {}


def _record_done_today(
    store: Any, uin: str, task_key: str, payload: dict[str, Any]
) -> None:
    if store is None:
        return

    sanitized = {
        k: v
        for k, v in payload.items()
        if not any(
            bad in k.lower()
            for bad in ("skey", "token", "cookie", "secret", "session", "openid")
        )
    }
    sanitized["success"] = True
    sanitized["updated_at"] = datetime.now().isoformat(timespec="seconds")

    generic = getattr(store, "record_task_done", None)
    if callable(generic):
        try:
            generic(uin, task_key, sanitized)
            return
        except TypeError:
            generic(uin, task_key)
            return

    load_unlocked = getattr(store, "_load_state_unlocked", None)
    save_unlocked = getattr(store, "_save_state_unlocked", None)
    ensure_acc = getattr(store, "_ensure_account", None)
    if callable(load_unlocked) and callable(save_unlocked) and callable(ensure_acc):
        lock = getattr(store, "_lock", None)
        cm = lock if lock is not None else nullcontext()
        day = today_str()
        with cm:
            state = load_unlocked()
            acc = ensure_acc(state, uin)
            acc.setdefault("daily_tasks", {}).setdefault(task_key, {})[day] = sanitized
            save_unlocked(state)


# ============================================================ 1. QQ 会员签到
class VipSignTask(BaseTask):
    """通过 club.vip.qq.com 执行 QQ 会员每日积分签到。"""

    key = "vip_signin"
    name = "QQ会员签到"
    icon = "👑"
    phase = "P2"
    implemented = True
    needs_browser = False
    risk_note = "调用 club.vip.qq.com 会员积分签到接口（幂等），建议每日仅执行一次。"

    def __init__(
        self,
        *,
        quick_login_cls: Any = QuickLogin,
        timeout: float = 15.0,
    ):
        self.quick_login_cls = quick_login_cls
        self.timeout = timeout

    def _query_sign_info(
        self,
        vip_cookies: list[dict],
        ti_cookies: Optional[list[dict]] = None,
    ) -> dict[str, Any]:
        """只读查询会员签到状态（club.vip.qq.com 优先，ti 代理回退）。"""
        vip_pskey = get_cookie_value(vip_cookies, "p_skey", "vip.qq.com")
        if vip_pskey:
            try:
                resp = requests.get(
                    CLUB_VIP_SIGN_INFO_URL,
                    params={"g_tk": str(g_tk(vip_pskey))},
                    headers={
                        "User-Agent": MOBILE_QQ_UA,
                        "Cookie": cookie_header(vip_cookies, "vip.qq.com"),
                        "Referer": "https://club.vip.qq.com/",
                    },
                    timeout=self.timeout,
                )
                if resp.status_code == 200:
                    body = resp.json()
                    if isinstance(body, dict) and body.get("code") == 0:
                        data = body.get("data") or {}
                        return {
                            "source": "club_vip",
                            "current_day_status": data.get("currentDayStatus"),
                            "signed_days": data.get("signedDays"),
                            "is_break": bool(data.get("isBreak", False)),
                        }
            except Exception:
                pass

        ti_pskey = get_cookie_value(ti_cookies or [], "p_skey", "ti.qq.com")
        if ti_pskey:
            try:
                resp = requests.get(
                    TI_PROXY_VIP_SIGN_INFO_URL,
                    params={"g_tk": str(g_tk(ti_pskey))},
                    headers={
                        "User-Agent": MOBILE_QQ_UA,
                        "Cookie": cookie_header(ti_cookies or [], "ti.qq.com"),
                        "Referer": "https://ti.qq.com/",
                    },
                    timeout=self.timeout,
                )
                if resp.status_code == 200:
                    body = resp.json()
                    if isinstance(body, dict) and body.get("code") == 0:
                        data = body.get("data") or {}
                        return {
                            "source": "ti_proxy",
                            "current_day_status": data.get("currentDayStatus"),
                            "signed_days": data.get("signedDays"),
                            "is_break": bool(data.get("isBreak", False)),
                        }
            except Exception:
                pass
        return {}

    def _query_privileges(self, vip_cookies: list[dict]) -> list[dict[str, Any]]:
        """只读拉取会员等级摘要（非关键路径，失败不阻塞签到）。"""
        vip_pskey = get_cookie_value(vip_cookies, "p_skey", "vip.qq.com")
        if not vip_pskey:
            return []
        try:
            resp = requests.get(
                CLUB_VIP_PRIVILEGES_URL,
                params={"g_tk": str(g_tk(vip_pskey))},
                headers={
                    "User-Agent": MOBILE_QQ_UA,
                    "Cookie": cookie_header(vip_cookies, "vip.qq.com"),
                    "Referer": "https://club.vip.qq.com/",
                },
                timeout=self.timeout,
            )
            if resp.status_code != 200:
                return []
            body = resp.json()
            if not isinstance(body, dict) or body.get("code") != 0:
                return []
            owners = (body.get("data") or {}).get("ownerPrivileges") or []
            out: list[dict[str, Any]] = []
            for item in owners:
                if not isinstance(item, dict):
                    continue
                lvl = item.get("level")
                try:
                    lvl_int = int(lvl) if lvl is not None else 0
                except (TypeError, ValueError):
                    lvl_int = 0
                if lvl_int > 0:
                    out.append(
                        {
                            "privilege": str(item.get("privilege") or ""),
                            "name": str(item.get("name") or ""),
                            "level": lvl_int,
                            "expire_time": str(item.get("expireTime") or ""),
                        }
                    )
            return out[:6]
        except Exception:
            return []

    def _exec_vip_score_signin(
        self, vip_cookies: list[dict], sub_act_id: str = CLUB_VIP_SIGN_SUB_ACT_ID
    ) -> dict[str, Any]:
        """调用 club.vip.qq.com/qqvip/api/vip-score/ExecAct 执行 QQ 会员积分签到。"""
        vip_pskey = get_cookie_value(vip_cookies, "p_skey", "vip.qq.com")
        if not vip_pskey:
            raise RuntimeError("未获取到 vip.qq.com 域的 p_skey")

        gtk = str(g_tk(vip_pskey))
        iso_args = _encode_isomorphism_args(sub_act_id)
        try:
            resp = requests.get(
                CLUB_VIP_EXEC_ACT_URL,
                params={"g_tk": gtk, "isomorphism-args": iso_args},
                headers={
                    "User-Agent": MOBILE_QQ_UA,
                    "Cookie": cookie_header(vip_cookies, "vip.qq.com"),
                    "Referer": "https://club.vip.qq.com/",
                    "Origin": "https://club.vip.qq.com",
                },
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise RuntimeError(f"会员签到请求异常: {_sanitize_error(exc)}") from None

        if resp.status_code != 200:
            raise RuntimeError(f"会员签到接口返回 HTTP {resp.status_code}")

        try:
            payload = resp.json()
        except ValueError as exc:
            raise RuntimeError(f"会员签到响应非合法 JSON: {exc}") from None

        if not isinstance(payload, dict) or payload.get("code") != 0:
            raise RuntimeError(
                f"会员签到外层返回异常 code={payload.get('code') if isinstance(payload, dict) else None}"
            )

        data_wrap = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        biz_code = data_wrap.get("code")
        trpc_code = data_wrap.get("trpcCode")
        biz_msg = str(data_wrap.get("msg") or data_wrap.get("info") or "")

        if biz_code == 0 and trpc_code in (None, 0):
            rewards: list[str] = []
            inner = data_wrap.get("data") if isinstance(data_wrap.get("data"), dict) else {}
            for op in inner.get("op") or []:
                if not isinstance(op, dict):
                    continue
                for pkt in op.get("packet") or []:
                    if not isinstance(pkt, dict):
                        continue
                    widgets = pkt.get("widgets") or []
                    if widgets and isinstance(widgets[0], dict) and widgets[0].get("name"):
                        rewards.append(str(widgets[0]["name"]))
                    elif pkt.get("name"):
                        rewards.append(str(pkt["name"]))
            return {
                "already_signed": False,
                "biz_code": 0,
                "trpc_code": trpc_code,
                "rewards": rewards,
                "message": biz_msg,
            }

        if biz_code == -4020 or any(
            kw in biz_msg for kw in ("日限制", "已签", "重复", "上限")
        ):
            return {
                "already_signed": True,
                "biz_code": biz_code,
                "trpc_code": trpc_code,
                "rewards": [],
                "message": biz_msg or "今日已完成会员积分签到",
            }

        raise RuntimeError(
            f"会员签到失败（code={biz_code}, trpcCode={trpc_code}）: {biz_msg or '未知错误'}"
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
            cached = _get_cached_today(ctx.store, ctx.uin, self.key)
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message="今日已完成 QQ 会员签到，跳过重复执行",
                details={"cached": cached},
                duration_ms=elapsed_ms(t0),
            )

        ql_cls = ctx.overrides.get("quick_login_cls") or self.quick_login_cls
        port = ctx.overrides.get("port")
        explicit_vip = ctx.overrides.get("vip_cookies")
        explicit_ti = ctx.overrides.get("ti_cookies")

        try:
            vip_cookies = _ensure_site_cookies(
                ctx.uin,
                explicit_vip if explicit_vip is not None else ctx.cookies,
                "vip",
                "vip.qq.com",
                quick_login_cls=ql_cls,
                port=port,
            )
        except Exception as exc:
            if ctx.dry_run:
                return TaskResult(
                    task_key=self.key,
                    task_name=self.name,
                    status="skipped",
                    message=f"[Dry-Run] 跳过真实 QQ 会员积分签到请求（登录预检未就绪: {_sanitize_error(exc)}）",
                    duration_ms=elapsed_ms(t0),
                )
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="failed",
                message=f"获取 vip.qq.com 登录态失败: {_sanitize_error(exc)}",
                duration_ms=elapsed_ms(t0),
            )

        if not get_cookie_value(vip_cookies, "p_skey", "vip.qq.com"):
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="failed",
                message="未获取到 vip.qq.com 域的 p_skey，无法完成 QQ 会员签到",
                duration_ms=elapsed_ms(t0),
            )

        ti_cookies: list[dict] = list(explicit_ti or [])
        sign_info = self._query_sign_info(vip_cookies, ti_cookies)
        privileges = self._query_privileges(vip_cookies)

        if ctx.dry_run:
            signed_days = sign_info.get("signed_days")
            note = f"（会员签到累计 {signed_days} 天）" if signed_days is not None else ""
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message=f"[Dry-Run] 跳过真实 QQ 会员积分签到请求{note}",
                details={"sign_info": sign_info, "privileges": privileges},
                duration_ms=elapsed_ms(t0),
            )

        sub_act_id = str(
            ctx.overrides.get("vip_sub_act_id") or CLUB_VIP_SIGN_SUB_ACT_ID
        )
        try:
            exec_res = self._exec_vip_score_signin(vip_cookies, sub_act_id=sub_act_id)
        except Exception as exc:
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="failed",
                message=str(exc),
                details={"sign_info": sign_info, "privileges": privileges},
                duration_ms=elapsed_ms(t0),
            )

        rewards = exec_res.get("rewards") or []
        already_signed = bool(exec_res.get("already_signed"))
        details = {
            "already_signed": already_signed,
            "biz_code": exec_res.get("biz_code"),
            "rewards": rewards,
            "sign_info": sign_info,
            "privileges": privileges,
        }
        _record_done_today(
            ctx.store,
            ctx.uin,
            self.key,
            {
                "already_signed": already_signed,
                "rewards": rewards,
                "signed_days": sign_info.get("signed_days"),
            },
        )

        if already_signed:
            msg = "今日 QQ 会员积分已签到（服务端提示达到每日上限）"
            ctx.log(msg)
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message=msg,
                details=details,
                duration_ms=elapsed_ms(t0),
            )

        reward_str = f"（奖励：{'、'.join(rewards)}）" if rewards else ""
        msg = f"QQ 会员积分签到成功{reward_str}"
        ctx.log(msg)
        return TaskResult(
            task_key=self.key,
            task_name=self.name,
            status="success",
            message=msg,
            details=details,
            duration_ms=elapsed_ms(t0),
        )


# ============================================================ 2. 黄钻签到
class YellowDiamondTask(BaseTask):
    """通过 vip.qzone.qq.com 执行黄钻贵族每日签到。"""

    key = "yellow_diamond"
    name = "黄钻签到"
    icon = "💎"
    phase = "P2"
    implemented = True
    needs_browser = False
    risk_note = "调用 QQ 空间黄钻签到接口（幂等），建议每日仅执行一次。"

    def __init__(
        self,
        *,
        quick_login_cls: Any = QuickLogin,
        timeout: float = 15.0,
    ):
        self.quick_login_cls = quick_login_cls
        self.timeout = timeout

    def _query_growth_summary(self, qz_cookies: list[dict]) -> dict[str, Any]:
        """只读查询黄钻成长基础记录（非关键路径，失败不阻塞签到）。"""
        qz_pskey = get_cookie_value(qz_cookies, "p_skey", "qzone.qq.com")
        if not qz_pskey:
            return {}
        try:
            resp = requests.post(
                YD_GROWTH_SEARCH_URL,
                params={"g_tk": str(g_tk(qz_pskey))},
                json={},
                headers={
                    "User-Agent": MOBILE_QQ_UA,
                    "Cookie": cookie_header(qz_cookies, "qzone.qq.com"),
                    "Referer": "https://h5.qzone.qq.com/vip/home?_wv=16777216",
                    "Origin": "https://h5.qzone.qq.com",
                },
                timeout=self.timeout,
            )
            if resp.status_code != 200:
                return {}
            body = resp.json()
            if not isinstance(body, dict) or body.get("code") != 0:
                return {}
            user_info = (body.get("data") or {}).get("user_info") or {}
            orders = user_info.get("order_id_list") or []
            return {
                "ok": True,
                "recent_task_count": len(orders) if isinstance(orders, list) else 0,
            }
        except Exception:
            return {}

    def _do_checkin(self, uin: str, qz_cookies: list[dict]) -> dict[str, Any]:
        """调用黄钻签到接口（直连 vip.qzone.qq.com 优先，h5 代理回退）。"""
        qz_pskey = get_cookie_value(qz_cookies, "p_skey", "qzone.qq.com")
        if not qz_pskey:
            raise RuntimeError("未获取到 qzone.qq.com 域的 p_skey")

        gtk = str(g_tk(qz_pskey))
        headers = {
            "User-Agent": MOBILE_QQ_UA,
            "Cookie": cookie_header(qz_cookies, "qzone.qq.com"),
            "Referer": "https://h5.qzone.qq.com/vip/home?_wv=16777216",
        }
        params = {
            "t": f"{random.random():.16f}",
            "g_tk": gtk,
            "uin": str(uin),
            "format": "json",
        }

        last_err = ""
        for source, url in (
            ("vip_qzone", YD_CHECKIN_URL),
            ("h5_proxy", YD_CHECKIN_PROXY_URL),
        ):
            try:
                resp = requests.get(
                    url, params=params, headers=headers, timeout=self.timeout
                )
            except requests.RequestException as exc:
                last_err = f"{source}: {_sanitize_error(exc)}"
                continue

            if resp.status_code != 200:
                last_err = f"{source}: HTTP {resp.status_code}"
                continue

            parsed = parse_qzone_callback(resp.text)
            if not parsed:
                last_err = f"{source}: 响应非合法 JSON"
                continue

            code = parsed.get("code")
            subcode = parsed.get("subcode")
            msg = str(parsed.get("message") or parsed.get("msg") or "")
            data = parsed.get("data") if isinstance(parsed.get("data"), dict) else {}

            if code == 0 and subcode in (None, 0):
                return {
                    "already_signed": False,
                    "source": source,
                    "code": 0,
                    "subcode": subcode,
                    "add_growth": data.get("add"),
                    "message": msg,
                }

            if (code == -10000 and subcode == -10135) or any(
                kw in msg for kw in ("只需要签到一次", "已签到", "重复签到")
            ):
                return {
                    "already_signed": True,
                    "source": source,
                    "code": code,
                    "subcode": subcode,
                    "add_growth": 0,
                    "message": msg or "每天只需要签到一次哦！",
                }

            last_err = f"{source}: code={code}, subcode={subcode}, msg={msg or '未知错误'}"
            # 非网络异常的业务失败无需盲目重试代理，但若是鉴权错误直接返回清晰提示
            if code in (-3000, -4001):
                break

        raise RuntimeError(f"黄钻签到失败（{last_err or '请求异常'}）")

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
            cached = _get_cached_today(ctx.store, ctx.uin, self.key)
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message="今日已完成黄钻签到，跳过重复执行",
                details={"cached": cached},
                duration_ms=elapsed_ms(t0),
            )

        ql_cls = ctx.overrides.get("quick_login_cls") or self.quick_login_cls
        port = ctx.overrides.get("port")
        explicit_qz = ctx.overrides.get("qzone_cookies")

        try:
            qz_cookies = _ensure_site_cookies(
                ctx.uin,
                explicit_qz if explicit_qz is not None else ctx.cookies,
                "qzone",
                "qzone.qq.com",
                quick_login_cls=ql_cls,
                port=port,
            )
        except Exception as exc:
            if ctx.dry_run:
                return TaskResult(
                    task_key=self.key,
                    task_name=self.name,
                    status="skipped",
                    message=f"[Dry-Run] 跳过真实黄钻签到请求（登录预检未就绪: {_sanitize_error(exc)}）",
                    duration_ms=elapsed_ms(t0),
                )
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="failed",
                message=f"获取 qzone.qq.com 登录态失败: {_sanitize_error(exc)}",
                duration_ms=elapsed_ms(t0),
            )

        if not get_cookie_value(qz_cookies, "p_skey", "qzone.qq.com"):
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="failed",
                message="未获取到 qzone.qq.com 域的 p_skey，无法执行黄钻签到",
                duration_ms=elapsed_ms(t0),
            )

        growth_info = self._query_growth_summary(qz_cookies)

        if ctx.dry_run:
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message="[Dry-Run] 跳过真实黄钻签到请求",
                details={"growth_summary": growth_info},
                duration_ms=elapsed_ms(t0),
            )

        try:
            res = self._do_checkin(ctx.uin, qz_cookies)
        except Exception as exc:
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="failed",
                message=str(exc),
                details={"growth_summary": growth_info},
                duration_ms=elapsed_ms(t0),
            )

        already_signed = bool(res.get("already_signed"))
        add_growth = res.get("add_growth")
        details = {
            "already_signed": already_signed,
            "add_growth": add_growth,
            "source": res.get("source"),
            "code": res.get("code"),
            "subcode": res.get("subcode"),
            "growth_summary": growth_info,
        }
        _record_done_today(
            ctx.store,
            ctx.uin,
            self.key,
            {
                "already_signed": already_signed,
                "add_growth": add_growth,
                "source": res.get("source"),
            },
        )

        if already_signed:
            msg = f"今日黄钻已签到（{res.get('message') or '每天只需要签到一次'}）"
            ctx.log(msg)
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message=msg,
                details=details,
                duration_ms=elapsed_ms(t0),
            )

        add_note = f"（成长值 +{add_growth}）" if add_growth is not None else ""
        msg = f"黄钻签到成功{add_note}"
        ctx.log(msg)
        return TaskResult(
            task_key=self.key,
            task_name=self.name,
            status="success",
            message=msg,
            details=details,
            duration_ms=elapsed_ms(t0),
        )


# ============================================================ 3. 腾讯视频会员打卡
def login_tencent_video(
    uin: str,
    port: Optional[int] = None,
    quick_login_cls: Any = QuickLogin,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """通过本机 QQ 快速登录 + QQ 互联 OAuth 换取腾讯视频（.video.qq.com）会话 Cookie。

    返回脱敏安全的会话字典（仅内存传递，调用方切勿打印 raw cookies）：
      {"vuserid": str, "has_session": bool, "cookies": list[dict]}
    """
    try:
        video_site = get_site("video")
    except KeyError:
        video_site = {}

    client_id = str(video_site.get("oauth_client_id") or VIDEO_DEFAULT_CLIENT_ID)
    redirect_uri = str(
        video_site.get("oauth_redirect_uri") or VIDEO_DEFAULT_REDIRECT_URI
    )

    ql = quick_login_cls()
    if port is not None:
        graph_cookies = ql.login(
            str(uin), "graph", port=port, pt_3rd_aid=client_id
        )
    else:
        graph_cookies = ql.login(str(uin), "graph", pt_3rd_aid=client_id)

    graph_pskey = get_cookie_value(graph_cookies, "p_skey", "graph.qq.com")
    if not graph_pskey:
        raise QuickLoginError(
            "未获取到 graph.qq.com 域的 p_skey，无法完成腾讯视频 OAuth 授权"
        )

    form_data = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": "get_user_info",
        "state": f"qqtool{random.randint(1000, 9999)}",
        "switch": "",
        "from_ptlogin": "1",
        "src": "1",
        "update_auth": "1",
        "openapi": "1010",
        "g_tk": str(g_tk(graph_pskey)),
        "auth_time": str(int(time.time() * 1000)),
        "ui": get_cookie_value(graph_cookies, "ui") or str(uuid.uuid4()).upper(),
    }
    try:
        auth_resp = requests.post(
            GRAPH_AUTHORIZE_URL,
            data=form_data,
            headers={
                "User-Agent": UA,
                "Cookie": cookie_header(graph_cookies, "graph.qq.com"),
                "Referer": "https://graph.qq.com/oauth2.0/show",
                "Origin": "https://graph.qq.com",
            },
            allow_redirects=False,
            timeout=timeout,
        )
    except requests.RequestException as exc:
        raise QuickLoginError(
            f"请求腾讯视频 OAuth 授权失败: {_sanitize_error(exc)}"
        ) from None

    location = (
        auth_resp.headers.get("Location") or auth_resp.headers.get("location") or ""
    )
    qs = parse_qs(urlparse(location).query) if location else {}
    code = (qs.get("code") or [""])[0].strip()
    if auth_resp.status_code not in (301, 302, 303, 307, 308) or not code:
        raise QuickLoginError(
            f"腾讯视频 OAuth 授权未返回有效 code（HTTP {auth_resp.status_code}）"
        )

    session = requests.Session()
    session.headers.update({"User-Agent": UA, "Referer": "https://v.qq.com/"})
    try:
        cb_resp = session.get(location, allow_redirects=True, timeout=timeout)
    except requests.RequestException as exc:
        raise QuickLoginError(
            f"腾讯视频回调换票失败: {_sanitize_error(exc)}"
        ) from None

    if cb_resp.status_code != 200:
        raise QuickLoginError(f"腾讯视频回调接口返回 HTTP {cb_resp.status_code}")

    cookies: list[dict] = []
    for c in session.cookies:
        cookies.append(
            {
                "name": str(c.name),
                "value": str(c.value),
                "domain": c.domain or ".video.qq.com",
                "path": c.path or "/",
                "secure": bool(c.secure),
            }
        )

    vuserid = get_cookie_value(cookies, "vqq_vuserid")
    vusession = get_cookie_value(cookies, "vqq_vusession")
    if not vuserid or not vusession:
        raise QuickLoginError("腾讯视频登录回调未下发 vqq_vuserid/vqq_vusession")

    return {
        "vuserid": vuserid,
        "has_session": True,
        "cookies": cookies,
    }


class TencentVideoTask(BaseTask):
    """通过 QQ 互联 OAuth + vip.video.qq.com tRPC 执行腾讯视频会员打卡。"""

    key = "tencent_video"
    name = "腾讯视频会员打卡"
    icon = "🎬"
    phase = "P2"
    implemented = True
    needs_browser = False
    risk_note = (
        "通过 QQ 互联 OAuth 登录腾讯视频并调用官方 TaskSystem/CheckIn 接口；"
        "账号未绑定手机号或触发安全风控时将被服务端拦截。"
    )

    def __init__(
        self,
        *,
        quick_login_cls: Any = QuickLogin,
        timeout: float = 15.0,
    ):
        self.quick_login_cls = quick_login_cls
        self.timeout = timeout

    @staticmethod
    def _video_headers(video_cookies: list[dict]) -> dict[str, str]:
        return {
            "User-Agent": UA,
            "Cookie": cookie_header(video_cookies, "video.qq.com"),
            "Referer": "https://v.qq.com/",
            "Origin": "https://v.qq.com",
        }

    def _query_vip_status(self, video_cookies: list[dict]) -> dict[str, Any]:
        """只读查询腾讯视频 VIP 等级与 V 力值摘要。"""
        headers = self._video_headers(video_cookies)
        summary: dict[str, Any] = {}

        try:
            r_vip = requests.get(
                VIDEO_PAYVIP_URL,
                params={"name": "payvip", "cmd": "1", "otype": "json"},
                headers=headers,
                timeout=self.timeout,
            )
            if r_vip.status_code == 200:
                parsed = _parse_video_jsonp(r_vip.text)
                res_obj = parsed.get("result") if isinstance(parsed.get("result"), dict) else {}
                if res_obj.get("code") == 0:
                    summary.update(
                        {
                            "is_vip": bool(parsed.get("vip")),
                            "annual_vip": bool(parsed.get("annualvip")),
                            "vip_level": parsed.get("level", 0),
                            "vip_score": parsed.get("score", 0),
                            "daily_score": parsed.get("dailyscore"),
                            "expire_days": parsed.get("expire_days", 0),
                        }
                    )
        except Exception:
            pass

        try:
            r_vs = requests.get(
                VIDEO_PAYVIP_URL,
                params={"name": "spp_vscore_user_mashup", "type": "1", "otype": "json"},
                headers=headers,
                timeout=self.timeout,
            )
            if r_vs.status_code == 200:
                parsed = _parse_video_jsonp(r_vs.text)
                if parsed.get("ret") == 0:
                    cscore = parsed.get("cscore_info") or {}
                    lscore = parsed.get("lscore_info") or {}
                    summary["vscore_total"] = cscore.get("vip_score_total", 0)
                    summary["vscore_level"] = lscore.get("level", 0)
        except Exception:
            pass

        return summary

    def _read_task_list(self, video_cookies: list[dict]) -> list[dict[str, Any]]:
        """只读查询腾讯视频新任务系统列表。"""
        try:
            resp = requests.get(
                VIDEO_READ_TASK_URL,
                params={"rpc_data": "{}"},
                headers=self._video_headers(video_cookies),
                timeout=self.timeout,
            )
            if resp.status_code != 200:
                return []
            body = resp.json()
            if isinstance(body, dict) and body.get("ret") == 0:
                raw_tasks = body.get("task_list")
                return raw_tasks if isinstance(raw_tasks, list) else []
        except Exception:
            pass
        return []

    def _do_checkin(self, video_cookies: list[dict]) -> dict[str, Any]:
        """调用官方 trpc.new_task_system.task_system.TaskSystem/CheckIn 执行打卡。"""
        try:
            resp = requests.get(
                VIDEO_CHECKIN_URL,
                params={"rpc_data": "{}"},
                headers=self._video_headers(video_cookies),
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise RuntimeError(
                f"腾讯视频打卡请求异常: {_sanitize_error(exc)}"
            ) from None

        if resp.status_code != 200:
            raise RuntimeError(f"腾讯视频打卡接口返回 HTTP {resp.status_code}")

        try:
            body = resp.json()
        except ValueError as exc:
            raise RuntimeError(f"腾讯视频打卡响应非合法 JSON: {exc}") from None

        if not isinstance(body, dict):
            raise RuntimeError("腾讯视频打卡响应格式异常")

        ret = body.get("ret")
        msg = str(body.get("msg") or body.get("err_msg") or "")
        sec = body.get("security_verify") if isinstance(body.get("security_verify"), dict) else {}

        if ret == 0:
            return {
                "ok": True,
                "already_signed": False,
                "ret": 0,
                "check_in_score": body.get("check_in_score", body.get("score")),
                "message": msg or "OK",
            }

        if ret in (-2002, 2002) or any(
            kw in msg for kw in ("已签到", "已打卡", "重复签到", "已经签到")
        ):
            return {
                "ok": True,
                "already_signed": True,
                "ret": ret,
                "check_in_score": 0,
                "message": msg or "今日已完成腾讯视频打卡",
            }

        if ret == -110009 or sec:
            user_msg = str(sec.get("sUserMsg") or msg or "安全校验未通过")
            return {
                "ok": False,
                "already_signed": False,
                "ret": ret,
                "security_blocked": True,
                "security_verify": {
                    "iRet": sec.get("iRet"),
                    "sUserMsg": user_msg,
                    "sBusinessId": str(sec.get("sBusinessId") or ""),
                },
                "message": f"腾讯视频安全校验未通过：{user_msg}（ret={ret}）",
            }

        return {
            "ok": False,
            "already_signed": False,
            "ret": ret,
            "security_blocked": False,
            "message": f"腾讯视频打卡失败（ret={ret}）: {msg or '未知错误'}",
        }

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
            cached = _get_cached_today(ctx.store, ctx.uin, self.key)
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message="今日已完成腾讯视频会员打卡，跳过重复执行",
                details={"cached": cached},
                duration_ms=elapsed_ms(t0),
            )

        ql_cls = ctx.overrides.get("quick_login_cls") or self.quick_login_cls
        port = ctx.overrides.get("port")
        explicit_video_cookies = ctx.overrides.get("video_cookies")

        video_cookies: list[dict] = []
        vuserid = ""
        if explicit_video_cookies is not None:
            video_cookies = list(explicit_video_cookies)
            vuserid = get_cookie_value(video_cookies, "vqq_vuserid")
        elif get_cookie_value(ctx.cookies, "vqq_vusession"):
            video_cookies = list(ctx.cookies)
            vuserid = get_cookie_value(video_cookies, "vqq_vuserid")
        else:
            try:
                session_info = login_tencent_video(
                    ctx.uin,
                    port=port,
                    quick_login_cls=ql_cls,
                    timeout=self.timeout,
                )
                video_cookies = session_info["cookies"]
                vuserid = str(session_info.get("vuserid") or "")
            except Exception as exc:
                if ctx.dry_run:
                    return TaskResult(
                        task_key=self.key,
                        task_name=self.name,
                        status="skipped",
                        message=f"[Dry-Run] 跳过腾讯视频打卡（登录预检未就绪: {_sanitize_error(exc)}）",
                        duration_ms=elapsed_ms(t0),
                    )
                return TaskResult(
                    task_key=self.key,
                    task_name=self.name,
                    status="failed",
                    message=f"腾讯视频 OAuth 登录失败: {_sanitize_error(exc)}",
                    duration_ms=elapsed_ms(t0),
                )

        if not get_cookie_value(video_cookies, "vqq_vusession"):
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="failed",
                message="缺少腾讯视频 vqq_vusession 登录态，无法执行打卡",
                duration_ms=elapsed_ms(t0),
            )

        vip_status = self._query_vip_status(video_cookies)
        tasks = self._read_task_list(video_cookies)

        if ctx.dry_run:
            lvl = vip_status.get("vip_level", 0)
            score = vip_status.get("vip_score", 0)
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message=(
                    f"[Dry-Run] 腾讯视频登录有效（VIP LV{lvl}，V力值 {score}，"
                    f"在线任务 {len(tasks)} 项），跳过真实打卡请求"
                ),
                details={
                    "vuserid": vuserid,
                    "vip_status": vip_status,
                    "task_count": len(tasks),
                    "legacy_cgi_note": "hierarchical_task_system 已被服务端下线（ret=-10），已改用 TaskSystem/CheckIn",
                },
                duration_ms=elapsed_ms(t0),
            )

        try:
            checkin_res = self._do_checkin(video_cookies)
        except Exception as exc:
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="failed",
                message=str(exc),
                details={"vuserid": vuserid, "vip_status": vip_status},
                duration_ms=elapsed_ms(t0),
            )

        details = {
            "vuserid": vuserid,
            "vip_status": vip_status,
            "task_count": len(tasks),
            "ret": checkin_res.get("ret"),
            "already_signed": bool(checkin_res.get("already_signed")),
            "check_in_score": checkin_res.get("check_in_score"),
        }
        if checkin_res.get("security_verify"):
            details["security_verify"] = checkin_res["security_verify"]

        # 失败时不写盘，绝不污染同日幂等
        if not checkin_res.get("ok"):
            msg = str(checkin_res.get("message") or "腾讯视频打卡失败")
            ctx.log(msg)
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="failed",
                message=msg,
                details=details,
                duration_ms=elapsed_ms(t0),
            )

        already_signed = bool(checkin_res.get("already_signed"))
        _record_done_today(
            ctx.store,
            ctx.uin,
            self.key,
            {
                "already_signed": already_signed,
                "check_in_score": checkin_res.get("check_in_score"),
                "vip_level": vip_status.get("vip_level"),
            },
        )

        if already_signed:
            msg = str(checkin_res.get("message") or "今日已完成腾讯视频会员打卡")
            ctx.log(msg)
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message=msg,
                details=details,
                duration_ms=elapsed_ms(t0),
            )

        score_val = checkin_res.get("check_in_score")
        score_note = f"（V力值 +{score_val}）" if score_val else ""
        msg = f"腾讯视频会员打卡成功{score_note}"
        ctx.log(msg)
        return TaskResult(
            task_key=self.key,
            task_name=self.name,
            status="success",
            message=msg,
            details=details,
            duration_ms=elapsed_ms(t0),
        )
