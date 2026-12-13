"""波点音乐独立扫码/凭证登录与每日任务模块（P2）。

波点音乐（bd-api.kuwo.cn）属于酷我体系，不共享本机 QQ 430x 快速登录，
本模块完全独立实现以下 Python 能力：
  1. generate_device_id(): 生成 36 位十六进制设备标识（devid / qimei36）。
  2. compute_bodian_sign(): 计算 bd-api.kuwo.cn 公开请求签名参数 sign。
  3. BodianAuthClient:
     - create_qr_code(): 调用 /api/ucenter/login/qrCode 获取扫码凭据与二维码链接
     - poll_qr_status(qr_code): 轮询 /api/ucenter/login/qrCodeStatus 并在确认后换取 uid/token
     - verify_session(uid, token, device_id): 校验用户资料与活动签到状态接口可用性
     - get_sign_info(uid, token, device_id): 查询 /api/activity/sign/info
     - execute_daily_task(uid, token, device_id): 执行每日任务（/api/service/advert/watch 等）
  4. BodianTask (key="bodian"): 读取 config/store 凭证，未登录时优雅跳过，已登录时
     执行会话校验、dry_run 预检或真实每日任务，并安全持久化按日幂等状态（绝不泄露 token）。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
import urllib.parse
import uuid
from contextlib import nullcontext
from datetime import datetime
from typing import Any, Optional

import requests

from ..store import today_str
from .base import BaseTask, TaskContext, TaskResult, elapsed_ms

BODIAN_API_BASE = "https://bd-api.kuwo.cn"
BODIAN_QR_DOWNLOAD_URL = "https://bodian-oia.kuwo.cn/bodian/download.html"

QR_CODE_PATH = "/api/ucenter/login/qrCode"
QR_STATUS_PATH = "/api/ucenter/login/qrCodeStatus"
USERS_LOGIN_PATH = "/api/ucenter/users/login"
USER_PUB_PATH_PREFIX = "/api/ucenter/users/pub/"
ACTIVITY_SIGN_INFO_PATH = "/api/activity/sign/info"
DAILY_WATCH_TASK_PATH = "/api/service/advert/watch"
LISTENING_USER_PATH = "/api/play/listening/user"

_SIGN_SALT = "kuwotest"
_QR_EXPIRE_SECONDS = 300
_UID_PATTERN = re.compile(r"^[1-9]\d{0,19}$")

# 常见的波点/酷我登录失效或账号异常业务码
_AUTH_ERROR_CODES = {401, -401, 11002, 11003, 11004, 11010, 11031}


class BodianError(RuntimeError):
    """波点音乐接口调用异常。"""

    def __init__(self, message: str, *, code: Optional[int] = None):
        super().__init__(message)
        self.code = code


def generate_device_id() -> str:
    """生成 36 位小写十六进制随机设备 ID（用于 devid 与 qimei36 请求头）。"""
    return uuid.uuid4().hex + uuid.uuid4().hex[:4]


def compute_bodian_sign(
    path: str,
    params: Optional[dict[str, Any]] = None,
    body: str = "",
) -> str:
    """根据请求路径、查询参数与可选 JSON 正文计算波点接口 MD5 签名。"""
    clean_params = {
        str(k): str(v)
        for k, v in (params or {}).items()
        if k != "sign" and v is not None
    }
    encoded_query = urllib.parse.urlencode(clean_params)
    sorted_alnum = "".join(sorted(ch for ch in encoded_query if ch.isalnum()))
    seed = f"{_SIGN_SALT}{sorted_alnum}"
    if body:
        body_hash = hashlib.md5(f"{body}{_SIGN_SALT}".encode("utf-8")).hexdigest()
        seed += body_hash
    return hashlib.md5(f"{seed}{path}".encode("utf-8")).hexdigest()


def _desktop_headers(
    device_id: str,
    *,
    uid: Optional[str] = None,
    token: Optional[str] = None,
) -> dict[str, str]:
    headers = {
        "User-Agent": "Dart/3.3 (dart:io)",
        "plat": "win",
        "channel": "W1",
        "ver": "1.1.7",
        "svrver": "13",
        "api-ver": "application/json",
        "brand": "Windows",
        "net": "wifi",
        "devid": device_id,
        "qimei36": device_id,
        "Content-Type": "application/json",
    }
    if uid:
        headers["uid"] = str(uid)
    if token:
        headers["token"] = str(token)
    return headers


def _extract_valid_uid(*candidates: Any) -> str:
    """从多个可能字段中提取并校验一致的数字 UID。"""
    seen: list[str] = []
    for raw in candidates:
        if raw is None or raw == "":
            continue
        val = str(raw).strip()
        if not _UID_PATTERN.match(val):
            return ""
        seen.append(val)
    if not seen:
        return ""
    first = seen[0]
    if any(item != first for item in seen):
        return ""
    return first


_SENSITIVE_QUERY_RE = re.compile(
    r"([?&](?:token|sign)=)[^&\s'\"\)\],}]+",
    re.IGNORECASE,
)


def _sanitize_error_text(text: Any, *, token: Optional[str] = None) -> str:
    """脱敏异常与日志文本，确保绝不暴露波点明文 token 或签名参数。"""
    cleaned = _SENSITIVE_QUERY_RE.sub(r"\1***", str(text or ""))
    tok = str(token or "").strip()
    if tok:
        cleaned = cleaned.replace(tok, "***")
        encoded = urllib.parse.quote(tok, safe="")
        if encoded and encoded != tok:
            cleaned = cleaned.replace(encoded, "***")
    return cleaned


class BodianAuthClient:
    """波点音乐扫码登录、会话校验与每日任务 HTTP 客户端。"""

    def __init__(
        self,
        *,
        device_id: Optional[str] = None,
        timeout: float = 15.0,
        session: Optional[requests.Session] = None,
    ):
        self.device_id = (device_id or "").strip() or generate_device_id()
        self.timeout = timeout
        self._session = session

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: Optional[dict[str, Any]] = None,
        json_body: Optional[dict[str, Any]] = None,
        uid: Optional[str] = None,
        token: Optional[str] = None,
        device_id: Optional[str] = None,
    ) -> dict[str, Any]:
        eff_devid = (device_id or "").strip() or self.device_id
        query = {
            str(k): str(v)
            for k, v in (params or {}).items()
            if k != "sign" and v is not None
        }
        body_str = (
            json.dumps(json_body, ensure_ascii=False, separators=(",", ":"))
            if json_body is not None
            else ""
        )
        query["sign"] = compute_bodian_sign(path, query, body_str)

        url = f"{BODIAN_API_BASE}{path}"
        headers = _desktop_headers(eff_devid, uid=uid, token=token)
        requester = self._session.request if self._session is not None else requests.request
        try:
            resp = requester(
                method.upper(),
                url,
                params=query,
                headers=headers,
                data=body_str.encode("utf-8") if body_str else None,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            safe_msg = _sanitize_error_text(exc, token=token or query.get("token"))
            raise BodianError(f"请求波点音乐接口失败: {safe_msg}") from None

        if resp.status_code == 401:
            raise BodianError("波点音乐登录态无效或已过期（HTTP 401）", code=401)
        if resp.status_code != 200:
            raise BodianError(
                f"波点音乐接口返回 HTTP {resp.status_code}",
                code=resp.status_code,
            )

        try:
            payload = resp.json()
        except ValueError as exc:
            raise BodianError(f"波点音乐响应非合法 JSON: {exc}") from exc

        if not isinstance(payload, dict):
            raise BodianError("波点音乐响应格式异常")
        return payload

    def create_qr_code(self) -> dict[str, Any]:
        """申请波点音乐登录二维码凭据与扫码链接。"""
        payload = self._request_json("GET", QR_CODE_PATH)
        code = payload.get("code")
        if code != 200:
            raise BodianError(
                f"申请波点二维码失败（code={code}）: {payload.get('msg') or '未知错误'}",
                code=code if isinstance(code, int) else None,
            )

        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        qr_code = str(data.get("qrCode") or "").strip()
        if not qr_code:
            raise BodianError("申请波点二维码成功但未返回 qrCode")

        qr_url = (
            f"{BODIAN_QR_DOWNLOAD_URL}?"
            + urllib.parse.urlencode(
                {"pageName": "login_pc", "pt": "3", "id": qr_code}
            )
        )
        return {
            "qr_code": qr_code,
            "qr_url": qr_url,
            "device_id": self.device_id,
            "expires_in": _QR_EXPIRE_SECONDS,
        }

    def poll_qr_status(self, qr_code: str) -> dict[str, Any]:
        """轮询波点音乐二维码扫码状态，确认后自动换取 uid 与 token。"""
        key = str(qr_code or "").strip()
        if not key:
            return {"state": "expired", "message": "二维码凭据为空"}

        payload = self._request_json(
            "GET",
            QR_STATUS_PATH,
            params={"qrCode": key},
        )
        code = payload.get("code")
        if code != 200:
            raise BodianError(
                f"查询波点扫码状态失败（code={code}）: {payload.get('msg') or '未知错误'}",
                code=code if isinstance(code, int) else None,
            )

        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        try:
            status = int(data.get("status"))
        except (TypeError, ValueError) as exc:
            raise BodianError(f"无法识别的波点扫码状态: {data.get('status')}") from exc

        if status == 1:
            return {"state": "waiting", "message": "等待波点音乐 App 扫码"}
        if status == 2:
            return {"state": "expired", "message": "二维码已过期，请重新生成"}
        if status != 3:
            raise BodianError(f"未知的波点扫码状态码: {status}")

        # status == 3: 尝试换取登录会话（11027 表示已扫码待手机端确认）
        login_payload = self._request_json(
            "POST",
            USERS_LOGIN_PATH,
            json_body={"authType": 10, "qrCode": key},
        )
        login_code = login_payload.get("code")
        if login_code == 11027:
            return {"state": "scanned", "message": "已扫码，请在波点音乐 App 中确认登录"}
        if login_code != 200:
            raise BodianError(
                f"波点换取登录会话失败（code={login_code}）: {login_payload.get('msg') or '未知错误'}",
                code=login_code if isinstance(login_code, int) else None,
            )

        login_data = (
            login_payload.get("data")
            if isinstance(login_payload.get("data"), dict)
            else {}
        )
        user_info = (
            login_data.get("userInfo")
            if isinstance(login_data.get("userInfo"), dict)
            else login_data.get("user")
            if isinstance(login_data.get("user"), dict)
            else {}
        )
        uid = _extract_valid_uid(
            login_data.get("uid"),
            login_data.get("id"),
            user_info.get("uid"),
            user_info.get("id"),
        )
        token = str(login_data.get("token") or "").strip()
        if not uid or not token:
            raise BodianError("波点登录成功但返回缺少有效 uid 或 token")

        return {
            "state": "confirmed",
            "message": "波点音乐扫码登录成功",
            "uid": uid,
            "token": token,
            "device_id": self.device_id,
            "nickname": str(user_info.get("nickname") or ""),
            "avatar_url": str(
                user_info.get("headImg") or user_info.get("avatarUrl") or ""
            ),
        }

    def verify_session(
        self,
        uid: str,
        token: str,
        device_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """校验波点音乐 uid / token / device_id 是否有效，并返回用户与签到状态摘要。"""
        uid_str = str(uid or "").strip()
        token_str = str(token or "").strip()
        eff_devid = (device_id or "").strip() or self.device_id

        if not _UID_PATTERN.match(uid_str):
            return {"valid": False, "reason": "波点 uid 格式无效（需为纯数字）"}
        if not token_str:
            return {"valid": False, "reason": "波点 token 不能为空"}

        try:
            pub_payload = self._request_json(
                "GET",
                f"{USER_PUB_PATH_PREFIX}{uid_str}",
                params={"uid": uid_str, "token": token_str},
                uid=uid_str,
                token=token_str,
                device_id=eff_devid,
            )
        except BodianError as exc:
            return {"valid": False, "reason": str(exc), "code": exc.code}

        pub_code = pub_payload.get("code")
        if pub_code in _AUTH_ERROR_CODES or pub_code != 200:
            msg = str(pub_payload.get("msg") or "账号或登录态异常")
            return {
                "valid": False,
                "reason": f"校验用户信息失败（code={pub_code}）: {msg}",
                "code": pub_code,
            }

        pub_data = (
            pub_payload.get("data")
            if isinstance(pub_payload.get("data"), dict)
            else {}
        )
        user_info = (
            pub_data.get("userInfo")
            if isinstance(pub_data.get("userInfo"), dict)
            else {}
        )
        resp_uid = _extract_valid_uid(pub_data.get("id"), user_info.get("id"))
        if resp_uid and resp_uid != uid_str:
            return {"valid": False, "reason": "返回的用户身份与配置 uid 不一致"}

        # 补充校验每日签到活动接口
        sign_info: dict[str, Any] = {}
        try:
            sign_info = self.get_sign_info(uid_str, token_str, device_id=eff_devid)
        except BodianError as exc:
            if exc.code in _AUTH_ERROR_CODES:
                return {"valid": False, "reason": str(exc), "code": exc.code}

        return {
            "valid": True,
            "uid": uid_str,
            "nickname": str(user_info.get("nickname") or ""),
            "avatar_url": str(user_info.get("headImg") or ""),
            "device_id": eff_devid,
            "sign_info": sign_info,
        }

    def get_sign_info(
        self,
        uid: str,
        token: str,
        device_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """查询波点音乐每日签到活动状态（/api/activity/sign/info）。"""
        uid_str = str(uid or "").strip()
        token_str = str(token or "").strip()
        payload = self._request_json(
            "GET",
            ACTIVITY_SIGN_INFO_PATH,
            params={"uid": uid_str, "token": token_str},
            uid=uid_str,
            token=token_str,
            device_id=device_id,
        )
        code = payload.get("code")
        if code != 200:
            raise BodianError(
                f"查询签到活动失败（code={code}）: {payload.get('msg') or '未知错误'}",
                code=code if isinstance(code, int) else None,
            )
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        return {
            "status": data.get("status"),
            "end_date": str(data.get("endDate") or ""),
        }

    def execute_daily_task(
        self,
        uid: str,
        token: str,
        device_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """执行波点音乐每日奖励任务（/api/service/advert/watch + 活动状态校验）。"""
        uid_str = str(uid or "").strip()
        token_str = str(token or "").strip()
        eff_devid = (device_id or "").strip() or self.device_id

        watch_payload = self._request_json(
            "POST",
            DAILY_WATCH_TASK_PATH,
            params={"uid": uid_str, "token": token_str},
            json_body={},
            uid=uid_str,
            token=token_str,
            device_id=eff_devid,
        )
        watch_code = watch_payload.get("code")
        watch_ok = watch_code == 200
        watch_msg = str(watch_payload.get("msg") or "")

        sign_info: dict[str, Any] = {}
        try:
            sign_info = self.get_sign_info(uid_str, token_str, device_id=eff_devid)
        except Exception:
            sign_info = {}

        listening_ok = False
        try:
            listen_payload = self._request_json(
                "GET",
                LISTENING_USER_PATH,
                params={"uid": uid_str, "token": token_str},
                uid=uid_str,
                token=token_str,
                device_id=eff_devid,
            )
            listening_ok = listen_payload.get("code") == 200
        except Exception:
            listening_ok = False

        return {
            "ok": watch_ok,
            "watch_code": watch_code,
            "watch_msg": watch_msg,
            "sign_info": sign_info,
            "listening_ok": listening_ok,
        }


# ------------------------------------------------------------------ store helpers
def save_bodian_credentials(
    store: Any,
    uin: str,
    *,
    uid: str,
    token: str,
    device_id: str,
    nickname: str = "",
) -> None:
    """将波点音乐凭证保存到本地状态存储（供 GUI/CLI 扫码登录成功后调用）。"""
    if store is None:
        return

    creds = {
        "bodian_uid": str(uid).strip(),
        "bodian_token": str(token).strip(),
        "bodian_device_id": str(device_id).strip() or generate_device_id(),
        "nickname": str(nickname or ""),
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    }

    dedicated = getattr(store, "save_bodian_credentials", None)
    if callable(dedicated):
        dedicated(uin, creds)
        return

    load_unlocked = getattr(store, "_load_state_unlocked", None)
    save_unlocked = getattr(store, "_save_state_unlocked", None)
    ensure_acc = getattr(store, "_ensure_account", None)
    if callable(load_unlocked) and callable(save_unlocked) and callable(ensure_acc):
        lock = getattr(store, "_lock", None)
        cm = lock if lock is not None else nullcontext()
        with cm:
            state = load_unlocked()
            acc = ensure_acc(state, uin)
            acc["bodian_credentials"] = creds
            save_unlocked(state)


def load_bodian_credentials(ctx: TaskContext) -> dict[str, str]:
    """按 overrides > config > store 优先级读取波点音乐凭证。"""
    uid = ""
    token = ""
    device_id = ""

    # 1. overrides
    if isinstance(ctx.overrides, dict):
        uid = str(ctx.overrides.get("bodian_uid") or "").strip()
        token = str(ctx.overrides.get("bodian_token") or "").strip()
        device_id = str(ctx.overrides.get("bodian_device_id") or "").strip()

    # 2. config
    if isinstance(ctx.config, dict):
        if not uid:
            uid = str(ctx.config.get("bodian_uid") or "").strip()
        if not token:
            token = str(ctx.config.get("bodian_token") or "").strip()
        if not device_id:
            device_id = str(ctx.config.get("bodian_device_id") or "").strip()

    # 3. store
    if (not uid or not token or not device_id) and ctx.store is not None:
        stored: dict[str, Any] = {}
        getter = getattr(ctx.store, "get_bodian_credentials", None)
        if callable(getter):
            res = getter(ctx.uin)
            if isinstance(res, dict):
                stored = res
        if not stored:
            get_acc = getattr(ctx.store, "get_account_state", None)
            if callable(get_acc):
                acc = get_acc(ctx.uin) or {}
                for field_name in ("bodian_credentials", "bodian_session", "bodian_auth"):
                    cand = acc.get(field_name)
                    if isinstance(cand, dict) and cand:
                        stored = cand
                        break
                if not stored and (acc.get("bodian_uid") or acc.get("bodian_token")):
                    stored = acc
        if stored:
            if not uid:
                uid = str(stored.get("bodian_uid") or stored.get("uid") or "").strip()
            if not token:
                token = str(
                    stored.get("bodian_token") or stored.get("token") or ""
                ).strip()
            if not device_id:
                device_id = str(
                    stored.get("bodian_device_id") or stored.get("device_id") or ""
                ).strip()

    return {
        "uid": uid,
        "token": token,
        "device_id": device_id,
    }


def _has_bodian_done_today(store: Any, uin: str) -> bool:
    if store is None:
        return False

    dedicated = getattr(store, "has_bodian_done_today", None)
    if callable(dedicated):
        return bool(dedicated(uin))

    generic = getattr(store, "has_task_done_today", None)
    if callable(generic):
        return bool(generic(uin, "bodian"))

    get_acc = getattr(store, "get_account_state", None)
    if callable(get_acc):
        acc = get_acc(uin) or {}
        day = today_str()
        rec = (acc.get("bodian") or {}).get(day)
        if isinstance(rec, dict) and rec.get("success"):
            return True
        daily = ((acc.get("daily_tasks") or {}).get("bodian") or {}).get(day)
        if isinstance(daily, dict) and daily.get("success"):
            return True
    return False


def _get_cached_bodian(store: Any, uin: str) -> dict[str, Any]:
    get_acc = getattr(store, "get_account_state", None)
    if not callable(get_acc):
        return {}
    acc = get_acc(uin) or {}
    day = today_str()
    rec = (acc.get("bodian") or {}).get(day)
    if isinstance(rec, dict):
        return dict(rec)
    daily = ((acc.get("daily_tasks") or {}).get("bodian") or {}).get(day)
    return dict(daily) if isinstance(daily, dict) else {}


def _record_bodian_done(store: Any, uin: str, info: dict[str, Any]) -> None:
    """持久化今日波点音乐完成记录（严格脱敏，绝不写入 token）。"""
    if store is None:
        return

    sanitized = {
        "success": True,
        "uid": str(info.get("uid") or ""),
        "nickname": str(info.get("nickname") or ""),
        "sign_status": (info.get("sign_info") or {}).get("status"),
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    }

    dedicated = getattr(store, "record_bodian", None)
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
            generic(uin, "bodian", sanitized)
            return
        except TypeError:
            generic(uin, "bodian")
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
            acc.setdefault("bodian", {})[day] = sanitized
            save_unlocked(state)


# ------------------------------------------------------------------ Task class
class BodianTask(BaseTask):
    """波点音乐每日任务（需先扫码登录或配置独立 uid/token）。"""

    key = "bodian"
    name = "波点音乐"
    icon = "🎵"
    phase = "P2"
    implemented = True
    needs_browser = False
    risk_note = "波点音乐使用独立账号凭据（uid/token），需先在设置中扫码登录或手动配置。"

    def __init__(self, *, client: Optional[BodianAuthClient] = None):
        self.client = client

    def _get_client(self, device_id: str) -> BodianAuthClient:
        if self.client is not None:
            return self.client
        return BodianAuthClient(device_id=device_id)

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

        creds = load_bodian_credentials(ctx)
        uid = creds["uid"]
        token = creds["token"]
        device_id = creds["device_id"] or generate_device_id()

        if not uid or not token:
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message="波点音乐未登录，请先在设置中扫码登录或配置 uid/token",
                details={"authenticated": False},
                duration_ms=elapsed_ms(t0),
            )

        if not ctx.force and _has_bodian_done_today(ctx.store, ctx.uin):
            cached = _get_cached_bodian(ctx.store, ctx.uin)
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message="今日已完成波点音乐每日任务，跳过重复执行",
                details={"cached": cached, "authenticated": True, "uid": uid},
                duration_ms=elapsed_ms(t0),
            )

        client = self._get_client(device_id)

        # 1. 校验会话有效性
        verify = client.verify_session(uid, token, device_id)
        if not verify.get("valid"):
            reason = _sanitize_error_text(verify.get("reason") or "登录态失效", token=token)
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="failed",
                message=f"波点音乐会话校验失败: {reason}",
                details={"authenticated": False, "uid": uid},
                duration_ms=elapsed_ms(t0),
            )

        nickname = str(verify.get("nickname") or "")
        sign_info = verify.get("sign_info") if isinstance(verify.get("sign_info"), dict) else {}
        display_user = nickname or uid

        if ctx.dry_run:
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message=f"[Dry-Run] 波点音乐会话有效（{display_user}），跳过真实每日任务请求",
                details={
                    "authenticated": True,
                    "uid": uid,
                    "nickname": nickname,
                    "sign_info": sign_info,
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

        # 2. 执行每日任务接口
        try:
            task_res = client.execute_daily_task(uid, token, device_id)
        except Exception as exc:
            safe_exc = _sanitize_error_text(exc, token=token)
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="failed",
                message=f"波点音乐每日任务请求异常: {safe_exc}",
                details={"authenticated": True, "uid": uid, "nickname": nickname},
                duration_ms=elapsed_ms(t0),
            )

        final_sign_info = task_res.get("sign_info") or sign_info
        details = {
            "authenticated": True,
            "uid": uid,
            "nickname": nickname,
            "watch_code": task_res.get("watch_code"),
            "listening_ok": bool(task_res.get("listening_ok")),
            "sign_info": final_sign_info,
        }

        if not task_res.get("ok"):
            err = task_res.get("watch_msg") or f"code={task_res.get('watch_code')}"
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="failed",
                message=f"波点音乐每日任务执行失败: {err}",
                details=details,
                duration_ms=elapsed_ms(t0),
            )

        _record_bodian_done(
            ctx.store,
            ctx.uin,
            {
                "uid": uid,
                "nickname": nickname,
                "sign_info": final_sign_info,
            },
        )
        ctx.log(f"波点音乐每日任务完成（账号 {display_user}）")
        return TaskResult(
            task_key=self.key,
            task_name=self.name,
            status="success",
            message=f"波点音乐每日任务完成（{display_user}）",
            details=details,
            duration_ms=elapsed_ms(t0),
        )
