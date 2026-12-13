"""萌宠（QQ 每日 Q 崽）与 QQ 空间花藤任务模块（P2）。

能力与接口说明（均经真实环境实测核验）：
  1. QQ 萌宠 / Q 崽（ti.qq.com/qbox/trpc/*，需 ti.qq.com 登录态，现行可用）：
     - POST https://ti.qq.com/qbox/trpc/GetUserInfo?bkn=<bkn>&g_tk=<gtk>
       拉取口粮余额、战力并触发“每天登录”任务进度；
     - POST https://ti.qq.com/qbox/trpc/GetSignInPage?bkn=<bkn>&g_tk=<gtk>
       查询今日是否已签到及宠物列表；
     - POST https://ti.qq.com/qbox/trpc/SignIn?bkn=<bkn>&g_tk=<gtk>
       执行 Q 崽每日签到（实测返回 errcode=0，如“口粮+20！进入崽窝战力加成1”；重复返回 70001）；
     - POST https://ti.qq.com/qbox/trpc/GetTaskList?bkn=<bkn>&g_tk=<gtk>
       + POST https://ti.qq.com/qbox/trpc/AwardTask?bkn=<bkn>&g_tk=<gtk> ({"task_id": "<id>"})
       自动领取已达标未领取的任务口粮奖励（实测 task_id="1" 领取 +60 口粮）；
     - POST https://ti.qq.com/qbox/trpc/Interact?bkn=<bkn>&g_tk=<gtk>
       执行每日互动（实测返回 errcode=0）。

  2. QQ 空间花藤（h5.qzone.qq.com/flower/proxy/*，需 qzone.qq.com 登录态）：
     - 现状核实：QQ 空间花藤 H5 页面（h5.qzone.qq.com/flower/index）已由腾讯官方展示
       “该应用已下架，无法再玩了哦~”公告；
     - 实测仍响应 code=0 的只读/礼包接口：
       * GET /flower/proxy/fcg-bin/fcg_get_user_flowerinfo（拉取花藤等级/雨露/光照/爱心/营养值）
       * GET /flower/proxy/cgi-bin/fg_get_giftpkg（查询花藤连续登录与每日礼包状态）
     - 养护写入接口（POST /flower/proxy/cgi-bin/fg_raise_flower）：
       * 仅当服务端返回有效花藤（iFlowerID > 0）时尝试浇水/光照/修剪/施肥（rain/sun/love/nutri）；
       * 当账号 iFlowerID == 0 或服务端返回 code=-26000（“该花藤id不存在”）时，如实标记花藤养护不可用，
         绝不伪造浇水/施肥成功！
"""

from __future__ import annotations

import re
import time
from contextlib import nullcontext
from datetime import datetime
from typing import Any, Optional

import requests

from ..auth import QuickLogin, cookie_header, g_tk, get_cookie_value
from ..store import today_str
from .base import BaseTask, TaskContext, TaskResult, elapsed_ms, parse_qzone_callback

MOBILE_QQ_UA = (
    "Mozilla/5.0 (Linux; Android 14; M2102K1AC Build/UKQ1.230804.001; wv) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/121.0.6167.178 "
    "Mobile Safari/537.36 V1_AND_SQ_9.0.60_6200_YYB_D QQ/9.0.60.16560 "
    "NetType/WIFI WebP/0.4.1 Pixel/1080 StatusBarHeight/80 SimpleUISwitch/0 "
    "QQTheme/1000 AppId/537219129"
)

QBOX_BASE_URL = "https://ti.qq.com/qbox/trpc"
QBOX_REFERER = "https://ti.qq.com/signin/public/index.html?_wv=1090528161&_wwv=13"

FLOWER_INFO_URL = (
    "https://h5.qzone.qq.com/flower/proxy/fcg-bin/fcg_get_user_flowerinfo"
)
FLOWER_GIFTPKG_URL = (
    "https://h5.qzone.qq.com/flower/proxy/cgi-bin/fg_get_giftpkg"
)
FLOWER_RAISE_URL = (
    "https://h5.qzone.qq.com/flower/proxy/cgi-bin/fg_raise_flower"
)
FLOWER_REFERER = "https://h5.qzone.qq.com/flower/index?_wv=3"

FLOWER_ACTIONS = (
    ("rain", "浇水", "iRainDayValue", "iRainDayMax"),
    ("sun", "光照", "iSunDayValue", "iSunDayMax"),
    ("love", "修剪", "iLoveDayValue", "iLoveDayMax"),
    ("nutri", "施肥", "iNutriDayValue", "iNutriDayMax"),
)

_SENSITIVE_RE = re.compile(
    r"((?:skey|p_skey|token|cookie|g_tk|bkn)=)[^&\s)'\"]+",
    re.IGNORECASE,
)


def _sanitize_error(text: Any) -> str:
    return _SENSITIVE_RE.sub(r"\1***", str(text or ""))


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
def _has_pet_done_today(store: Any, uin: str) -> bool:
    if store is None:
        return False

    generic = getattr(store, "has_task_done_today", None)
    if callable(generic):
        return bool(generic(uin, "pet"))

    get_acc = getattr(store, "get_account_state", None)
    if callable(get_acc):
        acc = get_acc(uin) or {}
        day = today_str()
        daily = ((acc.get("daily_tasks") or {}).get("pet") or {}).get(day)
        if isinstance(daily, dict) and daily.get("success"):
            return True
        legacy = (acc.get("pet") or {}).get(day)
        if isinstance(legacy, dict) and legacy.get("success"):
            return True
    return False


def _get_cached_pet(store: Any, uin: str) -> dict[str, Any]:
    if store is None:
        return {}

    getter = getattr(store, "get_task_state_today", None)
    if callable(getter):
        rec = getter(uin, "pet")
        return dict(rec) if isinstance(rec, dict) else {}

    get_acc = getattr(store, "get_account_state", None)
    if callable(get_acc):
        acc = get_acc(uin) or {}
        day = today_str()
        daily = ((acc.get("daily_tasks") or {}).get("pet") or {}).get(day)
        if isinstance(daily, dict):
            return dict(daily)
        legacy = (acc.get("pet") or {}).get(day)
        if isinstance(legacy, dict):
            return dict(legacy)
    return {}


def _record_pet_done(store: Any, uin: str, payload: dict[str, Any]) -> None:
    if store is None:
        return

    sanitized = {
        "success": True,
        "qbox_signed": bool(payload.get("qbox_signed")),
        "qbox_award_total": int(payload.get("qbox_award_total") or 0),
        "qbox_interacted": bool(payload.get("qbox_interacted")),
        "flower_care_count": int(payload.get("flower_care_count") or 0),
        "flower_status": str(payload.get("flower_status") or ""),
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    }

    generic = getattr(store, "record_task_done", None)
    if callable(generic):
        try:
            generic(uin, "pet", sanitized)
            return
        except TypeError:
            generic(uin, "pet")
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
            acc.setdefault("daily_tasks", {}).setdefault("pet", {})[day] = sanitized
            save_unlocked(state)


# ------------------------------------------------------------------ Qbox client
class QboxClient:
    """封装 ti.qq.com/qbox/trpc/*（QQ 萌宠 / Q 崽）每日接口。"""

    def __init__(self, timeout: float = 15.0):
        self.timeout = timeout

    def _post_trpc(
        self,
        ti_cookies: list[dict],
        method_name: str,
        body: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        ti_pskey = get_cookie_value(ti_cookies, "p_skey", "ti.qq.com")
        skey = get_cookie_value(ti_cookies, "skey")
        if not ti_pskey:
            raise RuntimeError("缺少 ti.qq.com 域的 p_skey")

        gtk = g_tk(ti_pskey)
        bkn = g_tk(skey) if skey else gtk
        try:
            resp = requests.post(
                f"{QBOX_BASE_URL}/{method_name}",
                params={"bkn": str(bkn), "g_tk": str(gtk)},
                json=body if body is not None else {},
                headers={
                    "User-Agent": MOBILE_QQ_UA,
                    "Cookie": cookie_header(ti_cookies, "ti.qq.com"),
                    "Referer": QBOX_REFERER,
                    "Origin": "https://ti.qq.com",
                    "Content-Type": "application/json",
                },
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise RuntimeError(
                f"Qbox/{method_name} 请求异常: {_sanitize_error(exc)}"
            ) from None

        if resp.status_code != 200:
            raise RuntimeError(f"Qbox/{method_name} 返回 HTTP {resp.status_code}")

        try:
            payload = resp.json()
        except ValueError as exc:
            raise RuntimeError(f"Qbox/{method_name} 响应非合法 JSON: {exc}") from None

        if not isinstance(payload, dict):
            raise RuntimeError(f"Qbox/{method_name} 响应结构异常")
        return payload

    def get_user_info(self, ti_cookies: list[dict]) -> dict[str, Any]:
        payload = self._post_trpc(ti_cookies, "GetUserInfo")
        if payload.get("errcode") != 0:
            raise RuntimeError(
                f"GetUserInfo 失败（errcode={payload.get('errcode')}）: {payload.get('errmsg') or ''}"
            )
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        balance = data.get("balance") if isinstance(data.get("balance"), dict) else {}
        power = data.get("power_info") if isinstance(data.get("power_info"), dict) else {}
        return {
            "nick": str(data.get("nick") or ""),
            "pet_id": str(data.get("pet_id") or ""),
            "food_balance": str(balance.get("count") or "0"),
            "total_power": str(power.get("total_power") or "0"),
        }

    def get_sign_in_page(self, ti_cookies: list[dict]) -> dict[str, Any]:
        payload = self._post_trpc(ti_cookies, "GetSignInPage")
        if payload.get("errcode") != 0:
            raise RuntimeError(
                f"GetSignInPage 失败（errcode={payload.get('errcode')}）: {payload.get('errmsg') or ''}"
            )
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        pets = data.get("pet_datas") if isinstance(data.get("pet_datas"), list) else []
        return {
            "sign_in_today": bool(data.get("sign_in_today")),
            "total_login_day": str(data.get("total_login_day") or "0"),
            "pet_count": len(pets),
        }

    def sign_in(self, ti_cookies: list[dict]) -> dict[str, Any]:
        payload = self._post_trpc(ti_cookies, "SignIn")
        errcode = payload.get("errcode")
        if errcode == 0:
            data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
            return {
                "ok": True,
                "already_signed": False,
                "wording": str(data.get("wording") or ""),
            }
        if errcode == 70001:
            return {
                "ok": True,
                "already_signed": True,
                "wording": "今日 Q 崽已签到",
            }
        return {
            "ok": False,
            "already_signed": False,
            "errcode": errcode,
            "errmsg": str(payload.get("errmsg") or ""),
        }

    def get_task_list(self, ti_cookies: list[dict]) -> list[dict[str, Any]]:
        payload = self._post_trpc(ti_cookies, "GetTaskList")
        if payload.get("errcode") != 0:
            raise RuntimeError(
                f"GetTaskList 失败（errcode={payload.get('errcode')}）: {payload.get('errmsg') or ''}"
            )
        raw_map = (
            ((payload.get("data") or {}).get("tasks") or {}).get("task_list") or {}
        )
        if not isinstance(raw_map, dict):
            return []
        tasks: list[dict[str, Any]] = []
        for tid, item in sorted(
            raw_map.items(),
            key=lambda kv: int(kv[0]) if str(kv[0]).isdigit() else 9999,
        ):
            if not isinstance(item, dict):
                continue
            cur = int(item.get("current_progress") or 0)
            total = int(item.get("total_progress") or 0)
            awarded = int(item.get("had_award_progress") or 0)
            tasks.append(
                {
                    "task_id": str(tid),
                    "title": str(item.get("title") or ""),
                    "current_progress": cur,
                    "total_progress": total,
                    "had_award_progress": awarded,
                    "award_count": int(item.get("award_count") or 0),
                    "claimable": total > 0 and cur >= total and awarded < total,
                }
            )
        return tasks

    def award_task(self, ti_cookies: list[dict], task_id: str) -> dict[str, Any]:
        payload = self._post_trpc(
            ti_cookies, "AwardTask", body={"task_id": str(task_id)}
        )
        if payload.get("errcode") == 0:
            data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
            return {
                "ok": True,
                "task_id": str(task_id),
                "award_count": int(data.get("award_count") or 0),
            }
        return {
            "ok": False,
            "task_id": str(task_id),
            "errcode": payload.get("errcode"),
            "errmsg": str(payload.get("errmsg") or ""),
        }

    def interact(self, ti_cookies: list[dict]) -> dict[str, Any]:
        payload = self._post_trpc(ti_cookies, "Interact", body={})
        return {
            "ok": payload.get("errcode") == 0,
            "errcode": payload.get("errcode"),
            "errmsg": str(payload.get("errmsg") or ""),
        }


# ------------------------------------------------------------------ Flower client
class QzoneFlowerClient:
    """封装 QQ 空间花藤（h5.qzone.qq.com/flower/proxy/*）查询与养护接口。"""

    def __init__(self, timeout: float = 15.0):
        self.timeout = timeout

    @staticmethod
    def _headers(qz_cookies: list[dict]) -> dict[str, str]:
        return {
            "User-Agent": MOBILE_QQ_UA,
            "Cookie": cookie_header(qz_cookies, "qzone.qq.com"),
            "Referer": FLOWER_REFERER,
            "Origin": "https://h5.qzone.qq.com",
        }

    def get_flower_info(self, uin: str, qz_cookies: list[dict]) -> dict[str, Any]:
        qz_pskey = get_cookie_value(qz_cookies, "p_skey", "qzone.qq.com")
        if not qz_pskey:
            raise RuntimeError("缺少 qzone.qq.com 域的 p_skey")

        try:
            resp = requests.get(
                FLOWER_INFO_URL,
                params={
                    "callbackFun": "flowerinfo",
                    "uin": str(uin),
                    "platform": "2",
                    "status": "1",
                    "type": "1",
                    "fupdate": "1",
                    "g_tk": str(g_tk(qz_pskey)),
                },
                headers=self._headers(qz_cookies),
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise RuntimeError(
                f"花藤信息请求异常: {_sanitize_error(exc)}"
            ) from None

        if resp.status_code != 200:
            raise RuntimeError(f"花藤信息接口返回 HTTP {resp.status_code}")

        parsed = parse_qzone_callback(resp.text)
        if not parsed or parsed.get("code") != 0:
            raise RuntimeError(
                f"花藤信息接口返回异常 code={parsed.get('code') if parsed else None}"
            )

        flower = (parsed.get("data") or {}).get("flower") or {}
        if not isinstance(flower, dict):
            flower = {}
        return {
            "flower_id": int(flower.get("iFlowerID") or 0),
            "user_level": int(flower.get("iUserLevel") or 0),
            "withered_days": int(flower.get("iWitheredDay") or 0),
            "rain": int(flower.get("iRain") or 0),
            "sun": int(flower.get("iSun") or 0),
            "love": int(flower.get("iLove") or 0),
            "nutri": int(flower.get("iNutri") or 0),
            "daily": {
                "rain": (
                    int(flower.get("iRainDayValue") or 0),
                    int(flower.get("iRainDayMax") or 0),
                ),
                "sun": (
                    int(flower.get("iSunDayValue") or 0),
                    int(flower.get("iSunDayMax") or 0),
                ),
                "love": (
                    int(flower.get("iLoveDayValue") or 0),
                    int(flower.get("iLoveDayMax") or 0),
                ),
                "nutri": (
                    int(flower.get("iNutriDayValue") or 0),
                    int(flower.get("iNutriDayMax") or 0),
                ),
            },
            "raw_flower": flower,
        }

    def get_giftpkg_status(self, uin: str, qz_cookies: list[dict]) -> dict[str, Any]:
        """只读查询花藤连续登录与每日礼包状态（服务端会自动更新连续登录天数）。"""
        qz_pskey = get_cookie_value(qz_cookies, "p_skey", "qzone.qq.com")
        if not qz_pskey:
            return {"ok": False, "reason": "缺少 qzone.qq.com p_skey"}

        try:
            resp = requests.get(
                FLOWER_GIFTPKG_URL,
                params={
                    "uin": str(uin),
                    "g_tk": str(g_tk(qz_pskey)),
                    "format": "json",
                },
                headers=self._headers(qz_cookies),
                timeout=self.timeout,
            )
            if resp.status_code != 200:
                return {"ok": False, "reason": f"HTTP {resp.status_code}"}
            parsed = parse_qzone_callback(resp.text)
            if not parsed or parsed.get("code") != 0:
                return {
                    "ok": False,
                    "code": parsed.get("code") if parsed else None,
                }
            data = parsed.get("data") if isinstance(parsed.get("data"), dict) else {}
            return {
                "ok": True,
                "series_login_days": int(data.get("iSeriesLoginDays") or 0),
                "unreceived_daily_count": int(
                    data.get("iUnReceivedDailyGiftpkgCount") or 0
                ),
            }
        except Exception as exc:
            return {"ok": False, "reason": _sanitize_error(exc)}

    def raise_flower(
        self, uin: str, qz_cookies: list[dict], action: str
    ) -> dict[str, Any]:
        """尝试对花藤执行单次养护操作（rain/sun/love/nutri），如实返回结果。"""
        qz_pskey = get_cookie_value(qz_cookies, "p_skey", "qzone.qq.com")
        if not qz_pskey:
            return {"ok": False, "action": action, "message": "缺少 p_skey"}

        headers = self._headers(qz_cookies)
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        try:
            resp = requests.post(
                FLOWER_RAISE_URL,
                params={"g_tk": str(g_tk(qz_pskey))},
                data={
                    "fl": "1",
                    "fupdate": "1",
                    "act": action,
                    "uin": str(uin),
                    "fuin": str(uin),
                    "format": "json",
                },
                headers=headers,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            return {
                "ok": False,
                "action": action,
                "message": f"请求异常: {_sanitize_error(exc)}",
            }

        if resp.status_code != 200:
            return {
                "ok": False,
                "action": action,
                "message": f"HTTP {resp.status_code}",
            }

        parsed = parse_qzone_callback(resp.text)
        code = parsed.get("code") if parsed else None
        msg = str((parsed or {}).get("message") or (parsed or {}).get("msg") or "")
        return {
            "ok": code == 0,
            "action": action,
            "code": code,
            "message": msg,
        }


# ------------------------------------------------------------------ Task class
class PetTask(BaseTask):
    """QQ 萌宠（每日 Q 崽签到/领口粮/互动）与 QQ 空间花藤养护任务。"""

    key = "pet"
    name = "萌宠与花藤任务"
    icon = "🐾"
    phase = "P2"
    implemented = True
    needs_browser = False
    risk_note = (
        "调用 ti.qq.com/qbox/trpc/* 执行 Q 崽每日签到、领任务口粮与互动，"
        "并查询/养护 QQ 空间花藤（若花藤已下架或无有效花藤将如实标记）。"
    )

    def __init__(
        self,
        *,
        quick_login_cls: Any = QuickLogin,
        qbox_client: Optional[QboxClient] = None,
        flower_client: Optional[QzoneFlowerClient] = None,
    ):
        self.quick_login_cls = quick_login_cls
        self.qbox_client = qbox_client or QboxClient()
        self.flower_client = flower_client or QzoneFlowerClient()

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

        if not ctx.force and _has_pet_done_today(ctx.store, ctx.uin):
            cached = _get_cached_pet(ctx.store, ctx.uin)
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message="今日已完成萌宠与花藤任务，跳过重复执行",
                details={"cached": cached},
                duration_ms=elapsed_ms(t0),
            )

        ql_cls = ctx.overrides.get("quick_login_cls") or self.quick_login_cls
        port = ctx.overrides.get("port")
        explicit_ti = ctx.overrides.get("ti_cookies")
        explicit_qz = ctx.overrides.get("qzone_cookies")

        ti_cookies: list[dict] = []
        qz_cookies: list[dict] = []
        login_errors: list[str] = []

        try:
            ti_cookies = _ensure_site_cookies(
                ctx.uin,
                explicit_ti if explicit_ti is not None else ctx.cookies,
                "ti",
                "ti.qq.com",
                quick_login_cls=ql_cls,
                port=port,
            )
        except Exception as exc:
            login_errors.append(f"ti登录失败: {_sanitize_error(exc)}")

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
            login_errors.append(f"qzone登录失败: {_sanitize_error(exc)}")

        # ----------------------------------------------------- Dry-Run 只读预检
        if ctx.dry_run:
            qbox_preview: dict[str, Any] = {}
            flower_preview: dict[str, Any] = {}

            if get_cookie_value(ti_cookies, "p_skey", "ti.qq.com"):
                try:
                    uinfo = self.qbox_client.get_user_info(ti_cookies)
                    page = self.qbox_client.get_sign_in_page(ti_cookies)
                    tasks = self.qbox_client.get_task_list(ti_cookies)
                    claimable = [t["task_id"] for t in tasks if t.get("claimable")]
                    qbox_preview = {
                        "ok": True,
                        "food_balance": uinfo.get("food_balance"),
                        "sign_in_today": page.get("sign_in_today"),
                        "pet_count": page.get("pet_count"),
                        "claimable_tasks": claimable,
                    }
                except Exception as exc:
                    qbox_preview = {"ok": False, "error": str(exc)}
            else:
                qbox_preview = {"ok": False, "error": "缺少 ti.qq.com 登录态"}

            if get_cookie_value(qz_cookies, "p_skey", "qzone.qq.com"):
                try:
                    finfo = self.flower_client.get_flower_info(ctx.uin, qz_cookies)
                    flower_preview = {
                        "ok": True,
                        "flower_id": finfo.get("flower_id"),
                        "user_level": finfo.get("user_level"),
                        "care_available": finfo.get("flower_id", 0) > 0,
                        "note": (
                            "空间花藤H5前端已下架，当前账号无有效花藤(iFlowerID=0)，仅支持只读查询"
                            if finfo.get("flower_id", 0) <= 0
                            else "检测到有效花藤，可尝试浇水/光照/修剪/施肥"
                        ),
                    }
                except Exception as exc:
                    flower_preview = {"ok": False, "error": str(exc)}
            else:
                flower_preview = {"ok": False, "error": "缺少 qzone.qq.com 登录态"}

            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message=(
                    f"[Dry-Run] Q崽口粮={qbox_preview.get('food_balance', '未知')}、"
                    f"今日已签={qbox_preview.get('sign_in_today', '未知')}、"
                    f"可领任务={len(qbox_preview.get('claimable_tasks', []))}项；"
                    f"空间花藤ID={flower_preview.get('flower_id', '未知')}，跳过真实写入"
                ),
                details={
                    "qbox": qbox_preview,
                    "flower": flower_preview,
                    "login_errors": login_errors,
                },
                duration_ms=elapsed_ms(t0),
            )

        # ----------------------------------------------------- 1. 执行 Q 崽任务
        qbox_res: dict[str, Any] = {
            "ok": False,
            "signed_now": False,
            "already_signed": False,
            "awarded_tasks": [],
            "award_total": 0,
            "interacted": False,
        }
        if get_cookie_value(ti_cookies, "p_skey", "ti.qq.com"):
            try:
                user_info = self.qbox_client.get_user_info(ti_cookies)
                page_info = self.qbox_client.get_sign_in_page(ti_cookies)
                qbox_res["user_info"] = user_info
                qbox_res["pet_count"] = page_info.get("pet_count", 0)

                sign_in_failed = False
                if page_info.get("sign_in_today"):
                    qbox_res["already_signed"] = True
                else:
                    sign_ret = self.qbox_client.sign_in(ti_cookies)
                    qbox_res["sign_in_ret"] = sign_ret
                    if sign_ret.get("ok"):
                        if sign_ret.get("already_signed"):
                            qbox_res["already_signed"] = True
                        else:
                            qbox_res["signed_now"] = True
                            ctx.log(
                                f"Q 崽每日签到成功：{sign_ret.get('wording') or 'OK'}"
                            )
                    else:
                        sign_in_failed = True
                        qbox_res["error"] = (
                            f"Q崽签到失败（errcode={sign_ret.get('errcode')}）: "
                            f"{sign_ret.get('errmsg') or '未知错误'}"
                        )

                # 拉取任务列表并自动领取已达标未领奖的任务（如 task_id="1" 每天登录 +60 口粮）
                tasks = self.qbox_client.get_task_list(ti_cookies)
                claimable = [t for t in tasks if t.get("claimable")]
                awarded_tasks: list[dict[str, Any]] = []
                award_total = 0
                for t in claimable:
                    if ctx.is_cancelled():
                        break
                    aw = self.qbox_client.award_task(ti_cookies, t["task_id"])
                    if aw.get("ok"):
                        cnt = int(aw.get("award_count") or 0)
                        award_total += cnt
                        awarded_tasks.append(
                            {
                                "task_id": t["task_id"],
                                "title": t.get("title") or "",
                                "award_count": cnt,
                            }
                        )
                        ctx.log(
                            f"Q 崽领取任务奖励成功：{t.get('title') or t['task_id']}（口粮+{cnt}）"
                        )
                qbox_res["awarded_tasks"] = awarded_tasks
                qbox_res["award_total"] = award_total

                # 每日互动（实测返回 errcode=0）
                if not ctx.is_cancelled():
                    inter = self.qbox_client.interact(ti_cookies)
                    qbox_res["interacted"] = bool(inter.get("ok"))

                qbox_res["sign_in_failed"] = sign_in_failed
                qbox_res["ok"] = (not sign_in_failed) and bool(
                    qbox_res["signed_now"]
                    or qbox_res["already_signed"]
                    or awarded_tasks
                    or qbox_res["interacted"]
                )
            except Exception as exc:
                qbox_res["error"] = str(exc)
                ctx.log(f"Q 崽任务执行异常: {exc}")
        else:
            qbox_res["error"] = "缺少 ti.qq.com 登录态 p_skey"

        # ----------------------------------------------------- 2. 执行空间花藤任务
        flower_res: dict[str, Any] = {
            "ok": False,
            "status": "unavailable",
            "care_actions": [],
            "care_count": 0,
            "reason": "",
        }
        if not ctx.is_cancelled() and get_cookie_value(
            qz_cookies, "p_skey", "qzone.qq.com"
        ):
            try:
                finfo = self.flower_client.get_flower_info(ctx.uin, qz_cookies)
                gift_status = self.flower_client.get_giftpkg_status(
                    ctx.uin, qz_cookies
                )
                flower_id = int(finfo.get("flower_id") or 0)
                flower_res["flower_id"] = flower_id
                flower_res["user_level"] = finfo.get("user_level")
                flower_res["giftpkg"] = gift_status

                if flower_id <= 0:
                    flower_res["ok"] = False
                    flower_res["status"] = "app_offline_or_no_flower"
                    flower_res["reason"] = (
                        "QQ 空间花藤 H5 前端已下架且当前账号无有效花藤（iFlowerID=0），"
                        "未执行浇水/施肥写入，仅完成只读信息与连续登录状态刷新"
                    )
                    ctx.log(flower_res["reason"])
                else:
                    raw_fl = finfo.get("raw_flower") or {}
                    actions_log: list[dict[str, Any]] = []
                    care_ok_count = 0
                    no_flower_err = False
                    for act_key, act_label, day_val_k, day_max_k in FLOWER_ACTIONS:
                        if ctx.is_cancelled():
                            break
                        cur_v = int(raw_fl.get(day_val_k) or 0)
                        max_v = int(raw_fl.get(day_max_k) or 0)
                        if max_v > 0 and cur_v >= max_v:
                            actions_log.append(
                                {
                                    "action": act_key,
                                    "label": act_label,
                                    "status": "already_max",
                                }
                            )
                            continue
                        r_act = self.flower_client.raise_flower(
                            ctx.uin, qz_cookies, act_key
                        )
                        actions_log.append(
                            {
                                "action": act_key,
                                "label": act_label,
                                "ok": bool(r_act.get("ok")),
                                "code": r_act.get("code"),
                                "message": r_act.get("message") or "",
                            }
                        )
                        if r_act.get("ok"):
                            care_ok_count += 1
                        elif r_act.get("code") == -26000:
                            no_flower_err = True
                            break

                    flower_res["care_actions"] = actions_log
                    flower_res["care_count"] = care_ok_count
                    if care_ok_count > 0:
                        flower_res["ok"] = True
                        flower_res["status"] = "cared"
                        ctx.log(f"空间花藤养护成功 {care_ok_count} 项")
                    elif no_flower_err:
                        flower_res["ok"] = False
                        flower_res["status"] = "app_offline_or_no_flower"
                        flower_res["reason"] = "服务端返回该花藤ID不存在（code=-26000），花藤已下架或无有效花藤"
                    else:
                        flower_res["ok"] = False
                        flower_res["status"] = "no_care_succeeded"
                        flower_res["reason"] = "花藤养护未产生新增成功记录"
            except Exception as exc:
                flower_res["error"] = str(exc)
                flower_res["reason"] = f"花藤查询异常: {exc}"
        elif not get_cookie_value(qz_cookies, "p_skey", "qzone.qq.com"):
            flower_res["reason"] = "缺少 qzone.qq.com 登录态 p_skey"

        # ----------------------------------------------------- 3. 汇总结果与幂等
        details = {
            "qbox": qbox_res,
            "flower": flower_res,
            "login_errors": login_errors,
        }

        any_effective_success = bool(qbox_res.get("ok") or flower_res.get("ok"))
        if not any_effective_success:
            err_parts = [
                p
                for p in (
                    qbox_res.get("error"),
                    flower_res.get("reason") or flower_res.get("error"),
                )
                if p
            ]
            msg = f"萌宠与花藤任务未成功：{'；'.join(err_parts) or '未知原因'}"
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="failed",
                message=msg,
                details=details,
                duration_ms=elapsed_ms(t0),
            )

        _record_pet_done(
            ctx.store,
            ctx.uin,
            {
                "qbox_signed": bool(
                    qbox_res.get("signed_now") or qbox_res.get("already_signed")
                ),
                "qbox_award_total": qbox_res.get("award_total", 0),
                "qbox_interacted": bool(qbox_res.get("interacted")),
                "flower_care_count": flower_res.get("care_count", 0),
                "flower_status": flower_res.get("status", ""),
            },
        )

        # 构造透明诚实的摘要文案
        summary_parts: list[str] = []
        if qbox_res.get("signed_now"):
            summary_parts.append("Q崽签到成功")
        elif qbox_res.get("already_signed"):
            summary_parts.append("Q崽今日已签")
        if qbox_res.get("award_total", 0) > 0:
            summary_parts.append(f"领取任务口粮+{qbox_res['award_total']}")
        if qbox_res.get("interacted"):
            summary_parts.append("Q崽互动完成")

        if flower_res.get("care_count", 0) > 0:
            summary_parts.append(f"花藤养护{flower_res['care_count']}项")
        elif flower_res.get("status") == "app_offline_or_no_flower":
            summary_parts.append("空间花藤已下架/无有效花藤(仅只读刷新)")
        elif flower_res.get("reason"):
            summary_parts.append(f"花藤受限({flower_res['reason'][:24]})")

        only_already_signed = (
            not qbox_res.get("signed_now")
            and qbox_res.get("award_total", 0) == 0
            and not qbox_res.get("interacted")
            and flower_res.get("care_count", 0) == 0
            and qbox_res.get("already_signed")
        )
        final_status = "skipped" if only_already_signed else "success"
        msg = "；".join(summary_parts) or "萌宠与花藤任务执行完成"
        ctx.log(msg)
        return TaskResult(
            task_key=self.key,
            task_name=self.name,
            status=final_status,
            message=msg,
            details=details,
            duration_ms=elapsed_ms(t0),
        )
