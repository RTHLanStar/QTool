"""QQ 空间好友互访任务模块（P2）。

协议说明（本机真实抓包验证）：
  - 好友列表读取（未配置白名单时兜底）：
    GET https://user.qzone.qq.com/proxy/domain/r.qzone.qq.com/cgi-bin/tfriend/friend_show_qqfriends.cgi
  - 空间主页访问（与桌面端 QQ 空间真实访问行为一致）：
    1. GET https://user.qzone.qq.com/{target_uin}（检测页面可达与权限设置）
    2. GET https://user.qzone.qq.com/proxy/domain/r.qzone.qq.com/cgi-bin/main_page_cgi
       （携带 param=3_{target}_0|8_8_{self}_0_1_0_0_1|16 与 g_tk，触发空间主页数据加载与访客记录，
        code==0 表示访问成功，code==-4009 表示对方设置了访问权限）
  - 可选 Edge CDP 回退（仅在明确启用或 HTTP 返回非预期异常时触发）。

安全与幂等原则：
  - 优先使用用户配置的 qzone_visit_targets 白名单，自动过滤主号自身与非法条目；
  - 单次上限默认 qzone_visit_max_count=5，相邻访问保留 1.5~3.5 秒随机延迟；
  - 仅记录真实访问成功的好友 UIN，失败或无权限绝不毒化同日幂等状态；
  - 严禁在日志、返回值或持久化记录中输出任何 Cookie/skey/p_skey。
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
from ..store import today_str
from .base import BaseTask, TaskContext, TaskResult, elapsed_ms, parse_qzone_callback

FRIEND_LIST_URL = (
    "https://user.qzone.qq.com/proxy/domain/r.qzone.qq.com"
    "/cgi-bin/tfriend/friend_show_qqfriends.cgi"
)
MAIN_PAGE_CGI_URL = (
    "https://user.qzone.qq.com/proxy/domain/r.qzone.qq.com"
    "/cgi-bin/main_page_cgi"
)
QZONE_HOME_URL = "https://user.qzone.qq.com/{uin}"

DEFAULT_VISIT_MAX_COUNT = 5
MAX_SAFE_VISIT_COUNT = 20
DEFAULT_DELAY_MIN = 1.5
DEFAULT_DELAY_MAX = 3.5

_QQ_UIN_RE = re.compile(r"^[1-9]\d{4,14}$")
_NO_PERM_RE = re.compile(r"主人设置了权限|没有权限访问|回答问题|仅自己可见|权限设置")


# --------------------------------------------------------------- config helpers
def normalize_visit_targets(
    raw_targets: Any,
    *,
    self_uin: str = "",
) -> tuple[list[str], list[str]]:
    """规范化空间互访目标列表，返回 (有效 QQ 号列表, 被忽略条目)。"""
    items: list[str] = []
    if isinstance(raw_targets, str):
        items = [part for part in re.split(r"[\s,;，；]+", raw_targets) if part]
    elif isinstance(raw_targets, (list, tuple, set)):
        items = [str(part).strip() for part in raw_targets if part is not None]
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
        if not _QQ_UIN_RE.match(s) or (self_norm and s == self_norm):
            ignored.append(s)
            continue
        if s not in seen:
            seen.add(s)
            valid.append(s)
    return valid, ignored


def resolve_visit_max_count(
    config: Optional[dict[str, Any]],
    overrides: Optional[dict[str, Any]] = None,
) -> int:
    """解析单次空间互访上限（默认 5，安全范围 [1, 20]）。"""
    raw = None
    if isinstance(overrides, dict) and overrides.get("qzone_visit_max_count") is not None:
        raw = overrides.get("qzone_visit_max_count")
    elif isinstance(config, dict) and config.get("qzone_visit_max_count") is not None:
        raw = config.get("qzone_visit_max_count")
    else:
        raw = DEFAULT_VISIT_MAX_COUNT

    try:
        parsed = int(raw)
    except (TypeError, ValueError):
        parsed = DEFAULT_VISIT_MAX_COUNT
    return max(1, min(MAX_SAFE_VISIT_COUNT, parsed))


def _resolve_delay_range(config: Optional[dict[str, Any]]) -> tuple[float, float]:
    cfg = config if isinstance(config, dict) else {}
    try:
        d_min = max(0.0, float(cfg.get("qzone_visit_delay_min", DEFAULT_DELAY_MIN)))
    except (TypeError, ValueError):
        d_min = DEFAULT_DELAY_MIN
    try:
        d_max = max(d_min, float(cfg.get("qzone_visit_delay_max", DEFAULT_DELAY_MAX)))
    except (TypeError, ValueError):
        d_max = max(d_min, DEFAULT_DELAY_MAX)
    return d_min, d_max


# --------------------------------------------------------------- store compat
def _get_visited_uins_today(store: Any, uin: str) -> set[str]:
    """读取今日已成功互访的好友 UIN 集合（兼容新旧 AppStore）。"""
    if store is None:
        return set()

    dedicated = getattr(store, "get_visited_uins_today", None)
    if callable(dedicated):
        try:
            return {str(x) for x in (dedicated(str(uin)) or []) if x}
        except Exception:
            pass

    generic = getattr(store, "get_task_state_today", None)
    if callable(generic):
        try:
            rec = generic(str(uin), "qzone_visit")
            if isinstance(rec, dict):
                raw_uins = rec.get("uins")
                if not isinstance(raw_uins, list) and isinstance(rec.get("data"), dict):
                    raw_uins = rec["data"].get("uins")
                if isinstance(raw_uins, list):
                    return {str(x) for x in raw_uins if x}
        except Exception:
            pass

    get_acc = getattr(store, "get_account_state", None)
    if callable(get_acc):
        try:
            acc = get_acc(str(uin)) or {}
            day = today_str()
            rec = (acc.get("qzone_visit") or {}).get(day)
            if isinstance(rec, list):
                return {str(x) for x in rec if x}
            if isinstance(rec, dict):
                return {str(x) for x in (rec.get("uins") or []) if x}
            daily = ((acc.get("daily_tasks") or {}).get("qzone_visit") or {}).get(day)
            if isinstance(daily, dict):
                raw_uins = daily.get("uins")
                if not isinstance(raw_uins, list) and isinstance(daily.get("data"), dict):
                    raw_uins = daily["data"].get("uins")
                if isinstance(raw_uins, list):
                    return {str(x) for x in raw_uins if x}
        except Exception:
            pass
    return set()


def _record_visited_uins(
    store: Any,
    uin: str,
    visited_uins: Iterable[str],
) -> None:
    """仅在真实访问成功后记录今日互访 UIN，兼容新旧 AppStore。"""
    targets = [str(x).strip() for x in visited_uins if str(x).strip()]
    if store is None or not targets:
        return

    dedicated = getattr(store, "record_visits", None)
    if callable(dedicated):
        try:
            dedicated(str(uin), targets)
            return
        except Exception:
            pass

    merged_existing = _get_visited_uins_today(store, uin)
    merged_list = list(dict.fromkeys([*sorted(merged_existing), *targets]))

    generic = getattr(store, "record_task_done", None)
    if callable(generic):
        try:
            generic(
                str(uin),
                "qzone_visit",
                {"uins": merged_list, "count": len(merged_list)},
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
                v_map = acc.setdefault("qzone_visit", {})
                prev = v_map.get(day)
                existing: list[str] = []
                if isinstance(prev, list):
                    existing = [str(x) for x in prev if x]
                elif isinstance(prev, dict):
                    existing = [str(x) for x in (prev.get("uins") or []) if x]
                seen = set(existing)
                for item in targets:
                    if item not in seen:
                        existing.append(item)
                        seen.add(item)
                v_map[day] = {
                    "success": True,
                    "uins": existing,
                    "count": len(existing),
                    "updated_at": datetime.now().isoformat(timespec="seconds"),
                }
                save_unlocked(state)
        except Exception:
            pass


# --------------------------------------------------------------- Qzone HTTP API
def _ensure_qzone_cookies(
    uin: str,
    cookies: Optional[list[dict]] = None,
    quick_login_cls: Any = QuickLogin,
) -> list[dict]:
    candidate = list(cookies) if cookies else []
    if get_cookie_value(candidate, "p_skey", "qzone.qq.com"):
        return candidate
    return quick_login_cls().login(str(uin), "qzone")


def fetch_qzone_friends(
    uin: str,
    cookies: list[dict],
    *,
    timeout: float = 15.0,
    http_get: Optional[Callable[..., Any]] = None,
) -> list[dict[str, Any]]:
    """通过 friend_show_qqfriends.cgi 拉取 QQ 空间好友列表。"""
    p_skey = get_cookie_value(cookies, "p_skey", "qzone.qq.com")
    if not p_skey:
        raise RuntimeError("缺少 qzone.qq.com 域的 p_skey，无法读取好友列表")

    getter = http_get or requests.get
    gtk = g_tk(p_skey)
    try:
        resp = getter(
            FRIEND_LIST_URL,
            params={
                "uin": str(uin),
                "follow_flag": "0",
                "groupface_flag": "0",
                "fupdate": "1",
                "g_tk": str(gtk),
            },
            headers={
                "User-Agent": UA,
                "Referer": QZONE_HOME_URL.format(uin=uin),
                "Cookie": cookie_header(cookies, "qzone.qq.com"),
            },
            timeout=timeout,
        )
    except requests.RequestException as exc:
        raise RuntimeError(f"拉取空间好友列表网络异常: {exc}") from exc

    if getattr(resp, "status_code", None) != 200:
        raise RuntimeError(f"空间好友列表接口返回 HTTP {getattr(resp, 'status_code', '?')}")

    parsed = parse_qzone_callback(getattr(resp, "text", ""))
    if not parsed:
        raise RuntimeError("无法解析空间好友列表响应")
    if parsed.get("code") != 0:
        raise RuntimeError(
            f"空间好友列表接口失败（code={parsed.get('code')}）: "
            f"{parsed.get('message') or '未知错误'}"
        )

    raw_items = ((parsed.get("data") or {}).get("items")) or []
    friends: list[dict[str, Any]] = []
    seen: set[str] = set()
    self_str = str(uin).strip()
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        f_uin = str(item.get("uin") or "").strip()
        if not _QQ_UIN_RE.match(f_uin) or f_uin == self_str or f_uin in seen:
            continue
        seen.add(f_uin)
        friends.append(
            {
                "uin": f_uin,
                "name": str(item.get("remark") or item.get("name") or "").strip(),
                "online": int(item.get("online") or 0),
            }
        )
    return friends


def visit_qzone_home_http(
    self_uin: str,
    target_uin: str,
    cookies: list[dict],
    *,
    timeout: float = 15.0,
    http_get: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    """通过 HTTP 访问目标好友 QQ 空间主页并触发 main_page_cgi 主页加载。

    返回字典包含:
      status: "visited" | "no_permission" | "auth_failed" | "failed"
      code: main_page_cgi 返回码
      message: 简明状态说明
      mode: "http"
    """
    p_skey = get_cookie_value(cookies, "p_skey", "qzone.qq.com")
    if not p_skey:
        return {
            "status": "auth_failed",
            "code": -3000,
            "message": "缺少 qzone.qq.com 域的 p_skey",
            "mode": "http",
        }

    getter = http_get or requests.get
    raw_cookie = cookie_header(cookies, "qzone.qq.com")
    gtk = g_tk(p_skey)
    target_home = QZONE_HOME_URL.format(uin=target_uin)

    # 第一步：请求目标空间主页 HTML
    try:
        home_resp = getter(
            target_home,
            headers={
                "User-Agent": UA,
                "Referer": QZONE_HOME_URL.format(uin=self_uin),
                "Cookie": raw_cookie,
            },
            timeout=timeout,
            allow_redirects=True,
        )
    except requests.RequestException as exc:
        return {
            "status": "failed",
            "code": -1,
            "message": f"访问空间主页网络异常: {exc}",
            "mode": "http",
        }

    home_status = getattr(home_resp, "status_code", None)
    if home_status != 200:
        return {
            "status": "failed",
            "code": -1,
            "message": f"空间主页返回 HTTP {home_status}",
            "mode": "http",
        }

    home_text = str(getattr(home_resp, "text", "") or "")
    home_no_perm = bool(_NO_PERM_RE.search(home_text))

    # 第二步：请求 PC 空间核心主页接口 main_page_cgi（携带访客参数 8_8_{self}_0_1_0_0_1）
    try:
        mp_resp = getter(
            MAIN_PAGE_CGI_URL,
            params={
                "uin": str(target_uin),
                "param": f"3_{target_uin}_0|8_8_{self_uin}_0_1_0_0_1|16",
                "g_tk": str(gtk),
            },
            headers={
                "User-Agent": UA,
                "Referer": target_home,
                "Cookie": raw_cookie,
            },
            timeout=timeout,
        )
    except requests.RequestException as exc:
        return {
            "status": "failed",
            "code": -1,
            "message": f"main_page_cgi 网络异常: {exc}",
            "mode": "http",
        }

    if getattr(mp_resp, "status_code", None) != 200:
        return {
            "status": "failed",
            "code": -1,
            "message": f"main_page_cgi 返回 HTTP {getattr(mp_resp, 'status_code', '?')}",
            "mode": "http",
        }

    parsed = parse_qzone_callback(getattr(mp_resp, "text", ""))
    code = parsed.get("code")
    msg = str(parsed.get("message") or "").strip()

    if code == 0:
        if home_no_perm:
            return {
                "status": "no_permission",
                "code": -4009,
                "message": "对方空间设置了访问权限",
                "mode": "http",
            }
        data = parsed.get("data") if isinstance(parsed.get("data"), dict) else {}
        return {
            "status": "visited",
            "code": 0,
            "message": "空间互访成功",
            "modules": sorted(data.keys()),
            "mode": "http",
        }

    if code == -4009 or (msg and _NO_PERM_RE.search(msg)) or home_no_perm:
        return {
            "status": "no_permission",
            "code": code if code is not None else -4009,
            "message": msg or "对方空间设置了访问权限",
            "mode": "http",
        }

    if code in (-3000, -3001, -4001):
        return {
            "status": "auth_failed",
            "code": code,
            "message": msg or "QQ 空间登录态已失效",
            "mode": "http",
        }

    return {
        "status": "failed",
        "code": code if code is not None else -1,
        "message": msg or f"main_page_cgi 返回异常 code={code}",
        "mode": "http",
    }


def _visit_qzone_home_cdp(
    ctx: TaskContext,
    target_uin: str,
    qzone_cookies: Optional[list[dict]] = None,
) -> dict[str, Any]:
    """浏览器回退模式：通过 EdgeCDPClient 打开好友空间主页。"""
    browser = ctx.get_browser()
    if qzone_cookies:
        browser.set_cookies(qzone_cookies)
    target_home = QZONE_HOME_URL.format(uin=target_uin)
    browser.clear_events()
    browser.navigate(target_home, settle_seconds=3.5, timeout=25.0)
    browser.drain_events(duration=1.5)
    info = browser.eval_js(
        """(() => {
          const text = (document.body && document.body.innerText) || '';
          return {
            title: document.title || '',
            url: location.href || '',
            hasNoPerm: /主人设置了权限|没有权限访问|回答问题/.test(text),
            needLogin: /ptlogin2\\.qq\\.com|登录QQ空间/.test(location.href + ' ' + text.slice(0, 200)),
          };
        })()"""
    ) or {}
    if info.get("needLogin"):
        return {
            "status": "auth_failed",
            "code": -3000,
            "message": "浏览器页面提示需要重新登录",
            "mode": "cdp",
        }
    if info.get("hasNoPerm"):
        return {
            "status": "no_permission",
            "code": -4009,
            "message": "对方空间设置了访问权限",
            "mode": "cdp",
        }
    return {
        "status": "visited",
        "code": 0,
        "message": "浏览器空间互访成功",
        "title": str(info.get("title") or "")[:60],
        "mode": "cdp",
    }


def _extract_feed_friend_uins_cdp(
    ctx: TaskContext,
    qzone_cookies: Optional[list[dict]] = None,
) -> list[str]:
    """可选辅助：从本人空间首页动态提取近期活跃好友 UIN。"""
    browser = ctx.get_browser()
    if qzone_cookies:
        browser.set_cookies(qzone_cookies)
    browser.navigate(QZONE_HOME_URL.format(uin=ctx.uin), settle_seconds=3.5, timeout=25.0)
    try:
        browser.wait_for_selector("li.f-single", timeout=10.0)
    except Exception:
        return []
    raw_uins = browser.eval_js(
        """(() => {
          const arr = [...document.querySelectorAll('li.f-single i[name="feed_data"]')]
            .map(el => el.getAttribute('data-uin') || '')
            .filter(Boolean);
          return [...new Set(arr)];
        })()"""
    ) or []
    valid, _ = normalize_visit_targets(raw_uins, self_uin=ctx.uin)
    return valid


# --------------------------------------------------------------- QzoneVisitTask
class QzoneVisitTask(BaseTask):
    """QQ 空间好友互访任务（白名单优先 + 好友列表自动选取 + 按日幂等）。"""

    key = "qzone_visit"
    name = "空间互访"
    icon = "👣"
    phase = "P2"
    implemented = True
    needs_browser = False
    risk_note = "按设定上限与随机间隔访问好友 QQ 空间主页；建议优先填写互访白名单并控制每日次数。"

    def __init__(
        self,
        *,
        quick_login_cls: Any = QuickLogin,
        http_get: Optional[Callable[..., Any]] = None,
        sleep_fn: Optional[Callable[[float], None]] = None,
    ):
        self._quick_login_cls = quick_login_cls
        self._http_get = http_get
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

        max_count = resolve_visit_max_count(ctx.config, ctx.overrides)
        delay_min, delay_max = _resolve_delay_range(ctx.config)
        use_cdp_fallback = bool(
            ctx.overrides.get("qzone_visit_cdp_fallback", ctx.config.get("qzone_visit_cdp_fallback", False))
        )

        # 1. 解析白名单目标
        raw_targets = (
            ctx.overrides.get("qzone_visit_targets")
            if ctx.overrides.get("qzone_visit_targets") is not None
            else ctx.config.get("qzone_visit_targets")
        )
        whitelist, ignored_targets = normalize_visit_targets(raw_targets, self_uin=ctx.uin)
        source = "whitelist" if whitelist else "friends"

        # 2. 获取 qzone 登录态（dry_run 且白名单已提供时可零网络预览）
        qzone_cookies = list(ctx.cookies) if ctx.cookies else []
        if not whitelist or not ctx.dry_run:
            try:
                qzone_cookies = _ensure_qzone_cookies(
                    ctx.uin,
                    qzone_cookies,
                    quick_login_cls=self._quick_login_cls,
                )
            except Exception as exc:
                if ctx.dry_run:
                    return TaskResult(
                        task_key=self.key,
                        task_name=self.name,
                        status="skipped",
                        message=f"[Dry-Run] 无法获取 QQ 空间登录态，跳过好友列表拉取: {exc}",
                        details={"dry_run": True, "source": source},
                        duration_ms=elapsed_ms(t0),
                    )
                return TaskResult(
                    task_key=self.key,
                    task_name=self.name,
                    status="failed",
                    message=f"获取 QQ 空间登录态失败: {exc}",
                    duration_ms=elapsed_ms(t0),
                )

        # 3. 确定候选好友列表
        candidates: list[str] = []
        friend_names: dict[str, str] = {}
        if whitelist:
            candidates = list(whitelist)
        else:
            try:
                friends = fetch_qzone_friends(
                    ctx.uin,
                    qzone_cookies,
                    http_get=self._http_get,
                )
                # 优先将在线好友排前，其余保持原序
                friends.sort(key=lambda item: (0 if item.get("online") else 1))
                for f in friends:
                    candidates.append(f["uin"])
                    if f.get("name"):
                        friend_names[f["uin"]] = f["name"]
                ctx.log(f"未配置互访白名单，已从空间好友列表加载 {len(candidates)} 位候选好友")
            except Exception as exc:
                # 若明确允许浏览器且未取消，尝试从空间首页动态作者提取
                if use_cdp_fallback and not ctx.dry_run:
                    ctx.log(f"拉取空间好友列表失败（{exc}），尝试从空间动态提取好友")
                    try:
                        candidates = _extract_feed_friend_uins_cdp(ctx, qzone_cookies)
                        source = "feeds"
                    except Exception as feed_exc:
                        return TaskResult(
                            task_key=self.key,
                            task_name=self.name,
                            status="failed",
                            message=f"获取互访候选好友失败: {feed_exc}",
                            duration_ms=elapsed_ms(t0),
                        )
                else:
                    return TaskResult(
                        task_key=self.key,
                        task_name=self.name,
                        status="failed",
                        message=f"获取空间好友列表失败: {exc}",
                        duration_ms=elapsed_ms(t0),
                    )

        # 4. 按日幂等去重
        visited_today = set() if ctx.force else _get_visited_uins_today(ctx.store, ctx.uin)
        pending = [u for u in candidates if u not in visited_today]

        if not pending:
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message="候选好友今日均已完成互访或无可用目标，跳过重复执行",
                details={
                    "source": source,
                    "visited_today_count": len(visited_today),
                    "ignored_targets": ignored_targets,
                },
                duration_ms=elapsed_ms(t0),
            )

        # 5. Dry-Run 预览
        if ctx.dry_run:
            preview = pending[:max_count]
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message=f"[Dry-Run] 计划互访 {len(preview)} 位好友空间（来源={source}，上限={max_count}）",
                details={
                    "dry_run": True,
                    "source": source,
                    "max_count": max_count,
                    "planned_targets": preview,
                    "total_pending": len(pending),
                    "ignored_targets": ignored_targets,
                },
                duration_ms=elapsed_ms(t0),
            )

        # 6. 逐个执行空间互访（遇 -4009 权限限制顺延下一位，避免单人锁空间导致空跑）
        visited_ok: list[str] = []
        no_perm_list: list[str] = []
        errors: list[str] = []
        attempt_cap = len(pending) if whitelist else min(len(pending), max(max_count * 4, 15))
        attempts = 0

        for target_uin in pending:
            if len(visited_ok) >= max_count or attempts >= attempt_cap:
                break
            if ctx.is_cancelled():
                ctx.log("收到停止信号，提前结束空间互访任务")
                break

            if attempts > 0 and delay_max > 0:
                self._sleep(random.uniform(delay_min, delay_max))
            attempts += 1

            res = visit_qzone_home_http(
                ctx.uin,
                target_uin,
                qzone_cookies,
                http_get=self._http_get,
            )

            # 若 HTTP 遇到非权限/非鉴权类异常且开启 CDP 回退，尝试浏览器访问
            if res["status"] == "failed" and use_cdp_fallback:
                ctx.log(f"HTTP 访问好友空间失败（{res['message']}），尝试 Edge CDP 回退")
                try:
                    res = _visit_qzone_home_cdp(ctx, target_uin, qzone_cookies)
                except Exception as cdp_exc:
                    res = {
                        "status": "failed",
                        "code": -1,
                        "message": f"浏览器访问异常: {cdp_exc}",
                        "mode": "cdp",
                    }

            masked = f"***{target_uin[-3:]}" if len(target_uin) > 3 else "***"
            label = friend_names.get(target_uin) or masked
            status_val = res["status"]

            if status_val == "visited":
                visited_ok.append(target_uin)
                _record_visited_uins(ctx.store, ctx.uin, [target_uin])
                ctx.log(
                    f"空间互访成功 ({len(visited_ok)}/{max_count}, mode={res.get('mode')}): {label}"
                )
            elif status_val == "no_permission":
                no_perm_list.append(target_uin)
                ctx.log(f"跳过无访问权限空间: {label} ({res.get('message')})")
            elif status_val == "auth_failed":
                err = f"登录态失效: {res.get('message')}"
                errors.append(err)
                ctx.log(err)
                break
            else:
                err = f"{masked}: {res.get('message')}"
                errors.append(err)
                ctx.log(f"空间互访失败 ({label}): {res.get('message')}")

        details: dict[str, Any] = {
            "source": source,
            "max_count": max_count,
            "attempted": attempts,
            "visited_count": len(visited_ok),
            "visited_uins": visited_ok,
            "no_permission_count": len(no_perm_list),
            "no_permission_uins": no_perm_list,
            "ignored_targets": ignored_targets,
            "errors": errors,
        }

        if visited_ok:
            extra = f"，跳过权限受限 {len(no_perm_list)} 位" if no_perm_list else ""
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="success",
                message=f"空间互访完成 {len(visited_ok)}/{max_count} 位好友{extra}",
                details=details,
                duration_ms=elapsed_ms(t0),
            )

        if no_perm_list and not errors:
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message=f"尝试的 {len(no_perm_list)} 位好友空间均设置了访问权限，本次未记录互访",
                details=details,
                duration_ms=elapsed_ms(t0),
            )

        reason = errors[0] if errors else "未成功访问任何好友空间"
        return TaskResult(
            task_key=self.key,
            task_name=self.name,
            status="failed",
            message=f"空间互访失败: {reason}",
            details=details,
            duration_ms=elapsed_ms(t0),
        )
