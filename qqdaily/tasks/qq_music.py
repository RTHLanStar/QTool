"""QQ 音乐金币中心日常任务（会话验证、每日签到、任务领奖、可选 QQ 等级加速兑换）。

协议说明（均由本机独立抓包与 H5 页面验证）：
  - 统一网关：POST https://u.y.qq.com/cgi-bin/musicu.fcg
  - 金币中心移动端 comm：ct=23, cv=0, platform="h5", needNewCode=1, tmeLoginType=2,
    mesh_devops="DevopsBase" / "DevopsCoinCenter3"（彻底规避 ct=24 触发的 retCode=100002）
  - 会话校验：music.UserInfo.userInfoServer.GetLoginUserInfo
  - 每日签到：music.actCenter.ActCenterSignNewSvr.{GetSignInSummary, GetSignInTaskList,
    GetSignInCalendar, SignIn, AwardPrize}（ActID="Z25hHGi", ScenesID="2"）
  - 每日任务：music.activeCenter.FloorManagerSvr.GetFloors (PageID="18NtBy")、
    ActiveCenterZoneSvr.GetFloors、ActTaskNewSvr.{GetTaskModules, AwardTaskPrize}
    （actID="Z1NRf2o"）
  - 金币余额与等级加速兑换：PointWithdrawSvr.QueryWithdrawTierInfo、
    FloorManagerSvr.GetFloors (PageID="Zicb9v")、
    music.pointcgi.ExchangeCgi.QQAccelerateTaskFulfillment /
    music.activeCenter.ActiveCenterExchangeSvr.ExchangeGift
    （默认关闭，仅当显式配置 music_auto_exchange_level=True 且金币充足时执行）
"""

from __future__ import annotations

import json
import time
from contextlib import nullcontext
from datetime import datetime
from typing import Any, Callable, Iterable, Optional

import requests

from .. import auth as qq_auth
from ..auth import QuickLoginError, UA, cookie_header, g_tk
from ..browser import EdgeCDPClient
from ..store import today_str
from .base import BaseTask, TaskContext, TaskResult, elapsed_ms

MUSICU_URL = "https://u.y.qq.com/cgi-bin/musicu.fcg"
COIN_CENTER_EARN_URL = (
    "https://i2.y.qq.com/n3/coin_center/pages/client_v1/index.html"
    "?from_tag=qq&channelId=2005001653&ADTAG=qqexchange&tabs_index=0&navTab=68"
)
COIN_CENTER_EXCHANGE_URL = (
    "https://i2.y.qq.com/n3/coin_center/pages/client_v1/index.html"
    "?from_tag=qq&channelId=2005001653&ADTAG=qqexchange&tabs_index=1&navTab=68"
)

MOBILE_QQMUSIC_UA = (
    "Mozilla/5.0 (Linux; Android 13; Pixel 7 Build/TQ3A.230901.001; wv) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/116.0.0.0 "
    "Mobile Safari/537.36 QQMUSIC/13060508"
)

SIGNIN_ACT_ID = "Z25hHGi"
SIGNIN_SCENES_ID = "2"
TASK_ACT_ID = "Z1NRf2o"
EARN_PAGE_ID = "18NtBy"
EXCHANGE_PAGE_ID = "Zicb9v"
EARN_TASK_FLOOR_IDS = (193, 104, 123, 71, 144)
DEFAULT_TASK_MODULE_IDS = ("ZGp4ja", "Z1igNGg")
QQ_LEVEL_GIFT_TYPE = 13

# 提前 5 分钟认为会话将过期并触发刷新
SESSION_EXPIRY_BUFFER_SECONDS = 300

# ActTaskNewSvr 任务状态枚举：0=LOCKED, 1=DOING/TODO, 2=DONE/WAITTOGET, 3=GOT
TASK_STATE_LOCKED = 0
TASK_STATE_DOING = 1
TASK_STATE_CLAIMABLE = 2
TASK_STATE_CLAIMED = 3

# ActCenterSignNewSvr 签到任务状态枚举：0=DOING, 1=GOT, 2=GET/DONE
SIGN_TASK_STATE_DOING = 0
SIGN_TASK_STATE_CLAIMED = 1
SIGN_TASK_STATE_CLAIMABLE = 2

# 兑换商品状态枚举：1=Incomplete(可兑), 2=Completed(已兑), 3=NoStockLeft(无库存)
GIFT_STATUS_AVAILABLE = 1
GIFT_STATUS_COMPLETED = 2
GIFT_STATUS_NO_STOCK = 3

# 非领奖类跳转活动任务类型（例如红包雨入口），避免误调 AwardTaskPrize
NON_CLAIMABLE_TASK_TYPES = frozenset({20})


# ------------------------------------------------------------- session helpers
def is_music_session_valid(
    session: Any,
    *,
    now: Optional[float] = None,
    buffer_seconds: int = SESSION_EXPIRY_BUFFER_SECONDS,
) -> bool:
    """检查缓存的 QQ 音乐会话是否包含必要凭证且尚未过期。"""
    if not isinstance(session, dict):
        return False
    musickey = str(session.get("musickey") or session.get("qm_keyst") or "").strip()
    musicid = str(session.get("str_musicid") or session.get("musicid") or "").strip()
    if not musickey or not musicid:
        return False

    expired_at = session.get("expired_at")
    if expired_at is not None:
        try:
            exp_ts = float(expired_at)
        except (TypeError, ValueError):
            return False
        current_ts = time.time() if now is None else float(now)
        if exp_ts > 0 and exp_ts <= current_ts + max(0, buffer_seconds):
            return False
    return True


def _session_musicid(session: dict[str, Any], fallback_uin: str = "") -> str:
    raw = session.get("str_musicid") or session.get("musicid") or fallback_uin
    return str(raw or "").strip()


def _session_musickey(session: dict[str, Any]) -> str:
    return str(session.get("musickey") or session.get("qm_keyst") or "").strip()


def ensure_music_cookies(
    session: dict[str, Any],
    uin: str = "",
) -> list[dict[str, Any]]:
    """规范化 QQ 音乐会话 Cookie，补齐 .y.qq.com 必备认证字段。"""
    cookies: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for item in session.get("cookies") or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        value = item.get("value")
        if not name or value is None:
            continue
        domain = str(item.get("domain") or ".y.qq.com")
        key = (name, domain)
        if key in seen:
            continue
        seen.add(key)
        cookies.append(
            {
                "name": name,
                "value": str(value),
                "domain": domain,
                "path": str(item.get("path") or "/"),
                "secure": bool(item.get("secure", False)),
            }
        )

    musickey = _session_musickey(session)
    musicid = _session_musicid(session, fallback_uin=uin)
    euin = ""
    for c in cookies:
        if c["name"] == "euin" and c["value"]:
            euin = c["value"]
            break

    required = [
        ("qqmusic_key", musickey),
        ("qm_keyst", musickey),
        ("uin", musicid),
        ("tmeLoginType", "2"),
    ]
    if euin:
        required.append(("euin", euin))

    for cname, cval in required:
        if not cval:
            continue
        if (cname, ".y.qq.com") not in seen and not any(
            c["name"] == cname and c["domain"].endswith("y.qq.com") for c in cookies
        ):
            cookies.append(
                {
                    "name": cname,
                    "value": cval,
                    "domain": ".y.qq.com",
                    "path": "/",
                    "secure": True,
                }
            )
            seen.add((cname, ".y.qq.com"))

    return cookies


def build_cdp_music_cookies(
    session: dict[str, Any],
    uin: str = "",
) -> list[dict[str, Any]]:
    """构造用于 Edge CDP 注入的 QQ 音乐 Cookie（同时覆盖 .y.qq.com 与 .qq.com）。"""
    cookies = ensure_music_cookies(session, uin=uin)
    existing = {(c["name"], c["domain"]) for c in cookies}

    musickey = _session_musickey(session)
    musicid = _session_musicid(session, fallback_uin=uin)
    euin = next((c["value"] for c in cookies if c["name"] == "euin" and c["value"]), "")

    for dom in (".y.qq.com", ".qq.com"):
        for cname, cval in (
            ("qqmusic_key", musickey),
            ("qm_keyst", musickey),
            ("uin", musicid),
            ("euin", euin),
            ("tmeLoginType", "2"),
        ):
            if cval and (cname, dom) not in existing:
                cookies.append(
                    {
                        "name": cname,
                        "value": cval,
                        "domain": dom,
                        "path": "/",
                        "secure": True,
                    }
                )
                existing.add((cname, dom))
    return cookies


def sanitize_session_meta(
    session: dict[str, Any],
    *,
    source: str,
    persisted: bool,
) -> dict[str, Any]:
    """返回不含任何敏感密钥/Cookie 的会话元数据，供 TaskResult.details 安全回传。"""
    musicid = _session_musicid(session)
    return {
        "musicid": session.get("musicid") or (int(musicid) if musicid.isdigit() else musicid),
        "str_musicid": musicid,
        "expired_at": session.get("expired_at"),
        "source": source,
        "has_musickey": bool(_session_musickey(session)),
        "cookie_count": len(session.get("cookies") or []),
        "persisted": bool(persisted),
    }


def _session_payload_for_store(session: dict[str, Any], uin: str) -> dict[str, Any]:
    """整理持久化到 AppStore 的 music_session 字典（不包含日志输出）。"""
    musickey = _session_musickey(session)
    musicid = _session_musicid(session, fallback_uin=uin)
    cookies = ensure_music_cookies(session, uin=uin)
    return {
        "musicid": session.get("musicid") or (int(musicid) if musicid.isdigit() else musicid),
        "str_musicid": musicid,
        "musickey": musickey,
        "qm_keyst": musickey,
        "expired_at": session.get("expired_at"),
        "cookies": cookies,
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    }


# ----------------------------------------------------------- store compat layer
def _get_cached_music_session(store: Any, uin: str) -> Optional[dict[str, Any]]:
    """从 AppStore 安全读取缓存的 music_session（兼容新旧 AppStore）。"""
    if store is None:
        return None

    dedicated = getattr(store, "get_music_session", None)
    if callable(dedicated):
        try:
            sess = dedicated(str(uin))
            if isinstance(sess, dict):
                return sess
        except Exception:
            pass

    get_acc = getattr(store, "get_account_state", None)
    if callable(get_acc):
        try:
            acc = get_acc(str(uin)) or {}
            sess = acc.get("music_session")
            if isinstance(sess, dict):
                return sess
        except Exception:
            pass
    return None


def _save_music_session(store: Any, uin: str, session: dict[str, Any]) -> bool:
    """将 QQ 音乐会话持久化到 AppStore（兼容新旧 AppStore）。"""
    if store is None:
        return False

    payload = _session_payload_for_store(session, uin)
    dedicated = getattr(store, "save_music_session", None)
    if callable(dedicated):
        try:
            dedicated(str(uin), payload)
            return True
        except TypeError:
            try:
                dedicated(str(uin), music_session=payload)
                return True
            except Exception:
                return False
        except Exception:
            return False

    load_unlocked = getattr(store, "_load_state_unlocked", None)
    save_unlocked = getattr(store, "_save_state_unlocked", None)
    ensure_acc = getattr(store, "_ensure_account", None)
    if callable(load_unlocked) and callable(save_unlocked) and callable(ensure_acc):
        lock = getattr(store, "_lock", None)
        cm = lock if lock is not None else nullcontext()
        try:
            with cm:
                state = load_unlocked()
                acc = ensure_acc(state, str(uin))
                acc["music_session"] = payload
                save_unlocked(state)
            return True
        except Exception:
            return False
    return False


def _has_music_done_today(store: Any, uin: str) -> bool:
    """检查今日 QQ 音乐日常任务是否已执行完成（兼容新旧 AppStore）。"""
    if store is None:
        return False

    for method_name in ("has_music_done_today", "has_music_completed_today"):
        fn = getattr(store, method_name, None)
        if callable(fn):
            try:
                return bool(fn(str(uin)))
            except Exception:
                pass

    generic = getattr(store, "has_task_done_today", None)
    if callable(generic):
        try:
            return bool(generic(str(uin), "music"))
        except Exception:
            pass

    rec = _get_cached_music_record(store, uin)
    return bool(rec.get("success"))


def _get_cached_music_record(store: Any, uin: str) -> dict[str, Any]:
    if store is None:
        return {}
    get_acc = getattr(store, "get_account_state", None)
    if not callable(get_acc):
        return {}
    try:
        acc = get_acc(str(uin)) or {}
    except Exception:
        return {}
    day = today_str()
    rec = (acc.get("music") or {}).get(day)
    if isinstance(rec, dict):
        return rec
    daily = ((acc.get("daily_tasks") or {}).get("music") or {}).get(day)
    return daily if isinstance(daily, dict) else {}


def _record_music_done(store: Any, uin: str, summary: dict[str, Any]) -> None:
    """记录今日 QQ 音乐任务完成状态（兼容新旧 AppStore）。"""
    if store is None:
        return

    for method_name in ("record_music", "record_music_run"):
        fn = getattr(store, method_name, None)
        if callable(fn):
            try:
                fn(str(uin), summary)
                return
            except TypeError:
                try:
                    fn(str(uin))
                    return
                except Exception:
                    pass
            except Exception:
                pass

    generic = getattr(store, "record_task_done", None)
    if callable(generic):
        try:
            generic(str(uin), "music", summary)
            return
        except TypeError:
            try:
                generic(str(uin), "music")
                return
            except Exception:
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
                rec = dict(summary)
                rec["success"] = True
                rec["updated_at"] = datetime.now().isoformat(timespec="seconds")
                acc.setdefault("music", {})[day] = rec
                save_unlocked(state)
        except Exception:
            pass


# --------------------------------------------------------------- musicu client
def build_musicu_comm(
    musicid: str,
    musickey: str,
    *,
    ct: int = 23,
    cv: int = 0,
    platform: str = "h5",
    mesh_devops: Optional[str] = "DevopsBase",
) -> dict[str, Any]:
    """构造 QQ 音乐 musicu.fcg 请求的公共 comm 参数。"""
    comm: dict[str, Any] = {
        "g_tk": g_tk(musickey),
        "uin": int(musicid) if str(musicid).isdigit() else 0,
        "format": "json",
        "inCharset": "utf-8",
        "outCharset": "utf-8",
        "notice": 0,
        "platform": platform,
        "needNewCode": 1,
        "ct": ct,
        "cv": cv,
        "tmeLoginType": 2,
    }
    if mesh_devops:
        comm["mesh_devops"] = mesh_devops
    return comm


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _is_explicit_true(value: Any) -> bool:
    """严格解析显式开启开关，避免字符串 'false'/'0' 被 bool() 误判为 True。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value == 1
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes", "on")
    return False


def _parse_json_maybe(raw: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


class QQMusicClient:
    """QQ 音乐 musicu.fcg HTTP 协议客户端。"""

    def __init__(
        self,
        session: dict[str, Any],
        *,
        uin: str = "",
        timeout: float = 15.0,
        http_post: Optional[Callable[..., Any]] = None,
    ):
        self.session = session
        self.uin = str(uin or "")
        self.timeout = timeout
        self._post = http_post or requests.post
        self.musicid = _session_musicid(session, fallback_uin=self.uin)
        self.musickey = _session_musickey(session)
        self.cookies = ensure_music_cookies(session, uin=self.uin)

    def _headers(self, *, mobile: bool = True) -> dict[str, str]:
        referer = "https://i2.y.qq.com/" if mobile else "https://y.qq.com/"
        origin = "https://i2.y.qq.com" if mobile else "https://y.qq.com"
        return {
            "User-Agent": MOBILE_QQMUSIC_UA if mobile else UA,
            "Referer": referer,
            "Origin": origin,
            "Cookie": cookie_header(self.cookies, "y.qq.com"),
            "Content-Type": "application/json",
        }

    def call(
        self,
        reqs: dict[str, dict[str, Any]],
        *,
        ct: int = 23,
        cv: int = 0,
        platform: str = "h5",
        mesh_devops: Optional[str] = "DevopsBase",
        mobile: bool = True,
    ) -> dict[str, Any]:
        """发送一次 musicu.fcg 批量 RPC 请求并返回 JSON 字典。"""
        comm = build_musicu_comm(
            self.musicid,
            self.musickey,
            ct=ct,
            cv=cv,
            platform=platform,
            mesh_devops=mesh_devops,
        )
        payload = {"comm": comm, **reqs}
        try:
            resp = self._post(
                MUSICU_URL,
                headers=self._headers(mobile=mobile),
                json=payload,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise RuntimeError(f"musicu.fcg 网络请求失败: {exc}") from exc

        if getattr(resp, "status_code", None) != 200:
            raise RuntimeError(f"musicu.fcg 返回 HTTP {getattr(resp, 'status_code', '?')}")

        try:
            data = resp.json()
        except ValueError as exc:
            raise RuntimeError(f"musicu.fcg 响应非合法 JSON: {exc}") from exc

        if not isinstance(data, dict):
            raise RuntimeError("musicu.fcg 响应格式异常")
        return data

    # ------------------------------------------------------------ user verify
    def get_login_user_info(self) -> dict[str, Any]:
        """调用 music.UserInfo.userInfoServer.GetLoginUserInfo 校验会话并读取昵称。"""
        body = self.call(
            {
                "user": {
                    "module": "music.UserInfo.userInfoServer",
                    "method": "GetLoginUserInfo",
                    "param": {},
                }
            },
            ct=24,
            cv=0,
            platform="yqq",
            mesh_devops=None,
            mobile=False,
        )
        top_code = _safe_int(body.get("code"), -1)
        user_blk = body.get("user") if isinstance(body.get("user"), dict) else {}
        req_code = _safe_int(user_blk.get("code"), -1)
        data = user_blk.get("data") if isinstance(user_blk.get("data"), dict) else {}
        info = data.get("info") if isinstance(data.get("info"), dict) else {}
        ret_code = _safe_int(info.get("retCode", data.get("retCode", 0)), 0)
        nick = str(info.get("nick") or "").strip()
        err_msg = str(data.get("errMsg") or user_blk.get("msg") or body.get("msg") or "")
        ok = top_code == 0 and req_code == 0 and ret_code == 0 and bool(info)
        return {
            "ok": ok,
            "top_code": top_code,
            "code": req_code,
            "ret_code": ret_code,
            "nick": nick,
            "musicid": self.musicid,
            "err_msg": err_msg,
        }

    # ---------------------------------------------------------------- sign-in
    def get_sign_in_status(
        self,
        *,
        act_id: str = SIGNIN_ACT_ID,
        scenes_id: str = SIGNIN_SCENES_ID,
    ) -> dict[str, Any]:
        """查询金币中心签到摘要、签到奖励列表与日历。"""
        body = self.call(
            {
                "summary": {
                    "module": "music.actCenter.ActCenterSignNewSvr",
                    "method": "GetSignInSummary",
                    "param": {"ActID": act_id},
                },
                "tasks": {
                    "module": "music.actCenter.ActCenterSignNewSvr",
                    "method": "GetSignInTaskList",
                    "param": {"ActID": act_id, "ScenesID": scenes_id},
                },
                "calendar": {
                    "module": "music.actCenter.ActCenterSignNewSvr",
                    "method": "GetSignInCalendar",
                    "param": {"ActID": act_id},
                },
            },
            ct=23,
            cv=0,
            platform="h5",
            mesh_devops="DevopsBase",
        )
        sum_blk = body.get("summary") if isinstance(body.get("summary"), dict) else {}
        sum_data = sum_blk.get("data") if isinstance(sum_blk.get("data"), dict) else {}
        info = sum_data.get("Info") if isinstance(sum_data.get("Info"), dict) else {}

        sum_code = _safe_int(sum_blk.get("code"), -1)
        sum_ret = _safe_int(sum_data.get("retCode"), -1)

        task_blk = body.get("tasks") if isinstance(body.get("tasks"), dict) else {}
        task_data = task_blk.get("data") if isinstance(task_blk.get("data"), dict) else {}
        task_list_info = (
            task_data.get("TaskListInfo")
            if isinstance(task_data.get("TaskListInfo"), dict)
            else {}
        )
        task_groups = (
            task_list_info.get("TaskList")
            if isinstance(task_list_info.get("TaskList"), dict)
            else {}
        )

        claimable_prizes: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for group_name in (
            "ContinueTaskList",
            "WeekTaskList",
            "MonthTaskList",
            "YearTaskList",
            "AccTaskList",
        ):
            group = task_groups.get(group_name)
            if not isinstance(group, dict):
                continue
            for item in group.values():
                if not isinstance(item, dict):
                    continue
                tid = str(item.get("ID") or "").strip()
                if not tid or tid in seen_ids:
                    continue
                state = _safe_int(item.get("State"), -1)
                if state == SIGN_TASK_STATE_CLAIMABLE:
                    seen_ids.add(tid)
                    prizes = [
                        str(p.get("Name") or "")
                        for p in (item.get("PrizeList") or [])
                        if isinstance(p, dict) and p.get("Name")
                    ]
                    claimable_prizes.append(
                        {
                            "task_id": tid,
                            "group": group_name,
                            "name": str(item.get("Name") or tid),
                            "state": state,
                            "prizes": prizes,
                        }
                    )

        cal_blk = body.get("calendar") if isinstance(body.get("calendar"), dict) else {}
        cal_data = cal_blk.get("data") if isinstance(cal_blk.get("data"), dict) else {}
        sign_days = cal_data.get("SignInDay") if isinstance(cal_data.get("SignInDay"), list) else []

        return {
            "ok": _safe_int(body.get("code"), -1) == 0 and sum_code == 0 and sum_ret == 0,
            "code": sum_code,
            "ret_code": sum_ret,
            "ret_msg": str(sum_data.get("retMsg") or ""),
            "is_signed_in": _safe_int(info.get("IsSignIn"), 0) == 1,
            "continue_days": _safe_int(info.get("ContinueSignInCount"), 0),
            "month_days": _safe_int(info.get("MonthSignInCount"), 0),
            "acc_days": _safe_int(info.get("AccSignInCount"), 0),
            "last_sign_in_day": _safe_int(info.get("LastSignInDay"), 0),
            "calendar_count": len(sign_days),
            "claimable_prizes": claimable_prizes,
        }

    def sign_in(
        self,
        *,
        act_id: str = SIGNIN_ACT_ID,
        scenes_id: str = SIGNIN_SCENES_ID,
    ) -> dict[str, Any]:
        """执行金币中心每日签到（ActCenterSignNewSvr.SignIn）。"""
        body = self.call(
            {
                "req_0": {
                    "module": "music.actCenter.ActCenterSignNewSvr",
                    "method": "SignIn",
                    "param": {"ActID": act_id, "ScenesID": scenes_id},
                }
            },
            ct=23,
            cv=0,
            platform="h5",
            mesh_devops="DevopsBase",
        )
        top_code = _safe_int(body.get("code"), -1)
        blk = body.get("req_0") if isinstance(body.get("req_0"), dict) else {}
        req_code = _safe_int(blk.get("code"), -1)
        data = blk.get("data") if isinstance(blk.get("data"), dict) else {}
        ret_code = _safe_int(data.get("retCode"), -1 if req_code != 0 else 0)
        ret_msg = str(data.get("retMsg") or blk.get("msg") or "")
        ok = top_code == 0 and req_code == 0 and ret_code == 0
        needs_fallback = (not ok) and (ret_code == 100002 or top_code != 0 or req_code != 0)
        return {
            "ok": ok,
            "top_code": top_code,
            "code": req_code,
            "ret_code": ret_code,
            "ret_msg": ret_msg,
            "needs_mobile_fallback": needs_fallback,
        }

    def award_sign_in_prize(
        self,
        task_id: str,
        *,
        act_id: str = SIGNIN_ACT_ID,
    ) -> dict[str, Any]:
        """领取签到奖励（ActCenterSignNewSvr.AwardPrize）。"""
        body = self.call(
            {
                "req_0": {
                    "module": "music.actCenter.ActCenterSignNewSvr",
                    "method": "AwardPrize",
                    "param": {"ActID": act_id, "TaskID": str(task_id)},
                }
            },
            ct=23,
            cv=0,
            platform="h5",
            mesh_devops="DevopsBase",
        )
        top_code = _safe_int(body.get("code"), -1)
        blk = body.get("req_0") if isinstance(body.get("req_0"), dict) else {}
        req_code = _safe_int(blk.get("code"), -1)
        data = blk.get("data") if isinstance(blk.get("data"), dict) else {}
        ret_code = _safe_int(data.get("retCode"), -1 if req_code != 0 else 0)
        ret_msg = str(data.get("retMsg") or blk.get("msg") or "")
        return {
            "ok": top_code == 0 and req_code == 0 and ret_code == 0,
            "code": req_code,
            "ret_code": ret_code,
            "ret_msg": ret_msg,
            "task_id": str(task_id),
        }

    # ----------------------------------------------------------- coins & tasks
    def get_coin_balance(self) -> dict[str, Any]:
        """查询当前金币余额（PointWithdrawSvr + ActiveCenterZoneSvr 双源兜底）。"""
        body = self.call(
            {
                "withdraw": {
                    "module": "music.adsEarning.PointWithdrawSvr",
                    "method": "QueryWithdrawTierInfo",
                    "param": {"placeholder": ""},
                },
                "zone": {
                    "module": "music.activeCenter.ActiveCenterZoneSvr",
                    "method": "GetFloors",
                    "param": {"release": 1, "withDuiba": True},
                },
            },
            ct=23,
            cv=0,
            platform="h5",
            mesh_devops="DevopsBase",
        )
        w_blk = body.get("withdraw") if isinstance(body.get("withdraw"), dict) else {}
        w_data = w_blk.get("data") if isinstance(w_blk.get("data"), dict) else {}
        point_balance = (
            _safe_int(w_data.get("pointBalance"), 0)
            if w_blk.get("code") == 0 and "pointBalance" in w_data
            else None
        )
        can_withdraw = (
            _safe_int(w_data.get("canWithdrawAmount"), 0)
            if w_blk.get("code") == 0 and "canWithdrawAmount" in w_data
            else None
        )

        z_blk = body.get("zone") if isinstance(body.get("zone"), dict) else {}
        z_data = z_blk.get("data") if isinstance(z_blk.get("data"), dict) else {}
        usr_info = z_data.get("UsrInfo") if isinstance(z_data.get("UsrInfo"), dict) else {}
        total_score = (
            _safe_int(usr_info.get("TotalScore"), 0)
            if z_blk.get("code") == 0 and "TotalScore" in usr_info
            else None
        )
        zone_floors = z_data.get("Floors") if isinstance(z_data.get("Floors"), list) else []

        effective_coins = (
            point_balance
            if point_balance is not None
            else (total_score if total_score is not None else 0)
        )
        return {
            "ok": (point_balance is not None) or (total_score is not None),
            "coins": effective_coins,
            "point_balance": point_balance,
            "total_score": total_score,
            "can_withdraw_amount": can_withdraw,
            "zone_floors": zone_floors,
        }

    def query_daily_tasks(
        self,
        *,
        zone_floors: Optional[list[dict[str, Any]]] = None,
        floor_ids: Iterable[int] = EARN_TASK_FLOOR_IDS,
        module_ids: Iterable[str] = DEFAULT_TASK_MODULE_IDS,
    ) -> list[dict[str, Any]]:
        """汇总查询金币中心日常任务（FloorManagerSvr + ActiveCenterZoneSvr + ActTaskNewSvr）。"""
        tasks: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()

        def _ingest_module(act_id: str, mod: dict[str, Any]) -> None:
            if not isinstance(mod, dict):
                return
            mod_id = str(mod.get("ID") or "")
            mod_name = str(mod.get("Name") or "")
            for raw_task in mod.get("TaskList") or []:
                if not isinstance(raw_task, dict):
                    continue
                tid = str(raw_task.get("ID") or "").strip()
                if not tid:
                    continue
                dedup_key = (act_id, tid)
                if dedup_key in seen:
                    continue
                seen.add(dedup_key)

                state = _safe_int(raw_task.get("State"), 0)
                progress = _safe_int(raw_task.get("Progress"), 0)
                target_num = _safe_int(raw_task.get("TargetNum"), 0)
                finish_time = _safe_int(raw_task.get("TaskFinishTime"), 0)
                max_times = _safe_int(raw_task.get("TaskMaxTimes"), 0)
                task_type = _safe_int(raw_task.get("Type"), 0)
                prize_names = [
                    str(p.get("Name") or "")
                    for p in (raw_task.get("PrizeList") or [])
                    if isinstance(p, dict) and p.get("Name")
                ]
                progress_ok = target_num <= 0 or progress >= target_num
                claimable = (
                    state == TASK_STATE_CLAIMABLE
                    and progress_ok
                    and task_type not in NON_CLAIMABLE_TASK_TYPES
                )
                tasks.append(
                    {
                        "act_id": act_id,
                        "module_id": mod_id,
                        "module_name": mod_name,
                        "task_id": tid,
                        "name": str(raw_task.get("Name") or tid).strip(),
                        "state": state,
                        "progress": progress,
                        "target_num": target_num,
                        "finish_time": finish_time,
                        "max_times": max_times,
                        "task_type": task_type,
                        "button_text": str(raw_task.get("ButtonText") or ""),
                        "prize_names": prize_names,
                        "claimable": claimable,
                    }
                )

        def _ingest_floors(floors: list[Any]) -> None:
            for fl in floors or []:
                if not isinstance(fl, dict):
                    continue
                for item in fl.get("ItemList") or []:
                    if not isinstance(item, dict):
                        continue
                    rc = _parse_json_maybe(item.get("ResourceConf"))
                    if not isinstance(rc, dict):
                        continue
                    act_id = str(rc.get("ActID") or TASK_ACT_ID)
                    mod = rc.get("ActTaskModule")
                    if isinstance(mod, dict):
                        _ingest_module(act_id, mod)

        # 1. FloorManagerSvr 赚金币页核心任务楼层
        fl_ids = list(floor_ids)
        if fl_ids:
            try:
                f_body = self.call(
                    {
                        "floors": {
                            "module": "music.activeCenter.FloorManagerSvr",
                            "method": "GetFloors",
                            "param": {
                                "Release": 1,
                                "PageID": EARN_PAGE_ID,
                                "PersonalityMode": 1,
                                "FloorIDs": fl_ids,
                            },
                        }
                    },
                    ct=23,
                    cv=0,
                    platform="h5",
                    mesh_devops="DevopsCoinCenter3",
                )
                f_data = ((f_body.get("floors") or {}).get("data")) or {}
                _ingest_floors(f_data.get("Floors") or [])
            except Exception:
                pass

        # 2. ActiveCenterZoneSvr 通用楼层（复用已查到的或单独查询）
        if zone_floors is not None:
            _ingest_floors(zone_floors)
        else:
            try:
                z_body = self.call(
                    {
                        "zone": {
                            "module": "music.activeCenter.ActiveCenterZoneSvr",
                            "method": "GetFloors",
                            "param": {"release": 1, "withDuiba": True},
                        }
                    },
                    ct=23,
                    cv=0,
                    platform="h5",
                    mesh_devops="DevopsBase",
                )
                z_data = ((z_body.get("zone") or {}).get("data")) or {}
                _ingest_floors(z_data.get("Floors") or [])
            except Exception:
                pass

        # 3. ActTaskNewSvr 指定任务模块（如定时宝箱 ZGp4ja、商城任务 Z1igNGg）
        mod_ids = list(module_ids)
        if mod_ids:
            try:
                m_body = self.call(
                    {
                        "modules": {
                            "module": "music.activeCenter.ActTaskNewSvr",
                            "method": "GetTaskModules",
                            "param": {
                                "actID": TASK_ACT_ID,
                                "taskModuleIDs": mod_ids,
                            },
                        }
                    },
                    ct=23,
                    cv=0,
                    platform="h5",
                    mesh_devops="DevopsBase",
                )
                m_data = ((m_body.get("modules") or {}).get("data")) or {}
                task_modules = m_data.get("taskModules") or {}
                if isinstance(task_modules, dict):
                    for mod in task_modules.values():
                        _ingest_module(TASK_ACT_ID, mod)
            except Exception:
                pass

        return tasks

    def award_task_prize(self, act_id: str, task_id: str) -> dict[str, Any]:
        """领取已完成任务的奖励（ActTaskNewSvr.AwardTaskPrize）。"""
        # 注意字段大小写：actID（小写 a）与 TaskID（大写 T），与线上 H5 bundle 一致
        body = self.call(
            {
                "req_0": {
                    "module": "music.activeCenter.ActTaskNewSvr",
                    "method": "AwardTaskPrize",
                    "param": {
                        "actID": str(act_id),
                        "TaskID": str(task_id),
                    },
                }
            },
            ct=23,
            cv=0,
            platform="h5",
            mesh_devops="DevopsBase",
        )
        top_code = _safe_int(body.get("code"), -1)
        blk = body.get("req_0") if isinstance(body.get("req_0"), dict) else {}
        req_code = _safe_int(blk.get("code"), -1)
        data = blk.get("data") if isinstance(blk.get("data"), dict) else {}
        ret_code = _safe_int(data.get("retCode"), -1 if req_code != 0 else 0)
        needs_sign = req_code == 500031
        ret_msg = str(data.get("retMsg") or blk.get("msg") or "")
        if not ret_msg and needs_sign:
            ret_msg = "网关要求签名上下文(code=500031)"
        return {
            "ok": top_code == 0 and req_code == 0 and ret_code == 0,
            "code": req_code,
            "ret_code": ret_code,
            "ret_msg": ret_msg,
            "needs_sign": needs_sign,
            "award_value": data.get("awardValue"),
            "act_id": str(act_id),
            "task_id": str(task_id),
        }

    # ------------------------------------------------------- QQ level exchange
    def find_qq_level_exchange_gift(self) -> Optional[dict[str, Any]]:
        """在金币兑换页（PageID=Zicb9v）中定位 QQ 等级加速商品（item.type == 13）。"""
        body = self.call(
            {
                "ex": {
                    "module": "music.activeCenter.FloorManagerSvr",
                    "method": "GetFloors",
                    "param": {
                        "Release": 1,
                        "PageID": EXCHANGE_PAGE_ID,
                        "PersonalityMode": 1,
                    },
                }
            },
            ct=23,
            cv=0,
            platform="h5",
            mesh_devops="Devops127338614",
        )
        ex_blk = body.get("ex") if isinstance(body.get("ex"), dict) else {}
        ex_data = ex_blk.get("data") if isinstance(ex_blk.get("data"), dict) else {}
        floors = ex_data.get("Floors") if isinstance(ex_data.get("Floors"), list) else []

        def _extract_gift(candidate: Any) -> Optional[dict[str, Any]]:
            if not isinstance(candidate, dict):
                return None
            item_info = candidate.get("item")
            if not isinstance(item_info, dict):
                return None
            item_type = _safe_int(item_info.get("type"), -1)
            item_name = str(item_info.get("name") or "")
            if item_type == QQ_LEVEL_GIFT_TYPE or "QQ等级加速" in item_name:
                return {
                    "task_id": _safe_int(candidate.get("taskID"), 0),
                    "name": item_name or "QQ等级加速",
                    "sub_title": str(item_info.get("subTitle") or ""),
                    "cost": _safe_int(candidate.get("cost"), 0),
                    "price": _safe_int(candidate.get("price"), 0),
                    "status": _safe_int(candidate.get("status"), GIFT_STATUS_AVAILABLE),
                    "type": item_type,
                }
            return None

        for fl in floors:
            if not isinstance(fl, dict):
                continue
            for item in fl.get("ItemList") or []:
                if not isinstance(item, dict):
                    continue
                rc = _parse_json_maybe(item.get("ResourceConf"))
                if not isinstance(rc, dict):
                    continue
                direct = _extract_gift(rc)
                if direct and direct["task_id"] > 0:
                    return direct
                # 嵌套子楼层（例如 Fid=69 -> Fid=68 免费绿钻 -> QQ等级加速）
                for sub_item in rc.get("ItemList") or []:
                    if not isinstance(sub_item, dict):
                        continue
                    sub_rc = _parse_json_maybe(sub_item.get("ResourceConf"))
                    found = _extract_gift(sub_rc)
                    if found and found["task_id"] > 0:
                        return found
        return None

    def exchange_qq_level(self, gift: dict[str, Any]) -> dict[str, Any]:
        """执行金币兑换 QQ 等级加速（仅在配置显式开启且金币充足时调用）。

        优先调用线上 H5 doExchangeForQQLevel 使用的
        music.pointcgi.ExchangeCgi.QQAccelerateTaskFulfillment；
        仅当主接口返回协议/路由级错误时回退 ActiveCenterExchangeSvr.ExchangeGift。
        """
        task_id = _safe_int(gift.get("task_id"), 0)
        if task_id <= 0:
            return {"ok": False, "code": -1, "ret_code": -1, "ret_msg": "无效的兑换商品 taskID"}

        body = self.call(
            {
                "req_0": {
                    "module": "music.pointcgi.ExchangeCgi",
                    "method": "QQAccelerateTaskFulfillment",
                    "param": {"taskID": task_id},
                }
            },
            ct=23,
            cv=0,
            platform="h5",
            mesh_devops="DevopsBase",
        )
        top_code = _safe_int(body.get("code"), -1)
        blk = body.get("req_0") if isinstance(body.get("req_0"), dict) else {}
        req_code = _safe_int(blk.get("code"), -1)
        data = blk.get("data") if isinstance(blk.get("data"), dict) else {}
        ret_code = _safe_int(data.get("retCode", data.get("code", 0)), 0)
        ret_msg = str(data.get("msg") or data.get("retMsg") or blk.get("msg") or "")

        if top_code == 0 and req_code == 0 and ret_code == 0:
            return {
                "ok": True,
                "endpoint": "QQAccelerateTaskFulfillment",
                "code": req_code,
                "ret_code": ret_code,
                "ret_msg": ret_msg or "兑换成功",
                "task_id": task_id,
            }

        # 若为业务级拒绝（如金币不足、今日已兑换、无库存），绝不重试避免风险
        if top_code == 0 and req_code == 0 and ret_code != 0:
            return {
                "ok": False,
                "endpoint": "QQAccelerateTaskFulfillment",
                "code": req_code,
                "ret_code": ret_code,
                "ret_msg": ret_msg or f"兑换失败(retCode={ret_code})",
                "task_id": task_id,
            }

        # 仅在网关路由/接口不存在等协议层错误时回退 ActiveCenterExchangeSvr.ExchangeGift
        fb_body = self.call(
            {
                "req_0": {
                    "module": "music.activeCenter.ActiveCenterExchangeSvr",
                    "method": "ExchangeGift",
                    "param": {"taskID": task_id, "TaskID": task_id},
                }
            },
            ct=23,
            cv=0,
            platform="h5",
            mesh_devops="DevopsBase",
        )
        fb_top = _safe_int(fb_body.get("code"), -1)
        fb_blk = fb_body.get("req_0") if isinstance(fb_body.get("req_0"), dict) else {}
        fb_req = _safe_int(fb_blk.get("code"), -1)
        fb_data = fb_blk.get("data") if isinstance(fb_blk.get("data"), dict) else {}
        fb_ret = _safe_int(fb_data.get("retCode", fb_data.get("code", 0)), 0)
        fb_msg = str(fb_data.get("retMsg") or fb_data.get("msg") or fb_blk.get("msg") or "")
        return {
            "ok": fb_top == 0 and fb_req == 0 and fb_ret == 0,
            "endpoint": "ExchangeGift",
            "code": fb_req,
            "ret_code": fb_ret,
            "ret_msg": fb_msg or f"兑换失败(code={fb_req}, retCode={fb_ret})",
            "task_id": task_id,
        }


# ----------------------------------------------------------- CDP mobile fallback
def _sign_in_via_cdp(ctx: TaskContext, session: dict[str, Any]) -> dict[str, Any]:
    """当 HTTP 签到返回 100002 或需要移动 H5 上下文时，使用独立移动 Edge CDP 完成签到。"""
    factory = ctx.browser_factory or EdgeCDPClient
    cdp_cookies = build_cdp_music_cookies(session, uin=ctx.uin)

    try:
        browser = factory(headless=ctx.headless, window_size=(390, 844))
    except TypeError:
        browser = factory(headless=ctx.headless)

    signed_via_cdp = False
    captured_ret: Optional[int] = None
    captured_msg = ""

    with browser:
        browser.send(
            "Emulation.setDeviceMetricsOverride",
            {
                "width": 390,
                "height": 844,
                "deviceScaleFactor": 3,
                "mobile": True,
            },
        )
        browser.send(
            "Emulation.setUserAgentOverride",
            {"userAgent": MOBILE_QQMUSIC_UA},
        )
        browser.set_cookies(cdp_cookies)
        browser.clear_events()
        browser.navigate(COIN_CENTER_EARN_URL, settle_seconds=6.0, timeout=30.0)
        browser.drain_events(duration=2.5)

        def _scan_events() -> tuple[bool, Optional[int], str]:
            reqs: dict[str, str] = {}
            for ev in browser.events:
                if ev.get("method") != "Network.requestWillBeSent":
                    continue
                params = ev.get("params") or {}
                req = params.get("request") or {}
                url = str(req.get("url") or "")
                post_data = str(req.get("postData") or "")
                if ("musics.fcg" in url or "musicu.fcg" in url) and (
                    "ActCenterSignNewSvr" in post_data
                ):
                    reqs[params.get("requestId", "")] = post_data

            ok_flag = False
            ret_val: Optional[int] = None
            msg_val = ""
            for rid, pd in reqs.items():
                if not rid:
                    continue
                try:
                    body = json.loads(browser.get_response_body(rid))
                except Exception:
                    continue
                if not isinstance(body, dict):
                    continue
                req_json = _parse_json_maybe(pd)
                if isinstance(req_json, dict):
                    for rk, rspec in req_json.items():
                        if rk == "comm" or not isinstance(rspec, dict):
                            continue
                        if rspec.get("module") != "music.actCenter.ActCenterSignNewSvr":
                            continue
                        method = rspec.get("method")
                        blk = body.get(rk) if isinstance(body.get(rk), dict) else {}
                        data = blk.get("data") if isinstance(blk.get("data"), dict) else {}
                        if method == "SignIn":
                            ret_val = _safe_int(data.get("retCode"), -1)
                            msg_val = str(data.get("retMsg") or "")
                            if body.get("code") == 0 and blk.get("code") == 0 and ret_val == 0:
                                ok_flag = True
                        elif method == "GetSignInSummary":
                            info = data.get("Info")
                            if isinstance(info, dict) and _safe_int(info.get("IsSignIn"), 0) == 1:
                                ok_flag = True
                else:
                    for blk in body.values():
                        if isinstance(blk, dict) and isinstance(blk.get("data"), dict):
                            info = blk["data"].get("Info")
                            if isinstance(info, dict) and _safe_int(info.get("IsSignIn"), 0) == 1:
                                ok_flag = True
            return ok_flag, ret_val, msg_val

        signed_via_cdp, captured_ret, captured_msg = _scan_events()

        if not signed_via_cdp:
            clicked = browser.eval_js(
                """(() => {
                  const nodes = [...document.querySelectorAll('button, a, div, span')];
                  const btn = nodes.find(el => {
                    const t = (el.innerText || '').trim();
                    return (t === '立即签到' || t === '签到领金币') && el.offsetParent !== null;
                  });
                  if (!btn) return false;
                  btn.click();
                  return true;
                })()"""
            )
            if clicked:
                browser.drain_events(duration=3.5)
                signed_via_cdp, captured_ret, captured_msg = _scan_events()

    return {
        "ok": signed_via_cdp,
        "mode": "cdp",
        "ret_code": captured_ret,
        "ret_msg": captured_msg,
    }


# --------------------------------------------------------------- QQMusicTask
class QQMusicTask(BaseTask):
    """QQ 音乐金币中心日常任务（验证会话、签到、领奖与可选等级加速兑换）。"""

    key = "music"
    name = "QQ音乐任务"
    icon = "🎵"
    phase = "P1"
    implemented = True
    needs_browser = False
    risk_note = (
        "调用 QQ 音乐金币中心接口执行每日签到与已完成任务领奖；"
        "默认不消耗金币兑换 QQ 等级加速（需显式开启 music_auto_exchange_level）。"
    )

    def __init__(
        self,
        *,
        login_fn: Optional[Callable[..., dict[str, Any]]] = None,
        http_post: Optional[Callable[..., Any]] = None,
    ):
        self._login_fn = login_fn
        self._http_post = http_post

    def _call_login(self, uin: str) -> dict[str, Any]:
        fn = self._login_fn or qq_auth.login_qqmusic
        return fn(str(uin))

    def _acquire_verified_session(
        self,
        ctx: TaskContext,
    ) -> tuple[dict[str, Any], QQMusicClient, dict[str, Any], str, bool]:
        """获取并验证有效的 QQ 音乐会话（优先复用缓存，失效则 OAuth 重登）。"""
        source = "oauth"
        candidate: Optional[dict[str, Any]] = None

        override_sess = ctx.overrides.get("music_session")
        if is_music_session_valid(override_sess):
            candidate = dict(override_sess)
            source = "override"
        else:
            cached = _get_cached_music_session(ctx.store, ctx.uin)
            if is_music_session_valid(cached):
                candidate = dict(cached)
                source = "cache"

        if candidate is not None:
            ctx.log(f"检测到可用 QQ 音乐会话（来源：{source}），正在校验有效性...")
            client = QQMusicClient(candidate, uin=ctx.uin, http_post=self._http_post)
            try:
                user_info = client.get_login_user_info()
                if user_info.get("ok"):
                    return candidate, client, user_info, source, False
                ctx.log("缓存的 QQ 音乐会话已失效，将重新通过本机 QQ OAuth 登录")
            except Exception as exc:
                ctx.log(f"校验缓存 QQ 音乐会话失败（{exc}），尝试重新 OAuth 登录")

        ctx.log("正在通过本机 QQ 快速登录换取 QQ 音乐会话...")
        fresh_session = self._call_login(ctx.uin)
        source = "oauth"
        client = QQMusicClient(fresh_session, uin=ctx.uin, http_post=self._http_post)
        user_info = client.get_login_user_info()
        if not user_info.get("ok"):
            raise RuntimeError(
                f"QQ 音乐 GetLoginUserInfo 校验失败（code={user_info.get('code')}, "
                f"retCode={user_info.get('ret_code')}: {user_info.get('err_msg') or '未登录'}）"
            )

        persisted = False
        if not ctx.dry_run:
            persisted = _save_music_session(ctx.store, ctx.uin, fresh_session)
        return fresh_session, client, user_info, source, persisted

    def run(self, ctx: TaskContext) -> TaskResult:
        t0 = time.monotonic()

        # 1. 同日幂等检查
        if not ctx.force and _has_music_done_today(ctx.store, ctx.uin):
            cached_rec = _get_cached_music_record(ctx.store, ctx.uin)
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message="今日已完成 QQ 音乐任务，跳过重复执行",
                details={"cached": cached_rec},
                duration_ms=elapsed_ms(t0),
            )

        if ctx.is_cancelled():
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message="任务已被用户取消",
                duration_ms=elapsed_ms(t0),
            )

        # 2. 获取并校验 QQ 音乐登录会话
        try:
            session, client, user_info, session_source, persisted = (
                self._acquire_verified_session(ctx)
            )
        except QuickLoginError as exc:
            if ctx.dry_run:
                return TaskResult(
                    task_key=self.key,
                    task_name=self.name,
                    status="skipped",
                    message=f"[Dry-Run] 无法获取本机 QQ 音乐登录态，跳过真实请求: {exc}",
                    details={"dry_run": True},
                    duration_ms=elapsed_ms(t0),
                )
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="failed",
                message=f"QQ 音乐登录失败: {exc}",
                duration_ms=elapsed_ms(t0),
            )
        except Exception as exc:
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="failed",
                message=f"QQ 音乐会话校验失败: {exc}",
                duration_ms=elapsed_ms(t0),
            )

        nick = user_info.get("nick") or ""
        musicid = user_info.get("musicid") or _session_musicid(session, ctx.uin)
        session_meta = sanitize_session_meta(
            session,
            source=session_source,
            persisted=persisted,
        )
        ctx.log(f"QQ 音乐会话校验通过：昵称={nick or '(未知)'}，来源={session_source}")

        errors: list[str] = []

        # 3. 金币中心每日签到 + 签到奖励领取
        sign_in_status: dict[str, Any] = {"ok": False}
        sign_prizes_claimed: list[dict[str, Any]] = []
        try:
            status_before = client.get_sign_in_status()
            sign_in_status = {
                "ok": bool(status_before.get("ok")),
                "already_signed": bool(status_before.get("is_signed_in")),
                "signed_today": bool(status_before.get("is_signed_in")),
                "continue_days": status_before.get("continue_days", 0),
                "month_days": status_before.get("month_days", 0),
                "acc_days": status_before.get("acc_days", 0),
                "mode": "http",
                "prizes_claimed": sign_prizes_claimed,
            }

            if ctx.dry_run:
                sign_in_status["dry_run"] = True
                sign_in_status["would_sign_in"] = not status_before.get("is_signed_in")
                sign_in_status["claimable_sign_prizes"] = [
                    p["task_id"] for p in status_before.get("claimable_prizes") or []
                ]
                ctx.log(
                    f"[Dry-Run] 签到状态：已签={status_before.get('is_signed_in')}，"
                    f"连签={status_before.get('continue_days')}天，"
                    f"待领签到奖励={len(status_before.get('claimable_prizes') or [])}项"
                )
            else:
                if not status_before.get("is_signed_in"):
                    ctx.log("今日尚未完成 QQ 音乐金币中心签到，正在执行签到...")
                    sign_res = client.sign_in()
                    if sign_res.get("ok"):
                        sign_in_status["signed_today"] = True
                        sign_in_status["mode"] = "http"
                        ctx.log("QQ 音乐金币中心 HTTP 签到成功")
                    elif sign_res.get("needs_mobile_fallback"):
                        ctx.log(
                            f"HTTP 签到返回 retCode={sign_res.get('ret_code')}，"
                            "回退 Edge CDP 移动端页面签到..."
                        )
                        cdp_res = _sign_in_via_cdp(ctx, session)
                        sign_in_status["mode"] = "cdp"
                        sign_in_status["cdp_ret_code"] = cdp_res.get("ret_code")
                        if cdp_res.get("ok"):
                            sign_in_status["signed_today"] = True
                            ctx.log("QQ 音乐金币中心 Edge CDP 移动端签到成功")
                        else:
                            msg = f"签到失败（HTTP ret={sign_res.get('ret_code')}, CDP 未确认）"
                            errors.append(msg)
                            ctx.log(msg)
                    else:
                        msg = (
                            f"签到失败（retCode={sign_res.get('ret_code')}）: "
                            f"{sign_res.get('ret_msg') or '未知错误'}"
                        )
                        errors.append(msg)
                        ctx.log(msg)

                    # 签到后刷新状态以捕获当日签到可领奖励
                    try:
                        status_after = client.get_sign_in_status()
                        if status_after.get("ok"):
                            status_before = status_after
                            sign_in_status["signed_today"] = bool(
                                status_after.get("is_signed_in") or sign_in_status["signed_today"]
                            )
                            sign_in_status["continue_days"] = status_after.get("continue_days", 0)
                            sign_in_status["month_days"] = status_after.get("month_days", 0)
                            sign_in_status["acc_days"] = status_after.get("acc_days", 0)
                    except Exception:
                        pass
                else:
                    ctx.log(
                        f"QQ 音乐今日已签到（连签 {status_before.get('continue_days')} 天，"
                        f"本月 {status_before.get('month_days')} 天）"
                    )

                # 领取所有可领签到奖励（State == 2）
                for sp in status_before.get("claimable_prizes") or []:
                    if ctx.is_cancelled():
                        break
                    aw = client.award_sign_in_prize(sp["task_id"])
                    if aw.get("ok"):
                        sign_prizes_claimed.append(
                            {
                                "task_id": sp["task_id"],
                                "name": sp["name"],
                                "prizes": sp.get("prizes") or [],
                            }
                        )
                        ctx.log(
                            f"领取签到奖励成功：{sp['name']} ({', '.join(sp.get('prizes') or [])})"
                        )
                    else:
                        ctx.log(
                            f"签到奖励 {sp['name']} 未领取成功"
                            f"（retCode={aw.get('ret_code')}：{aw.get('ret_msg') or ''}）"
                        )
        except Exception as exc:
            err_text = f"签到流程异常: {exc}"
            errors.append(err_text)
            ctx.log(err_text)

        # 4. 查询金币余额与每日任务，并领取已完成任务奖励
        coins_info: dict[str, Any] = {"coins": 0}
        zone_floors: Optional[list[dict[str, Any]]] = None
        try:
            bal = client.get_coin_balance()
            zone_floors = bal.pop("zone_floors", None)
            coins_info = bal
        except Exception as exc:
            errors.append(f"查询金币余额异常: {exc}")
            ctx.log(f"查询金币余额异常: {exc}")

        discovered_tasks: list[dict[str, Any]] = []
        tasks_claimed: list[dict[str, Any]] = []
        tasks_claim_failed: list[dict[str, Any]] = []
        if not ctx.is_cancelled():
            try:
                discovered_tasks = client.query_daily_tasks(zone_floors=zone_floors)
                claimable_tasks = [t for t in discovered_tasks if t.get("claimable")]
                ctx.log(
                    f"扫描到 {len(discovered_tasks)} 项金币中心任务，"
                    f"其中 {len(claimable_tasks)} 项已完成可领奖"
                )
                if not ctx.dry_run:
                    for item in claimable_tasks:
                        if ctx.is_cancelled():
                            break
                        aw = client.award_task_prize(item["act_id"], item["task_id"])
                        if aw.get("ok"):
                            tasks_claimed.append(
                                {
                                    "act_id": item["act_id"],
                                    "task_id": item["task_id"],
                                    "name": item["name"],
                                    "award_value": aw.get("award_value"),
                                    "prizes": item.get("prize_names") or [],
                                }
                            )
                            ctx.log(
                                f"领取任务奖励成功：{item['name']} "
                                f"(award={aw.get('award_value')})"
                            )
                        else:
                            tasks_claim_failed.append(
                                {
                                    "act_id": item["act_id"],
                                    "task_id": item["task_id"],
                                    "name": item["name"],
                                    "code": aw.get("code"),
                                    "ret_code": aw.get("ret_code"),
                                    "ret_msg": aw.get("ret_msg") or "",
                                    "needs_sign": bool(aw.get("needs_sign")),
                                }
                            )
                            ctx.log(
                                f"任务 [{item['name']}] 领奖未成功"
                                f"（code={aw.get('code')}, retCode={aw.get('ret_code')}："
                                f"{aw.get('ret_msg') or '未知'}）"
                            )
            except Exception as exc:
                err_text = f"查询/领取每日任务异常: {exc}"
                errors.append(err_text)
                ctx.log(err_text)

        # 若有新领取奖励，刷新一次金币余额
        if not ctx.dry_run and (tasks_claimed or sign_prizes_claimed):
            try:
                bal_after = client.get_coin_balance()
                bal_after.pop("zone_floors", None)
                coins_info["coins_before"] = coins_info.get("coins", 0)
                coins_info.update(bal_after)
            except Exception:
                pass

        # 5. 可选：金币兑换 QQ 等级加速（默认严格关闭）
        raw_auto_exchange = (
            ctx.overrides.get("music_auto_exchange_level")
            if ctx.overrides.get("music_auto_exchange_level") is not None
            else ctx.config.get("music_auto_exchange_level", False)
        )
        auto_exchange = _is_explicit_true(raw_auto_exchange)
        level_exchange: dict[str, Any] = {
            "enabled": auto_exchange,
            "status": "disabled",
            "exchanged": False,
        }
        if not ctx.is_cancelled():
            gift: Optional[dict[str, Any]] = None
            try:
                gift = client.find_qq_level_exchange_gift()
            except Exception as exc:
                if auto_exchange:
                    errors.append(f"查询 QQ 等级加速商品失败: {exc}")
                level_exchange["error"] = str(exc)

            if gift is not None:
                level_exchange["gift"] = {
                    "task_id": gift["task_id"],
                    "name": gift["name"],
                    "cost": gift["cost"],
                    "status": gift["status"],
                }

            current_coins = _safe_int(coins_info.get("coins"), 0)
            if not auto_exchange:
                level_exchange["status"] = "disabled"
                level_exchange["reason"] = "默认关闭（如需自动兑换请配置 music_auto_exchange_level=True）"
            elif gift is None:
                level_exchange["status"] = "not_found"
                level_exchange["reason"] = "兑换商城中未找到 QQ 等级加速商品"
            elif gift["status"] == GIFT_STATUS_COMPLETED:
                level_exchange["status"] = "already_exchanged"
                level_exchange["reason"] = "今日已兑换过 QQ 等级加速"
            elif gift["status"] == GIFT_STATUS_NO_STOCK:
                level_exchange["status"] = "no_stock"
                level_exchange["reason"] = "QQ 等级加速当前无库存"
            elif current_coins < gift["cost"]:
                level_exchange["status"] = "insufficient_coins"
                level_exchange["reason"] = (
                    f"金币不足（当前 {current_coins} < 需要 {gift['cost']}）"
                )
                ctx.log(f"跳过 QQ 等级加速兑换：{level_exchange['reason']}")
            elif ctx.dry_run:
                level_exchange["status"] = "dry_run"
                level_exchange["would_exchange"] = True
                level_exchange["reason"] = (
                    f"[Dry-Run] 金币充足（{current_coins} >= {gift['cost']}），"
                    f"正式执行时将兑换 {gift['name']}"
                )
            else:
                ctx.log(
                    f"已开启自动兑换且金币充足（{current_coins} >= {gift['cost']}），"
                    f"正在兑换 {gift['name']} (taskID={gift['task_id']})..."
                )
                ex_res = client.exchange_qq_level(gift)
                level_exchange["result"] = ex_res
                if ex_res.get("ok"):
                    level_exchange["status"] = "exchanged"
                    level_exchange["exchanged"] = True
                    ctx.log(f"QQ 等级加速兑换成功（消耗 {gift['cost']} 金币）")
                    try:
                        bal_post = client.get_coin_balance()
                        bal_post.pop("zone_floors", None)
                        coins_info.update(bal_post)
                    except Exception:
                        pass
                else:
                    level_exchange["status"] = "failed"
                    msg = f"QQ 等级加速兑换未成功: {ex_res.get('ret_msg') or ''}"
                    errors.append(msg)
                    ctx.log(msg)

        # 6. 汇总 TaskResult
        claimable_list = [t for t in discovered_tasks if t.get("claimable")]
        tasks_summary = [
            {
                "task_id": t["task_id"],
                "module": t["module_name"],
                "name": t["name"],
                "state": t["state"],
                "progress": f"{t['progress']}/{t['target_num']}",
                "claimable": t["claimable"],
            }
            for t in discovered_tasks[:25]
        ]

        details: dict[str, Any] = {
            "musicid": musicid,
            "nick": nick,
            "sign_in_status": sign_in_status,
            "sign_prizes_claimed": sign_prizes_claimed,
            "tasks_total": len(discovered_tasks),
            "tasks_claimable": len(claimable_list),
            "tasks_claimed": tasks_claimed,
            "tasks_claim_failed": tasks_claim_failed,
            "tasks_summary": tasks_summary,
            "coins": coins_info,
            "level_exchange": level_exchange,
            "music_session": session_meta,
            "errors": errors,
        }

        if ctx.dry_run:
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message=(
                    f"[Dry-Run] 会话有效（{nick or musicid}），"
                    f"已签={sign_in_status.get('signed_today')}，"
                    f"任务={len(discovered_tasks)}项（可领 {len(claimable_list)} 项），"
                    f"金币={coins_info.get('coins', 0)}"
                ),
                details=details,
                duration_ms=elapsed_ms(t0),
            )

        signed_today = bool(sign_in_status.get("signed_today"))
        any_action_ok = (
            signed_today
            or bool(sign_prizes_claimed)
            or bool(tasks_claimed)
            or bool(level_exchange.get("exchanged"))
        )

        if not any_action_ok:
            fail_reason = errors[0] if errors else "签到未完成且无已领取的日常奖励"
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="failed",
                message=f"QQ 音乐任务执行失败: {fail_reason}",
                details=details,
                duration_ms=elapsed_ms(t0),
            )

        # 仅在今日签到确认完成时写入按日幂等标记，避免签到失败污染后续重试
        if signed_today:
            _record_music_done(
                ctx.store,
                ctx.uin,
                {
                    "musicid": musicid,
                    "nick": nick,
                    "signed_today": True,
                    "continue_days": sign_in_status.get("continue_days", 0),
                    "sign_prizes_claimed": len(sign_prizes_claimed),
                    "tasks_claimed": len(tasks_claimed),
                    "coins": coins_info.get("coins", 0),
                    "level_exchanged": bool(level_exchange.get("exchanged")),
                },
            )

        parts = [
            f"账号={nick or musicid}",
            f"签到={'已签' if sign_in_status.get('signed_today') else '未签'}"
            f"(连签{sign_in_status.get('continue_days', 0)}天)",
            f"领奖={len(sign_prizes_claimed) + len(tasks_claimed)}项",
            f"金币={coins_info.get('coins', 0)}",
        ]
        if level_exchange.get("exchanged"):
            parts.append("等级加速=已兑换")
        if errors:
            parts.append(f"警告={len(errors)}项")

        return TaskResult(
            task_key=self.key,
            task_name=self.name,
            status="success",
            message="QQ 音乐任务完成（" + "，".join(parts) + "）",
            details=details,
            duration_ms=elapsed_ms(t0),
        )
