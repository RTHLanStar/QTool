"""QQ 等级与每日加速任务查询 + ti.qq.com 日签卡打卡任务模块。

功能：
  1. fetch_qq_level(): 拉取 ti.qq.com/qqlevel/index 页面并解析 window.__INITIAL_STATE__，
     返回等级、排名、距升级天数、当前进度、会员加速倍率、昵称、额外奖励入口及任务列表。
  2. TiDailySignTask (key="ti_signin"): 执行 ti.qq.com 日签卡打卡（daily_attendance HTTP
     直连优先 + EdgeCDPClient 手Q UA 回退）以及 Qbox 每日 Q 崽打卡补充，支持按日幂等、
     dry_run 与 force。
"""

from __future__ import annotations

import json
import re
import time
from contextlib import nullcontext
from datetime import datetime
from typing import Any, Optional

import requests

from ..auth import QuickLogin, UA, cookie_header, g_tk, get_cookie_value
from ..browser import EdgeCDPClient
from ..store import today_str
from .base import BaseTask, TaskContext, TaskResult, elapsed_ms

QQ_LEVEL_URL = "https://ti.qq.com/qqlevel/index?_wv=3&_wwv=1&tab=7&source=1"
TI_SIGNIN_PAGE_URL = "https://ti.qq.com/signin/public/index.html?_wv=1090528161&_wwv=13"

DAILY_SIGN_MAIN_URL = (
    "https://ti.qq.com/hybrid-h5/api/json/daily_attendance/SignInMainPage"
)
DAILY_SIGN_URL = "https://ti.qq.com/hybrid-h5/api/json/daily_attendance/SignIn"
QBOX_GET_PAGE_URL = "https://ti.qq.com/qbox/trpc/GetSignInPage"
QBOX_SIGNIN_URL = "https://ti.qq.com/qbox/trpc/SignIn"

MOBILE_QQ_QUA = "V1_AND_SQ_9.0.60_6200_YYB_D"
MOBILE_QQ_UA = (
    "Mozilla/5.0 (Linux; Android 14; M2102K1AC Build/UKQ1.230804.001; wv) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/121.0.6167.178 "
    "Mobile Safari/537.36 V1_AND_SQ_9.0.60_6200_YYB_D QQ/9.0.60.16560 "
    "NetType/WIFI WebP/0.4.1 Pixel/1080 StatusBarHeight/80 SimpleUISwitch/0 "
    "QQTheme/1000 AppId/537219129"
)


def _tianshu_ads_req_json() -> str:
    return json.dumps(
        {"app": "QQ", "os": "Android", "version": "9.0.60", "imei": ""},
        separators=(",", ":"),
    )


def _ensure_ti_cookies(
    uin: str,
    cookies: Optional[list[dict]] = None,
    quick_login_cls: type[QuickLogin] = QuickLogin,
    port: Optional[int] = None,
) -> list[dict]:
    """确保拥有有效的 ti.qq.com 域登录态 Cookie。"""
    candidate = list(cookies) if cookies else []
    if get_cookie_value(candidate, "p_skey", "ti.qq.com"):
        return candidate

    ql = quick_login_cls()
    if port is not None:
        return ql.login(str(uin), "ti", port=port)
    return ql.login(str(uin), "ti")


def parse_qq_level_html(html: str, uin: str = "") -> dict[str, Any]:
    """从 ti.qq.com/qqlevel/index 的 HTML 中解析 window.__INITIAL_STATE__。"""
    if not html:
        raise ValueError("QQ 等级页面内容为空")

    match = re.search(r"window\.__INITIAL_STATE__\s*=\s*(\{)", html)
    if not match:
        raise ValueError("页面中未找到 window.__INITIAL_STATE__（可能登录态失效或页面结构变更）")

    try:
        state, _ = json.JSONDecoder().raw_decode(html, match.start(1))
    except json.JSONDecodeError as exc:
        raise ValueError(f"解析 window.__INITIAL_STATE__ JSON 失败: {exc}") from exc

    if not isinstance(state, dict):
        raise ValueError("window.__INITIAL_STATE__ 格式异常")

    level_info = state.get("levelInfo") if isinstance(state.get("levelInfo"), dict) else {}
    level_progress = (
        level_info.get("levelProgress")
        if isinstance(level_info.get("levelProgress"), dict)
        else {}
    )
    qq_level_info = (
        state.get("qqLevelInfo") if isinstance(state.get("qqLevelInfo"), dict) else {}
    )
    prize_info = state.get("prizeInfo") if isinstance(state.get("prizeInfo"), dict) else {}
    raw_tasks = state.get("taskList") if isinstance(state.get("taskList"), list) else []

    tasks: list[dict[str, Any]] = []
    for item in raw_tasks:
        if not isinstance(item, dict):
            continue
        raw_status = item.get("status")
        try:
            status_int = int(raw_status) if raw_status is not None else 0
        except (TypeError, ValueError):
            status_int = 0
        tasks.append(
            {
                "task_id": str(item.get("taskId") or ""),
                "status": status_int,
                "title": str(item.get("title") or ""),
                "sub_title": str(item.get("subTitle") or ""),
                "button_text": str(item.get("buttonText") or ""),
                "jump_schema": str(item.get("jumpSchema") or ""),
            }
        )

    return {
        "uin": str(uin),
        "level": level_info.get("level"),
        "rank": level_info.get("rank"),
        "upgrade_days": level_info.get("upgradeDays"),
        "cur_level_days": level_progress.get("curLevelDays"),
        "cur_level_total_days": level_progress.get("curLevelTotalDays"),
        "vip_speed_rate": qq_level_info.get("iVipSpeedRate"),
        "nickname": str(qq_level_info.get("sNickName") or ""),
        "prize_info": dict(prize_info),
        "tasks": tasks,
    }


def fetch_qq_level(
    uin: str,
    cookies: Optional[list[dict]] = None,
    quick_login_cls: type[QuickLogin] = QuickLogin,
    port: Optional[int] = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """查询指定 QQ 的等级信息与每日加速任务列表。

    若未传入包含 ti.qq.com p_skey 的 cookies，将自动通过 quick_login_cls 登录 ti 站点。
    """
    ti_cookies = _ensure_ti_cookies(
        str(uin),
        cookies=cookies,
        quick_login_cls=quick_login_cls,
        port=port,
    )
    if not get_cookie_value(ti_cookies, "p_skey", "ti.qq.com"):
        raise RuntimeError("未获取到 ti.qq.com 域的 p_skey，无法查询 QQ 等级信息")

    headers = {
        "User-Agent": UA,
        "Cookie": cookie_header(ti_cookies, "ti.qq.com"),
        "Referer": "https://ti.qq.com/",
    }
    try:
        resp = requests.get(QQ_LEVEL_URL, headers=headers, timeout=timeout)
    except requests.RequestException as exc:
        raise RuntimeError(f"请求 QQ 等级页面失败: {exc}") from exc

    if resp.status_code != 200:
        raise RuntimeError(f"QQ 等级页面返回 HTTP {resp.status_code}")

    final_url = str(getattr(resp, "url", "") or "")
    if "ptlogin2.qq.com" in final_url:
        raise RuntimeError("QQ 等级页面跳转到登录页，ti.qq.com 登录态无效或已过期")

    return parse_qq_level_html(resp.text, uin=str(uin))


# ------------------------------------------------------------------ store helpers
def _has_ti_signed_today(store: Any, uin: str) -> bool:
    """检查今日是否已完成 ti_signin（兼容尚未扩展新方法的 AppStore）。"""
    if store is None:
        return False

    dedicated = getattr(store, "has_ti_signed_today", None)
    if callable(dedicated):
        return bool(dedicated(uin))

    generic = getattr(store, "has_task_done_today", None)
    if callable(generic):
        return bool(generic(uin, "ti_signin"))

    get_acc = getattr(store, "get_account_state", None)
    if callable(get_acc):
        acc = get_acc(uin) or {}
        day = today_str()
        rec = (acc.get("ti_signin") or {}).get(day)
        if isinstance(rec, dict) and rec.get("success"):
            return True
        daily = ((acc.get("daily_tasks") or {}).get("ti_signin") or {}).get(day)
        if isinstance(daily, dict) and daily.get("success"):
            return True
    return False


def _record_ti_signin(store: Any, uin: str, info: dict[str, Any]) -> None:
    """记录今日 ti_signin 成功状态（兼容新旧 AppStore）。"""
    if store is None:
        return

    dedicated = getattr(store, "record_ti_signin", None)
    if callable(dedicated):
        try:
            dedicated(uin, info)
            return
        except TypeError:
            dedicated(uin)
            return

    generic = getattr(store, "record_task_done", None)
    if callable(generic):
        try:
            generic(uin, "ti_signin", info)
            return
        except TypeError:
            generic(uin, "ti_signin")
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
            rec = {
                "success": True,
                "total_days": info.get("total_days"),
                "mode": info.get("mode"),
                "updated_at": datetime.now().isoformat(timespec="seconds"),
            }
            acc.setdefault("ti_signin", {})[day] = rec
            save_unlocked(state)


def _get_cached_ti_signin(store: Any, uin: str) -> dict[str, Any]:
    get_acc = getattr(store, "get_account_state", None)
    if not callable(get_acc):
        return {}
    acc = get_acc(uin) or {}
    day = today_str()
    rec = (acc.get("ti_signin") or {}).get(day)
    if isinstance(rec, dict):
        return rec
    daily = ((acc.get("daily_tasks") or {}).get("ti_signin") or {}).get(day)
    return daily if isinstance(daily, dict) else {}


# ----------------------------------------------------------- ti.qq.com sign-in API
def _ti_mobile_headers(ti_cookies: list[dict]) -> dict[str, str]:
    return {
        "User-Agent": MOBILE_QQ_UA,
        "Cookie": cookie_header(ti_cookies, "ti.qq.com"),
        "Referer": TI_SIGNIN_PAGE_URL,
        "Origin": "https://ti.qq.com",
        "Content-Type": "application/json",
    }


def _daily_attendance_signin_http(
    uin: str,
    ti_cookies: list[dict],
    timeout: float = 15.0,
) -> dict[str, Any]:
    """通过 ti.qq.com daily_attendance HTTP 接口完成日签卡查询与打卡。"""
    ti_p_skey = get_cookie_value(ti_cookies, "p_skey", "ti.qq.com")
    skey = get_cookie_value(ti_cookies, "skey")
    if not ti_p_skey:
        raise RuntimeError("缺少 ti.qq.com 域的 p_skey")

    bkn = g_tk(ti_p_skey or skey)
    headers = _ti_mobile_headers(ti_cookies)
    uin_int = int(uin) if str(uin).isdigit() else 0
    ads_req = _tianshu_ads_req_json()

    # 1. 查询当前日签卡状态与 sId
    main_resp = requests.post(
        DAILY_SIGN_MAIN_URL,
        params={"bkn": str(bkn)},
        json={
            "uin": uin_int,
            "QYY": 2,
            "qua": MOBILE_QQ_QUA,
            "loc": {},
            "mpExtend": {"tianshuAdsReq": ads_req},
        },
        headers=headers,
        timeout=timeout,
    )
    if main_resp.status_code != 200:
        raise RuntimeError(f"SignInMainPage 返回 HTTP {main_resp.status_code}")

    main_json = main_resp.json()
    if main_json.get("ret") != 0:
        raise RuntimeError(
            f"SignInMainPage 失败（ret={main_json.get('ret')}）: {main_json.get('msg') or ''}"
        )

    main_data = main_json.get("data") or {}
    if main_data.get("retCode", 0) != 0:
        raise RuntimeError(f"SignInMainPage retCode={main_data.get('retCode')}")

    cards = (main_data.get("vecSignInfo") or {}).get("value") or []
    daily_card: dict[str, Any] = {}
    for card in cards:
        if isinstance(card, dict) and card.get("type") == 1:
            daily_card = card
            break

    total_days = daily_card.get("totalDays")
    sign_in_result = daily_card.get("signInResult")
    s_id = str((daily_card.get("signInCover") or {}).get("sId") or "")

    if sign_in_result == 1:
        return {
            "already_signed": True,
            "total_days": total_days,
            "ret_code": 1,
            "mode": "http",
        }

    # 2. 执行日签卡打卡（type=1）
    sign_resp = requests.post(
        DAILY_SIGN_URL,
        params={"bkn": str(bkn)},
        json={
            "uin": uin_int,
            "type": 1,
            "sId": s_id,
            "qua": MOBILE_QQ_QUA,
            "mpExtend": {"tianshuAdsReq": ads_req},
        },
        headers=headers,
        timeout=timeout,
    )
    if sign_resp.status_code != 200:
        raise RuntimeError(f"daily_attendance/SignIn 返回 HTTP {sign_resp.status_code}")

    sign_json = sign_resp.json()
    if sign_json.get("ret") != 0:
        raise RuntimeError(
            f"daily_attendance/SignIn 失败（ret={sign_json.get('ret')}）: {sign_json.get('msg') or ''}"
        )

    sign_data = sign_json.get("data") or {}
    ret_code = sign_data.get("retCode")
    new_total_days = sign_data.get("totalDays")
    if new_total_days is None:
        new_total_days = total_days

    if ret_code == 0:
        return {
            "already_signed": False,
            "total_days": new_total_days,
            "ret_code": 0,
            "mode": "http",
        }
    if ret_code == 1:
        return {
            "already_signed": True,
            "total_days": new_total_days,
            "ret_code": 1,
            "mode": "http",
        }

    raise RuntimeError(f"daily_attendance/SignIn 返回异常 retCode={ret_code}")


def _qbox_signin_http(
    ti_cookies: list[dict],
    timeout: float = 15.0,
) -> dict[str, Any]:
    """补充执行 ti.qq.com Qbox（每日 Q 崽）打卡（尽力而为，不阻塞主日签卡）。"""
    ti_p_skey = get_cookie_value(ti_cookies, "p_skey", "ti.qq.com")
    skey = get_cookie_value(ti_cookies, "skey")
    if not ti_p_skey:
        return {"ok": False, "reason": "missing_p_skey"}

    gtk = g_tk(ti_p_skey)
    bkn = g_tk(skey) if skey else gtk
    headers = _ti_mobile_headers(ti_cookies)
    params = {"bkn": str(bkn), "g_tk": str(gtk)}

    try:
        page_resp = requests.post(
            QBOX_GET_PAGE_URL,
            params=params,
            json={},
            headers=headers,
            timeout=timeout,
        )
        if page_resp.status_code != 200:
            return {"ok": False, "reason": f"http_{page_resp.status_code}"}
        page_json = page_resp.json()
        if page_json.get("errcode") != 0:
            return {
                "ok": False,
                "errcode": page_json.get("errcode"),
                "errmsg": str(page_json.get("errmsg") or ""),
            }
        page_data = page_json.get("data") or {}
        if page_data.get("sign_in_today"):
            return {
                "ok": True,
                "already_signed": True,
                "total_login_day": page_data.get("total_login_day"),
            }

        sign_resp = requests.post(
            QBOX_SIGNIN_URL,
            params=params,
            json={},
            headers=headers,
            timeout=timeout,
        )
        if sign_resp.status_code != 200:
            return {"ok": False, "reason": f"signin_http_{sign_resp.status_code}"}
        sign_json = sign_resp.json()
        if sign_json.get("errcode") != 0:
            return {
                "ok": False,
                "errcode": sign_json.get("errcode"),
                "errmsg": str(sign_json.get("errmsg") or ""),
            }
        sign_data = sign_json.get("data") or {}
        return {
            "ok": True,
            "already_signed": False,
            "wording": str(sign_data.get("wording") or ""),
        }
    except Exception as exc:
        return {"ok": False, "reason": str(exc)}


def _daily_attendance_signin_browser(
    ctx: TaskContext,
    ti_cookies: list[dict],
) -> dict[str, Any]:
    """使用 EdgeCDPClient 模拟手Q移动端访问日签卡页面并点击打卡（HTTP 失败时的回退）。"""
    factory = ctx.browser_factory or EdgeCDPClient
    browser = factory(headless=ctx.headless, window_size=(390, 844))
    browser.start()
    try:
        browser.send(
            "Emulation.setDeviceMetricsOverride",
            {
                "width": 390,
                "height": 844,
                "deviceScaleFactor": 2,
                "mobile": True,
            },
        )
        browser.send(
            "Network.setUserAgentOverride",
            {"userAgent": MOBILE_QQ_UA, "platform": "Linux armv8l"},
        )
        browser.set_cookies(ti_cookies)
        browser.clear_events()
        browser.navigate(TI_SIGNIN_PAGE_URL, settle_seconds=5.0)

        page_state = json.loads(
            browser.eval_js(
                """(() => {
                  const text = (document.body && document.body.innerText) || '';
                  const btns = [...document.querySelectorAll('.btn, button')];
                  const signBtn = btns.find(el => (el.innerText || '').trim() === '立即打卡');
                  const m = text.match(/已坚持日签\\s*(\\d+)\\s*天/);
                  return JSON.stringify({
                    hasSignBtn: Boolean(signBtn),
                    alreadyText: Boolean(m || text.includes('今日已打卡') || text.includes('已坚持日签')),
                    days: m ? parseInt(m[1], 10) : null
                  });
                })()"""
            )
            or "{}"
        )

        if not page_state.get("hasSignBtn") and page_state.get("alreadyText"):
            return {
                "already_signed": True,
                "total_days": page_state.get("days"),
                "ret_code": 1,
                "mode": "browser",
            }

        if not page_state.get("hasSignBtn"):
            raise RuntimeError("页面中未找到“立即打卡”按钮")

        browser.clear_events()
        clicked = browser.eval_js(
            """(() => {
              const btns = [...document.querySelectorAll('.btn, button')];
              const signBtn = btns.find(el => (el.innerText || '').trim() === '立即打卡');
              if (!signBtn) return false;
              signBtn.scrollIntoView({block: 'center'});
              signBtn.click();
              return true;
            })()"""
        )
        if not clicked:
            raise RuntimeError("点击“立即打卡”按钮失败")

        deadline = time.monotonic() + 12.0
        matched_rids: set[str] = set()
        target_rid: Optional[str] = None
        finished = False

        def _scan_events(events_list: list[dict]) -> None:
            nonlocal target_rid, finished
            for ev in events_list:
                if not isinstance(ev, dict):
                    continue
                method = ev.get("method")
                params = ev.get("params") or {}
                if method == "Network.requestWillBeSent":
                    url = (params.get("request") or {}).get("url") or ""
                    if "daily_attendance/SignIn" in url and "SignInMainPage" not in url:
                        rid = params.get("requestId")
                        if rid:
                            matched_rids.add(rid)
                            target_rid = rid
                elif method == "Network.loadingFinished":
                    rid = params.get("requestId")
                    if rid and rid in matched_rids:
                        target_rid = rid
                        finished = True
                        return

        _scan_events(list(getattr(browser, "events", None) or []))
        while not finished and time.monotonic() < deadline:
            chunk = browser.drain_events(duration=0.4)
            _scan_events(chunk)
            if not finished:
                _scan_events(list(getattr(browser, "events", None) or []))

        if not target_rid:
            raise RuntimeError("点击打卡后未捕获到 daily_attendance/SignIn 网络请求")

        raw_body = browser.get_response_body(target_rid)
        payload = json.loads(raw_body)
        data = payload.get("data") or {}
        ret_code = data.get("retCode")
        if payload.get("ret") == 0 and ret_code == 0:
            return {
                "already_signed": False,
                "total_days": data.get("totalDays"),
                "ret_code": 0,
                "mode": "browser",
            }
        if payload.get("ret") == 0 and ret_code == 1:
            return {
                "already_signed": True,
                "total_days": data.get("totalDays"),
                "ret_code": 1,
                "mode": "browser",
            }
        raise RuntimeError(
            f"浏览器日签卡打卡响应异常（ret={payload.get('ret')}, retCode={ret_code}）"
        )
    finally:
        browser.close()


class TiDailySignTask(BaseTask):
    """执行 ti.qq.com QQ 日签卡打卡任务（完成每日 0.5 天等级加速）。"""

    key = "ti_signin"
    name = "QQ日签卡打卡"
    icon = "🗓️"
    phase = "P1"
    implemented = True
    needs_browser = False
    risk_note = "调用 ti.qq.com 日签卡与每日 Q 崽打卡接口（幂等），用于完成每日 0.5 天等级加速任务。"

    def run(self, ctx: TaskContext) -> TaskResult:
        t0 = time.monotonic()

        if not ctx.force and _has_ti_signed_today(ctx.store, ctx.uin):
            cached = _get_cached_ti_signin(ctx.store, ctx.uin)
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message="今日已完成 QQ 日签卡打卡，跳过重复执行",
                details={"cached": cached},
                duration_ms=elapsed_ms(t0),
            )

        if ctx.is_cancelled():
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message="任务已取消",
                duration_ms=elapsed_ms(t0),
            )

        if ctx.dry_run:
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message="[Dry-Run] 跳过真实 QQ 日签卡打卡请求",
                duration_ms=elapsed_ms(t0),
            )

        quick_login_cls = ctx.overrides.get("quick_login_cls") or QuickLogin
        explicit_ti_cookies = ctx.overrides.get("ti_cookies")
        try:
            ti_cookies = _ensure_ti_cookies(
                ctx.uin,
                cookies=explicit_ti_cookies if explicit_ti_cookies is not None else ctx.cookies,
                quick_login_cls=quick_login_cls,
            )
        except Exception as exc:
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="failed",
                message=f"获取 ti.qq.com 登录态失败: {exc}",
                duration_ms=elapsed_ms(t0),
            )

        if not get_cookie_value(ti_cookies, "p_skey", "ti.qq.com"):
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="failed",
                message="未获取到 ti.qq.com 域的 p_skey，无法执行日签卡打卡",
                duration_ms=elapsed_ms(t0),
            )

        sign_mode = str(ctx.overrides.get("ti_signin_mode") or "auto").lower()
        daily_result: Optional[dict[str, Any]] = None
        http_err: Optional[str] = None

        if sign_mode in ("auto", "http"):
            try:
                daily_result = _daily_attendance_signin_http(ctx.uin, ti_cookies)
            except Exception as exc:
                http_err = str(exc)
                if sign_mode == "http":
                    return TaskResult(
                        task_key=self.key,
                        task_name=self.name,
                        status="failed",
                        message=f"日签卡 HTTP 打卡失败: {http_err}",
                        duration_ms=elapsed_ms(t0),
                    )
                ctx.log(f"日签卡 HTTP 直连未成功（{http_err}），尝试移动端浏览器回退")

        if daily_result is None:
            try:
                daily_result = _daily_attendance_signin_browser(ctx, ti_cookies)
            except Exception as exc:
                detail_msg = f"浏览器回退失败: {exc}"
                if http_err:
                    detail_msg = f"HTTP({http_err})；{detail_msg}"
                return TaskResult(
                    task_key=self.key,
                    task_name=self.name,
                    status="failed",
                    message=f"QQ 日签卡打卡失败: {detail_msg}",
                    duration_ms=elapsed_ms(t0),
                )

        # 补充 Qbox 每日 Q 崽打卡（尽力而为，不阻塞主结果）
        qbox_result = _qbox_signin_http(ti_cookies)
        if qbox_result.get("ok") and not qbox_result.get("already_signed"):
            ctx.log("每日 Q 崽打卡补充成功")

        total_days = daily_result.get("total_days")
        already_signed = bool(daily_result.get("already_signed"))
        mode = daily_result.get("mode", "http")

        _record_ti_signin(
            ctx.store,
            ctx.uin,
            {"total_days": total_days, "mode": mode},
        )

        details = {
            "total_days": total_days,
            "already_signed": already_signed,
            "mode": mode,
            "ret_code": daily_result.get("ret_code"),
            "qbox": qbox_result,
        }

        if already_signed:
            days_note = f"（累计 {total_days} 天）" if total_days is not None else ""
            msg = f"今日日签卡已完成打卡{days_note}"
            ctx.log(msg)
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message=msg,
                details=details,
                duration_ms=elapsed_ms(t0),
            )

        days_note = f"（累计 {total_days} 天，模式={mode}）" if total_days is not None else f"（模式={mode}）"
        msg = f"日签卡打卡成功{days_note}"
        ctx.log(msg)
        return TaskResult(
            task_key=self.key,
            task_name=self.name,
            status="success",
            message=msg,
            details=details,
            duration_ms=elapsed_ms(t0),
        )
