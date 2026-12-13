"""通过本机 QQ 客户端的“快速登录”接口获取各站点登录态。

原理（QQ 客户端自带能力，本机回环接口）：
  1. 请求 ptlogin 登录框，拿到 pt_local_token
  2. 本机 localhost.ptlogin2.qq.com:430x 扫描已登录 QQ 号
  3. 用 QQ 号向本机换取 clientkey
  4. clientkey 去 ssl.ptlogin2.qq.com/jump 换 check_sig 跳转地址
  5. 跟随 check_sig 完成登录，得到 skey / p_skey 等 cookie

整个流程只在本机进行，不接触 QQ 密码，也不修改 QQ 客户端。
"""

from __future__ import annotations

import json
import random
import re
import time
import uuid
from typing import Any, Iterable, Optional
from urllib.parse import parse_qs, urlparse

import requests
import urllib3

from .sites import get_site

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36 Edg/123.0.0.0"
)

PTLOGIN_XLOGIN = "https://xui.ptlogin2.qq.com/cgi-bin/xlogin"
PTLOGIN_JUMP = "https://ssl.ptlogin2.qq.com/jump"
LOCAL_HOST = "localhost.ptlogin2.qq.com"
LOCAL_PORTS = (4301, 4300, *range(4302, 4310))

# QQ 音乐互联 OAuth 授权与登录换票参数
QQMUSIC_CLIENT_ID = "100497308"
QQMUSIC_REDIRECT_URI = (
    "https://y.qq.com/portal/wx_redirect.html?login_type=1&surl=https://y.qq.com/"
)
GRAPH_AUTHORIZE_URL = "https://graph.qq.com/oauth2.0/authorize"
QQMUSIC_LOGIN_URL = "https://u.y.qq.com/cgi-bin/musicu.fcg"

# 扫描本机账号时用的登录框参数（QQ空间）
SCAN_SITE = "qzone"


class QuickLoginError(Exception):
    """快速登录链路中的可读错误。"""


def _rand() -> str:
    return f"{random.random():.16f}"


class QuickLogin:
    """封装本机 QQ 快速登录链路。一个实例对应一次会话。"""

    def __init__(
        self,
        timeout: float = 10.0,
        *,
        onebot_url: Optional[str] = None,
        onebot_token: Optional[str] = None,
    ):
        self.timeout = timeout
        self.onebot_url = onebot_url
        self.onebot_token = onebot_token
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": UA,
                "Referer": "https://xui.ptlogin2.qq.com/",
            }
        )
        self.pt_local_token: Optional[str] = None

    # ------------------------------------------------------------------ token
    def refresh_token(self) -> str:
        """获取新的 pt_local_token。"""
        site = get_site(SCAN_SITE)
        params = {
            "s_url": site["u1"],
            "style": "20",
            "appid": site["pt_aid"],
            "daid": site["daid"],
            "hide_title_bar": "1",
            "low_login": "0",
            "qlogin_auto_login": "1",
            "no_verifyimg": "1",
            "link_target": "blank",
            "target": "self",
        }
        try:
            self.session.get(PTLOGIN_XLOGIN, params=params, timeout=self.timeout)
        except requests.RequestException as exc:
            raise QuickLoginError(f"连接 QQ 登录服务失败，请检查网络: {exc}") from exc

        token = self.session.cookies.get("pt_local_token")
        if not token:
            raise QuickLoginError("没有拿到 pt_local_token，请确认网络可访问 xui.ptlogin2.qq.com")
        self.pt_local_token = token
        return token

    def _token(self) -> str:
        return self.pt_local_token or self.refresh_token()

    # ------------------------------------------------------------------ local
    def _local_get(
        self,
        port: int,
        path: str,
        params: dict,
        token: str,
        timeout: float,
    ) -> requests.Response:
        # 直连 127.0.0.1 并显式绕过系统代理，避免假 IP DNS 或本地代理劫持回环请求
        url = f"https://127.0.0.1:{port}{path}"
        return self.session.get(
            url,
            params=params,
            headers={
                "Host": f"{LOCAL_HOST}:{port}",
                "Referer": "https://xui.ptlogin2.qq.com/",
                "Cookie": f"pt_local_token={token}",
            },
            proxies={"http": None, "https": None},
            timeout=timeout,
            verify=False,
        )

    # ---------------------------------------------------------------- scan/uin
    def scan_accounts(self) -> list[dict]:
        """扫描本机 QQ 客户端当前登录的账号。"""
        token = self._token()
        errors = []
        for port in LOCAL_PORTS:
            try:
                resp = self._local_get(
                    port,
                    "/pt_get_uins",
                    params={
                        "callback": "ptui_getuins_CB",
                        "r": _rand(),
                        "pt_local_tk": token,
                    },
                    token=token,
                    timeout=2.5,
                )
            except requests.RequestException as exc:
                errors.append(f"{port}: {exc.__class__.__name__}")
                continue

            match = re.search(r"\[.*\]", resp.text, re.S)
            if not match:
                continue
            try:
                data = json.loads(match.group(0))
            except json.JSONDecodeError:
                continue

            accounts = []
            for item in data or []:
                uin = str(item.get("uin") or item.get("account") or "").strip()
                if not uin.isdigit():
                    continue
                accounts.append(
                    {
                        "uin": uin,
                        "nickname": item.get("nickname") or "",
                        "port": port,
                    }
                )
            if accounts:
                return accounts

        detail = ("；".join(errors)) if errors else "本机端口 4300-4309 均未响应"
        raise QuickLoginError(
            "没有找到已登录的 QQ。请确认 QQ 客户端已登录并保持运行（" + detail + "）"
        )

    # ------------------------------------------------------------- clientkey
    def _try_napcat_clientkey(self, uin: str) -> Optional[str]:
        """当本机配置了 NapCat/OneBot 且当前在线 QQ 匹配目标账号时，优先读取 /get_clientkey。"""
        url = str(self.onebot_url or "").strip()
        tok = str(self.onebot_token or "").strip()
        if not url:
            try:
                from .store import AppStore

                cfg = AppStore().load_config()
                url = str(cfg.get("onebot_http_url") or "").strip()
                if not tok:
                    tok = str(cfg.get("onebot_access_token") or "").strip()
            except Exception:
                return None
        if not url:
            return None
        try:
            from .desktop_qq import fetch_napcat_clientkey

            key = fetch_napcat_clientkey(
                url,
                expected_uin=str(uin).strip(),
                access_token=tok,
                timeout=3.0,
            )
            return key or None
        except Exception:
            return None

    def get_clientkey(self, uin: str, port: Optional[int] = None) -> str:
        if port is None:
            nap_key = self._try_napcat_clientkey(uin)
            if nap_key:
                return nap_key

        token = self._token()
        ports: Iterable[int] = (port,) if port else LOCAL_PORTS
        for p in ports:
            try:
                resp = self._local_get(
                    p,
                    "/pt_get_st",
                    params={
                        "clientuin": str(uin),
                        "callback": "ptui_getst_CB",
                        "r": _rand(),
                        "pt_local_tk": token,
                    },
                    token=token,
                    timeout=3.0,
                )
            except requests.RequestException:
                continue

            key = resp.cookies.get("clientkey")
            if not key:
                match = re.search(r"clientkey=([0-9a-fA-F]+)", resp.text or "")
                key = match.group(1) if match else None
            if key:
                return key

        raise QuickLoginError("获取 clientkey 失败，请重新登录 QQ 后再试")

    # ------------------------------------------------------------------ jump
    def jump(
        self,
        uin: str,
        clientkey: str,
        site_key: str,
        pt_3rd_aid: Optional[str] = None,
    ) -> str:
        site = get_site(site_key)
        token = self._token()
        effective_3rd_aid = (
            str(pt_3rd_aid).strip() if pt_3rd_aid is not None else ""
        ) or "0"
        params = {
            "clientuin": str(uin),
            "keyindex": "19",
            "pt_aid": site["pt_aid"],
            "daid": site["daid"],
            "u1": site["u1"],
            "pt_local_tk": token,
            "pt_3rd_aid": effective_3rd_aid,
            "ptopt": "1",
            "style": "40",
            "has_onekey": "1",
        }
        try:
            resp = self.session.get(
                PTLOGIN_JUMP,
                params=params,
                headers={
                    "Referer": "https://xui.ptlogin2.qq.com/",
                    "Cookie": (
                        f"pt_local_token={token};clientuin={uin};clientkey={clientkey}"
                    ),
                },
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise QuickLoginError(f"请求 QQ 登录跳转失败: {exc}") from exc

        match = re.search(
            r"ptui_qlogin_CB\(\s*'([^']*)'\s*,\s*'([^']*)'\s*,\s*'([^']*)'\s*\)",
            resp.text,
        )
        if not match:
            raise QuickLoginError(
                "登录跳转返回格式异常，可能是 QQ 版本变化: " + resp.text[:120]
            )
        code, url, message = match.groups()
        if code != "0":
            raise QuickLoginError(f"QQ 快速登录被拒绝（code={code}）: {message or '请重试'}")
        return url

    # ------------------------------------------------------------- check_sig
    def follow(self, check_url: str, site_key: str) -> None:
        """跟随 check_sig，让 skey / p_skey 落到目标域。"""
        site = get_site(site_key)
        try:
            self.session.get(check_url, timeout=self.timeout, allow_redirects=True)
        except requests.RequestException as exc:
            raise QuickLoginError(f"完成登录跳转失败: {exc}") from exc

        # 有些站点需要在目标域再访问一次才会下发 p_skey
        try:
            self.session.get(site["u1"], timeout=self.timeout, allow_redirects=True)
        except requests.RequestException:
            pass

    # ------------------------------------------------------------------ main
    def login(
        self,
        uin: str,
        site_key: str,
        port: Optional[int] = None,
        pt_3rd_aid: Optional[str] = None,
    ) -> list[dict]:
        """完整登录流程，返回该会话下的 cookie 列表。"""
        self.refresh_token()
        clientkey = self.get_clientkey(uin, port=port)
        check_url = self.jump(uin, clientkey, site_key, pt_3rd_aid=pt_3rd_aid)
        self.follow(check_url, site_key)
        cookies = self.cookie_list()
        names = {c["name"] for c in cookies}
        if not ({"skey", "p_skey"} & names):
            raise QuickLoginError(
                "登录流程完成但没有拿到 skey/p_skey，QQ 版本可能已变更"
            )
        return cookies

    # ---------------------------------------------------------------- cookies
    def cookie_list(self) -> list[dict]:
        result = []
        for c in self.session.cookies:
            result.append(
                {
                    "name": c.name,
                    "value": c.value,
                    "domain": c.domain,
                    "path": c.path or "/",
                    "secure": bool(c.secure),
                }
            )
        return result


def _norm_domain(domain: Optional[str]) -> str:
    return (domain or "").strip().lstrip(".").lower()


def _domain_matches(cookie_domain: str, suffix: str) -> bool:
    if not cookie_domain or not suffix:
        return False
    return cookie_domain == suffix or cookie_domain.endswith("." + suffix)


def get_cookie_value(
    cookies: Iterable[dict],
    name: str,
    domain_suffix: Optional[str] = None,
) -> str:
    """按 cookie 名称与目标域后缀优先提取值，避免多域同名冲突。"""
    matches: list[tuple[str, str]] = []
    for c in cookies:
        if c.get("name") != name:
            continue
        val = str(c.get("value") or "")
        if not val:
            continue
        matches.append((_norm_domain(c.get("domain")), val))

    if not matches:
        return ""

    if not domain_suffix:
        return matches[-1][1]

    suffix = _norm_domain(domain_suffix)
    domain_hits = [(dom, val) for dom, val in matches if _domain_matches(dom, suffix)]
    if not domain_hits:
        return ""

    domain_hits.sort(key=lambda item: (item[0] == suffix, len(item[0])))
    return domain_hits[-1][1]


def cookie_header(
    cookies: Iterable[dict],
    domain_suffix: Optional[str] = None,
) -> str:
    """构建按域过滤且去重的原始 Cookie 请求头。"""
    suffix = _norm_domain(domain_suffix)
    candidates: list[tuple[tuple[bool, int], str, str]] = []
    for c in cookies:
        name = str(c.get("name") or "").strip()
        value = str(c.get("value") or "")
        if not name:
            continue
        dom = _norm_domain(c.get("domain"))
        if suffix and dom:
            valid = (
                dom == suffix
                or suffix.endswith("." + dom)
                or dom.endswith("." + suffix)
            )
            if not valid:
                continue
        specificity = (bool(suffix and dom == suffix), len(dom))
        candidates.append((specificity, name, value))

    candidates.sort(key=lambda item: item[0])
    merged: dict[str, str] = {}
    for _, name, value in candidates:
        merged[name] = value
    return "; ".join(f"{k}={v}" for k, v in merged.items())


def cookie_dict(cookies: Iterable[dict], domain_suffix: str) -> dict:
    """从 cookie 列表中筛选某域可用的 name=value。"""
    suffix = _norm_domain(domain_suffix)
    out = {}
    for c in cookies:
        domain = _norm_domain(c.get("domain"))
        if _domain_matches(domain, suffix):
            out[c["name"]] = c["value"]
    return out


def g_tk(skey: str, seed: int = 5381) -> int:
    """腾讯 web 接口常用的 csrf token（bkn / getACSRFToken）。"""
    h = seed
    for ch in skey:
        h = (h + (h << 5) + ord(ch)) & 0xFFFFFFFF
    return h & 0x7FFFFFFF


def build_session(cookies: Iterable[dict], referer: str = "https://qzone.qq.com/") -> requests.Session:
    """用保存的 cookie 重建 requests 会话。"""
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Referer": referer})
    for c in cookies:
        s.cookies.set(
            c["name"],
            c["value"],
            domain=c.get("domain") or None,
            path=c.get("path") or "/",
        )
    return s


def login_and_save(uin: str, site_key: str) -> list[dict]:
    """便捷入口：登录并返回 cookie，供 CLI/调试使用。"""
    return QuickLogin().login(uin, site_key)


def _extract_response_cookies(
    cookie_jar: Any,
    default_domain: str = ".y.qq.com",
) -> list[dict]:
    """将 requests CookieJar（或兼容列表）规范化为 cookie 字典列表。"""
    result: list[dict] = []
    if cookie_jar is None:
        return result
    for c in cookie_jar:
        if isinstance(c, dict):
            name = str(c.get("name") or "").strip()
            value = str(c.get("value") or "")
            if name:
                result.append(
                    {
                        "name": name,
                        "value": value,
                        "domain": c.get("domain") or default_domain,
                        "path": c.get("path") or "/",
                        "secure": bool(c.get("secure", False)),
                    }
                )
        else:
            name = getattr(c, "name", None)
            if not name:
                continue
            result.append(
                {
                    "name": str(name),
                    "value": str(getattr(c, "value", "") or ""),
                    "domain": getattr(c, "domain", None) or default_domain,
                    "path": getattr(c, "path", None) or "/",
                    "secure": bool(getattr(c, "secure", False)),
                }
            )
    return result


def login_qqmusic(
    uin: str,
    port: Optional[int] = None,
    quick_login_cls: type[QuickLogin] = QuickLogin,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """通过本机 QQ 快速登录 + QQ 互联 OAuth 换取 QQ 音乐会话凭证。

    流程：
      1. 使用 QuickLogin 登录 graph 站点（pt_3rd_aid="100497308"）获取 graph.qq.com p_skey
      2. POST https://graph.qq.com/oauth2.0/authorize 提取 302 Location 中的一次性 code
      3. POST https://u.y.qq.com/cgi-bin/musicu.fcg (QQConnectLogin.LoginServer.QQLogin)
         换取 musicid / musickey 及 y.qq.com 域会话 Cookie

    返回字典包含:
      musicid, str_musicid, musickey, refresh_key, openid, unionid, expired_at, cookies
    """
    ql = quick_login_cls()
    graph_cookies = ql.login(
        str(uin),
        "graph",
        port=port,
        pt_3rd_aid=QQMUSIC_CLIENT_ID,
    )

    graph_p_skey = get_cookie_value(graph_cookies, "p_skey", "graph.qq.com")
    if not graph_p_skey:
        raise QuickLoginError(
            "未获取到 graph.qq.com 域的 p_skey，无法完成 QQ 音乐 OAuth 授权"
        )

    form_data = {
        "response_type": "code",
        "client_id": QQMUSIC_CLIENT_ID,
        "redirect_uri": QQMUSIC_REDIRECT_URI,
        "scope": "get_user_info,get_app_friends",
        "state": f"qqtool{random.randint(1000, 9999)}",
        "switch": "",
        "from_ptlogin": "1",
        "src": "1",
        "update_auth": "1",
        "openapi": "1010_1030",
        "g_tk": str(g_tk(graph_p_skey)),
        "auth_time": str(int(time.time() * 1000)),
        "ui": get_cookie_value(graph_cookies, "ui") or str(uuid.uuid4()).upper(),
    }
    auth_headers = {
        "User-Agent": UA,
        "Cookie": cookie_header(graph_cookies, "graph.qq.com"),
        "Referer": "https://graph.qq.com/oauth2.0/show",
        "Origin": "https://graph.qq.com",
    }

    try:
        auth_resp = requests.post(
            GRAPH_AUTHORIZE_URL,
            data=form_data,
            headers=auth_headers,
            allow_redirects=False,
            timeout=timeout,
        )
    except requests.RequestException as exc:
        raise QuickLoginError(f"请求 QQ 音乐 OAuth 授权失败: {exc}") from exc

    location = auth_resp.headers.get("Location") or auth_resp.headers.get("location") or ""
    code = ""
    if location:
        qs = parse_qs(urlparse(location).query)
        code = (qs.get("code") or [""])[0].strip()
        if not code:
            m = re.search(r"[?&]code=([^&#]+)", location)
            if m:
                code = m.group(1).strip()

    if auth_resp.status_code not in (301, 302, 303, 307, 308) or not code:
        raise QuickLoginError(
            f"QQ 音乐 OAuth 授权未返回有效 code（HTTP {auth_resp.status_code}）"
        )

    music_payload = {
        "comm": {
            "g_tk": 5381,
            "platform": "yqq",
            "ct": 24,
            "cv": 0,
            "tmeLoginType": 2,
        },
        "req": {
            "module": "QQConnectLogin.LoginServer",
            "method": "QQLogin",
            "param": {"code": code},
        },
    }
    music_headers = {
        "User-Agent": UA,
        "Referer": "https://y.qq.com/",
        "Origin": "https://y.qq.com",
        "Content-Type": "application/json",
    }

    try:
        login_resp = requests.post(
            QQMUSIC_LOGIN_URL,
            json=music_payload,
            headers=music_headers,
            timeout=timeout,
        )
    except requests.RequestException as exc:
        raise QuickLoginError(f"QQ 音乐换票请求失败: {exc}") from exc

    if login_resp.status_code != 200:
        raise QuickLoginError(
            f"QQ 音乐换票接口返回 HTTP {login_resp.status_code}"
        )

    try:
        body = login_resp.json()
    except ValueError as exc:
        raise QuickLoginError(f"QQ 音乐换票响应非合法 JSON: {exc}") from exc

    req_block = body.get("req") if isinstance(body, dict) else None
    if not isinstance(req_block, dict):
        raise QuickLoginError("QQ 音乐换票响应格式异常：缺少 req 字段")

    top_code = body.get("code", 0)
    req_code = req_block.get("code")
    if top_code != 0 or req_code != 0:
        err_msg = (
            req_block.get("msg")
            or req_block.get("message")
            or body.get("msg")
            or "换票失败"
        )
        raise QuickLoginError(
            f"QQ 音乐换票失败（code={top_code}, req.code={req_code}）: {err_msg}"
        )

    data = req_block.get("data") or {}
    musicid = data.get("musicid")
    str_musicid = str(data.get("str_musicid") or ("" if musicid is None else musicid))
    musickey = str(data.get("musickey") or "")
    refresh_key = str(data.get("refresh_key") or data.get("refresh_token") or "")
    openid = str(data.get("openid") or "")
    unionid = str(data.get("unionid") or "")
    expired_at = data.get("expired_at")

    if not musickey:
        raise QuickLoginError("QQ 音乐换票成功但未返回 musickey")

    music_cookies = _extract_response_cookies(login_resp.cookies, default_domain=".y.qq.com")
    cookie_names = {c["name"] for c in music_cookies}
    fallback_entries = [
        ("qqmusic_key", musickey),
        ("qm_keyst", musickey),
        ("uin", str_musicid or str(uin)),
        ("tmeLoginType", "2"),
    ]
    for cname, cval in fallback_entries:
        if cname not in cookie_names and cval:
            music_cookies.append(
                {
                    "name": cname,
                    "value": cval,
                    "domain": ".y.qq.com",
                    "path": "/",
                    "secure": False,
                }
            )

    return {
        "musicid": musicid,
        "str_musicid": str_musicid,
        "musickey": musickey,
        "refresh_key": refresh_key,
        "openid": openid,
        "unionid": unionid,
        "expired_at": expired_at,
        "cookies": music_cookies,
    }


if __name__ == "__main__":  # pragma: no cover - 手动调试
    import sys

    site = sys.argv[1] if len(sys.argv) > 1 else "qzone"
    ql = QuickLogin()
    accounts = ql.scan_accounts()
    print("本机账号:", accounts)
    uin = accounts[0]["uin"]
    cookies = QuickLogin().login(uin, site)
    print(f"uin={uin} site={site} cookies:")
    for c in cookies:
        value = c["value"]
        print(f"  {c['domain']:<24} {c['name']:<16} {value[:16]}...")
