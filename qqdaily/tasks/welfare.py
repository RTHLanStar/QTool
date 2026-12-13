"""QQ 会员福利社签到与等级战令福利刷新任务模块（P2）。

能力与接口说明（均已通过真实环境安全实测验证）：
  1. 会员签到状态查询：
     - 优先：GET https://ti.qq.com/proxy/domain/club.vip.qq.com/mono/api/sign-in/getVipSignInInfo?g_tk=<gtk>
     - 备选：GET https://club.vip.qq.com/mono/api/sign-in/getVipSignInInfo?g_tk=<gtk>
  2. 会员签到触发（当 currentDayStatus == 0 时）：
     - 优先 HTTP：POST https://ti.qq.com/hybrid-h5/api/json/daily_attendance/SignIn?g_tk=<gtk>
       （实测手Q UA + qua 参数触发后会同步更新 getVipSignInInfo.currentDayStatus 为 1）
     - 回退：EdgeCDPClient 手Q移动端 UA 打开签到与战令福利页，全量扫描 browser.events 校验状态
  3. 等级战令福利刷新（QQ 等级页 prizeInfo 入口 act.qzone.qq.com/v2/vip/tx/p/54124_2ccd214c）：
     - POST https://act.qzone.qq.com/v2/vip/tx/trpc/qq-big-war-order/RefreshPlayScore?g_tk=<gtk>
     - POST https://act.qzone.qq.com/v2/vip/tx/trpc/player-bp/GetOneRank?g_tk=<gtk>
  4. 会员特权只读摘要（可选）：
     - GET https://club.vip.qq.com/api/getPrivileges?g_tk=<gtk>

说明：QQ 等级任务 taskId=41 指向的 `club.vip.qq.com/transfer?...vas_qqvip_benefit...`
属于手机 QQ 原生 Kuikly 容器页面（mqqapi://kuikly/open），网页端仅中转唤起客户端；
本模块优先完成全部可在 Web/H5 端安全闭环的福利社签到与等级战令福利刷新，并在结果中透明说明。
"""

from __future__ import annotations

import json
import time
from contextlib import nullcontext
from datetime import datetime
from typing import Any, Optional

import requests

from ..auth import QuickLogin, cookie_header, g_tk, get_cookie_value
from ..browser import EdgeCDPClient
from ..store import today_str
from .base import BaseTask, TaskContext, TaskResult, elapsed_ms

TI_PROXY_VIP_SIGN_INFO_URL = (
    "https://ti.qq.com/proxy/domain/club.vip.qq.com/mono/api/sign-in/getVipSignInInfo"
)
CLUB_VIP_SIGN_INFO_URL = "https://club.vip.qq.com/mono/api/sign-in/getVipSignInInfo"
CLUB_VIP_PRIVILEGES_URL = "https://club.vip.qq.com/api/getPrivileges"

TI_DAILY_SIGN_MAIN_URL = (
    "https://ti.qq.com/hybrid-h5/api/json/daily_attendance/SignInMainPage"
)
TI_DAILY_SIGN_URL = "https://ti.qq.com/hybrid-h5/api/json/daily_attendance/SignIn"
TI_SIGNIN_PAGE_URL = (
    "https://ti.qq.com/signin/public/index.html?_wv=1090528161&_wwv=13"
)

WAR_ORDER_ENTRY_URL = (
    "https://act.qzone.qq.com/v2/vip/tx/p/54124_2ccd214c"
    "?enteranceld=qqdisy&_wv=16777216&_wwv=8"
)
WAR_ORDER_REFERER = (
    "https://act.qzone.qq.com/v2/vip/tx/p/55537_8df93e7c"
    "?_wv=16777216&enteranceId=moren"
)
WAR_ORDER_REFRESH_URL = (
    "https://act.qzone.qq.com/v2/vip/tx/trpc/qq-big-war-order/RefreshPlayScore"
)
WAR_ORDER_RANK_URL = (
    "https://act.qzone.qq.com/v2/vip/tx/trpc/player-bp/GetOneRank"
)
WAR_ORDER_APP_ID = "10026"

VAS_BENEFIT_ENTRY_URL = (
    "https://club.vip.qq.com/transfer?open_kuikly_info=%7B%22bundle_name%22%3A"
    "%22vas_qqvip_benefit%22%7D&qqmc_config=vas_kuikly_config"
    "&page_name=vas_qqvip_benefit"
)

MOBILE_QQ_QUA = "V1_AND_SQ_9.0.80_6800_YYB_D"
MOBILE_QQ_UA = (
    "Mozilla/5.0 (Linux; Android 13; M2012K11AC Build/TKQ1.220829.002; wv) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/109.0.5414.86 "
    "MQQBrowser/6.2 TBS/046910 Mobile Safari/537.36 "
    "V1_AND_SQ_9.0.80_6800_YYB_D QQ/9.0.80.19475 NetType/WIFI WebP/0.3.0 "
    "Pixel/1080 StatusBarHeight/96 SimpleUISwitch/0 QQTheme/1000"
)


def _tianshu_ads_req_json() -> str:
    return json.dumps(
        {"app": "QQ", "os": "Android", "version": "9.0.80", "imei": ""},
        separators=(",", ":"),
    )


def _merge_cookies(*cookie_groups: Optional[list[dict]]) -> list[dict]:
    """合并多个站点的 Cookie 列表并按 (domain, name) 去重。"""
    merged: dict[tuple[str, str], dict] = {}
    for group in cookie_groups:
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
    """确保 Cookie 列表中包含指定目标域的 p_skey，缺失时按需快速登录对应站点。"""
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


# ------------------------------------------------------------------ store helpers
def _has_welfare_done_today(store: Any, uin: str) -> bool:
    """检查今日是否已完成福利社任务（兼容新旧 AppStore）。"""
    if store is None:
        return False

    dedicated = getattr(store, "has_welfare_today", None)
    if callable(dedicated):
        return bool(dedicated(uin))

    generic = getattr(store, "has_task_done_today", None)
    if callable(generic):
        return bool(generic(uin, "welfare"))

    get_acc = getattr(store, "get_account_state", None)
    if callable(get_acc):
        acc = get_acc(uin) or {}
        day = today_str()
        rec = (acc.get("welfare") or {}).get(day)
        if isinstance(rec, dict) and rec.get("success"):
            return True
        daily = ((acc.get("daily_tasks") or {}).get("welfare") or {}).get(day)
        if isinstance(daily, dict) and daily.get("success"):
            return True
    return False


def _get_cached_welfare(store: Any, uin: str) -> dict[str, Any]:
    get_acc = getattr(store, "get_account_state", None)
    if not callable(get_acc):
        return {}
    acc = get_acc(uin) or {}
    day = today_str()
    rec = (acc.get("welfare") or {}).get(day)
    if isinstance(rec, dict):
        return dict(rec)
    daily = ((acc.get("daily_tasks") or {}).get("welfare") or {}).get(day)
    return dict(daily) if isinstance(daily, dict) else {}


def _record_welfare_done(store: Any, uin: str, info: dict[str, Any]) -> None:
    """持久化今日福利社完成记录（仅保存脱敏后的摘要，不写入任何密钥/Cookie）。"""
    if store is None:
        return

    sanitized = {
        "success": True,
        "signed_today": bool(info.get("signed_today")),
        "signed_days": info.get("signed_days"),
        "war_order_refreshed": bool(info.get("war_order_refreshed")),
        "war_order_score": info.get("war_order_score"),
        "mode": str(info.get("mode") or "http"),
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    }

    dedicated = getattr(store, "record_welfare", None)
    if callable(dedicated):
        try:
            dedicated(uin, sanitized)
            return
        except TypeError:
            dedicated(uin)
            return

    generic = getattr(store, "record_task_done", None)
    if callable(generic):
        try:
            generic(uin, "welfare", sanitized)
            return
        except TypeError:
            generic(uin, "welfare")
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
            acc.setdefault("welfare", {})[day] = sanitized
            save_unlocked(state)


# ------------------------------------------------------------------ HTTP client
class WelfareClient:
    """封装 QQ 会员福利社签到、特权摘要与等级战令福利 HTTP/CDP 请求。"""

    def __init__(self, timeout: float = 15.0):
        self.timeout = timeout

    def get_vip_sign_in_info(
        self,
        *,
        ti_cookies: Optional[list[dict]] = None,
        vip_cookies: Optional[list[dict]] = None,
    ) -> dict[str, Any]:
        """查询会员福利社签到状态（优先 ti 代理，失败回退 club.vip.qq.com 直连）。"""
        errors: list[str] = []

        ti_pskey = get_cookie_value(ti_cookies or [], "p_skey", "ti.qq.com")
        if ti_pskey:
            try:
                resp = requests.get(
                    TI_PROXY_VIP_SIGN_INFO_URL,
                    params={"g_tk": str(g_tk(ti_pskey))},
                    headers={
                        "Cookie": cookie_header(ti_cookies or [], "ti.qq.com"),
                        "User-Agent": MOBILE_QQ_UA,
                        "Referer": TI_SIGNIN_PAGE_URL,
                    },
                    timeout=self.timeout,
                )
                return self._parse_sign_in_info_response(resp, source="ti_proxy")
            except Exception as exc:
                errors.append(f"ti_proxy: {exc}")

        vip_key = (
            get_cookie_value(vip_cookies or [], "p_skey", "vip.qq.com")
            or get_cookie_value(vip_cookies or [], "skey")
        )
        if vip_key:
            try:
                resp = requests.get(
                    CLUB_VIP_SIGN_INFO_URL,
                    params={"g_tk": str(g_tk(vip_key))},
                    headers={
                        "Cookie": cookie_header(vip_cookies or [], "vip.qq.com"),
                        "User-Agent": MOBILE_QQ_UA,
                        "Referer": "https://club.vip.qq.com/",
                    },
                    timeout=self.timeout,
                )
                return self._parse_sign_in_info_response(resp, source="club_vip")
            except Exception as exc:
                errors.append(f"club_vip: {exc}")

        detail = "；".join(errors) if errors else "缺少 ti.qq.com 与 vip.qq.com 登录态 p_skey"
        raise RuntimeError(f"查询会员福利社签到状态失败: {detail}")

    @staticmethod
    def _parse_sign_in_info_response(
        resp: requests.Response, source: str
    ) -> dict[str, Any]:
        if resp.status_code != 200:
            raise RuntimeError(f"HTTP {resp.status_code}")
        try:
            payload = resp.json()
        except ValueError as exc:
            raise RuntimeError(f"响应非合法 JSON: {exc}") from exc

        if not isinstance(payload, dict) or payload.get("code") != 0:
            code = payload.get("code") if isinstance(payload, dict) else None
            msg = payload.get("message") or payload.get("msg") if isinstance(payload, dict) else ""
            raise RuntimeError(f"接口返回异常 code={code}: {msg or '未知错误'}")

        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        raw_gifts = data.get("giftList") if isinstance(data.get("giftList"), list) else []
        gifts = [
            {
                "day_no": g.get("dayNo"),
                "name": str(g.get("name") or ""),
                "status": g.get("status"),
            }
            for g in raw_gifts
            if isinstance(g, dict)
        ]
        current_status = data.get("currentDayStatus")
        try:
            current_status_int = int(current_status) if current_status is not None else 0
        except (TypeError, ValueError):
            current_status_int = 0

        signed_days = data.get("signedDays")
        try:
            signed_days_int = int(signed_days) if signed_days is not None else 0
        except (TypeError, ValueError):
            signed_days_int = 0

        return {
            "source": source,
            "current_day_status": current_status_int,
            "signed_today": current_status_int == 1,
            "signed_days": signed_days_int,
            "is_break": bool(data.get("isBreak", False)),
            "is_priv_user": bool(data.get("isPrivUser", False)),
            "gift_list": gifts,
        }

    def trigger_vip_sign_in_http(
        self,
        ti_cookies: list[dict],
        uin: str = "",
    ) -> dict[str, Any]:
        """通过手Q日签/会员签到联动 HTTP 接口触发当日会员签到（bkn + SignInMainPage -> SignIn）。"""
        ti_pskey = get_cookie_value(ti_cookies, "p_skey", "ti.qq.com")
        if not ti_pskey:
            raise RuntimeError("缺少 ti.qq.com 域 p_skey，无法发起 HTTP 签到")

        uin_str = str(uin or "").strip()
        if not uin_str.isdigit():
            raw_cookie_uin = (
                get_cookie_value(ti_cookies, "p_uin", "ti.qq.com")
                or get_cookie_value(ti_cookies, "uin")
            )
            uin_str = raw_cookie_uin.lstrip("oO0").strip()
        uin_int = int(uin_str) if uin_str.isdigit() else 0

        bkn = str(g_tk(ti_pskey))
        headers = {
            "Cookie": cookie_header(ti_cookies, "ti.qq.com"),
            "User-Agent": MOBILE_QQ_UA,
            "Referer": TI_SIGNIN_PAGE_URL,
            "Origin": "https://ti.qq.com",
            "Content-Type": "application/json;charset=UTF-8",
        }
        ads_req = _tianshu_ads_req_json()

        # 1. 先请求 SignInMainPage 校验状态并提取当日日签卡 sId
        main_resp = requests.post(
            TI_DAILY_SIGN_MAIN_URL,
            params={"bkn": bkn},
            headers=headers,
            json={
                "uin": uin_int,
                "QYY": 2,
                "qua": MOBILE_QQ_QUA,
                "loc": {},
                "mpExtend": {"tianshuAdsReq": ads_req},
            },
            timeout=self.timeout,
        )
        if main_resp.status_code != 200:
            raise RuntimeError(f"SignInMainPage 返回 HTTP {main_resp.status_code}")

        try:
            main_payload = main_resp.json()
        except ValueError as exc:
            raise RuntimeError(f"SignInMainPage 响应非合法 JSON: {exc}") from exc

        if not isinstance(main_payload, dict) or main_payload.get("ret") != 0:
            raise RuntimeError(
                f"SignInMainPage 失败（ret={main_payload.get('ret') if isinstance(main_payload, dict) else None}）: "
                f"{main_payload.get('msg') if isinstance(main_payload, dict) else ''}"
            )

        main_data = main_payload.get("data") if isinstance(main_payload.get("data"), dict) else {}
        if main_data.get("retCode", 0) != 0:
            raise RuntimeError(f"SignInMainPage retCode={main_data.get('retCode')}")

        cards = (main_data.get("vecSignInfo") or {}).get("value") or []
        daily_card: dict[str, Any] = {}
        for card in cards:
            if isinstance(card, dict) and card.get("type") == 1:
                daily_card = card
                break

        s_id = str((daily_card.get("signInCover") or {}).get("sId") or "")
        total_days = daily_card.get("totalDays")
        if daily_card.get("signInResult") == 1:
            return {
                "ok": True,
                "already_signed": True,
                "ret": 0,
                "sub_ret": 1,
                "sign_in_result": 1,
                "total_days": total_days,
                "s_id": s_id,
                "message": "今日已完成打卡",
            }

        # 2. 调用 daily_attendance/SignIn（type=1, 带 sId 与 mpExtend）
        resp = requests.post(
            TI_DAILY_SIGN_URL,
            params={"bkn": bkn},
            headers=headers,
            json={
                "uin": uin_int,
                "type": 1,
                "sId": s_id,
                "qua": MOBILE_QQ_QUA,
                "mpExtend": {"tianshuAdsReq": ads_req},
            },
            timeout=self.timeout,
        )
        if resp.status_code != 200:
            raise RuntimeError(f"签到接口返回 HTTP {resp.status_code}")

        try:
            payload = resp.json()
        except ValueError as exc:
            raise RuntimeError(f"签到响应非合法 JSON: {exc}") from exc

        if not isinstance(payload, dict):
            raise RuntimeError("签到响应结构异常")

        ret = payload.get("ret")
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        sub_ret = data.get("retCode")
        new_total_days = data.get("totalDays")
        if new_total_days is None:
            new_total_days = total_days
        msg = str(
            data.get("retMsg")
            or payload.get("msg")
            or payload.get("message")
            or ""
        )

        # ret == 0 且 retCode == 0（新打卡）或 retCode == 1（今日已签）均视为成功
        ok = ret == 0 and sub_ret in (0, 1)
        return {
            "ok": bool(ok),
            "already_signed": sub_ret == 1,
            "ret": ret,
            "sub_ret": sub_ret,
            "sign_in_result": 1 if ok else 0,
            "total_days": new_total_days,
            "s_id": s_id,
            "message": msg,
        }

    def get_vip_privileges(
        self, vip_cookies: list[dict]
    ) -> dict[str, Any]:
        """只读拉取 QQ 会员特权等级摘要（用于信息展示，不影响任务成败）。"""
        vip_key = (
            get_cookie_value(vip_cookies, "p_skey", "vip.qq.com")
            or get_cookie_value(vip_cookies, "skey")
        )
        if not vip_key:
            return {"ok": False, "privileges": [], "reason": "缺少 vip.qq.com 凭据"}

        resp = requests.get(
            CLUB_VIP_PRIVILEGES_URL,
            params={"g_tk": str(g_tk(vip_key))},
            headers={
                "Cookie": cookie_header(vip_cookies, "vip.qq.com"),
                "User-Agent": MOBILE_QQ_UA,
                "Referer": "https://club.vip.qq.com/",
            },
            timeout=self.timeout,
        )
        if resp.status_code != 200:
            return {"ok": False, "privileges": [], "reason": f"HTTP {resp.status_code}"}

        try:
            payload = resp.json()
        except ValueError:
            return {"ok": False, "privileges": [], "reason": "非合法 JSON"}

        if not isinstance(payload, dict) or payload.get("code") != 0:
            return {
                "ok": False,
                "privileges": [],
                "reason": f"code={payload.get('code') if isinstance(payload, dict) else 'unknown'}",
            }

        owners = (payload.get("data") or {}).get("ownerPrivileges") or []
        active: list[dict[str, Any]] = []
        for item in owners:
            if not isinstance(item, dict):
                continue
            level = item.get("level")
            try:
                level_int = int(level) if level is not None else -1
            except (TypeError, ValueError):
                level_int = -1
            if level_int > 0:
                active.append(
                    {
                        "privilege": str(item.get("privilege") or ""),
                        "name": str(item.get("name") or ""),
                        "level": level_int,
                    }
                )
        return {"ok": True, "privileges": active[:8]}

    def refresh_war_order_welfare(
        self, qzone_cookies: list[dict]
    ) -> dict[str, Any]:
        """通过 HTTP 直连刷新 QQ 等级战令福利（act.qzone.qq.com/v2/vip/tx/p/54124_2ccd214c）。"""
        qz_pskey = get_cookie_value(qzone_cookies, "p_skey", "qzone.qq.com")
        if not qz_pskey:
            return {
                "ok": False,
                "refreshed": False,
                "reason": "缺少 qzone.qq.com 域 p_skey",
            }

        gtk = str(g_tk(qz_pskey))
        headers = {
            "Cookie": cookie_header(qzone_cookies, "qzone.qq.com"),
            "User-Agent": MOBILE_QQ_UA,
            "Referer": WAR_ORDER_REFERER,
            "Origin": "https://act.qzone.qq.com",
            "Content-Type": "application/json",
        }

        resp = requests.post(
            WAR_ORDER_REFRESH_URL,
            params={"g_tk": gtk},
            headers=headers,
            json={"appid": WAR_ORDER_APP_ID},
            timeout=self.timeout,
        )
        if resp.status_code != 200:
            return {
                "ok": False,
                "refreshed": False,
                "reason": f"RefreshPlayScore HTTP {resp.status_code}",
            }

        try:
            payload = resp.json()
        except ValueError as exc:
            return {
                "ok": False,
                "refreshed": False,
                "reason": f"RefreshPlayScore 非合法 JSON: {exc}",
            }

        if not isinstance(payload, dict) or payload.get("code") != 0:
            return {
                "ok": False,
                "refreshed": False,
                "reason": (
                    f"RefreshPlayScore code={payload.get('code') if isinstance(payload, dict) else None}: "
                    f"{payload.get('message') if isinstance(payload, dict) else ''}"
                ),
            }

        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        result: dict[str, Any] = {
            "ok": True,
            "refreshed": True,
            "score": data.get("score"),
            "translation_score": data.get("translation_score"),
            "translation_limit": data.get("translation_limit"),
            "rank": None,
        }

        # 只读补充战令排名
        try:
            rank_resp = requests.post(
                WAR_ORDER_RANK_URL,
                params={"g_tk": gtk},
                headers=headers,
                json={"app_id": WAR_ORDER_APP_ID},
                timeout=self.timeout,
            )
            if rank_resp.status_code == 200:
                rank_payload = rank_resp.json()
                if isinstance(rank_payload, dict) and rank_payload.get("code") == 0:
                    rank_data = rank_payload.get("data") or {}
                    result["rank"] = rank_data.get("rank")
        except Exception:
            pass

        return result


def _try_mobile_cdp_signin(
    ctx: TaskContext,
    cookies: list[dict],
) -> dict[str, Any]:
    """使用隔离的移动端 EdgeCDPClient 回退触发手Q签到页并全量扫描 CDP 事件。"""
    factory = ctx.browser_factory or EdgeCDPClient
    client = factory(headless=ctx.headless)
    created = False
    try:
        client.start()
        created = True
        try:
            client.send(
                "Emulation.setDeviceMetricsOverride",
                {
                    "width": 390,
                    "height": 844,
                    "deviceScaleFactor": 2,
                    "mobile": True,
                },
            )
            client.send(
                "Network.setUserAgentOverride",
                {"userAgent": MOBILE_QQ_UA},
            )
        except Exception:
            pass

        if cookies:
            client.set_cookies(cookies)

        client.clear_events()
        client.navigate(TI_SIGNIN_PAGE_URL, settle_seconds=3.0)

        # 点击前清空页面初加载事件（避免 SignInMainPage/getVipSignInInfo 干扰点击后的写入响应捕获）
        client.clear_events()

        # 尝试点击签到按钮（若页面存在）
        clicked = False
        try:
            clicked = bool(
                client.eval_js(
                    r"""(() => {
                      const nodes = [...document.querySelectorAll('button, a, div, span')];
                      const target = nodes.find(el => {
                        const t = (el.innerText || '').trim();
                        return t === '打卡' || t === '立即打卡' || t === '签到' || t === '立即签到';
                      });
                      if (!target) return false;
                      target.click();
                      return true;
                    })()"""
                )
            )
        except Exception:
            clicked = False

        # 全量扫描 browser.events（避免 eval_js 期间入队事件被 drain_events 遗漏）
        matched_rids: set[str] = set()
        finished_rids: set[str] = set()
        deadline = time.monotonic() + (8.0 if clicked else 2.0)

        def _is_signin_write_url(url: str) -> bool:
            if "daily_attendance/SignIn" in url and "SignInMainPage" not in url:
                return True
            if "mono/api/sign-in/" in url and "getVipSignInInfo" not in url:
                return True
            return False

        def _scan_events(events: list[dict]) -> None:
            for ev in events:
                method = ev.get("method")
                params = ev.get("params") or {}
                if method == "Network.requestWillBeSent":
                    url = str((params.get("request") or {}).get("url") or "")
                    if _is_signin_write_url(url):
                        rid = str(params.get("requestId") or "")
                        if rid:
                            matched_rids.add(rid)
                elif method == "Network.loadingFinished":
                    rid = str(params.get("requestId") or "")
                    if rid:
                        finished_rids.add(rid)

        _scan_events(list(getattr(client, "events", []) or []))
        while time.monotonic() < deadline:
            chunk = client.drain_events(duration=0.35) or []
            _scan_events(chunk)
            _scan_events(list(getattr(client, "events", []) or []))
            if matched_rids & finished_rids:
                break

        captured_bodies: list[dict[str, Any]] = []
        for rid in sorted(matched_rids & finished_rids):
            try:
                raw_body = client.get_response_body(rid)
                parsed = json.loads(raw_body)
                if isinstance(parsed, dict):
                    captured_bodies.append(parsed)
            except Exception:
                continue

        return {
            "ok": bool(clicked or captured_bodies),
            "clicked": clicked,
            "captured_count": len(captured_bodies),
        }
    finally:
        if created:
            try:
                client.close()
            except Exception:
                pass


# ------------------------------------------------------------------ Task class
class WelfareTask(BaseTask):
    """QQ 会员福利社签到与等级战令福利刷新任务。"""

    key = "welfare"
    name = "福利社"
    icon = "🎁"
    phase = "P2"
    implemented = True
    needs_browser = False
    risk_note = (
        "调用 QQ 会员福利社签到与等级战令福利刷新接口，建议每日仅执行一次。"
    )

    def __init__(
        self,
        *,
        quick_login_cls: Any = QuickLogin,
        client: Optional[WelfareClient] = None,
    ):
        self.quick_login_cls = quick_login_cls
        self.client = client or WelfareClient()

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

        if not ctx.force and _has_welfare_done_today(ctx.store, ctx.uin):
            cached = _get_cached_welfare(ctx.store, ctx.uin)
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message="今日已完成福利社签到与福利刷新，跳过重复执行",
                details={"cached": cached},
                duration_ms=elapsed_ms(t0),
            )

        port = ctx.overrides.get("port")
        base_cookies = list(ctx.cookies or [])
        ti_cookies: list[dict] = []
        vip_cookies: list[dict] = []
        qzone_cookies: list[dict] = list(base_cookies)

        # 获取 ti / vip 登录态（优先复用 ctx.cookies 中已有的域 Cookie）
        login_errors: list[str] = []
        try:
            ti_cookies = _ensure_site_cookies(
                ctx.uin, base_cookies, "ti", "ti.qq.com", self.quick_login_cls, port=port
            )
        except Exception as exc:
            login_errors.append(f"ti登录失败: {exc}")

        try:
            vip_cookies = _ensure_site_cookies(
                ctx.uin, base_cookies, "vip", "vip.qq.com", self.quick_login_cls, port=port
            )
        except Exception as exc:
            login_errors.append(f"vip登录失败: {exc}")

        if not get_cookie_value(qzone_cookies, "p_skey", "qzone.qq.com"):
            try:
                qzone_cookies = _ensure_site_cookies(
                    ctx.uin,
                    base_cookies,
                    "qzone",
                    "qzone.qq.com",
                    self.quick_login_cls,
                    port=port,
                )
            except Exception as exc:
                login_errors.append(f"qzone登录失败: {exc}")

        # 1. 查询福利社/会员签到当前状态（只读）
        sign_info: dict[str, Any] = {}
        sign_query_error = ""
        try:
            sign_info = self.client.get_vip_sign_in_info(
                ti_cookies=ti_cookies,
                vip_cookies=vip_cookies,
            )
        except Exception as exc:
            sign_query_error = str(exc)

        # 可选：只读会员特权摘要
        priv_info: dict[str, Any] = {}
        if vip_cookies:
            try:
                priv_info = self.client.get_vip_privileges(vip_cookies)
            except Exception:
                priv_info = {}

        if ctx.dry_run:
            if sign_info:
                status_label = "今日已签到" if sign_info.get("signed_today") else "今日待签到"
                msg = (
                    f"[Dry-Run] 福利社签到状态：{status_label}"
                    f"（累计签到 {sign_info.get('signed_days', 0)} 天），跳过真实写入请求"
                )
            else:
                msg = (
                    "[Dry-Run] 跳过真实福利社签到与战令刷新请求"
                    + (f"（只读预检未就绪: {sign_query_error}）" if sign_query_error else "")
                )
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message=msg,
                details={
                    "sign_info": sign_info,
                    "privileges": priv_info.get("privileges", []),
                    "vas_benefit_note": "vas_qqvip_benefit 为手Q原生 Kuikly 页面，网页端仅作中转",
                    "vas_benefit_url": VAS_BENEFIT_ENTRY_URL,
                },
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

        already_signed_before = bool(sign_info.get("signed_today"))
        signed_today = already_signed_before
        mode = "http"
        sign_action: dict[str, Any] = {}
        sign_error = ""

        # 2. 若今日尚未签到（或无法确认状态），触发 HTTP 签到 + 可选移动端 CDP 回退
        if not signed_today:
            if ti_cookies:
                try:
                    sign_action = self.client.trigger_vip_sign_in_http(
                        ti_cookies, uin=ctx.uin
                    )
                    ctx.log(
                        f"福利社 HTTP 签到已提交（ok={sign_action.get('ok')}）"
                    )
                except Exception as exc:
                    sign_error = str(exc)
                    ctx.log(f"福利社 HTTP 签到异常: {exc}")

            # 复查 getVipSignInInfo 确认服务器状态
            try:
                after_info = self.client.get_vip_sign_in_info(
                    ti_cookies=ti_cookies,
                    vip_cookies=vip_cookies,
                )
                sign_info = after_info
                signed_today = bool(after_info.get("signed_today"))
            except Exception as exc:
                if not sign_query_error:
                    sign_query_error = str(exc)

            # 若仍未确认签到且允许浏览器回退，尝试移动端 EdgeCDPClient 回退
            allow_cdp = bool(
                ctx.overrides.get(
                    "welfare_allow_browser_fallback",
                    ctx.config.get("welfare_allow_browser_fallback", True),
                )
            )
            has_browser_auth = bool(
                get_cookie_value(ti_cookies, "p_skey", "ti.qq.com")
                or get_cookie_value(vip_cookies, "p_skey", "vip.qq.com")
            )
            if not signed_today and allow_cdp and has_browser_auth and not ctx.is_cancelled():
                ctx.log("HTTP 签到未确认完成，尝试移动端 Edge CDP 回退...")
                try:
                    merged_all = _merge_cookies(ti_cookies, vip_cookies, qzone_cookies)
                    cdp_res = _try_mobile_cdp_signin(ctx, merged_all)
                    sign_action["cdp_fallback"] = cdp_res
                    mode = "cdp"
                    after_cdp = self.client.get_vip_sign_in_info(
                        ti_cookies=ti_cookies,
                        vip_cookies=vip_cookies,
                    )
                    sign_info = after_cdp
                    signed_today = bool(after_cdp.get("signed_today"))
                except Exception as exc:
                    sign_action["cdp_fallback_error"] = str(exc)
                    if not sign_error:
                        sign_error = str(exc)

        # 3. 刷新等级战令福利（act.qzone.qq.com/v2/vip/tx/p/54124_2ccd214c）
        war_order_res: dict[str, Any] = {"ok": False, "refreshed": False}
        if not ctx.is_cancelled() and get_cookie_value(
            qzone_cookies, "p_skey", "qzone.qq.com"
        ):
            try:
                war_order_res = self.client.refresh_war_order_welfare(qzone_cookies)
                if war_order_res.get("refreshed"):
                    ctx.log(
                        f"等级战令福利积分已刷新（当前积分 {war_order_res.get('score')}，"
                        f"排名 {war_order_res.get('rank')}）"
                    )
            except Exception as exc:
                war_order_res = {
                    "ok": False,
                    "refreshed": False,
                    "reason": str(exc),
                }

        war_order_refreshed = bool(war_order_res.get("refreshed"))
        signed_days = sign_info.get("signed_days")

        details: dict[str, Any] = {
            "signed_today": signed_today,
            "already_signed_before": already_signed_before,
            "signed_days": signed_days,
            "sign_info": sign_info,
            "sign_action": sign_action,
            "war_order": war_order_res,
            "privileges": priv_info.get("privileges", []),
            "mode": mode,
            "vas_benefit_note": "vas_qqvip_benefit 为手Q原生 Kuikly 页面，网页端仅作中转",
        }
        if login_errors:
            details["login_warnings"] = login_errors

        # 防误判/防毒化幂等：仅当服务端确认今日已签到时才写入当日幂等记录
        if signed_today:
            _record_welfare_done(
                ctx.store,
                ctx.uin,
                {
                    "signed_today": True,
                    "signed_days": signed_days,
                    "war_order_refreshed": war_order_refreshed,
                    "war_order_score": war_order_res.get("score"),
                    "mode": mode,
                },
            )
            parts: list[str] = []
            if already_signed_before:
                parts.append(f"会员签到今日已完成（累计 {signed_days} 天）")
            else:
                parts.append(f"会员签到成功（累计 {signed_days} 天）")
            if war_order_refreshed:
                parts.append(f"等级战令积分已刷新（{war_order_res.get('score')}）")

            # 若签到原本已完成且未触发新写入（无战令刷新），且非强制执行，返回 skipped 避免虚报
            if already_signed_before and not war_order_refreshed and not ctx.force:
                return TaskResult(
                    task_key=self.key,
                    task_name=self.name,
                    status="skipped",
                    message="；".join(parts),
                    details=details,
                    duration_ms=elapsed_ms(t0),
                )

            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="success",
                message="；".join(parts),
                details=details,
                duration_ms=elapsed_ms(t0),
            )

        # 未确认会员签到完成 -> 绝不写入当日幂等记录，避免毒化后续重试
        err_msg = sign_error or sign_query_error or (
            "；".join(login_errors) if login_errors else "会员签到未确认完成"
        )
        if war_order_refreshed:
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="failed",
                message=(
                    f"等级战令积分已刷新（{war_order_res.get('score')}），"
                    f"但会员福利社签到未确认完成: {err_msg}"
                ),
                details=details,
                duration_ms=elapsed_ms(t0),
            )

        return TaskResult(
            task_key=self.key,
            task_name=self.name,
            status="failed",
            message=f"福利社签到失败: {err_msg}",
            details=details,
            duration_ms=elapsed_ms(t0),
        )
