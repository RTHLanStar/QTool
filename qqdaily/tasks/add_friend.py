"""官方 QQ 机器人自动筛选加删 / 白名单加好友任务模块（P2，严格防风控模式）。

核心安全红线：
  1. 严禁自动抓取随机陌生人或群成员列表；仅支持：
     - 从内置已核验官方/公开 QQ 机器人名单 OFFICIAL_QQ_BOTS 中自动筛选；或
     - 用户在 config["add_friend_whitelist"] 中显式填写的白名单 QQ 号。
  2. 单日申请上限硬性封顶为 min(3, int(add_friend_max_count))（默认 1，最高不超过 3）。
  3. 添加后自动删除（add_friend_auto_delete_bot=True）启用双重安全断言：
     - 仅允许删除 is_official_bot_uin(target) == True 的官方 QQ 机器人；
     - 且仅允许删除在本次执行中刚新添加成功的机器人（绝不误删用户原有好友或原有机器人）。
  4. 遇到腾讯验证码、滑块、安全校验或桌面 QQ 无障碍未开启时立即中止，绝不绕过或盲发键鼠。
  5. 仅在确认添加成功时写入当日已处理记录，避免失败毒化当日状态。
"""

from __future__ import annotations

import random
import re
import time
from contextlib import nullcontext
from datetime import datetime
from typing import Any, Callable, Iterable, Optional

import requests

from ..auth import UA, cookie_header, g_tk, get_cookie_value
from ..desktop_qq import (
    DesktopQQError,
    DesktopQQRiskError,
    DesktopQQUnavailableError,
    WindowsQQAutomator,
    delete_napcat_friend,
)
from ..store import today_str
from .base import BaseTask, TaskContext, TaskResult, elapsed_ms, parse_qzone_callback

FRIEND_LIST_URL = (
    "https://user.qzone.qq.com/proxy/domain/r.qzone.qq.com"
    "/cgi-bin/tfriend/friend_show_qqfriends.cgi"
)
AUTH_FRIEND_URL = (
    "https://user.qzone.qq.com/proxy/domain/w.qzone.qq.com"
    "/cgi-bin/tfriend/friend_authfriend.cgi"
)
ADD_FRIEND_URL = (
    "https://user.qzone.qq.com/proxy/domain/w.qzone.qq.com"
    "/cgi-bin/tfriend/friend_addfriend.cgi"
)
DELETE_FRIEND_URL = (
    "https://user.qzone.qq.com/proxy/domain/w.qzone.qq.com"
    "/cgi-bin/tfriend/friend_delete_qqfriend.cgi"
)
ADDFRIEND_PAGE_URL = (
    "https://user.qzone.qq.com/proxy/domain/qzs.qq.com"
    "/qzone/v6/friend_manage/addfriend/index.html"
)

MAX_DAILY_LIMIT = 3
DEFAULT_VERIFY_MSG = "日常互加验证"
_QQ_UIN_RE = re.compile(r"^[1-9]\d{4,14}$")

WEB_ADD_FRIEND_LIMITED = (
    "实测说明：腾讯网页端 friend_addfriend.cgi 对 QQ 机器人等目标常返回 "
    "code=-99997/subcode=-5011（服务器繁忙/网页策略拦截），默认建议走本机 QQ 桌面窗口添加后自动删除。"
)

# 已只读核验存在的腾讯官方 / QQ 开放平台公开机器人池（绝不含个人账号）
OFFICIAL_QQ_BOTS: tuple[tuple[str, str], ...] = (
    ("66600000", "小Q"),
    ("2854203313", "小呱呱"),
    ("3889009441", "元梦星妹"),
    ("3889006679", "Hikari丨光"),
    ("3889011141", "Saya丨咲弥"),
    ("3889862358", "AuroraBot"),
    ("2854196310", "Q群管家"),
    ("2854196306", "小冰"),
    ("2854196316", "和平精英小助手"),
    ("2854196320", "QQ官方机器人"),
    ("2854196321", "腾讯文档机器人"),
    ("2854196326", "PushBot"),
)
OFFICIAL_QQ_BOT_NAMES: dict[str, str] = dict(OFFICIAL_QQ_BOTS)
RECOMMENDED_QQ_BOTS: tuple[tuple[str, str], ...] = OFFICIAL_QQ_BOTS


def is_official_bot_uin(uin: str) -> bool:
    """判断是否为腾讯官方/QQ 开放平台常见机器人号段，仅用于日志与统计标识。"""
    s = str(uin or "").strip()
    if not _QQ_UIN_RE.match(s):
        return False
    if s == "66600000":
        return True
    try:
        num = int(s)
    except ValueError:
        return False
    return (2854196300 <= num <= 2854216399) or (3889000000 <= num <= 3889999999)


def _target_label(target_uin: str) -> str:
    return "QQ 机器人" if is_official_bot_uin(target_uin) else "白名单账号"


def _validate_target_uin(
    ctx: TaskContext,
    target_uin: str,
    allowed_whitelist: set[str],
) -> str:
    target = str(target_uin or "").strip()
    if not _QQ_UIN_RE.match(target):
        raise ValueError(f"非法目标 QQ 号: {target!r}")
    if target == str(ctx.uin).strip():
        raise ValueError("禁止向当前主号自身发送好友申请")
    if target not in allowed_whitelist:
        raise ValueError(f"安全拦截：目标 {target} 不在用户显式配置的白名单中")
    return target


def _raise_if_risk_or_auth_error(
    code: Any,
    subcode: Any,
    msg: str,
    *,
    action_label: str,
) -> None:
    lower_msg = msg.lower()
    if code in (-3000, -4001):
        raise RuntimeError(f"QQ 空间登录态已失效（code={code}）: {msg or '请重新登录'}")
    if (code == -99997 and subcode == -87996) or code in (-3001, -3002):
        raise FriendRiskControlError(
            f"触发腾讯图形/安全验证码（code={code}, subcode={subcode}）: "
            f"{msg or '需人工输入验证码'}，已中止{action_label}"
        )
    if code == -99997 and subcode == -5011:
        raise FriendRiskControlError(
            f"腾讯网页端接口受策略/频控拦截（code={code}, subcode={subcode}）: "
            f"{msg or '服务器繁忙'}，{WEB_ADD_FRIEND_LIMITED}"
        )
    if any(
        kw in lower_msg or kw in msg
        for kw in ("验证码", "verify", "captcha", "vcode", "频繁", "限制", "安全")
    ):
        raise FriendRiskControlError(
            f"触发腾讯安全校验或频率限制（code={code}, subcode={subcode}）: "
            f"{msg or '需人工验证'}，已中止{action_label}"
        )


class FriendRiskControlError(RuntimeError):
    """触发腾讯安全验证、验证码或接口风控限制时抛出，用于立即中止后续发送。"""


def normalize_whitelist(
    raw_whitelist: Any,
    *,
    self_uin: str = "",
) -> tuple[list[str], list[str]]:
    """规范化用户手动配置的白名单小号列表，返回 (有效小号列表, 被忽略条目)。"""
    items: list[str] = []
    if isinstance(raw_whitelist, str):
        items = [part for part in re.split(r"[\s,;，；]+", raw_whitelist) if part]
    elif isinstance(raw_whitelist, (list, tuple, set)):
        items = [str(part).strip() for part in raw_whitelist if part is not None]
    else:
        return [], []

    self_norm = str(self_uin or "").strip()
    valid: list[str] = []
    ignored: list[str] = []
    seen: set[str] = set()

    for raw in items:
        s = raw.strip()
        if not s:
            continue
        if not _QQ_UIN_RE.match(s):
            ignored.append(s)
            continue
        if self_norm and s == self_norm:
            ignored.append(s)
            continue
        if s not in seen:
            seen.add(s)
            valid.append(s)
    return valid, ignored


def resolve_daily_limit(
    config: Optional[dict[str, Any]],
    overrides: Optional[dict[str, Any]] = None,
) -> int:
    """解析单日加好友上限，硬性限制在 [1, 3] 范围内。"""
    raw = None
    if isinstance(overrides, dict) and overrides.get("add_friend_max_count") is not None:
        raw = overrides.get("add_friend_max_count")
    elif isinstance(config, dict) and config.get("add_friend_max_count") is not None:
        raw = config.get("add_friend_max_count")
    else:
        raw = 1

    try:
        parsed = int(raw)
    except (TypeError, ValueError):
        parsed = 1
    if parsed < 1:
        parsed = 1
    return min(MAX_DAILY_LIMIT, parsed)


# ------------------------------------------------------------------ store helpers
def _get_added_friends_today(store: Any, uin: str) -> set[str]:
    if store is None:
        return set()

    dedicated = getattr(store, "get_added_friends_today", None)
    if callable(dedicated):
        return {str(x) for x in (dedicated(uin) or []) if x}

    get_acc = getattr(store, "get_account_state", None)
    if callable(get_acc):
        acc = get_acc(uin) or {}
        day = today_str()
        rec = (acc.get("add_friend") or {}).get(day)
        if isinstance(rec, list):
            return {str(x) for x in rec if x}
        if isinstance(rec, dict):
            return {str(x) for x in (rec.get("uins") or []) if x}
    return set()


def _record_added_friends(
    store: Any,
    uin: str,
    target_uins: Iterable[str],
) -> None:
    targets = [str(x).strip() for x in target_uins if str(x).strip()]
    if store is None or not targets:
        return

    dedicated = getattr(store, "record_added_friends", None)
    if callable(dedicated):
        dedicated(uin, targets)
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
            af_map = acc.setdefault("add_friend", {})
            existing_rec = af_map.get(day)
            existing_list: list[str]
            if isinstance(existing_rec, list):
                existing_list = [str(x) for x in existing_rec]
            elif isinstance(existing_rec, dict):
                existing_list = [str(x) for x in (existing_rec.get("uins") or [])]
            else:
                existing_list = []

            seen = set(existing_list)
            for item in targets:
                if item not in seen:
                    existing_list.append(item)
                    seen.add(item)

            af_map[day] = {
                "uins": existing_list,
                "count": len(existing_list),
                "updated_at": datetime.now().isoformat(timespec="seconds"),
            }
            save_unlocked(state)


# ------------------------------------------------------------------ Qzone helpers
def fetch_existing_friend_uins(
    uin: str,
    cookies: list[dict],
    *,
    timeout: float = 15.0,
) -> Optional[set[str]]:
    """只读拉取当前 QQ 好友列表 UIN 集合，用于自动跳过已是好友的小号。"""
    p_skey = get_cookie_value(cookies, "p_skey", "qzone.qq.com")
    if not p_skey:
        return None

    gtk = g_tk(p_skey)
    headers = {
        "Cookie": cookie_header(cookies, "qzone.qq.com"),
        "User-Agent": UA,
        "Referer": f"https://user.qzone.qq.com/{uin}",
    }
    try:
        resp = requests.get(
            FRIEND_LIST_URL,
            params={
                "uin": str(uin),
                "follow_flag": "0",
                "groupface_flag": "0",
                "fupdate": "1",
                "g_tk": str(gtk),
            },
            headers=headers,
            timeout=timeout,
        )
    except requests.RequestException:
        return None

    if resp.status_code != 200:
        return None

    parsed = parse_qzone_callback(resp.text)
    if not parsed or parsed.get("code") != 0:
        return None

    items = (parsed.get("data") or {}).get("items") or []
    result: set[str] = set()
    for item in items:
        if isinstance(item, dict) and item.get("uin") is not None:
            result.add(str(item["uin"]).strip())
    return result


def check_friend_auth(
    ctx: TaskContext,
    target_uin: str,
    *,
    allowed_whitelist: set[str],
    from_source: int = 4,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """只读校验目标 QQ 加好友认证方式（friend_authfriend.cgi）。"""
    target = _validate_target_uin(ctx, target_uin, allowed_whitelist)
    p_skey = get_cookie_value(ctx.cookies, "p_skey", "qzone.qq.com")
    if not p_skey:
        raise RuntimeError("未获取到 qzone.qq.com 域的 p_skey，无法查询好友认证状态")

    gtk = g_tk(p_skey)
    qz_ref = f"{ADDFRIEND_PAGE_URL}?ouin={target}&from_source={from_source}"
    headers = {
        "Cookie": cookie_header(ctx.cookies, "qzone.qq.com"),
        "User-Agent": UA,
        # 注意：w.qzone 网关对带 query 参数的 Referer 可能返回 HTTP 501，保持无 query 主页路径
        "Referer": ADDFRIEND_PAGE_URL,
        "Origin": "https://user.qzone.qq.com",
        "Content-Type": "application/x-www-form-urlencoded",
    }
    data = {
        "sid": "0",
        "ouin": target,
        "from_source": str(from_source),
        "uin": str(ctx.uin),
        "fupdate": "1",
        "qzreferrer": qz_ref,
    }

    try:
        resp = requests.post(
            AUTH_FRIEND_URL,
            params={"g_tk": str(gtk)},
            data=data,
            headers=headers,
            timeout=timeout,
        )
    except requests.RequestException as exc:
        raise RuntimeError(f"查询好友认证状态网络异常: {exc}") from exc

    if resp.status_code in (403, 500):
        raise FriendRiskControlError(
            f"QQ 空间好友认证接口受风控或策略限制（HTTP {resp.status_code}），"
            "已中止发送，建议在手机 QQ 客户端手动添加"
        )
    if resp.status_code != 200:
        raise RuntimeError(f"查询好友认证状态返回 HTTP {resp.status_code}")

    parsed = parse_qzone_callback(resp.text)
    if not parsed:
        raise RuntimeError("好友认证状态接口返回非预期格式，无法解析结果")

    code = parsed.get("code")
    subcode = parsed.get("subcode")
    msg = str(parsed.get("message") or parsed.get("msg") or "").strip()

    if code == -99997 and subcode == -89851:
        return {
            "status": "already_friend",
            "target_uin": target,
            "state": None,
            "code": code,
            "subcode": subcode,
            "message": msg or "已是好友",
        }

    _raise_if_risk_or_auth_error(code, subcode, msg, action_label="前置认证校验")

    if code != 0:
        raise RuntimeError(f"查询好友认证状态失败（code={code}, subcode={subcode}）: {msg or '未知错误'}")

    raw_state = (parsed.get("data") or {}).get("state")
    try:
        state_val: Optional[int] = int(raw_state) if raw_state is not None else None
    except (TypeError, ValueError):
        state_val = None

    if state_val == 0:
        auth_status = "direct"
    elif state_val == 1:
        auth_status = "verify"
    elif state_val == 2:
        auth_status = "forbid"
    elif state_val in (3, 4):
        auth_status = "qa"
    else:
        auth_status = "unknown"

    return {
        "status": auth_status,
        "target_uin": target,
        "state": state_val,
        "code": 0,
        "subcode": subcode,
        "question": (parsed.get("data") or {}).get("question"),
        "message": msg or auth_status,
    }


def send_friend_request(
    ctx: TaskContext,
    target_uin: str,
    *,
    allowed_whitelist: set[str],
    verify_msg: str = DEFAULT_VERIFY_MSG,
    group_id: int = 0,
    from_source: int = 4,
    auth_state: Optional[int] = None,
    timeout: float = 20.0,
) -> dict[str, Any]:
    """向白名单内的本人小号或公开 QQ 机器人发送好友申请（多层安全断言防误发）。"""
    target = _validate_target_uin(ctx, target_uin, allowed_whitelist)

    p_skey = get_cookie_value(ctx.cookies, "p_skey", "qzone.qq.com")
    if not p_skey:
        raise RuntimeError("未获取到 qzone.qq.com 域的 p_skey，无法发送好友申请")

    gtk = g_tk(p_skey)
    qz_ref = f"{ADDFRIEND_PAGE_URL}?ouin={target}&from_source={from_source}"
    headers = {
        "Cookie": cookie_header(ctx.cookies, "qzone.qq.com"),
        "User-Agent": UA,
        "Referer": ADDFRIEND_PAGE_URL,
        "Origin": "https://user.qzone.qq.com",
        "Content-Type": "application/x-www-form-urlencoded",
    }
    data: dict[str, str] = {
        "sid": "0",
        "ouin": target,
        "from_source": str(from_source),
        "uin": str(ctx.uin),
        "fupdate": "1",
        "rd": f"{random.random():.16f}",
        "flag": "0",
        "groupId": str(group_id),
        "im": "0",
        "from": "9",
        "qzreferrer": qz_ref,
    }
    if auth_state != 0:
        data["strmsg"] = str(verify_msg or DEFAULT_VERIFY_MSG)[:45]

    try:
        resp = requests.post(
            ADD_FRIEND_URL,
            params={"g_tk": str(gtk)},
            data=data,
            headers=headers,
            timeout=timeout,
        )
    except requests.RequestException as exc:
        raise RuntimeError(f"发送好友申请网络异常: {exc}") from exc

    if resp.status_code in (403, 500):
        raise FriendRiskControlError(
            f"QQ 空间网页端加好友接口受风控或策略限制（HTTP {resp.status_code}），"
            f"已中止发送，{WEB_ADD_FRIEND_LIMITED}"
        )
    if resp.status_code != 200:
        raise RuntimeError(f"加好友接口返回 HTTP {resp.status_code}")

    parsed = parse_qzone_callback(resp.text)
    if not parsed:
        raise RuntimeError("加好友接口返回非预期格式，无法解析结果")

    code = parsed.get("code")
    subcode = parsed.get("subcode")
    msg = str(parsed.get("message") or parsed.get("msg") or "").strip()
    lower_msg = msg.lower()

    if code == 0:
        return {
            "status": "sent",
            "target_uin": target,
            "code": 0,
            "subcode": subcode,
            "is_bot": is_official_bot_uin(target),
            "message": msg or "已发送",
        }

    if (
        (code == -99997 and subcode == -89851)
        or "已是好友" in msg
        or "already" in lower_msg
    ):
        return {
            "status": "already_friend",
            "target_uin": target,
            "code": code,
            "subcode": subcode,
            "message": msg or "已是好友",
        }

    _raise_if_risk_or_auth_error(code, subcode, msg, action_label="后续发送")

    raise RuntimeError(
        f"加好友请求被拒绝（code={code}, subcode={subcode}）: {msg or '未知错误'}"
    )


def select_official_bot_candidates(
    existing_friends: Optional[set[str]] = None,
    sent_today: Optional[set[str]] = None,
    *,
    limit: Optional[int] = None,
    custom_whitelist: Optional[Iterable[str]] = None,
    self_uin: str = "",
) -> list[str]:
    """筛选尚未添加且今日未处理过的官方 QQ 机器人候选名单（优先自定义白名单）。"""
    existing = existing_friends or set()
    done = sent_today or set()
    self_norm = str(self_uin or "").strip()

    if custom_whitelist:
        pool = [str(x).strip() for x in custom_whitelist if str(x).strip()]
    else:
        pool = [bot_uin for bot_uin, _ in OFFICIAL_QQ_BOTS]

    selected: list[str] = []
    seen: set[str] = set()
    for target in pool:
        if not _QQ_UIN_RE.match(target) or target == self_norm or target in seen:
            continue
        seen.add(target)
        if target in existing or target in done:
            continue
        selected.append(target)
        if limit is not None and len(selected) >= max(0, limit):
            break
    return selected


def delete_bot_friend_http(
    ctx: TaskContext,
    target_uin: str,
    *,
    newly_added_bots: set[str],
    timeout: float = 15.0,
) -> dict[str, Any]:
    """通过 Qzone 官方 friend_delete_qqfriend.cgi 删除本次新添加的官方 QQ 机器人。

    双重安全红线断言：
      1. 目标必须是官方机器人号段（严禁删除任何真人好友）；
      2. 目标必须存在于 newly_added_bots 集合中（严禁删除原有老好友/老机器人）。
    """
    target = str(target_uin or "").strip()
    if not _QQ_UIN_RE.match(target):
        raise ValueError(f"非法目标 QQ 号: {target!r}")
    if not is_official_bot_uin(target):
        raise ValueError(f"安全拦截：目标 {target} 不是官方 QQ 机器人，禁止自动删除")
    if target not in newly_added_bots:
        raise ValueError(
            f"安全拦截：目标 {target} 非本次执行新添加的机器人，禁止删除原有好友"
        )

    p_skey = get_cookie_value(ctx.cookies, "p_skey", "qzone.qq.com")
    if not p_skey:
        raise RuntimeError("未获取到 qzone.qq.com 域的 p_skey，无法执行删除好友")

    gtk = g_tk(p_skey)
    headers = {
        "Cookie": cookie_header(ctx.cookies, "qzone.qq.com"),
        "User-Agent": UA,
        "Referer": f"https://user.qzone.qq.com/{ctx.uin}",
        "Origin": "https://user.qzone.qq.com",
        "Content-Type": "application/x-www-form-urlencoded",
    }
    data = {
        "fupdate": "1",
        "uin": str(ctx.uin),
        "num": "1",
        "fuin": target,
    }

    try:
        resp = requests.post(
            DELETE_FRIEND_URL,
            params={"g_tk": str(gtk)},
            data=data,
            headers=headers,
            timeout=timeout,
        )
    except requests.RequestException as exc:
        raise RuntimeError(f"删除机器人好友网络异常: {exc}") from exc

    if resp.status_code != 200:
        raise RuntimeError(f"删除好友接口返回 HTTP {resp.status_code}")

    parsed = parse_qzone_callback(resp.text)
    if not parsed:
        raise RuntimeError("删除好友接口返回非预期格式")

    code = parsed.get("code")
    msg = str(parsed.get("message") or parsed.get("msg") or "").strip()
    fail_uins = {
        str(x).strip() for x in ((parsed.get("data") or {}).get("fail_uins") or [])
    }

    if code == 0 and target not in fail_uins:
        return {"status": "deleted", "target_uin": target, "code": 0, "message": msg or "已删除"}

    raise RuntimeError(f"删除机器人好友失败（code={code}）: {msg or '系统繁忙或被 fail_uins 拦截'}")


def delete_bot_friend_napcat(
    ctx: TaskContext,
    target_uin: str,
    *,
    newly_added_bots: set[str],
    onebot_url: str,
    access_token: str = "",
    napcat_deleter: Callable[..., dict[str, Any]] = delete_napcat_friend,
) -> dict[str, Any]:
    """通过 NapCat 原生接口 /delete_friend 自动删除本次新添加的官方 QQ 机器人。

    安全红线与 HTTP 删除完全一致：必须同时满足「属于官方机器人号段」与「在 newly_added_bots 中」。
    """
    target = str(target_uin or "").strip()
    if not _QQ_UIN_RE.match(target):
        raise ValueError(f"非法目标 QQ 号: {target!r}")
    if target == str(ctx.uin).strip():
        raise ValueError("禁止删除当前主号自身")
    if not is_official_bot_uin(target):
        raise ValueError(f"安全拦截：目标 {target} 不是官方 QQ 机器人，禁止自动删除")
    if target not in newly_added_bots:
        raise ValueError(
            f"安全拦截：目标 {target} 非本次执行新添加的机器人，禁止删除原有好友"
        )
    res = napcat_deleter(onebot_url, target, access_token=access_token)
    return {"status": "deleted", "channel": "napcat", "target_uin": target, "retcode": res.get("retcode", 0)}


# ------------------------------------------------------------------ Task class
class AddFriendTask(BaseTask):
    """官方 QQ 机器人自动筛选加删 / 白名单防风控加好友任务。"""

    key = "add_friend"
    name = "官方机器人加删"
    icon = "👥"
    phase = "P2"
    implemented = True
    needs_browser = False
    risk_note = (
        "支持自动从官方 QQ 机器人名单中筛选尚未添加的机器人，通过本机 QQ 窗口添加后自动删除"
        "（仅删除本次新增官方机器人，绝不触碰真人好友，单日硬封顶 3 个）。"
    )

    def __init__(
        self,
        *,
        desktop_automator_factory: Any = WindowsQQAutomator,
        sleep_fn: Optional[Callable[[float], None]] = None,
        napcat_deleter: Callable[..., dict[str, Any]] = delete_napcat_friend,
    ):
        self._desktop_automator_factory = desktop_automator_factory
        self._sleep = sleep_fn or time.sleep
        self._napcat_deleter = napcat_deleter

    def _resolve_bool(self, ctx: TaskContext, key: str, default: bool) -> bool:
        if key in ctx.overrides and ctx.overrides.get(key) is not None:
            return bool(ctx.overrides.get(key))
        if key in ctx.config and ctx.config.get(key) is not None:
            return bool(ctx.config.get(key))
        return default

    def _resolve_channel(self, ctx: TaskContext) -> str:
        raw = (
            ctx.overrides.get("add_friend_channel")
            if ctx.overrides.get("add_friend_channel") is not None
            else ctx.config.get("add_friend_channel") or "desktop"
        )
        ch = str(raw).strip().lower()
        return ch if ch in ("desktop", "web") else "desktop"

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

        raw_whitelist = (
            ctx.overrides.get("add_friend_whitelist")
            if ctx.overrides.get("add_friend_whitelist") is not None
            else ctx.config.get("add_friend_whitelist", [])
        )
        whitelist, ignored = normalize_whitelist(raw_whitelist, self_uin=ctx.uin)
        use_official_bots = self._resolve_bool(ctx, "add_friend_use_official_bots", True)
        auto_delete_bot = self._resolve_bool(ctx, "add_friend_auto_delete_bot", True)
        channel = self._resolve_channel(ctx)

        if not whitelist and not use_official_bots:
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message="未配置加好友白名单（为防风控，仅支持手动填写本人小号或开启官方 QQ 机器人自动筛选）",
                details={"whitelist_count": 0, "bot_targets": [], "ignored": ignored},
                duration_ms=elapsed_ms(t0),
            )

        pool_source = "whitelist" if whitelist else "official_bots"
        candidate_pool = (
            whitelist
            if whitelist
            else [bot_uin for bot_uin, _ in OFFICIAL_QQ_BOTS if bot_uin != str(ctx.uin).strip()]
        )
        bot_targets = [u for u in candidate_pool if is_official_bot_uin(u)]

        max_count = resolve_daily_limit(ctx.config, ctx.overrides)
        raw_verify_msg = None
        for msg_key in ("add_friend_verify_msg", "add_friend_message"):
            if ctx.overrides.get(msg_key) is not None:
                raw_verify_msg = ctx.overrides.get(msg_key)
                break
        if raw_verify_msg is None:
            for msg_key in ("add_friend_verify_msg", "add_friend_message"):
                if ctx.config.get(msg_key) is not None:
                    raw_verify_msg = ctx.config.get(msg_key)
                    break
        verify_msg = str(raw_verify_msg or "").strip() or DEFAULT_VERIFY_MSG

        sent_today = set() if ctx.force else _get_added_friends_today(ctx.store, ctx.uin)
        remaining_quota = max(0, max_count - len(sent_today))
        if not ctx.force and remaining_quota <= 0:
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message=f"今日加好友/机器人已达单日上限（{len(sent_today)}/{max_count}），跳过执行",
                details={
                    "sent_today": sorted(sent_today),
                    "max_count": max_count,
                    "whitelist_count": len(candidate_pool),
                    "bot_targets": bot_targets,
                    "pool_source": pool_source,
                },
                duration_ms=elapsed_ms(t0),
            )

        pending = [u for u in candidate_pool if u not in sent_today]
        if not pending:
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message="候选账号/官方机器人今日均已处理，跳过重复操作",
                details={
                    "sent_today": sorted(sent_today),
                    "max_count": max_count,
                    "whitelist_count": len(candidate_pool),
                    "bot_targets": bot_targets,
                    "pool_source": pool_source,
                },
                duration_ms=elapsed_ms(t0),
            )

        quota = max_count if ctx.force else remaining_quota

        if ctx.dry_run:
            candidates = pending[:quota]
            names_preview = [
                f"{u}({OFFICIAL_QQ_BOT_NAMES[u]})" if u in OFFICIAL_QQ_BOT_NAMES else u
                for u in candidates
            ]
            del_note = "（添加后自动删除）" if auto_delete_bot else ""
            ch_label = "本机 QQ 窗口" if channel == "desktop" else "Qzone Web"
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message=(
                    f"[Dry-Run] 将通过 {ch_label} 处理 {len(candidates)} 个候选"
                    f"{del_note}（单日上限 {max_count}）: {', '.join(names_preview)}"
                ),
                details={
                    "candidates": candidates,
                    "channel": channel,
                    "pool_source": pool_source,
                    "auto_delete_bot": auto_delete_bot,
                    "max_count": max_count,
                    "whitelist_count": len(candidate_pool),
                    "bot_targets": bot_targets,
                    "verify_msg": verify_msg,
                    "ignored": ignored,
                },
                duration_ms=elapsed_ms(t0),
            )

        if not get_cookie_value(ctx.cookies, "p_skey", "qzone.qq.com"):
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="failed",
                message="未获取到 qzone.qq.com 域的 p_skey，无法核验现有好友与删除机器人",
                duration_ms=elapsed_ms(t0),
            )

        # 先按现有好友列表过滤已是好友的目标（并保存初始快照防止误删老好友）
        existing_friends = fetch_existing_friend_uins(ctx.uin, ctx.cookies)
        pre_existing_friends: set[str] = set(existing_friends) if existing_friends is not None else set()
        already_friends: list[str] = []
        eligible: list[str] = []
        for target in pending:
            if existing_friends is not None and target in existing_friends:
                already_friends.append(target)
                ctx.log(f"{_target_label(target)} {target} 已是好友，自动跳过")
            else:
                eligible.append(target)

        to_send = eligible[:quota]

        if not to_send:
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message=f"候选账号/官方机器人均已是好友（{len(already_friends)} 个），无需重复添加",
                details={
                    "already_friends": already_friends,
                    "max_count": max_count,
                    "whitelist_count": len(candidate_pool),
                    "bot_targets": bot_targets,
                    "pool_source": pool_source,
                },
                duration_ms=elapsed_ms(t0),
            )

        try:
            delay_min = max(0.0, float(ctx.config.get("add_friend_delay_min", 3.0)))
        except (TypeError, ValueError):
            delay_min = 3.0
        try:
            delay_max = max(delay_min, float(ctx.config.get("add_friend_delay_max", 6.0)))
        except (TypeError, ValueError):
            delay_max = max(delay_min, 6.0)

        allowed_set = set(candidate_pool)
        sent: list[str] = []
        newly_added_bots: set[str] = set()
        deleted_bots: list[str] = []
        delete_errors: list[str] = []
        errors: list[str] = []
        risk_aborted = False
        unavailable_aborted = False

        automator = self._desktop_automator_factory() if channel == "desktop" else None

        for idx, target in enumerate(to_send):
            if ctx.is_cancelled():
                ctx.log("收到停止信号，提前结束加好友任务")
                break
            if idx > 0 and delay_max > 0:
                self._sleep(random.uniform(delay_min, delay_max))

            label = _target_label(target)
            try:
                if channel == "desktop":
                    assert automator is not None
                    res = automator.add_bot_friend(
                        target,
                        verify_msg=verify_msg,
                        cancel_event=ctx.cancel_event,
                    )
                else:
                    auth_res = check_friend_auth(ctx, target, allowed_whitelist=allowed_set)
                    auth_status = auth_res.get("status")
                    if auth_status == "already_friend":
                        already_friends.append(target)
                        ctx.log(f"{label} {target} 已是好友（前置校验已确认）")
                        continue
                    if auth_status == "forbid":
                        reason = "对方设置拒绝被添加为好友（state=2）"
                        errors.append(f"{target}: {reason}")
                        ctx.log(f"{label} {target} {reason}，跳过")
                        continue
                    if auth_status == "qa":
                        reason = "对方设置了验证问题（state>=3），无法自动回答"
                        errors.append(f"{target}: {reason}")
                        ctx.log(f"{label} {target} {reason}，跳过")
                        continue
                    res = send_friend_request(
                        ctx,
                        target,
                        allowed_whitelist=allowed_set,
                        verify_msg=verify_msg,
                        auth_state=auth_res.get("state"),
                    )
            except (FriendRiskControlError, DesktopQQRiskError) as exc:
                risk_aborted = True
                errors.append(f"{target}: {exc}")
                ctx.log(f"加好友触发风控或策略拦截并中止: {exc}")
                break
            except DesktopQQUnavailableError as exc:
                unavailable_aborted = True
                errors.append(f"{target}: {exc}")
                ctx.log(f"本机 QQ 窗口不可用并中止: {exc}")
                break
            except (DesktopQQError, Exception) as exc:
                errors.append(f"{target}: {exc}")
                ctx.log(f"添加{label} {target} 失败: {exc}")
                continue

            if res.get("status") == "already_friend":
                already_friends.append(target)
                ctx.log(f"{label} {target} 已是好友")
            elif res.get("status") == "sent":
                _record_added_friends(ctx.store, ctx.uin, [target])
                sent.append(target)
                ctx.log(f"已添加{label} {target}（{len(sent)}/{len(to_send)}）")

                if (
                    auto_delete_bot
                    and is_official_bot_uin(target)
                    and target not in pre_existing_friends
                ):
                    newly_added_bots.add(target)
                    self._sleep(2.0)
                    ob_url = str(
                        ctx.overrides.get("onebot_http_url")
                        if ctx.overrides.get("onebot_http_url") is not None
                        else ctx.config.get("onebot_http_url") or ""
                    ).strip()
                    ob_tok = str(
                        ctx.overrides.get("onebot_access_token")
                        if ctx.overrides.get("onebot_access_token") is not None
                        else ctx.config.get("onebot_access_token") or ""
                    ).strip()
                    deleted_done = False
                    if ob_url:
                        try:
                            delete_bot_friend_napcat(
                                ctx,
                                target,
                                newly_added_bots=newly_added_bots,
                                onebot_url=ob_url,
                                access_token=ob_tok,
                                napcat_deleter=self._napcat_deleter,
                            )
                            deleted_bots.append(target)
                            deleted_done = True
                            ctx.log(f"已通过 NapCat 自动删除刚添加的官方机器人 {target}")
                        except Exception as nc_exc:
                            ctx.log(f"NapCat 删除机器人 {target} 未完成，尝试 Qzone HTTP 删除: {nc_exc}")
                    if not deleted_done:
                        try:
                            delete_bot_friend_http(
                                ctx,
                                target,
                                newly_added_bots=newly_added_bots,
                            )
                            deleted_bots.append(target)
                            ctx.log(f"已自动删除刚添加的官方机器人 {target}")
                        except Exception as del_exc:
                            delete_errors.append(f"{target}: {del_exc}")
                            ctx.log(f"自动删除官方机器人 {target} 失败: {del_exc}")

        details = {
            "channel": channel,
            "pool_source": pool_source,
            "auto_delete_bot": auto_delete_bot,
            "sent": sent,
            "deleted_bots": deleted_bots,
            "delete_errors": delete_errors,
            "already_friends": already_friends,
            "errors": errors,
            "risk_aborted": risk_aborted,
            "unavailable_aborted": unavailable_aborted,
            "max_count": max_count,
            "whitelist_count": len(candidate_pool),
            "bot_targets": bot_targets,
        }

        if sent:
            msg = f"已通过{'本机 QQ 窗口' if channel == 'desktop' else '网页'}添加 {len(sent)} 个账号/机器人"
            if deleted_bots:
                msg += f"，并自动删除 {len(deleted_bots)} 个"
            if delete_errors:
                msg += f"（{len(delete_errors)} 个自动删除失败）"
            if already_friends:
                msg += f"（另有 {len(already_friends)} 个已是好友）"
            if errors:
                msg += f"（{len(errors)} 个失败）"
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="success",
                message=msg,
                details=details,
                duration_ms=elapsed_ms(t0),
            )

        if already_friends and not errors:
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message=f"候选账号/官方机器人均已是好友（{len(already_friends)} 个），无需重复添加",
                details=details,
                duration_ms=elapsed_ms(t0),
            )

        return TaskResult(
            task_key=self.key,
            task_name=self.name,
            status="failed",
            message=f"官方机器人加删/加好友未成功: {errors[0] if errors else '未发送任何请求'}",
            details=details,
            duration_ms=elapsed_ms(t0),
        )
