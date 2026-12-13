"""QQ 群列表查询与群消息代替打卡任务模块（P2）。

协议实测说明：
  1. 群列表查询（现行可用）：
     POST https://qun.qq.com/cgi-bin/qun_mgr/get_group_list（携带 qun 站点 Cookie 与 bkn=g_tk(skey)），
     稳定返回 ec=0 及 create / manage / join 群组列表（含 gc、gn、owner）。
  2. 群打卡替代方案（双通道发送自定义群消息）：
     由于腾讯已关闭纯 Web/H5 群打卡接口（qiandao/sign/publish 对 Web Cookie 统一返回 retcode=2），
     本模块改为在白名单群内发送一句自定义消息代替打卡：
       - 优先通过本地 OneBot v11 HTTP 接口（POST /send_group_msg）发送；
       - 未配置 OneBot 时，通过本机 Windows QQ 桌面窗口 UIA 无障碍通道发送。

安全与诚实原则：
  - 仅支持用户通过 qun_checkin_groups 显式配置群号白名单（默认空列表，绝不向工作群乱发消息）；
  - 单次执行默认不设上限（超过 10 个群自动按每批 10 个分批执行并加入批间防风控冷却），支持 {date} 占位符、dry_run、force、cancel_event 与按日幂等；
  - 仅在明确发送成功时写入当日已完成记录，失败/无障碍受限/风控绝不毒化幂等。
"""

from __future__ import annotations

import random
import re
import time
from contextlib import nullcontext
from datetime import datetime
from typing import Any, Callable, Iterable, Optional

import requests

from ..auth import QuickLogin, UA, cookie_header, g_tk, get_cookie_value
from ..desktop_qq import (
    DesktopQQError,
    DesktopQQRiskError,
    DesktopQQUnavailableError,
    WindowsQQAutomator,
    fetch_onebot_group_list,
    send_napcat_group_sign,
    send_onebot_group_msg,
)
from ..store import today_str
from .base import BaseTask, TaskContext, TaskResult, elapsed_ms

DEFAULT_QUN_MESSAGE = "每日打卡"

QUN_GROUP_LIST_URL = "https://qun.qq.com/cgi-bin/qun_mgr/get_group_list"
QUN_SIGN_LIST_URL = "https://qun.qq.com/cgi-bin/qiandao/sign/list"
QUN_SIGN_PUBLISH_URL = "https://qun.qq.com/cgi-bin/qiandao/sign/publish"
QUN_MEMBER_REFERER = "https://qun.qq.com/member.html"

MOBILE_QQ_UA = (
    "Mozilla/5.0 (Linux; Android 14; M2102K1AC Build/UKQ1.230804.001; wv) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/121.0.6167.178 "
    "Mobile Safari/537.36 V1_AND_SQ_9.0.60_6200_YYB_D QQ/9.0.60.16560 NetType/WIFI"
)

WEB_QUN_CHECKIN_RESTRICTION = (
    "腾讯已关闭纯 Web/H5 群打卡能力（qun.qq.com 旧版 H5 入口 404/503，"
    "qiandao/sign/publish 对 Web Cookie 返回 retcode=2），目前仅支持手Q客户端原生协议打卡"
)

MAX_SAFE_GROUPS_PER_RUN = 0
QUN_BATCH_SIZE = 10
QUN_INTRA_BATCH_DELAY_RANGE = (1.5, 3.0)
QUN_BATCH_COOLDOWN_RANGE = (18.0, 32.0)
_GROUP_ID_RE = re.compile(r"^[1-9]\d{4,11}$")


# --------------------------------------------------------------- config helpers
def normalize_group_whitelist(raw_groups: Any) -> tuple[list[str], list[str]]:
    """规范化用户配置的群打卡白名单，返回 (有效群号列表, 被忽略条目)。"""
    items: list[str] = []
    if isinstance(raw_groups, str):
        items = [part for part in re.split(r"[\s,;，；]+", raw_groups) if part]
    elif isinstance(raw_groups, (list, tuple, set)):
        items = [str(part).strip() for part in raw_groups if part is not None]
    else:
        return [], []

    valid: list[str] = []
    ignored: list[str] = []
    seen: set[str] = set()
    for raw in items:
        s = raw.strip()
        if not s:
            continue
        if not _GROUP_ID_RE.match(s):
            ignored.append(s)
            continue
        if s not in seen:
            seen.add(s)
            valid.append(s)
    return valid, ignored


def resolve_max_groups(
    config: Optional[dict[str, Any]],
    overrides: Optional[dict[str, Any]] = None,
) -> Optional[int]:
    """解析单次群打卡上限：默认 None 表示不设上限；仅当显式配置正整数时截断。"""
    raw = None
    if isinstance(overrides, dict) and overrides.get("qun_checkin_max_count") is not None:
        raw = overrides.get("qun_checkin_max_count")
    elif isinstance(config, dict) and config.get("qun_checkin_max_count") is not None:
        raw = config.get("qun_checkin_max_count")
    else:
        return None

    try:
        parsed = int(raw)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _sleep_cancellable(
    sleep_fn: Callable[[float], None],
    seconds: float,
    ctx: TaskContext,
) -> bool:
    """分片休眠（真实 time.sleep 下支持快速响应停止信号）；被取消时返回 False。"""
    delay = max(0.0, float(seconds))
    if delay <= 0:
        return not ctx.is_cancelled()
    if sleep_fn is time.sleep and ctx.cancel_event is not None:
        deadline = time.monotonic() + delay
        while time.monotonic() < deadline:
            if ctx.is_cancelled():
                return False
            time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))
        return not ctx.is_cancelled()
    sleep_fn(delay)
    return not ctx.is_cancelled()


# --------------------------------------------------------------- store compat
def _get_checked_groups_today(store: Any, uin: str) -> set[str]:
    """读取今日已完成群打卡的群号集合（兼容新旧 AppStore）。"""
    if store is None:
        return set()

    dedicated = getattr(store, "get_checked_groups_today", None)
    if callable(dedicated):
        try:
            return {str(x) for x in (dedicated(str(uin)) or []) if x}
        except Exception:
            pass

    generic = getattr(store, "get_task_state_today", None)
    if callable(generic):
        try:
            rec = generic(str(uin), "qun_checkin")
            if isinstance(rec, dict):
                raw_groups = rec.get("groups")
                if not isinstance(raw_groups, list) and isinstance(rec.get("data"), dict):
                    raw_groups = rec["data"].get("groups")
                if isinstance(raw_groups, list):
                    return {str(x) for x in raw_groups if x}
        except Exception:
            pass

    get_acc = getattr(store, "get_account_state", None)
    if callable(get_acc):
        try:
            acc = get_acc(str(uin)) or {}
            day = today_str()
            rec = (acc.get("qun_checkin") or {}).get(day)
            if isinstance(rec, list):
                return {str(x) for x in rec if x}
            if isinstance(rec, dict):
                return {str(x) for x in (rec.get("groups") or []) if x}
            daily = ((acc.get("daily_tasks") or {}).get("qun_checkin") or {}).get(day)
            if isinstance(daily, dict):
                raw_groups = daily.get("groups")
                if not isinstance(raw_groups, list) and isinstance(daily.get("data"), dict):
                    raw_groups = daily["data"].get("groups")
                if isinstance(raw_groups, list):
                    return {str(x) for x in raw_groups if x}
        except Exception:
            pass
    return set()


def _record_checked_groups(
    store: Any,
    uin: str,
    group_ids: Iterable[str],
) -> None:
    """仅在服务端返回成功（retcode==0）时记录今日已打卡群号。"""
    groups = [str(x).strip() for x in group_ids if str(x).strip()]
    if store is None or not groups:
        return

    dedicated = getattr(store, "record_qun_checkins", None)
    if callable(dedicated):
        try:
            dedicated(str(uin), groups)
            return
        except Exception:
            pass

    existing_set = _get_checked_groups_today(store, uin)
    merged = list(dict.fromkeys([*sorted(existing_set), *groups]))

    generic = getattr(store, "record_task_done", None)
    if callable(generic):
        try:
            generic(
                str(uin),
                "qun_checkin",
                {"groups": merged, "count": len(merged)},
            )
            return
        except TypeError:
            pass
        except Exception:
            pass

    load_unlocked = getattr(store, "_load_state_unlocked", None)
    save_unlocked = getattr(store, "_save_state_unlocked", None)
    ensure_acc = getattr(store, "_ensure_account", None)
    if callable(load_unlocked) and callable(save_unlocked) and callable(ensure_acc):
        lock = getattr(store, "_lock", None)
        cm = lock if lock is not None else nullcontext()
        day = today_str()
        try:
            with cm:
                state = load_unlocked()
                acc = ensure_acc(state, str(uin))
                q_map = acc.setdefault("qun_checkin", {})
                prev = q_map.get(day)
                existing: list[str] = []
                if isinstance(prev, list):
                    existing = [str(x) for x in prev if x]
                elif isinstance(prev, dict):
                    existing = [str(x) for x in (prev.get("groups") or []) if x]
                seen = set(existing)
                for gid in groups:
                    if gid not in seen:
                        existing.append(gid)
                        seen.add(gid)
                q_map[day] = {
                    "success": True,
                    "groups": existing,
                    "count": len(existing),
                    "updated_at": datetime.now().isoformat(timespec="seconds"),
                }
                save_unlocked(state)
        except Exception:
            pass


# --------------------------------------------------------------- qun.qq.com API
def _ensure_qun_cookies(
    uin: str,
    cookies: Optional[list[dict]] = None,
    quick_login_cls: Any = QuickLogin,
) -> list[dict]:
    """确保拥有有效的 qun.qq.com 登录态 Cookie。"""
    candidate = list(cookies) if cookies else []
    if get_cookie_value(candidate, "p_skey", "qun.qq.com") and get_cookie_value(candidate, "skey"):
        return candidate
    return quick_login_cls().login(str(uin), "qun")


def _qun_bkn(qun_cookies: list[dict]) -> int:
    skey = get_cookie_value(qun_cookies, "skey")
    p_skey = get_cookie_value(qun_cookies, "p_skey", "qun.qq.com")
    key = skey or p_skey
    if not key:
        raise RuntimeError("缺少 qun.qq.com 域所需的 skey/p_skey")
    return g_tk(key)


def fetch_group_list(
    uin: str,
    *,
    cookies: Optional[list[dict]] = None,
    quick_login_cls: Any = QuickLogin,
    timeout: float = 15.0,
    http_post: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    """拉取当前 QQ 加入/管理/创建的群列表（qun.qq.com/cgi-bin/qun_mgr/get_group_list）。

    返回字典:
      {
        "ok": True,
        "total": int,
        "create_count": int,
        "manage_count": int,
        "join_count": int,
        "groups": [{"gc": str, "gn": str, "owner": str, "role": "create"|"manage"|"join"}],
      }
    """
    qun_cookies = _ensure_qun_cookies(uin, cookies, quick_login_cls=quick_login_cls)
    bkn = _qun_bkn(qun_cookies)
    poster = http_post or requests.post

    try:
        resp = poster(
            QUN_GROUP_LIST_URL,
            data={"bkn": str(bkn)},
            headers={
                "User-Agent": UA,
                "Referer": QUN_MEMBER_REFERER,
                "Origin": "https://qun.qq.com",
                "Cookie": cookie_header(qun_cookies, "qun.qq.com"),
            },
            timeout=timeout,
        )
    except requests.RequestException as exc:
        raise RuntimeError(f"拉取 QQ 群列表网络异常: {exc}") from exc

    if getattr(resp, "status_code", None) != 200:
        raise RuntimeError(f"QQ 群列表接口返回 HTTP {getattr(resp, 'status_code', '?')}")

    try:
        payload = resp.json()
    except ValueError as exc:
        raise RuntimeError(f"QQ 群列表响应非合法 JSON: {exc}") from exc

    if not isinstance(payload, dict) or payload.get("ec") != 0:
        raise RuntimeError(
            f"QQ 群列表接口返回异常（ec={payload.get('ec') if isinstance(payload, dict) else '?'}）: "
            f"{(payload.get('em') or '') if isinstance(payload, dict) else ''}"
        )

    groups: list[dict[str, Any]] = []
    seen: set[str] = set()
    counts = {"create": 0, "manage": 0, "join": 0}
    for role in ("create", "manage", "join"):
        raw_list = payload.get(role) or []
        if not isinstance(raw_list, list):
            continue
        counts[role] = len(raw_list)
        for item in raw_list:
            if not isinstance(item, dict):
                continue
            gc = str(item.get("gc") or "").strip()
            if not gc or gc in seen:
                continue
            seen.add(gc)
            groups.append(
                {
                    "gc": gc,
                    "gn": str(item.get("gn") or "").strip(),
                    "owner": str(item.get("owner") or "").strip(),
                    "role": role,
                }
            )

    return {
        "ok": True,
        "total": len(groups),
        "create_count": counts["create"],
        "manage_count": counts["manage"],
        "join_count": counts["join"],
        "groups": groups,
    }


def probe_web_checkin_support(
    qun_cookies: list[dict],
    gc: str,
    *,
    timeout: float = 10.0,
    http_post: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    """只读探测 qun.qq.com/cgi-bin/qiandao/sign/list 判断纯 Web 群打卡是否受限。"""
    bkn = _qun_bkn(qun_cookies)
    poster = http_post or requests.post
    try:
        resp = poster(
            QUN_SIGN_LIST_URL,
            data={"gc": str(gc), "bkn": str(bkn), "st": "0", "num": "1"},
            headers={
                "User-Agent": MOBILE_QQ_UA,
                "Referer": "https://qun.qq.com/",
                "Origin": "https://qun.qq.com",
                "Cookie": cookie_header(qun_cookies, "qun.qq.com"),
            },
            timeout=timeout,
        )
    except requests.RequestException as exc:
        return {"supported": False, "retcode": -1, "reason": f"探测网络异常: {exc}"}

    if getattr(resp, "status_code", None) != 200:
        return {
            "supported": False,
            "retcode": -1,
            "reason": f"接口返回 HTTP {getattr(resp, 'status_code', '?')}，{WEB_QUN_CHECKIN_RESTRICTION}",
        }

    try:
        data = resp.json()
    except ValueError:
        return {"supported": False, "retcode": -1, "reason": WEB_QUN_CHECKIN_RESTRICTION}

    if not isinstance(data, dict):
        return {"supported": False, "retcode": -1, "reason": WEB_QUN_CHECKIN_RESTRICTION}

    retcode = data.get("retcode")
    cgicode = data.get("cgicode", 0)
    if retcode == 0 and cgicode == 0:
        return {"supported": True, "retcode": 0, "cgicode": 0, "reason": ""}

    if retcode == 2 or cgicode == 2:
        return {
            "supported": False,
            "retcode": retcode,
            "cgicode": cgicode,
            "reason": WEB_QUN_CHECKIN_RESTRICTION,
        }

    return {
        "supported": False,
        "retcode": retcode,
        "cgicode": cgicode,
        "reason": str(data.get("msg") or WEB_QUN_CHECKIN_RESTRICTION),
    }


def publish_qun_checkin(
    qun_cookies: list[dict],
    gc: str,
    *,
    text: str = "",
    timeout: float = 15.0,
    http_post: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    """尝试调用 qun.qq.com/cgi-bin/qiandao/sign/publish 对指定白名单群号执行打卡。

    绝不伪造成功：仅当 HTTP 200 且 cgicode==0 且 retcode==0 时返回 ok=True。
    """
    bkn = _qun_bkn(qun_cookies)
    poster = http_post or requests.post
    try:
        resp = poster(
            QUN_SIGN_PUBLISH_URL,
            data={
                "gc": str(gc),
                "bkn": str(bkn),
                "lgt": "0",
                "lat": "0",
                "poi": "",
                "pic_id": "",
                "text": str(text or ""),
                "is_sign": "1",
                "client": "1",
            },
            headers={
                "User-Agent": MOBILE_QQ_UA,
                "Referer": "https://qun.qq.com/",
                "Origin": "https://qun.qq.com",
                "Cookie": cookie_header(qun_cookies, "qun.qq.com"),
            },
            timeout=timeout,
        )
    except requests.RequestException as exc:
        return {
            "ok": False,
            "restricted": False,
            "retcode": -1,
            "cgicode": -1,
            "msg": f"群打卡网络异常: {exc}",
        }

    if getattr(resp, "status_code", None) != 200:
        return {
            "ok": False,
            "restricted": getattr(resp, "status_code", None) in (403, 404, 500, 503),
            "retcode": -1,
            "cgicode": -1,
            "msg": f"群打卡接口返回 HTTP {getattr(resp, 'status_code', '?')}",
        }

    try:
        payload = resp.json()
    except ValueError:
        return {
            "ok": False,
            "restricted": True,
            "retcode": -1,
            "cgicode": -1,
            "msg": WEB_QUN_CHECKIN_RESTRICTION,
        }

    if not isinstance(payload, dict) or not payload:
        return {
            "ok": False,
            "restricted": True,
            "retcode": -1,
            "cgicode": -1,
            "msg": WEB_QUN_CHECKIN_RESTRICTION,
        }

    cgicode = payload.get("cgicode", 0)
    retcode = payload.get("retcode", -1)
    msg = str(payload.get("msg") or "").strip()

    if cgicode == 0 and retcode == 0:
        return {
            "ok": True,
            "restricted": False,
            "retcode": 0,
            "cgicode": 0,
            "msg": msg or "群打卡成功",
        }

    if retcode == 2 or cgicode == 2:
        return {
            "ok": False,
            "restricted": True,
            "retcode": retcode,
            "cgicode": cgicode,
            "msg": WEB_QUN_CHECKIN_RESTRICTION,
        }

    return {
        "ok": False,
        "restricted": False,
        "retcode": retcode,
        "cgicode": cgicode,
        "msg": msg or f"群打卡失败（cgicode={cgicode}, retcode={retcode}）",
    }


def render_qun_message(template: Any) -> str:
    """渲染群消息模板（支持 {date} 占位符），留空则回退默认文案。"""
    raw = str(template or "").strip()
    if not raw:
        return DEFAULT_QUN_MESSAGE
    return raw.replace("{date}", today_str())


def resolve_qun_channel(
    config: Optional[dict[str, Any]],
    overrides: Optional[dict[str, Any]] = None,
) -> tuple[str, str, str]:
    """解析群消息发送通道与 OneBot 配置，返回 (channel, onebot_url, onebot_token)。"""
    cfg = config or {}
    ov = overrides or {}

    onebot_url = str(
        ov.get("onebot_http_url")
        if ov.get("onebot_http_url") is not None
        else cfg.get("onebot_http_url") or ""
    ).strip()
    onebot_token = str(
        ov.get("onebot_access_token")
        if ov.get("onebot_access_token") is not None
        else cfg.get("onebot_access_token") or ""
    ).strip()
    raw_mode = str(
        ov.get("qun_checkin_mode")
        if ov.get("qun_checkin_mode") is not None
        else cfg.get("qun_checkin_mode") or "auto"
    ).strip().lower()

    if raw_mode in ("onebot", "desktop", "web"):
        return raw_mode, onebot_url, onebot_token
    return ("onebot" if onebot_url else "desktop"), onebot_url, onebot_token


# --------------------------------------------------------------- QunCheckinTask
class QunCheckinTask(BaseTask):
    """QQ 群白名单自定义消息打卡任务（OneBot HTTP 优先 + 本机 QQ 窗口回退）。"""

    key = "qun_checkin"
    name = "群消息打卡"
    icon = "💬"
    phase = "P2"
    implemented = True
    needs_browser = False
    risk_note = (
        "仅向 qun_checkin_groups 白名单群发送自定义消息代替群打卡（默认空不打扰工作群）；"
        "优先 OneBot HTTP，未配置时调用本机 QQ 窗口发送。"
    )

    def __init__(
        self,
        *,
        quick_login_cls: Any = QuickLogin,
        http_post: Optional[Callable[..., Any]] = None,
        sleep_fn: Optional[Callable[[float], None]] = None,
        desktop_automator_factory: Any = WindowsQQAutomator,
        onebot_sender: Optional[Callable[..., Any]] = None,
        napcat_sign_sender: Optional[Callable[..., Any]] = None,
    ):
        self._quick_login_cls = quick_login_cls
        self._http_post = http_post
        self._sleep = sleep_fn or time.sleep
        self._desktop_automator_factory = desktop_automator_factory
        self._onebot_sender = onebot_sender or send_onebot_group_msg
        self._napcat_sign_sender = napcat_sign_sender or send_napcat_group_sign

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

        raw_groups = (
            ctx.overrides.get("qun_checkin_groups")
            if ctx.overrides.get("qun_checkin_groups") is not None
            else ctx.config.get("qun_checkin_groups")
        )
        whitelist, ignored_groups = normalize_group_whitelist(raw_groups)
        max_groups = resolve_max_groups(ctx.config, ctx.overrides)
        channel, onebot_url, onebot_token = resolve_qun_channel(
            ctx.config, ctx.overrides
        )
        napcat_sign = (
            bool(ctx.overrides.get("qun_checkin_napcat_sign"))
            if ctx.overrides.get("qun_checkin_napcat_sign") is not None
            else bool(ctx.config.get("qun_checkin_napcat_sign", True))
        )
        raw_msg = (
            ctx.overrides.get("qun_checkin_message")
            if ctx.overrides.get("qun_checkin_message") is not None
            else ctx.config.get("qun_checkin_message")
            or ctx.config.get("qun_checkin_text")
        )
        msg_text = render_qun_message(raw_msg)

        # 1. 拉取群列表（用于预览与群名称匹配；OneBot/Desktop 下拉取失败不阻塞已配置白名单）
        qun_cookies: list[dict] = []
        group_info: dict[str, Any] = {
            "ok": False,
            "total": 0,
            "create_count": 0,
            "manage_count": 0,
            "join_count": 0,
            "groups": [],
        }
        try:
            if channel == "onebot" and onebot_url and not get_cookie_value(ctx.cookies, "p_skey", "qun.qq.com"):
                try:
                    ob_groups = fetch_onebot_group_list(
                        onebot_url,
                        access_token=onebot_token,
                        timeout=5.0,
                    )
                    if ob_groups:
                        group_info = {
                            "ok": True,
                            "total": len(ob_groups),
                            "create_count": 0,
                            "manage_count": 0,
                            "join_count": len(ob_groups),
                            "groups": [
                                {
                                    "gc": str(g.get("group_id") or "").strip(),
                                    "gn": str(g.get("group_name") or g.get("group_id") or "").strip(),
                                    "role": "join",
                                }
                                for g in ob_groups
                                if str(g.get("group_id") or "").strip()
                            ],
                        }
                        ctx.log(f"已通过 OneBot 获取 QQ 群列表：共 {group_info['total']} 个群")
                except Exception:
                    pass
            if not group_info.get("ok"):
                qun_cookies = _ensure_qun_cookies(
                    ctx.uin,
                    ctx.cookies,
                    quick_login_cls=self._quick_login_cls,
                )
                group_info = fetch_group_list(
                    ctx.uin,
                    cookies=qun_cookies,
                    quick_login_cls=self._quick_login_cls,
                    http_post=self._http_post,
                )
                ctx.log(
                    f"已获取 QQ 群列表：共 {group_info['total']} 个群"
                    f"（创建 {group_info['create_count']} / 管理 {group_info['manage_count']} / 加入 {group_info['join_count']}）"
                )
        except Exception as exc:
            if not whitelist:
                return TaskResult(
                    task_key=self.key,
                    task_name=self.name,
                    status="skipped",
                    message=(
                        "未配置群消息白名单（为防打扰工作群，仅支持手动填写 qun_checkin_groups）；"
                        f"群列表获取未完成: {exc}"
                    ),
                    details={"ignored_groups": ignored_groups, "group_list_error": str(exc)},
                    duration_ms=elapsed_ms(t0),
                )
            if channel == "web":
                if ctx.dry_run:
                    return TaskResult(
                        task_key=self.key,
                        task_name=self.name,
                        status="skipped",
                        message=f"[Dry-Run] 无法获取 qun.qq.com 登录态，跳过群列表与打卡探测: {exc}",
                        details={"dry_run": True, "planned_groups": whitelist[:max_groups], "ignored_groups": ignored_groups},
                        duration_ms=elapsed_ms(t0),
                    )
                return TaskResult(
                    task_key=self.key,
                    task_name=self.name,
                    status="failed",
                    message=f"获取 qun.qq.com 登录态或群列表失败: {exc}",
                    details={"ignored_groups": ignored_groups},
                    duration_ms=elapsed_ms(t0),
                )
            ctx.log(f"群列表获取未完成（将直接按白名单群号执行 {channel} 发送）: {exc}")

        group_map = {g["gc"]: g for g in group_info.get("groups") or []}
        groups_preview = [
            {"gc": g["gc"], "gn": g["gn"], "role": g["role"]}
            for g in (group_info.get("groups") or [])[:30]
        ]

        # 2. 白名单为空 -> 安全跳过，并附带群列表供用户挑选配置
        if not whitelist:
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message=(
                    f"未配置群消息白名单（为防打扰工作群，请手动配置 qun_checkin_groups；"
                    f"当前共查到 {group_info['total']} 个群）"
                ),
                details={
                    "groups_total": group_info["total"],
                    "create_count": group_info["create_count"],
                    "manage_count": group_info["manage_count"],
                    "join_count": group_info["join_count"],
                    "groups_preview": groups_preview,
                    "ignored_groups": ignored_groups,
                },
                duration_ms=elapsed_ms(t0),
            )

        # 3. 过滤不在账号群列表内的无效群号与今日已完成群号
        not_in_groups = [gc for gc in whitelist if group_map and gc not in group_map]
        valid_targets = [gc for gc in whitelist if (not group_map) or (gc in group_map)]
        checked_today = set() if ctx.force else _get_checked_groups_today(ctx.store, ctx.uin)
        pending = [gc for gc in valid_targets if gc not in checked_today]
        if max_groups is not None:
            pending = pending[:max_groups]
        total_batches = (len(pending) + QUN_BATCH_SIZE - 1) // QUN_BATCH_SIZE if pending else 0

        if not valid_targets:
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message="配置的群消息白名单群号均不在当前账号的群列表中",
                details={
                    "groups_total": group_info["total"],
                    "not_in_groups": not_in_groups,
                    "ignored_groups": ignored_groups,
                },
                duration_ms=elapsed_ms(t0),
            )

        if not pending:
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message="白名单群今日均已发送打卡消息，跳过重复执行",
                details={
                    "groups_total": group_info["total"],
                    "checked_today": sorted(checked_today),
                    "not_in_groups": not_in_groups,
                    "ignored_groups": ignored_groups,
                },
                duration_ms=elapsed_ms(t0),
            )

        # 4. Dry-Run 预览（零发包、零触碰桌面窗口）
        channel_label = {
            "onebot": "NapCat 原生群打卡 + 自定义消息" if napcat_sign else "OneBot HTTP",
            "desktop": "本机 QQ 桌面窗口",
            "web": "QQ 网页群打卡",
        }.get(channel, channel)

        if ctx.dry_run:
            planned_preview = [
                {"gc": gc, "gn": (group_map.get(gc) or {}).get("gn", "")}
                for gc in pending
            ]
            batch_hint = (
                f"（共分 {total_batches} 批，每批 {QUN_BATCH_SIZE} 个防风控）"
                if len(pending) > QUN_BATCH_SIZE
                else ""
            )
            dry_msg = (
                f"[Dry-Run] 计划对 {len(pending)} 个白名单群{batch_hint}先执行 NapCat 原生群打卡，再发送「{msg_text}」"
                if (channel == "onebot" and napcat_sign)
                else f"[Dry-Run] 计划通过 {channel_label} 向 {len(pending)} 个白名单群{batch_hint}发送「{msg_text}」"
            )
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message=dry_msg,
                details={
                    "dry_run": True,
                    "channel": channel,
                    "message_text": msg_text,
                    "groups_total": group_info["total"],
                    "batch_size": QUN_BATCH_SIZE,
                    "total_batches": total_batches,
                    "planned_groups": planned_preview,
                    "not_in_groups": not_in_groups,
                    "ignored_groups": ignored_groups,
                },
                duration_ms=elapsed_ms(t0),
            )

        # 5. 显式保留传统 Web 群打卡通道（仅当 qun_checkin_mode="web" 时启用）
        if channel == "web":
            probe = probe_web_checkin_support(
                qun_cookies,
                pending[0],
                http_post=self._http_post,
            )
            if not probe.get("supported") and probe.get("retcode") == 2:
                ctx.log(f"纯 Web 群打卡受限：{probe.get('reason')}")
                return TaskResult(
                    task_key=self.key,
                    task_name=self.name,
                    status="failed",
                    message=(
                        f"已成功获取 {group_info['total']} 个群列表，但{WEB_QUN_CHECKIN_RESTRICTION}"
                    ),
                    details={
                        "channel": "web",
                        "groups_total": group_info["total"],
                        "groups_preview": groups_preview,
                        "planned_groups": pending,
                        "checked_groups": [],
                        "web_checkin_supported": False,
                        "restriction_reason": WEB_QUN_CHECKIN_RESTRICTION,
                        "probe": probe,
                        "not_in_groups": not_in_groups,
                        "ignored_groups": ignored_groups,
                    },
                    duration_ms=elapsed_ms(t0),
                )

        # 6. 正式执行发送（OneBot HTTP / 本机 QQ 桌面窗口 / Web）
        checked_ok: list[str] = []
        used_methods: list[str] = []
        sign_ok_count = 0
        msg_ok_count = 0
        errors: list[str] = []
        unavailable_aborted = False
        risk_aborted = False
        rate_limit_aborted = False
        consecutive_errors = 0
        automator = self._desktop_automator_factory() if channel == "desktop" else None

        if channel == "onebot" and not onebot_url:
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="failed",
                message="已指定 OneBot 通道但未配置 onebot_http_url",
                duration_ms=elapsed_ms(t0),
            )

        batches = [
            pending[i * QUN_BATCH_SIZE : (i + 1) * QUN_BATCH_SIZE]
            for i in range(total_batches)
        ]
        stop_all = False
        for batch_idx, batch in enumerate(batches):
            if ctx.is_cancelled() or stop_all:
                break
            if batch_idx > 0:
                cooldown = random.uniform(*QUN_BATCH_COOLDOWN_RANGE)
                ctx.log(
                    f"第 {batch_idx}/{total_batches} 批已完成，防风控休眠 {cooldown:.1f} 秒后继续第 {batch_idx + 1}/{total_batches} 批..."
                )
                if not _sleep_cancellable(self._sleep, cooldown, ctx):
                    ctx.log("收到停止信号，提前结束群消息打卡任务")
                    break

            for in_batch_idx, gc in enumerate(batch):
                if ctx.is_cancelled():
                    ctx.log("收到停止信号，提前结束群消息打卡任务")
                    stop_all = True
                    break
                if in_batch_idx > 0:
                    if not _sleep_cancellable(
                        self._sleep, random.uniform(*QUN_INTRA_BATCH_DELAY_RANGE), ctx
                    ):
                        ctx.log("收到停止信号，提前结束群消息打卡任务")
                        stop_all = True
                        break

                gname = (group_map.get(gc) or {}).get("gn") or f"群***{gc[-3:]}"
                try:
                    if channel == "onebot":
                        if napcat_sign:
                            try:
                                self._napcat_sign_sender(
                                    onebot_url,
                                    gc,
                                    access_token=onebot_token,
                                )
                                sign_ok_count += 1
                                used_methods.append("napcat_group_sign")
                                ctx.log(f"{gname} NapCat 原生群打卡成功")
                            except Exception as sign_exc:
                                ctx.log(
                                    f"{gname} NapCat 原生打卡暂不可用，继续发送自定义消息: {sign_exc}"
                                )
                        self._onebot_sender(
                            onebot_url,
                            gc,
                            msg_text,
                            access_token=onebot_token,
                            http_post=self._http_post,
                        )
                        msg_ok_count += 1
                        used_methods.append("onebot_group_msg")
                    elif channel == "desktop":
                        assert automator is not None
                        automator.send_group_message(
                            gc,
                            msg_text,
                            cancel_event=ctx.cancel_event,
                        )
                    else:
                        res = publish_qun_checkin(
                            qun_cookies,
                            gc,
                            text=msg_text,
                            http_post=self._http_post,
                        )
                        if not res.get("ok"):
                            raise DesktopQQError(res.get("msg") or "打卡失败")
                except DesktopQQRiskError as exc:
                    risk_aborted = True
                    err_msg = f"{gname}: {exc}"
                    errors.append(err_msg)
                    ctx.log(err_msg)
                    stop_all = True
                    break
                except DesktopQQUnavailableError as exc:
                    unavailable_aborted = True
                    err_msg = f"{gname}: {exc}"
                    errors.append(err_msg)
                    ctx.log(err_msg)
                    stop_all = True
                    break
                except Exception as exc:
                    consecutive_errors += 1
                    err_msg = f"{gname}: {exc}"
                    errors.append(err_msg)
                    ctx.log(err_msg)
                    if total_batches > 1 and consecutive_errors >= 5:
                        rate_limit_aborted = True
                        ctx.log("连续 5 个群发送失败，为避免触发风控已提前终止后续批次")
                        stop_all = True
                        break
                    continue

                consecutive_errors = 0
                checked_ok.append(gc)
                _record_checked_groups(ctx.store, ctx.uin, [gc])
                batch_tag = f"[第 {batch_idx + 1}/{total_batches} 批] " if total_batches > 1 else ""
                ctx.log(
                    f"群消息打卡成功 {batch_tag}({len(checked_ok)}/{len(pending)}) [{channel_label}]: {gname}"
                )

        details = {
            "channel": channel,
            "methods": used_methods,
            "sign_ok_count": sign_ok_count,
            "msg_ok_count": msg_ok_count,
            "message_text": msg_text,
            "groups_total": group_info["total"],
            "batch_size": QUN_BATCH_SIZE,
            "total_batches": total_batches,
            "checked_groups": checked_ok,
            "checked_count": len(checked_ok),
            "unavailable_aborted": unavailable_aborted,
            "risk_aborted": risk_aborted,
            "rate_limit_aborted": rate_limit_aborted,
            "not_in_groups": not_in_groups,
            "ignored_groups": ignored_groups,
            "errors": errors,
        }

        batch_note = f"（分 {total_batches} 批防风控）" if total_batches > 1 else ""
        if checked_ok:
            if channel == "onebot" and sign_ok_count > 0 and msg_ok_count > 0:
                ok_msg = (
                    f"已完成 {len(checked_ok)}/{len(pending)} 个白名单群{batch_note}"
                    f"（NapCat 原生打卡 {sign_ok_count} 个 + 发送「{msg_text}」 {msg_ok_count} 个）"
                )
            else:
                ok_msg = f"已通过 {channel_label} 向 {len(checked_ok)}/{len(pending)} 个白名单群{batch_note}发送「{msg_text}」"
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="success",
                message=ok_msg,
                details=details,
                duration_ms=elapsed_ms(t0),
            )

        fail_msg = (
            f"NapCat 原生打卡成功 {sign_ok_count}/{len(pending)} 个群，但发送「{msg_text}」失败: {errors[0] if errors else '未知错误'}"
            if sign_ok_count > 0
            else f"群消息打卡未成功: {errors[0] if errors else '未发送任何消息'}"
        )
        return TaskResult(
            task_key=self.key,
            task_name=self.name,
            status="failed",
            message=fail_msg,
            details=details,
            duration_ms=elapsed_ms(t0),
        )
