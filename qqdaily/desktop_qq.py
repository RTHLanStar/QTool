"""本机 Windows QQ（QQNT）无障碍辅助与 OneBot v11 HTTP 通道封装。

安全设计原则：
  1. OneBot v11 HTTP 优先（不抢占桌面焦点，Token 异常全脱敏）。
  2. 本机 Windows QQ 窗口操作前强制执行 UIA 可访问性预检（必须存在可见主窗口且暴露
     可交互 Edit/Button 控件，即以 ``--force-renderer-accessibility`` 启动并展开窗口）；
     若未检测到控件树，绝不盲目发送键鼠，直接抛出 DesktopQQUnavailableError。
  3. 剪贴板写入全程由 ``clipboard_preserve()`` 上下文保护，退出时无条件恢复原文本。
  4. 检测到验证码、滑块或安全校验提示时立即抛出 DesktopQQRiskError 中止。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import os
import re
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, Optional
from urllib.parse import urlparse

import requests

_CF_UNICODETEXT = 13
_GMEM_MOVEABLE = 0x0002
_KEYEVENTF_KEYUP = 0x0002
_VK_MAP = {
    "ctrl": 0x11,
    "alt": 0x12,
    "shift": 0x10,
    "enter": 0x0D,
    "esc": 0x1B,
    "tab": 0x09,
    "back": 0x08,
    "a": 0x41,
    "c": 0x43,
    "f": 0x46,
    "v": 0x56,
}

_SENSITIVE_TOKEN_RE = re.compile(
    r"((?:Bearer\s+|access_token=|token=))[^\s&'\",;)]+",
    re.IGNORECASE,
)

UIA_HINT_MESSAGE = (
    "未检测到开启无障碍控件树的可见 QQ 主窗口，为防止误发消息已中止。"
    '请先展开 QQ 主窗口并以 "QQ.exe --force-renderer-accessibility" 启动，'
    "或在设置中配置本地 OneBot HTTP 地址。"
)


class DesktopQQError(RuntimeError):
    """桌面 QQ 或 OneBot 通道基础异常。"""


class DesktopQQUnavailableError(DesktopQQError):
    """本机 QQ 窗口不可见、未开启无障碍控件树或被锁屏隔离时抛出。"""


class DesktopQQRiskError(DesktopQQError):
    """检测到安全校验、滑块或验证码弹窗时立即中止，绝不绕过。"""


def sanitize_onebot_error(text: Any) -> str:
    """脱敏 OneBot 网络错误中可能包含的 Bearer Token 或查询串密钥。"""
    return _SENSITIVE_TOKEN_RE.sub(r"\1***", str(text or ""))


def _loopback_proxies(url: str) -> Optional[dict[str, Any]]:
    """对回环地址强制绕过系统/TUN 代理，避免本机 OneBot 服务请求误走代理超时。"""
    host = (urlparse(url).hostname or "").strip().lower()
    if host in ("127.0.0.1", "localhost", "::1"):
        return {"http": None, "https": None}
    return None


# ------------------------------------------------------------------ OneBot v11
def send_onebot_group_msg(
    base_url: str,
    group_id: str | int,
    message: str,
    *,
    access_token: str = "",
    timeout: float = 15.0,
    http_post: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    """通过本地或自建 OneBot v11 HTTP 接口发送群消息（POST /send_group_msg）。"""
    base = str(base_url or "").strip().rstrip("/")
    if not base:
        raise ValueError("OneBot HTTP 地址不能为空")
    if not (base.startswith("http://") or base.startswith("https://")):
        raise ValueError(f"非法 OneBot HTTP 地址: {base}")

    try:
        gid_int = int(str(group_id).strip())
    except ValueError as exc:
        raise ValueError(f"非法 QQ 群号: {group_id!r}") from exc

    text = str(message or "").strip()
    if not text:
        raise ValueError("待发送的群消息不能为空")

    url = f"{base}/send_group_msg"
    headers = {"Content-Type": "application/json"}
    tok = str(access_token or "").strip()
    if tok:
        headers["Authorization"] = f"Bearer {tok}"

    poster = http_post or requests.post
    post_kwargs: dict[str, Any] = {
        "json": {"group_id": gid_int, "message": text},
        "headers": headers,
        "timeout": timeout,
    }
    if http_post is None:
        proxies = _loopback_proxies(url)
        if proxies is not None:
            post_kwargs["proxies"] = proxies

    try:
        resp = poster(url, **post_kwargs)
    except Exception as exc:
        raise DesktopQQError(
            f"OneBot 发送群消息网络异常: {sanitize_onebot_error(exc)}"
        ) from None

    if getattr(resp, "status_code", None) != 200:
        raise DesktopQQError(f"OneBot 接口返回 HTTP {getattr(resp, 'status_code', None)}")

    try:
        body = resp.json()
    except ValueError as exc:
        raise DesktopQQError("OneBot 返回非 JSON 响应") from exc

    if not isinstance(body, dict):
        raise DesktopQQError("OneBot 响应格式异常")

    status = str(body.get("status") or "").lower()
    retcode = body.get("retcode")
    if status == "ok" or retcode == 0:
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        return {
            "channel": "onebot",
            "group_id": str(gid_int),
            "sent": True,
            "message_id": data.get("message_id"),
            "retcode": retcode if retcode is not None else 0,
        }

    msg = sanitize_onebot_error(
        body.get("wording") or body.get("message") or body.get("msg") or "发送失败"
    )
    raise DesktopQQError(f"OneBot 发送群消息被拒绝（retcode={retcode}）: {msg}")


def probe_onebot_http(
    base_url: str,
    *,
    access_token: str = "",
    timeout: float = 8.0,
    http_get: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    """探测 OneBot v11 HTTP 服务连通性与登录状态（严格绕过回环代理并脱敏异常）。"""
    base = str(base_url or "").strip().rstrip("/")
    if not base:
        return {
            "ok": False,
            "online": False,
            "url": "",
            "user_id": "",
            "nickname": "",
            "app_name": "",
            "error": "OneBot HTTP 地址为空",
        }
    if not (base.startswith("http://") or base.startswith("https://")):
        return {
            "ok": False,
            "online": False,
            "url": base,
            "user_id": "",
            "nickname": "",
            "app_name": "",
            "error": f"非法 OneBot HTTP 地址: {base}",
        }

    headers: dict[str, str] = {}
    tok = str(access_token or "").strip()
    if tok:
        headers["Authorization"] = f"Bearer {tok}"

    getter = http_get or requests.get
    get_kwargs: dict[str, Any] = {"headers": headers, "timeout": timeout}
    if http_get is None:
        proxies = _loopback_proxies(base)
        if proxies is not None:
            get_kwargs["proxies"] = proxies

    def _call_json(endpoint: str) -> tuple[Optional[int], Optional[dict[str, Any]], str]:
        try:
            resp = getter(f"{base}{endpoint}", **get_kwargs)
        except Exception as exc:
            return None, None, sanitize_onebot_error(exc)
        status_code = getattr(resp, "status_code", None)
        if status_code != 200:
            return status_code, None, f"HTTP {status_code}"
        try:
            body = resp.json()
        except ValueError:
            return status_code, None, "返回非 JSON 响应"
        if not isinstance(body, dict):
            return status_code, None, "响应格式异常"
        return status_code, body, ""

    login_code, login_body, login_err = _call_json("/get_login_info")
    if login_body is not None and (
        str(login_body.get("status") or "").lower() == "ok" or login_body.get("retcode") == 0
    ):
        data = login_body.get("data") if isinstance(login_body.get("data"), dict) else {}
        app_name = ""
        _, ver_body, _ = _call_json("/get_version_info")
        if isinstance(ver_body, dict) and isinstance(ver_body.get("data"), dict):
            app_name = str(ver_body["data"].get("app_name") or "").strip()
        return {
            "ok": True,
            "online": True,
            "url": base,
            "user_id": str(data.get("user_id") or "").strip(),
            "nickname": str(data.get("nickname") or "").strip(),
            "app_name": app_name,
            "error": "",
        }

    status_http: Optional[int] = None
    status_body: Optional[dict[str, Any]] = None
    status_err = ""
    if login_code is not None:
        status_http, status_body, status_err = _call_json("/get_status")
    if status_body is not None and (
        str(status_body.get("status") or "").lower() == "ok" or status_body.get("retcode") == 0
    ):
        data = status_body.get("data") if isinstance(status_body.get("data"), dict) else {}
        online = bool(data.get("online", True))
        return {
            "ok": True,
            "online": online,
            "url": base,
            "user_id": "",
            "nickname": "",
            "app_name": str(data.get("engine") or "").strip(),
            "error": "" if online else "服务已启动，等待扫码或登录 QQ",
        }

    if login_code == 401 or status_http == 401:
        err_msg = "Access Token 鉴权失败 (HTTP 401)"
    elif login_body is not None:
        err_msg = sanitize_onebot_error(
            login_body.get("wording") or login_body.get("message") or login_err or "接口返回异常"
        )
    else:
        err_msg = sanitize_onebot_error(login_err or status_err or "无法连接")

    return {
        "ok": False,
        "online": False,
        "url": base,
        "user_id": "",
        "nickname": "",
        "app_name": "",
        "error": err_msg,
    }


def fetch_onebot_group_list(
    base_url: str,
    *,
    access_token: str = "",
    timeout: float = 6.0,
    http_get: Optional[Callable[..., Any]] = None,
) -> list[dict[str, Any]]:
    """通过 OneBot v11 HTTP `GET /get_group_list` 获取当前账号群列表。"""
    base = str(base_url or "").strip().rstrip("/")
    if not base:
        raise ValueError("OneBot HTTP 地址不能为空")
    if not (base.startswith("http://") or base.startswith("https://")):
        raise ValueError(f"非法 OneBot HTTP 地址: {base}")

    headers: dict[str, str] = {}
    tok = str(access_token or "").strip()
    if tok:
        headers["Authorization"] = f"Bearer {tok}"

    getter = http_get or requests.get
    get_kwargs: dict[str, Any] = {"headers": headers, "timeout": timeout}
    if http_get is None:
        proxies = _loopback_proxies(base)
        if proxies is not None:
            get_kwargs["proxies"] = proxies

    try:
        resp = getter(f"{base}/get_group_list", **get_kwargs)
    except Exception as exc:
        raise DesktopQQError(
            f"OneBot 拉取群列表网络异常: {sanitize_onebot_error(exc)}"
        ) from None

    status_code = getattr(resp, "status_code", None)
    if status_code == 401:
        raise DesktopQQError("OneBot 拉取群列表鉴权失败 (HTTP 401)")
    if status_code != 200:
        raise DesktopQQError(f"OneBot 拉取群列表返回 HTTP {status_code}")

    try:
        body = resp.json()
    except ValueError as exc:
        raise DesktopQQError("OneBot /get_group_list 返回非 JSON 响应") from exc

    if not isinstance(body, dict):
        raise DesktopQQError("OneBot /get_group_list 响应格式异常")

    status = str(body.get("status") or "").lower()
    retcode = body.get("retcode")
    if status != "ok" and retcode != 0:
        msg = sanitize_onebot_error(
            body.get("wording") or body.get("message") or body.get("msg") or "未知错误"
        )
        raise DesktopQQError(f"OneBot 获取群列表失败（retcode={retcode}）: {msg}")

    raw_data = body.get("data")
    if not isinstance(raw_data, list):
        raise DesktopQQError("OneBot /get_group_list 返回数据非列表")

    groups: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw_data:
        if not isinstance(item, dict):
            continue
        gid = str(item.get("group_id") or item.get("gc") or "").strip()
        if not gid or gid in seen:
            continue
        seen.add(gid)
        gname = str(item.get("group_name") or item.get("gn") or gid).strip() or gid
        try:
            mc = int(item.get("member_count") or 0)
        except (TypeError, ValueError):
            mc = 0
        try:
            mmc = int(item.get("max_member_count") or 0)
        except (TypeError, ValueError):
            mmc = 0
        groups.append(
            {
                "group_id": gid,
                "group_name": gname,
                "member_count": mc,
                "max_member_count": mmc,
            }
        )
    return groups


def _onebot_call(
    base_url: str,
    endpoint: str,
    *,
    method: str = "POST",
    payload: Optional[dict[str, Any]] = None,
    access_token: str = "",
    timeout: float = 10.0,
    http_fn: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    """通用 OneBot v11 / NapCat HTTP 请求辅助函数（绕过回环代理并严格脱敏错误）。"""
    base = str(base_url or "").strip().rstrip("/")
    if not base:
        raise ValueError("OneBot HTTP 地址不能为空")
    if not (base.startswith("http://") or base.startswith("https://")):
        raise ValueError(f"非法 OneBot HTTP 地址: {base}")

    ep = "/" + str(endpoint or "").strip().lstrip("/")
    headers: dict[str, str] = {}
    tok = str(access_token or "").strip()
    if tok:
        headers["Authorization"] = f"Bearer {tok}"

    upper_m = str(method or "POST").strip().upper()
    url = f"{base}{ep}"
    kwargs: dict[str, Any] = {"headers": headers, "timeout": timeout}
    if upper_m == "POST":
        headers["Content-Type"] = "application/json"
        kwargs["json"] = payload if payload is not None else {}
    caller = http_fn or (requests.get if upper_m == "GET" else requests.post)
    if http_fn is None:
        proxies = _loopback_proxies(base)
        if proxies is not None:
            kwargs["proxies"] = proxies

    try:
        resp = caller(url, **kwargs)
    except Exception as exc:
        raise DesktopQQError(
            f"OneBot {ep} 网络异常: {sanitize_onebot_error(exc)}"
        ) from None

    status_code = getattr(resp, "status_code", None)
    if status_code == 401:
        raise DesktopQQError(f"OneBot {ep} 鉴权失败 (HTTP 401)")
    if status_code != 200:
        raise DesktopQQError(f"OneBot {ep} 返回 HTTP {status_code}")

    try:
        body = resp.json()
    except ValueError as exc:
        raise DesktopQQError(f"OneBot {ep} 返回非 JSON 响应") from exc

    if not isinstance(body, dict):
        raise DesktopQQError(f"OneBot {ep} 响应格式异常")

    status = str(body.get("status") or "").lower()
    retcode = body.get("retcode")
    if status == "ok" or retcode == 0:
        return body

    msg = sanitize_onebot_error(
        body.get("wording") or body.get("message") or body.get("msg") or "调用失败"
    )
    raise DesktopQQError(f"OneBot {ep} 执行失败（retcode={retcode}）: {msg}")


def _validate_numeric_id(value: str | int, *, label: str) -> str:
    raw = str(value or "").strip()
    if not raw.isdigit() or len(raw) < 5:
        raise ValueError(f"非法{label}: {value!r}")
    return raw


def fetch_onebot_friend_list(
    base_url: str,
    *,
    access_token: str = "",
    timeout: float = 8.0,
    http_get: Optional[Callable[..., Any]] = None,
) -> list[dict[str, Any]]:
    """通过 OneBot /get_friend_list 获取当前账号好友列表。"""
    body = _onebot_call(
        base_url,
        "/get_friend_list",
        method="GET",
        access_token=access_token,
        timeout=timeout,
        http_fn=http_get,
    )
    raw_data = body.get("data")
    if not isinstance(raw_data, list):
        raise DesktopQQError("OneBot /get_friend_list 返回数据非列表")

    friends: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw_data:
        if not isinstance(item, dict):
            continue
        uid = str(item.get("user_id") or item.get("uin") or "").strip()
        if not uid or uid in seen:
            continue
        seen.add(uid)
        nick = str(item.get("nickname") or item.get("nick") or uid).strip() or uid
        remark = str(item.get("remark") or "").strip()
        friends.append({"user_id": uid, "nickname": nick, "remark": remark})
    return friends


def fetch_napcat_profile_likes(
    base_url: str,
    *,
    access_token: str = "",
    start: int = 0,
    count: int = 20,
    timeout: float = 8.0,
    http_post: Optional[Callable[..., Any]] = None,
) -> list[dict[str, Any]]:
    """通过 NapCat 扩展接口 /get_profile_like 获取给自己名片点过赞的用户列表。"""
    body = _onebot_call(
        base_url,
        "/get_profile_like",
        method="POST",
        payload={"start": max(0, int(start)), "count": max(1, int(count))},
        access_token=access_token,
        timeout=timeout,
        http_fn=http_post,
    )
    data = body.get("data")
    raw_items: list[Any] = []
    if isinstance(data, list):
        raw_items = data
    elif isinstance(data, dict):
        vote_info = data.get("voteInfo")
        fav_info = data.get("favoriteInfo")
        if isinstance(vote_info, dict) and isinstance(vote_info.get("userInfos"), list):
            raw_items = vote_info["userInfos"]
        elif isinstance(fav_info, dict) and isinstance(fav_info.get("userInfos"), list):
            raw_items = fav_info["userInfos"]
        elif isinstance(data.get("userInfos"), list):
            raw_items = data["userInfos"]
        elif isinstance(data.get("users"), list):
            raw_items = data["users"]

    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        uid = str(item.get("uin") or item.get("user_id") or "").strip()
        if not uid.isdigit() or uid in seen:
            continue
        seen.add(uid)
        nick = str(item.get("nick") or item.get("nickname") or uid).strip() or uid
        try:
            cnt = int(item.get("count") or item.get("times") or 1)
        except (TypeError, ValueError):
            cnt = 1
        result.append({"user_id": uid, "nickname": nick, "count": max(1, cnt)})
    return result


def send_onebot_like(
    base_url: str,
    user_id: str | int,
    times: int = 10,
    *,
    access_token: str = "",
    timeout: float = 10.0,
    http_post: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    """通过 OneBot /send_like 为指定好友名片点赞（每日上限 1..10 次）。"""
    uid = _validate_numeric_id(user_id, label="好友 QQ 号")
    clamped_times = max(1, min(10, int(times)))
    body = _onebot_call(
        base_url,
        "/send_like",
        method="POST",
        payload={"user_id": int(uid), "times": clamped_times},
        access_token=access_token,
        timeout=timeout,
        http_fn=http_post,
    )
    return {"user_id": uid, "times": clamped_times, "retcode": body.get("retcode", 0)}


def send_onebot_private_msg(
    base_url: str,
    user_id: str | int,
    message: str,
    *,
    access_token: str = "",
    timeout: float = 10.0,
    http_post: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    """通过 OneBot /send_private_msg 向指定白名单好友发送私聊消息。"""
    uid = _validate_numeric_id(user_id, label="好友 QQ 号")
    text = str(message or "").strip()
    if not text:
        raise ValueError("待发送的私聊消息不能为空")
    body = _onebot_call(
        base_url,
        "/send_private_msg",
        method="POST",
        payload={"user_id": int(uid), "message": text},
        access_token=access_token,
        timeout=timeout,
        http_fn=http_post,
    )
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    return {"user_id": uid, "message_id": data.get("message_id"), "retcode": body.get("retcode", 0)}


def send_napcat_friend_poke(
    base_url: str,
    user_id: str | int,
    *,
    access_token: str = "",
    timeout: float = 10.0,
    http_post: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    """通过 NapCat /friend_poke（必要时回退 /send_poke）对好友发起戳一戳互动。"""
    uid = _validate_numeric_id(user_id, label="好友 QQ 号")
    try:
        body = _onebot_call(
            base_url,
            "/friend_poke",
            method="POST",
            payload={"user_id": int(uid)},
            access_token=access_token,
            timeout=timeout,
            http_fn=http_post,
        )
        return {"user_id": uid, "action": "friend_poke", "retcode": body.get("retcode", 0)}
    except DesktopQQError as first_err:
        err_txt = str(first_err)
        if "404" in err_txt or "1404" in err_txt or "Unsupported" in err_txt:
            body2 = _onebot_call(
                base_url,
                "/send_poke",
                method="POST",
                payload={"user_id": int(uid)},
                access_token=access_token,
                timeout=timeout,
                http_fn=http_post,
            )
            return {"user_id": uid, "action": "send_poke", "retcode": body2.get("retcode", 0)}
        raise


def send_napcat_group_sign(
    base_url: str,
    group_id: str | int,
    *,
    access_token: str = "",
    timeout: float = 10.0,
    http_post: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    """通过 NapCat 原生接口 /set_group_sign 执行静默群打卡。"""
    gid = _validate_numeric_id(group_id, label="QQ 群号")
    body = _onebot_call(
        base_url,
        "/set_group_sign",
        method="POST",
        payload={"group_id": int(gid)},
        access_token=access_token,
        timeout=timeout,
        http_fn=http_post,
    )
    return {"group_id": gid, "method": "napcat_group_sign", "sent": True, "retcode": body.get("retcode", 0)}


def delete_napcat_friend(
    base_url: str,
    user_id: str | int,
    *,
    access_token: str = "",
    timeout: float = 10.0,
    http_post: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    """通过 NapCat 原生接口 /delete_friend 删除指定好友（调用方须先做官方机器人安全校验）。"""
    uid = _validate_numeric_id(user_id, label="好友 QQ 号")
    body = _onebot_call(
        base_url,
        "/delete_friend",
        method="POST",
        payload={"user_id": int(uid)},
        access_token=access_token,
        timeout=timeout,
        http_fn=http_post,
    )
    return {"user_id": uid, "deleted": True, "retcode": body.get("retcode", 0)}


def fetch_napcat_clientkey(
    base_url: str,
    expected_uin: str = "",
    *,
    access_token: str = "",
    timeout: float = 4.0,
    http_get: Optional[Callable[..., Any]] = None,
    http_post: Optional[Callable[..., Any]] = None,
) -> str:
    """从在线 NapCat 获取当前登录 QQ 的 clientkey（严格校对 expected_uin 防止串号）。"""
    probe = probe_onebot_http(
        base_url,
        access_token=access_token,
        timeout=min(2.5, float(timeout)),
        http_get=http_get,
    )
    if not (probe.get("ok") and probe.get("online")):
        raise DesktopQQError("OneBot/NapCat 服务未在线")
    active_uid = str(probe.get("user_id") or "").strip()
    want_uid = str(expected_uin or "").strip()
    if want_uid and active_uid != want_uid:
        raise DesktopQQError("OneBot/NapCat 当前登录账号与目标 QQ 不一致")

    body = _onebot_call(
        base_url,
        "/get_clientkey",
        method="POST",
        payload={},
        access_token=access_token,
        timeout=timeout,
        http_fn=http_post,
    )
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    clientkey = str(data.get("clientkey") or "").strip()
    if not clientkey:
        raise DesktopQQError("NapCat /get_clientkey 未返回有效凭证")
    return clientkey


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _normalize_group_member(
    item: dict[str, Any], *, fallback_group_id: str = ""
) -> dict[str, Any]:
    gid = str(item.get("group_id") or fallback_group_id or "").strip()
    uid = str(item.get("user_id") or item.get("uin") or "").strip()
    return {
        "group_id": gid,
        "user_id": uid,
        "nickname": str(item.get("nickname") or item.get("nick") or "").strip(),
        "card": str(item.get("card") or ""),
        "role": str(item.get("role") or "member").strip().lower() or "member",
        "title": str(item.get("title") or "").strip(),
        "level": str(item.get("level") or "").strip(),
        "join_time": _safe_int(item.get("join_time"), 0),
        "last_sent_time": _safe_int(item.get("last_sent_time"), 0),
        "card_changeable": bool(item.get("card_changeable", True)),
    }


def fetch_onebot_group_member_info(
    base_url: str,
    group_id: str | int,
    user_id: str | int,
    *,
    no_cache: bool = False,
    access_token: str = "",
    timeout: float = 8.0,
    http_post: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    """通过 OneBot /get_group_member_info 获取指定群成员信息（含群名片与角色）。"""
    gid = _validate_numeric_id(group_id, label="QQ 群号")
    uid = _validate_numeric_id(user_id, label="QQ 号")
    body = _onebot_call(
        base_url,
        "/get_group_member_info",
        method="POST",
        payload={"group_id": int(gid), "user_id": int(uid), "no_cache": bool(no_cache)},
        access_token=access_token,
        timeout=timeout,
        http_fn=http_post,
    )
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    return {
        "group_id": gid,
        "user_id": uid,
        "nickname": str(data.get("nickname") or data.get("nick") or "").strip(),
        "card": str(data.get("card") or ""),
        "role": str(data.get("role") or "").strip().lower(),
        "title": str(data.get("title") or "").strip(),
        "level": str(data.get("level") or "").strip(),
        "join_time": _safe_int(data.get("join_time"), 0),
        "last_sent_time": _safe_int(data.get("last_sent_time"), 0),
    }


def fetch_onebot_group_member_list(
    base_url: str,
    group_id: str | int,
    *,
    no_cache: bool = False,
    access_token: str = "",
    timeout: float = 20.0,
    http_post: Optional[Callable[..., Any]] = None,
) -> list[dict[str, Any]]:
    """通过 OneBot /get_group_member_list 获取指定群的全部成员列表（按角色与 QQ 号排序）。"""
    gid = _validate_numeric_id(group_id, label="QQ 群号")
    body = _onebot_call(
        base_url,
        "/get_group_member_list",
        method="POST",
        payload={"group_id": int(gid), "no_cache": bool(no_cache)},
        access_token=access_token,
        timeout=timeout,
        http_fn=http_post,
    )
    raw_data = body.get("data")
    if not isinstance(raw_data, list):
        raise DesktopQQError("OneBot /get_group_member_list 返回数据非列表")

    members: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw_data:
        if not isinstance(item, dict):
            continue
        norm = _normalize_group_member(item, fallback_group_id=gid)
        uid = norm["user_id"]
        if not uid or uid in seen:
            continue
        seen.add(uid)
        members.append(norm)

    role_rank = {"owner": 0, "admin": 1, "member": 2}
    members.sort(
        key=lambda m: (
            role_rank.get(m["role"], 3),
            _safe_int(m["user_id"], 0),
            m["user_id"],
        )
    )
    return members


def set_onebot_group_card(
    base_url: str,
    group_id: str | int,
    user_id: str | int,
    card: Optional[str],
    *,
    access_token: str = "",
    timeout: float = 10.0,
    http_post: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    """通过 OneBot /set_group_card 设置或清空（传空串）指定群内的群名片。"""
    gid = _validate_numeric_id(group_id, label="QQ 群号")
    uid = _validate_numeric_id(user_id, label="QQ 号")
    card_text = "" if card is None else str(card)
    body = _onebot_call(
        base_url,
        "/set_group_card",
        method="POST",
        payload={"group_id": int(gid), "user_id": int(uid), "card": card_text},
        access_token=access_token,
        timeout=timeout,
        http_fn=http_post,
    )
    return {
        "group_id": gid,
        "user_id": uid,
        "card": card_text,
        "retcode": body.get("retcode", 0),
    }


def set_napcat_friend_remark(
    base_url: str,
    user_id: str | int,
    remark: Optional[str],
    *,
    access_token: str = "",
    timeout: float = 10.0,
    http_post: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    """通过 NapCat /set_friend_remark 设置或清空（传空串）指定好友的备注。"""
    uid = _validate_numeric_id(user_id, label="好友 QQ 号")
    remark_text = "" if remark is None else str(remark)
    body = _onebot_call(
        base_url,
        "/set_friend_remark",
        method="POST",
        payload={"user_id": int(uid), "remark": remark_text},
        access_token=access_token,
        timeout=timeout,
        http_fn=http_post,
    )
    return {
        "user_id": uid,
        "remark": remark_text,
        "retcode": body.get("retcode", 0),
    }


def set_onebot_group_leave(
    base_url: str,
    group_id: str | int,
    *,
    is_dismiss: bool = False,
    access_token: str = "",
    timeout: float = 10.0,
    http_post: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    """通过 OneBot /set_group_leave 退出指定群聊（永久禁止解散群）。"""
    if bool(is_dismiss):
        raise ValueError("安全限制：批量退群工具永久禁止解散群聊 (is_dismiss=True)")
    gid = _validate_numeric_id(group_id, label="QQ 群号")
    body = _onebot_call(
        base_url,
        "/set_group_leave",
        method="POST",
        payload={"group_id": int(gid), "is_dismiss": False},
        access_token=access_token,
        timeout=timeout,
        http_fn=http_post,
    )
    return {
        "group_id": gid,
        "left": True,
        "is_dismiss": False,
        "retcode": body.get("retcode", 0),
    }


def set_napcat_online_status(
    base_url: str,
    status: int,
    ext_status: int = 0,
    battery_status: int = 0,
    *,
    access_token: str = "",
    timeout: float = 10.0,
    http_post: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    """通过 NapCat /set_online_status 切换 QQ 在线状态与趣味扩展状态。"""
    try:
        st = int(status)
        ext = int(ext_status)
        bat = int(battery_status)
    except (TypeError, ValueError) as exc:
        raise ValueError("在线状态码与电量必须为整数") from exc
    if bat < 0 or bat > 100:
        raise ValueError(f"电量百分比必须在 0~100 之间（当前={bat}）")
    body = _onebot_call(
        base_url,
        "/set_online_status",
        method="POST",
        payload={"status": st, "ext_status": ext, "battery_status": bat},
        access_token=access_token,
        timeout=timeout,
        http_fn=http_post,
    )
    return {
        "status": st,
        "ext_status": ext,
        "battery_status": bat,
        "retcode": body.get("retcode", 0),
    }


# ----------------------------------------------------------- Win32 / Clipboard
def get_clipboard_text() -> Optional[str]:
    """安全读取当前 Windows 剪贴板 Unicode 文本，非文本或不可访问时返回 None。"""
    if os.name != "nt":
        return None
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    if not user32.IsClipboardFormatAvailable(_CF_UNICODETEXT):
        return None
    if not user32.OpenClipboard(None):
        return None
    try:
        handle = user32.GetClipboardData(_CF_UNICODETEXT)
        if not handle:
            return None
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return None
        try:
            return ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(handle)
    except Exception:
        return None
    finally:
        user32.CloseClipboard()


def set_clipboard_text(text: str) -> bool:
    """安全写入文本到 Windows 剪贴板。"""
    if os.name != "nt":
        return False
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    kernel32.GlobalAlloc.restype = wt.HGLOBAL
    kernel32.GlobalLock.argtypes = [wt.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wt.HGLOBAL]
    user32.SetClipboardData.argtypes = [wt.UINT, wt.HANDLE]

    raw = (str(text) + "\x00").encode("utf-16-le")
    for _ in range(3):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.05)
    else:
        return False

    try:
        user32.EmptyClipboard()
        h_mem = kernel32.GlobalAlloc(_GMEM_MOVEABLE, len(raw))
        if not h_mem:
            return False
        ptr = kernel32.GlobalLock(h_mem)
        if not ptr:
            kernel32.GlobalFree(h_mem)
            return False
        ctypes.memmove(ptr, raw, len(raw))
        kernel32.GlobalUnlock(h_mem)
        user32.SetClipboardData(_CF_UNICODETEXT, h_mem)
        return True
    finally:
        user32.CloseClipboard()


@contextmanager
def clipboard_preserve() -> Iterator[None]:
    """备份并在退出时恢复用户剪贴板文本。"""
    prev = get_clipboard_text()
    try:
        yield
    finally:
        if prev is not None:
            set_clipboard_text(prev)


def send_hotkey(*keys: str, hold_delay: float = 0.03) -> None:
    """发送组合键或单键（例如 send_hotkey('ctrl', 'v')）。"""
    if os.name != "nt":
        return
    user32 = ctypes.windll.user32
    vks = [_VK_MAP[k.lower()] for k in keys if k.lower() in _VK_MAP]
    if not vks:
        return
    for vk in vks:
        user32.keybd_event(vk, 0, 0, 0)
        time.sleep(hold_delay)
    for vk in reversed(vks):
        user32.keybd_event(vk, 0, _KEYEVENTF_KEYUP, 0)
        time.sleep(hold_delay)


def find_qq_exe_path() -> Optional[str]:
    """定位本机 QQ 客户端可执行文件路径。"""
    candidates = [
        r"D:\soft\QQNT\QQ.exe",
        r"C:\Program Files\Tencent\QQNT\QQ.exe",
        r"C:\Program Files (x86)\Tencent\QQNT\QQ.exe",
    ]
    for path in candidates:
        if Path(path).is_file():
            return path
    return None


# ----------------------------------------------------------- Windows QQ UIA
_INSPECT_UIA_PS = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes

$qqPids = @(Get-Process -Name 'QQ','QQNT' -ErrorAction SilentlyContinue | ForEach-Object { $_.Id })
if ($qqPids.Count -eq 0) {
    @{ ok = $false; reason = 'not_running'; visible = $false; interactive_count = 0 } | ConvertTo-Json -Compress
    exit 0
}

$root = [System.Windows.Automation.AutomationElement]::RootElement
$wins = $root.FindAll([System.Windows.Automation.TreeScope]::Children, [System.Windows.Automation.Condition]::TrueCondition)
$targetWin = $null
foreach ($w in $wins) {
    if ($qqPids -contains $w.Current.ProcessId) {
        $rect = $w.Current.BoundingRectangle
        if ($w.Current.ClassName -eq 'Chrome_WidgetWin_1' -and $rect.Width -ge 500 -and $rect.Height -ge 400) {
            $targetWin = $w
            break
        }
    }
}

if ($null -eq $targetWin) {
    @{ ok = $false; reason = 'no_main_window'; visible = $false; interactive_count = 0 } | ConvertTo-Json -Compress
    exit 0
}

$all = $targetWin.FindAll([System.Windows.Automation.TreeScope]::Descendants, [System.Windows.Automation.Condition]::TrueCondition)
$interactive = 0
$riskHit = $false
foreach ($el in $all) {
    $ct = $el.Current.ControlType.ProgrammaticName
    $nm = ($el.Current.Name -replace '\r|\n', ' ').Trim()
    if ($ct -match 'Edit|Button') { $interactive++ }
    if ($nm -match '验证码|滑块|安全验证|拼图验证|拖动下方') { $riskHit = $true }
}

@{
    ok = ($interactive -gt 0)
    visible = $true
    hwnd = [int]$targetWin.Current.NativeWindowHandle
    interactive_count = $interactive
    risk_hit = $riskHit
} | ConvertTo-Json -Compress
"""

_FOCUS_SEARCH_PS = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes

$qqPids = @(Get-Process -Name 'QQ','QQNT' -ErrorAction SilentlyContinue | ForEach-Object { $_.Id })
$root = [System.Windows.Automation.AutomationElement]::RootElement
$wins = $root.FindAll([System.Windows.Automation.TreeScope]::Children, [System.Windows.Automation.Condition]::TrueCondition)
$targetWin = $null
foreach ($w in $wins) {
    if ($qqPids -contains $w.Current.ProcessId) {
        $rect = $w.Current.BoundingRectangle
        if ($w.Current.ClassName -eq 'Chrome_WidgetWin_1' -and $rect.Width -ge 500 -and $rect.Height -ge 400) {
            $targetWin = $w
            break
        }
    }
}
if ($null -eq $targetWin) {
    @{ ok = $false; reason = 'no_main_window' } | ConvertTo-Json -Compress
    exit 0
}
try {
    $wp = $targetWin.GetCurrentPattern([System.Windows.Automation.WindowPattern]::Pattern)
    if ($wp.Current.WindowVisualState -eq [System.Windows.Automation.WindowVisualState]::Minimized) {
        $wp.SetWindowVisualState([System.Windows.Automation.WindowVisualState]::Normal)
    }
} catch {}
try { $targetWin.SetFocus() } catch {}

$edits = $targetWin.FindAll(
    [System.Windows.Automation.TreeScope]::Descendants,
    (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::Edit))
)
$searchBox = $null
foreach ($ed in $edits) {
    if ($ed.Current.Name -match '搜索') {
        $searchBox = $ed
        break
    }
}
if ($null -eq $searchBox) {
    @{ ok = $false; reason = 'no_search_box' } | ConvertTo-Json -Compress
    exit 0
}
$searchBox.SetFocus()
@{ ok = $true } | ConvertTo-Json -Compress
"""

_SELECT_GROUP_AND_FOCUS_INPUT_PS = r"""
param([string]$GroupId)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes

$qqPids = @(Get-Process -Name 'QQ','QQNT' -ErrorAction SilentlyContinue | ForEach-Object { $_.Id })
$root = [System.Windows.Automation.AutomationElement]::RootElement
$wins = $root.FindAll([System.Windows.Automation.TreeScope]::Children, [System.Windows.Automation.Condition]::TrueCondition)
$targetWin = $null
foreach ($w in $wins) {
    if ($qqPids -contains $w.Current.ProcessId) {
        $rect = $w.Current.BoundingRectangle
        if ($w.Current.ClassName -eq 'Chrome_WidgetWin_1' -and $rect.Width -ge 500 -and $rect.Height -ge 400) {
            $targetWin = $w
            break
        }
    }
}
if ($null -eq $targetWin) {
    @{ ok = $false; reason = 'no_main_window' } | ConvertTo-Json -Compress
    exit 0
}

$all = $targetWin.FindAll([System.Windows.Automation.TreeScope]::Descendants, [System.Windows.Automation.Condition]::TrueCondition)
$matched = $null
foreach ($el in $all) {
    $nm = ($el.Current.Name -replace '\r|\n', ' ').Trim()
    $ct = $el.Current.ControlType.ProgrammaticName
    if ($nm -match '验证码|滑块|安全验证|拼图验证') {
        @{ ok = $false; risk = $true; reason = 'risk_popup' } | ConvertTo-Json -Compress
        exit 0
    }
    if ($ct -match 'ListItem|Button|Text|Pane' -and $nm -like "*$GroupId*") {
        $matched = $el
        break
    }
}
if ($null -eq $matched) {
    @{ ok = $false; reason = 'group_not_matched' } | ConvertTo-Json -Compress
    exit 0
}
try {
    $ip = $matched.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern)
    $ip.Invoke()
} catch {
    try {
        $sp = $matched.GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern)
        $sp.Select()
    } catch {
        $matched.SetFocus()
    }
}
Start-Sleep -Milliseconds 350

$edits = $targetWin.FindAll(
    [System.Windows.Automation.TreeScope]::Descendants,
    (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::Edit))
)
$msgInput = $null
foreach ($ed in $edits) {
    if ($ed.Current.Name -notmatch '搜索') {
        $msgInput = $ed
    }
}
if ($null -eq $msgInput) {
    @{ ok = $false; reason = 'no_chat_input' } | ConvertTo-Json -Compress
    exit 0
}
$msgInput.SetFocus()
@{ ok = $true } | ConvertTo-Json -Compress
"""

_OPEN_ADD_FRIEND_PS = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes

$qqPids = @(Get-Process -Name 'QQ','QQNT' -ErrorAction SilentlyContinue | ForEach-Object { $_.Id })
$root = [System.Windows.Automation.AutomationElement]::RootElement
$wins = $root.FindAll([System.Windows.Automation.TreeScope]::Children, [System.Windows.Automation.Condition]::TrueCondition)
$targetWin = $null
foreach ($w in $wins) {
    if ($qqPids -contains $w.Current.ProcessId) {
        $rect = $w.Current.BoundingRectangle
        if ($w.Current.ClassName -eq 'Chrome_WidgetWin_1' -and $rect.Width -ge 500 -and $rect.Height -ge 400) {
            $targetWin = $w
            break
        }
    }
}
if ($null -eq $targetWin) {
    @{ ok = $false; reason = 'no_main_window' } | ConvertTo-Json -Compress
    exit 0
}
try {
    $wp = $targetWin.GetCurrentPattern([System.Windows.Automation.WindowPattern]::Pattern)
    if ($wp.Current.WindowVisualState -eq [System.Windows.Automation.WindowVisualState]::Minimized) {
        $wp.SetWindowVisualState([System.Windows.Automation.WindowVisualState]::Normal)
    }
} catch {}
try { $targetWin.SetFocus() } catch {}
$btns = $targetWin.FindAll(
    [System.Windows.Automation.TreeScope]::Descendants,
    (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::Button))
)
$addBtn = $null
foreach ($b in $btns) {
    $nm = ($b.Current.Name -replace '\r|\n', ' ').Trim()
    if ($nm -match '加好友|添加好友|\+') {
        $addBtn = $b
        break
    }
}
if ($null -eq $addBtn) {
    @{ ok = $false; reason = 'no_add_button' } | ConvertTo-Json -Compress
    exit 0
}
try {
    $ip = $addBtn.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern)
    $ip.Invoke()
} catch {
    $addBtn.SetFocus()
}
@{ ok = $true } | ConvertTo-Json -Compress
"""

_SUBMIT_ADD_BOT_PS = r"""
param([string]$BotUin)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes

$qqPids = @(Get-Process -Name 'QQ','QQNT' -ErrorAction SilentlyContinue | ForEach-Object { $_.Id })
$root = [System.Windows.Automation.AutomationElement]::RootElement
$wins = $root.FindAll([System.Windows.Automation.TreeScope]::Children, [System.Windows.Automation.Condition]::TrueCondition)
$allTargets = @()
foreach ($w in $wins) {
    if ($qqPids -contains $w.Current.ProcessId) { $allTargets += $w }
}
if ($allTargets.Count -eq 0) {
    @{ ok = $false; reason = 'no_qq_window' } | ConvertTo-Json -Compress
    exit 0
}
foreach ($w in $allTargets) {
    $all = $w.FindAll([System.Windows.Automation.TreeScope]::Descendants, [System.Windows.Automation.Condition]::TrueCondition)
    foreach ($el in $all) {
        $nm = ($el.Current.Name -replace '\r|\n', ' ').Trim()
        if ($nm -match '验证码|滑块|安全验证|拼图验证|拖动下方') {
            @{ ok = $false; risk = $true; reason = 'risk_popup' } | ConvertTo-Json -Compress
            exit 0
        }
    }
    $btns = $w.FindAll(
        [System.Windows.Automation.TreeScope]::Descendants,
        (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::Button))
    )
    foreach ($b in $btns) {
        $nm = ($b.Current.Name -replace '\r|\n', ' ').Trim()
        if ($nm -match '加为好友|添加好友|加好友|添加|发送') {
            try {
                $ip = $b.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern)
                $ip.Invoke()
                @{ ok = $true; clicked = $nm } | ConvertTo-Json -Compress
                exit 0
            } catch {}
        }
    }
}
@{ ok = $false; reason = 'no_confirm_button' } | ConvertTo-Json -Compress
"""


class WindowsQQAutomator:
    """本机 Windows QQ（QQNT）无障碍 UIA 自动化操作器。"""

    def __init__(
        self,
        *,
        ps_runner: Optional[Callable[[str, list[str], float], dict[str, Any]]] = None,
        timeout: float = 12.0,
    ):
        self.ps_runner = ps_runner
        self.timeout = timeout

    def _run_uia_ps(
        self,
        script: str,
        args: Optional[list[str]] = None,
        timeout: Optional[float] = None,
    ) -> dict[str, Any]:
        eff_timeout = self.timeout if timeout is None else timeout
        if callable(self.ps_runner):
            return self.ps_runner(script, list(args or []), eff_timeout)

        if os.name != "nt":
            raise DesktopQQUnavailableError("当前系统非 Windows，无法调用本机 QQ 桌面窗口")

        ps_body = script
        if args:
            escaped_args = " ".join(
                "'" + str(a).replace("'", "''") + "'" for a in args
            )
            ps_body = f"& {{\n{script}\n}} {escaped_args}"

        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_body],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=eff_timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise DesktopQQUnavailableError("查询本机 QQ 窗口 UIA 超时") from exc
        except Exception as exc:
            raise DesktopQQUnavailableError(f"调用 Windows UIA 失败: {exc}") from exc

        raw = (proc.stdout or "").strip()
        if not raw:
            err = (proc.stderr or "").strip()
            raise DesktopQQUnavailableError(
                f"本机 QQ UIA 探测无输出{': ' + err if err else ''}"
            )
        try:
            parsed = json.loads(raw.splitlines()[-1])
        except ValueError as exc:
            raise DesktopQQUnavailableError(f"解析 QQ UIA 结果失败: {raw[:120]}") from exc
        if not isinstance(parsed, dict):
            raise DesktopQQUnavailableError("QQ UIA 返回格式非 JSON 对象")
        return parsed

    def inspect_qq_uia(self) -> dict[str, Any]:
        """预检本机 QQ 主窗口是否可见且暴露可交互 UIA 控件。"""
        info = self._run_uia_ps(_INSPECT_UIA_PS)
        if info.get("risk_hit"):
            raise DesktopQQRiskError("检测到 QQ 安全校验或验证码弹窗，已立即中止操作")
        if not info.get("ok") or int(info.get("interactive_count") or 0) <= 0:
            raise DesktopQQUnavailableError(UIA_HINT_MESSAGE)
        return info

    def send_group_message(
        self,
        group_id: str,
        message: str,
        *,
        cancel_event: Any = None,
    ) -> dict[str, Any]:
        """通过本机 QQ 桌面窗口向目标群发送自定义消息。"""
        if cancel_event is not None and cancel_event.is_set():
            raise DesktopQQError("任务已取消")

        gid = str(group_id or "").strip()
        msg = str(message or "").strip()
        if not gid or not msg:
            raise ValueError("群号与自定义消息均不能为空")

        self.inspect_qq_uia()
        with clipboard_preserve():
            focus_res = self._run_uia_ps(_FOCUS_SEARCH_PS)
            if not focus_res.get("ok"):
                raise DesktopQQUnavailableError(UIA_HINT_MESSAGE)
            set_clipboard_text(gid)
            send_hotkey("ctrl", "a")
            send_hotkey("ctrl", "v")
            time.sleep(0.9)

            sel_res = self._run_uia_ps(_SELECT_GROUP_AND_FOCUS_INPUT_PS, [gid])
            if sel_res.get("risk"):
                raise DesktopQQRiskError("检测到 QQ 安全验证弹窗，已立即中止发消息")
            if not sel_res.get("ok"):
                raise DesktopQQError(
                    f"未在 QQ 窗口匹配到目标群 {gid} 或聊天输入框（{sel_res.get('reason')}），已中止以防误发"
                )

            if cancel_event is not None and cancel_event.is_set():
                raise DesktopQQError("任务已取消")

            set_clipboard_text(msg)
            send_hotkey("ctrl", "v")
            time.sleep(0.2)
            send_hotkey("enter")

        return {
            "channel": "desktop",
            "group_id": gid,
            "sent": True,
            "message": msg,
        }

    def add_bot_friend(
        self,
        bot_uin: str,
        *,
        verify_msg: str = "日常添加",
        cancel_event: Any = None,
    ) -> dict[str, Any]:
        """通过本机 QQ 桌面窗口搜索并添加官方 QQ 机器人。"""
        if cancel_event is not None and cancel_event.is_set():
            raise DesktopQQError("任务已取消")

        target = str(bot_uin or "").strip()
        if not target:
            raise ValueError("机器人 QQ 号不能为空")

        self.inspect_qq_uia()
        with clipboard_preserve():
            open_res = self._run_uia_ps(_OPEN_ADD_FRIEND_PS)
            if not open_res.get("ok"):
                raise DesktopQQUnavailableError(
                    f"无法在当前 QQ 窗口定位加好友入口（{open_res.get('reason')}），{UIA_HINT_MESSAGE}"
                )
            time.sleep(0.6)
            set_clipboard_text(target)
            send_hotkey("ctrl", "v")
            time.sleep(0.2)
            send_hotkey("enter")
            time.sleep(1.2)

            submit_res = self._run_uia_ps(_SUBMIT_ADD_BOT_PS, [target])
            if submit_res.get("risk"):
                raise DesktopQQRiskError("加好友触发 QQ 安全验证或滑块弹窗，已立即中止")
            if not submit_res.get("ok"):
                raise DesktopQQError(
                    f"桌面窗口添加机器人 {target} 未找到确认按钮（{submit_res.get('reason')}）"
                )
            if verify_msg:
                time.sleep(0.5)
                set_clipboard_text(verify_msg)
                send_hotkey("ctrl", "v")
                time.sleep(0.2)
                send_hotkey("enter")

        return {
            "channel": "desktop",
            "target_uin": target,
            "status": "sent",
            "clicked": submit_res.get("clicked", ""),
        }

    def delete_bot_friend(
        self,
        bot_uin: str,
        *,
        cancel_event: Any = None,
    ) -> dict[str, Any]:
        """仅当 Qzone HTTP 删好友失败时作为提示型桌面检查兜底。"""
        if cancel_event is not None and cancel_event.is_set():
            raise DesktopQQError("任务已取消")
        self.inspect_qq_uia()
        raise DesktopQQError(
            f"Qzone HTTP 删好友失败后暂不支持无确认自动删除桌面联系人 {bot_uin}，请在 QQ 客户端手动移除"
        )
