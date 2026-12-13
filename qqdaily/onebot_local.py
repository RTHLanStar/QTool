"""本地 OneBot v11 一键构建、管理与零下载内置 HTTP 服务。

提供三种极简本地方案：
  1. ``builtin``  （推荐默认，零下载秒启）：直接在本机开启标准 OneBot v11 HTTP 服务
     (``/get_status``, ``/get_version_info``, ``/get_login_info``, ``/get_group_list``,
     ``/send_group_msg``)，结合本地 QQ 客户端能力向 QQDailyTool 暴露标准 OneBot 接口。
  2. ``llbot``    （LuckyLilliaBot / LLOneBot CLI）：自动下载官方 Release 至纯英文路径
     ``%LOCALAPPDATA%\\QQDailyTool\\onebot\\llbot``，预写 ``data/default_config.json``、
     ``data/webui_token.txt`` 与 ``start_llbot.bat``（开启 OneBot 11 HTTP 端口）。
  3. ``lagrange`` （Lagrange.OneBot）：自动下载自包含 Windows x64 包至纯英文路径，
     预写 ``appsettings.json`` 与 ``start_lagrange.bat``。
"""

from __future__ import annotations

import hmac
import http.server
import json
import os
import secrets
import shutil
import socket
import subprocess
import threading
import time
import zipfile
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, urlparse

import requests

from . import __version__
from .auth import QuickLogin
from .desktop_qq import (
    DesktopQQError,
    WindowsQQAutomator,
    fetch_onebot_group_list,
    probe_onebot_http,
    sanitize_onebot_error,
)
from .store import AppStore
from .tasks.qun_checkin import fetch_group_list

DEFAULT_ONEBOT_PORT = 3000
DEFAULT_WEBUI_PORT = 3080
DEFAULT_NAPCAT_WEBUI_PORT = 6099

NAPCAT_ARCHIVE_VERSION = "v4.18.42"
NAPCAT_WIN_NODE_URL = (
    "https://github.com/XingYunStar/NapCatQQ/releases/download/"
    f"{NAPCAT_ARCHIVE_VERSION}/NapCat.Shell.Windows.Node.zip"
)

LLBOT_RELEASE_LATEST_URL = "https://github.com/LuckyLilliaDev/LuckyLilliaBot/releases/latest"
LLBOT_CLI_ASSET_NAME = "LuckyLillia-CLI-win-x64.zip"
LLBOT_AUTH_PORTAL_URL = "https://auth.luckylillia.com"
LAGRANGE_NIGHTLY_ASSET_URL = (
    "https://github.com/LagrangeDev/Lagrange.Core/releases/download/nightly/"
    "Lagrange.OneBot_win-x64_net9.0_SelfContained.zip"
)


def get_onebot_home(custom_dir: Optional[str | Path] = None) -> Path:
    """返回纯英文路径友好的一键部署根目录，避免中文路径导致 Node/Rust/.NET 异常。"""
    if custom_dir is not None and str(custom_dir).strip():
        return Path(custom_dir).expanduser().resolve()
    local_app = os.environ.get("LOCALAPPDATA")
    base = Path(local_app) if local_app else Path.home()
    return (base / "QQDailyTool" / "onebot").resolve()


def generate_access_token(length: int = 24) -> str:
    """生成纯 ASCII URL 安全随机鉴权 Token。"""
    tok = secrets.token_urlsafe(max(12, int(length)))
    return tok[: max(16, int(length))]


def is_port_open(host: str, port: int, timeout: float = 0.5) -> bool:
    """检查目标主机端口是否处于可连接状态。"""
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def find_available_port(
    preferred_port: int = DEFAULT_ONEBOT_PORT,
    host: str = "127.0.0.1",
    span: int = 20,
) -> int:
    """优先寻找从 preferred_port 起的空闲本地端口，若均被占用则返回系统临时端口 0。"""
    base = max(1024, min(65535, int(preferred_port)))
    for offset in range(max(1, int(span))):
        cand = base + offset
        if cand > 65535:
            break
        if is_port_open(host, cand, timeout=0.15):
            continue
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            sock.bind((host, cand))
            return cand
        except OSError:
            continue
        finally:
            try:
                sock.close()
            except OSError:
                pass
    return 0


def normalize_onebot_message(message: Any) -> str:
    """兼容纯字符串或 OneBot v11 消息段数组，统一提取纯文本消息。"""
    if isinstance(message, str):
        return message.strip()
    if isinstance(message, dict):
        if str(message.get("type") or "") == "text":
            return str((message.get("data") or {}).get("text") or "").strip()
        return ""
    if isinstance(message, (list, tuple)):
        parts: list[str] = []
        for seg in message:
            if isinstance(seg, str):
                parts.append(seg)
            elif isinstance(seg, dict) and str(seg.get("type") or "") == "text":
                data = seg.get("data")
                if isinstance(data, dict):
                    parts.append(str(data.get("text") or ""))
        return "".join(parts).strip()
    return str(message or "").strip()


def safe_extract_zip(zip_path: Path, dest_dir: Path) -> list[str]:
    """安全解压 ZIP 包并拦截 Zip-Slip 路径穿越。"""
    dest_resolved = Path(dest_dir).resolve()
    dest_resolved.mkdir(parents=True, exist_ok=True)
    extracted: list[str] = []

    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            member = info.filename
            if not member or member.startswith("/") or member.startswith("\\"):
                raise ValueError(f"非法 ZIP 路径条目: {member}")
            target = (dest_resolved / member).resolve()
            if target != dest_resolved and not target.is_relative_to(dest_resolved):
                raise ValueError(f"检测到 Zip-Slip 路径穿越条目: {member}")
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, target.open("wb") as dst:
                shutil.copyfileobj(src, dst)
            extracted.append(str(target))
    return extracted


def sync_onebot_config(
    store: AppStore,
    *,
    port: int,
    access_token: str = "",
    engine: str = "builtin",
    webui_port: int = DEFAULT_WEBUI_PORT,
) -> dict[str, Any]:
    """将本地 OneBot 服务配置同步写入 AppStore（供群消息打卡自动直连）。"""
    cfg = store.load_config()
    cfg["onebot_http_url"] = f"http://127.0.0.1:{int(port)}"
    cfg["onebot_access_token"] = str(access_token or "").strip()
    cfg["onebot_local_engine"] = str(engine or "builtin").strip().lower()
    cfg["onebot_local_port"] = int(port)
    cfg["onebot_local_webui_port"] = int(webui_port)
    return store.save_config(cfg)


# ------------------------------------------------------- Built-in OB11 Bridge
def render_builtin_webui_html(*, port: int, auth_required: bool) -> str:
    """生成内置零下载 OneBot v11 轻量控制台页面（纯离线单文件 HTML，绝不含任何明文 Token）。"""
    auth_block = (
        '<div class="card"><label>Access Token（已启用鉴权）：</label>'
        '<input id="obToken" type="password" placeholder="输入鉴权 Token 后点击刷新" style="width:260px;margin-right:8px;" />'
        '<button onclick="refreshAll(true)">校验并刷新</button></div>'
        if auth_required
        else ""
    )
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>QQDailyTool-OneBot 内置控制台</title>
<style>
  body{{font-family:"Microsoft YaHei UI",system-ui,-apple-system,sans-serif;background:#f1f5f9;color:#0f172a;margin:0;padding:24px;}}
  .wrap{{max-width:860px;margin:0 auto;}}
  .header{{background:#0f172a;color:#f8fafc;padding:18px 22px;border-radius:12px;margin-bottom:16px;display:flex;justify-content:space-between;align-items:center;}}
  .badge{{background:#16a34a;color:#fff;padding:4px 10px;border-radius:999px;font-size:12px;font-weight:bold;}}
  .card{{background:#fff;border:1px solid #e2e8f0;border-radius:10px;padding:16px 18px;margin-bottom:14px;}}
  h3{{margin:0 0 10px 0;font-size:15px;}}
  button{{background:#2563eb;color:#fff;border:none;border-radius:6px;padding:7px 14px;cursor:pointer;font-size:13px;}}
  button.sec{{background:#e2e8f0;color:#0f172a;}}
  input,textarea{{border:1px solid #cbd5e1;border-radius:6px;padding:6px 10px;font-size:13px;}}
  table{{width:100%;border-collapse:collapse;margin-top:10px;font-size:13px;}}
  th,td{{text-align:left;padding:8px;border-bottom:1px solid #e2e8f0;}}
  .muted{{color:#64748b;font-size:12px;}}
  .ok{{color:#16a34a;font-weight:bold;}} .err{{color:#dc2626;font-weight:bold;}}
</style>
</head>
<body>
<div class="wrap">
  <div class="header">
    <div>
      <div style="font-size:18px;font-weight:bold;">QQDailyTool-OneBot 内置控制台</div>
      <div style="font-size:12px;color:#94a3b8;margin-top:4px;">OneBot v11 HTTP 地址：http://127.0.0.1:{int(port)}</div>
    </div>
    <span class="badge" id="statusBadge">检测中...</span>
  </div>
  {auth_block}
  <div class="card">
    <h3>当前 QQ 登录与服务信息</h3>
    <div id="acctInfo" class="muted">正在读取状态...</div>
    <div style="margin-top:10px;">
      <button onclick="refreshAll(true)">刷新 QQ 登录状态</button>
      <button class="sec" onclick="loadGroups()" style="margin-left:8px;">获取 QQ 群列表</button>
    </div>
  </div>
  <div class="card">
    <h3>快速测试发送群消息（POST /send_group_msg）</h3>
    <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
      <input id="gidInput" placeholder="群号" style="width:150px;" />
      <input id="msgInput" value="每日打卡" placeholder="消息内容" style="flex:1;min-width:200px;" />
      <button onclick="sendTestMsg()">发送测试</button>
    </div>
    <div id="sendResult" class="muted" style="margin-top:8px;"></div>
  </div>
  <div class="card">
    <h3>QQ 群列表</h3>
    <div id="groupHint" class="muted">点击上方「获取 QQ 群列表」加载当前账号加入的群。</div>
    <table id="groupTable" style="display:none;">
      <thead><tr><th>群号</th><th>群名称</th><th>操作</th></tr></thead>
      <tbody></tbody>
    </table>
  </div>
</div>
<script>
function authHeaders(){{
  var el=document.getElementById('obToken');
  var h={{}};
  if(el && el.value.trim()) h['Authorization']='Bearer '+el.value.trim();
  return h;
}}
async function callApi(path, opts){{
  opts=opts||{{}};
  opts.headers=Object.assign({{'Content-Type':'application/json'}}, authHeaders(), opts.headers||{{}});
  var r=await fetch(path, opts);
  return await r.json();
}}
async function refreshAll(forceRefresh){{
  var badge=document.getElementById('statusBadge');
  var box=document.getElementById('acctInfo');
  try{{
    var st=await callApi('/get_status');
    var ver=await callApi('/get_version_info');
    var lg=await callApi('/get_login_info'+(forceRefresh?'?refresh=1':''));
    var app=(ver.data&&ver.data.app_name)||'QQDailyTool-OneBot';
    if(lg.retcode===0 && lg.data){{
      badge.textContent='在线'; badge.style.background='#16a34a';
      box.innerHTML='<span class="ok">已连接</span> | 引擎：'+app+' | QQ：<b>'+lg.data.nickname+'</b> ('+lg.data.user_id+')';
    }}else{{
      badge.textContent='待登录 QQ'; badge.style.background='#d97706';
      box.innerHTML='<span class="err">未检测到已登录 QQ</span>（请先在电脑上登录 QQ，再点击刷新）'+(lg.wording?' - '+lg.wording:'');
    }}
  }}catch(e){{
    badge.textContent='连接异常'; badge.style.background='#dc2626';
    box.textContent='读取失败：'+e;
  }}
}}
async function loadGroups(){{
  var hint=document.getElementById('groupHint');
  var tbl=document.getElementById('groupTable');
  var tbody=tbl.querySelector('tbody');
  hint.textContent='正在获取群列表...';
  try{{
    var res=await callApi('/get_group_list');
    if(res.retcode!==0 || !Array.isArray(res.data)){{
      hint.innerHTML='<span class="err">获取失败：</span>'+(res.wording||'请先登录本机 QQ');
      tbl.style.display='none';
      return;
    }}
    tbody.innerHTML='';
    res.data.forEach(function(g){{
      var tr=document.createElement('tr');
      tr.innerHTML='<td>'+g.group_id+'</td><td>'+g.group_name+'</td><td><button class="sec" onclick="document.getElementById(\\'gidInput\\').value=\\''+g.group_id+'\\'">填入测试框</button></td>';
      tbody.appendChild(tr);
    }});
    tbl.style.display=res.data.length?'table':'none';
    hint.textContent='共获取到 '+res.data.length+' 个 QQ 群。';
  }}catch(e){{
    hint.textContent='请求异常：'+e;
  }}
}}
async function sendTestMsg(){{
  var gid=document.getElementById('gidInput').value.trim();
  var msg=document.getElementById('msgInput').value.trim();
  var out=document.getElementById('sendResult');
  if(!gid||!msg){{ out.textContent='请先填写群号与消息内容'; return; }}
  out.textContent='正在发送...';
  try{{
    var res=await callApi('/send_group_msg', {{method:'POST', body:JSON.stringify({{group_id:Number(gid), message:msg}})}});
    out.innerHTML=(res.retcode===0)?'<span class="ok">发送成功 (message_id='+res.data.message_id+')</span>':'<span class="err">发送失败：</span>'+(res.wording||res.retcode);
  }}catch(e){{
    out.textContent='发送异常：'+e;
  }}
}}
refreshAll(false);
</script>
</body>
</html>"""


class _SilentThreadingHTTPServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class LocalOneBotBridgeServer:
    """零下载、本机开箱即用的 OneBot v11 HTTP 服务。

    将本地 QQ 客户端快速登录账号/群列表查表与 Windows QQ 发送通道封装为标准
    OneBot v11 HTTP 端点，支持 ``port=0`` 动态端口以便单元测试无冲突运行。
    """

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = DEFAULT_ONEBOT_PORT,
        access_token: str = "",
        preferred_uin: str = "",
        account_provider: Optional[Callable[[], list[dict[str, Any]]]] = None,
        group_list_provider: Optional[Callable[[str], list[dict[str, Any]]]] = None,
        friend_list_provider: Optional[Callable[[str], list[dict[str, Any]]]] = None,
        group_sender: Optional[Callable[[str, str], dict[str, Any]]] = None,
        cache_ttl: Optional[float] = None,
        warm_cache: bool = False,
        log_fn: Optional[Callable[[str], None]] = None,
    ):
        self.host = str(host or "127.0.0.1").strip() or "127.0.0.1"
        self._requested_port = int(port)
        self.port = int(port)
        self.access_token = str(access_token or "").strip()
        self.preferred_uin = str(preferred_uin or "").strip()
        self._using_default_account_provider = account_provider is None
        self._account_provider = account_provider or self._default_account_provider
        self._group_list_provider = group_list_provider or self._default_group_list_provider
        self._friend_list_provider = friend_list_provider
        self._group_sender = group_sender or self._default_group_sender
        self._cache_ttl = (60.0 if account_provider is None else 0.0) if cache_ttl is None else float(cache_ttl)
        self._warm_cache = bool(warm_cache)
        self._account_cache: list[dict[str, Any]] = []
        self._account_cache_ts: float = 0.0
        self._cache_lock = threading.Lock()
        self._log_fn = log_fn
        self._msg_seq = 1000
        self._seq_lock = threading.Lock()
        self._httpd: Optional[_SilentThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def is_running(self) -> bool:
        return self._httpd is not None and self._thread is not None and self._thread.is_alive()

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def set_preferred_uin(self, uin: str, nickname: str = "") -> None:
        """动态更新默认绑定的本机 QQ 号（无需重启 HTTP 服务）。"""
        uin_clean = str(uin or "").strip()
        self.preferred_uin = uin_clean
        if uin_clean:
            nick_clean = str(nickname or "").strip()
            with self._cache_lock:
                found = any(str(a.get("uin") or "").strip() == uin_clean for a in self._account_cache)
                if not found:
                    self._account_cache.insert(0, {"uin": uin_clean, "nickname": nick_clean or uin_clean})
                    self._account_cache_ts = time.monotonic()

    def set_accounts_cache(self, accounts: list[dict[str, Any]]) -> None:
        """直接注入已扫描到的本机 QQ 账号列表缓存，避免 /get_login_info 重复扫描超时。"""
        with self._cache_lock:
            self._account_cache = [dict(a) for a in (accounts or []) if isinstance(a, dict) and a.get("uin")]
            self._account_cache_ts = time.monotonic()

    def _warm_accounts_bg(self) -> None:
        def _work() -> None:
            try:
                accs = self._account_provider() or []
                if accs:
                    self.set_accounts_cache(accs)
            except Exception:
                pass

        threading.Thread(target=_work, daemon=True, name="qqdaily-onebot-warmup").start()

    def _log(self, msg: str) -> None:
        if self._log_fn is not None:
            self._log_fn(sanitize_onebot_error(msg))

    def _next_message_id(self) -> int:
        with self._seq_lock:
            self._msg_seq += 1
            return self._msg_seq

    @staticmethod
    def _default_account_provider() -> list[dict[str, Any]]:
        return QuickLogin().scan_accounts()

    @staticmethod
    def _default_group_list_provider(uin: str) -> list[dict[str, Any]]:
        res = fetch_group_list(str(uin), quick_login_cls=QuickLogin)
        return list(res.get("groups") or [])

    @staticmethod
    def _default_group_sender(group_id: str, message: str) -> dict[str, Any]:
        return WindowsQQAutomator().send_group_message(str(group_id), str(message))

    def _pick_account(self, *, refresh: bool = False) -> Optional[dict[str, Any]]:
        now = time.monotonic()
        if not refresh and self._cache_ttl > 0:
            with self._cache_lock:
                if self._account_cache and (now - self._account_cache_ts) < self._cache_ttl:
                    accounts = list(self._account_cache)
                else:
                    accounts = []
        else:
            accounts = []

        if not accounts:
            accounts = self._account_provider() or []
            if self._cache_ttl > 0 and accounts:
                self.set_accounts_cache(accounts)

        if not accounts:
            return None
        if self.preferred_uin:
            for acc in accounts:
                if str(acc.get("uin") or "").strip() == self.preferred_uin:
                    return acc
        return accounts[0]

    def _check_auth(self, headers: Any, query_params: dict[str, list[str]]) -> bool:
        expected = self.access_token
        if not expected:
            return True
        auth_header = str(headers.get("Authorization") or "").strip()
        if auth_header.lower().startswith("bearer "):
            cand = auth_header[7:].strip()
            if hmac.compare_digest(cand, expected):
                return True
        q_tokens = query_params.get("access_token") or []
        if q_tokens and hmac.compare_digest(str(q_tokens[0]).strip(), expected):
            return True
        return False

    def _handle_action(self, action: str, params: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if action == "get_status":
            return 200, {
                "status": "ok",
                "retcode": 0,
                "data": {"online": True, "good": True, "engine": "qqdaily-builtin"},
            }

        if action == "get_version_info":
            return 200, {
                "status": "ok",
                "retcode": 0,
                "data": {
                    "app_name": "QQDailyTool-OneBot",
                    "app_version": __version__,
                    "protocol_version": "v11",
                },
            }

        if action == "get_login_info":
            refresh_flag = str(params.get("refresh") or "").strip().lower() in ("1", "true", "yes")
            try:
                acc = self._pick_account(refresh=refresh_flag)
            except Exception as exc:
                return 200, {"status": "failed", "retcode": 1404, "wording": sanitize_onebot_error(exc)}
            if not acc:
                return 200, {"status": "failed", "retcode": 1404, "wording": "未检测到本机已登录 QQ"}
            uin_str = str(acc.get("uin") or "").strip()
            try:
                uid_val: int | str = int(uin_str)
            except ValueError:
                uid_val = uin_str
            return 200, {
                "status": "ok",
                "retcode": 0,
                "data": {"user_id": uid_val, "nickname": str(acc.get("nickname") or uin_str)},
            }

        if action == "get_group_list":
            try:
                acc = self._pick_account()
                target_uin = str((acc or {}).get("uin") or self.preferred_uin or "").strip()
                if not target_uin:
                    return 200, {"status": "failed", "retcode": 1404, "wording": "未检测到可用 QQ 账号"}
                groups = self._group_list_provider(target_uin)
                formatted: list[dict[str, Any]] = []
                for g in groups:
                    gc = str(g.get("gc") or g.get("group_id") or "").strip()
                    if not gc:
                        continue
                    try:
                        gid_int: int | str = int(gc)
                    except ValueError:
                        gid_int = gc
                    formatted.append(
                        {
                            "group_id": gid_int,
                            "group_name": str(g.get("gn") or g.get("group_name") or gc),
                            "member_count": int(g.get("member_count") or 0),
                            "max_member_count": int(g.get("max_member_count") or 0),
                        }
                    )
                return 200, {"status": "ok", "retcode": 0, "data": formatted}
            except Exception as exc:
                return 200, {"status": "failed", "retcode": 1400, "wording": sanitize_onebot_error(exc)}

        if action == "get_friend_list":
            try:
                acc = self._pick_account()
                target_uin = str((acc or {}).get("uin") or self.preferred_uin or "").strip()
                if self._friend_list_provider is not None:
                    raw_friends = self._friend_list_provider(target_uin) or []
                else:
                    raw_friends = []
                formatted_f: list[dict[str, Any]] = []
                for f in raw_friends:
                    if not isinstance(f, dict):
                        continue
                    uid = str(f.get("user_id") or f.get("uin") or "").strip()
                    if not uid:
                        continue
                    try:
                        uid_val2: int | str = int(uid)
                    except ValueError:
                        uid_val2 = uid
                    formatted_f.append(
                        {
                            "user_id": uid_val2,
                            "nickname": str(f.get("nickname") or f.get("nick") or uid),
                            "remark": str(f.get("remark") or ""),
                        }
                    )
                return 200, {"status": "ok", "retcode": 0, "data": formatted_f}
            except Exception as exc:
                return 200, {"status": "failed", "retcode": 1400, "wording": sanitize_onebot_error(exc)}

        if action == "send_group_msg":
            raw_gid = str(params.get("group_id") or "").strip()
            if not raw_gid.isdigit():
                return 200, {"status": "failed", "retcode": 1400, "wording": f"非法 QQ 群号: {raw_gid!r}"}
            msg_text = normalize_onebot_message(params.get("message"))
            if not msg_text:
                return 200, {"status": "failed", "retcode": 1400, "wording": "待发送群消息不能为空"}
            try:
                res = self._group_sender(raw_gid, msg_text)
                if isinstance(res, dict) and res.get("sent") is False:
                    raise DesktopQQError(str(res.get("message") or "桌面发送未完成"))
                msg_id = (res or {}).get("message_id") if isinstance(res, dict) else None
                if msg_id is None:
                    msg_id = self._next_message_id()
                self._log(f"[OneBot] 已转发群消息至 {raw_gid} (message_id={msg_id})")
                return 200, {
                    "status": "ok",
                    "retcode": 0,
                    "data": {"message_id": msg_id},
                }
            except Exception as exc:
                err_txt = sanitize_onebot_error(exc)
                self._log(f"[OneBot] 发送群 {raw_gid} 失败: {err_txt}")
                return 200, {"status": "failed", "retcode": 1400, "wording": err_txt}

        return 404, {"status": "failed", "retcode": 1404, "wording": f"Unsupported OneBot action: {action}"}

    def start(self) -> int:
        if self.is_running:
            return self.port

        bridge = self

        class _OneBotHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_json(self, code: int, payload: dict[str, Any]) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)

            def _send_html(self, code: int, html: str) -> None:
                raw = html.encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)

            def _dispatch(self, body_bytes: bytes = b"") -> None:
                parsed = urlparse(self.path)
                if not body_bytes and parsed.path in ("", "/", "/webui", "/webui/"):
                    self._send_html(
                        200,
                        render_builtin_webui_html(
                            port=bridge.port,
                            auth_required=bool(bridge.access_token),
                        ),
                    )
                    return

                action = parsed.path.strip("/")
                query = parse_qs(parsed.query, keep_blank_values=True)
                if not bridge._check_auth(self.headers, query):
                    self._send_json(401, {"status": "failed", "retcode": 1401, "wording": "Invalid access token"})
                    return

                params: dict[str, Any] = {k: v[0] if len(v) == 1 else v for k, v in query.items()}
                if body_bytes:
                    ctype = str(self.headers.get("Content-Type") or "").lower()
                    if "application/x-www-form-urlencoded" in ctype:
                        form = parse_qs(body_bytes.decode("utf-8", errors="replace"), keep_blank_values=True)
                        for k, v in form.items():
                            params[k] = v[0] if len(v) == 1 else v
                    else:
                        try:
                            parsed_body = json.loads(body_bytes.decode("utf-8"))
                            if isinstance(parsed_body, dict):
                                params.update(parsed_body)
                        except ValueError:
                            self._send_json(400, {"status": "failed", "retcode": 1400, "wording": "Invalid JSON body"})
                            return

                code, payload = bridge._handle_action(action, params)
                self._send_json(code, payload)

            def do_GET(self) -> None:  # noqa: N802
                self._dispatch()

            def do_POST(self) -> None:  # noqa: N802
                try:
                    length = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    length = 0
                raw = self.rfile.read(max(0, min(length, 2 * 1024 * 1024))) if length > 0 else b""
                self._dispatch(raw)

        self._httpd = _SilentThreadingHTTPServer((self.host, self._requested_port), _OneBotHandler)
        self.port = int(self._httpd.server_address[1])
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.2},
            daemon=True,
            name=f"qqdaily-onebot-{self.port}",
        )
        self._thread.start()
        if self._warm_cache and self._using_default_account_provider:
            self._warm_accounts_bg()
        return self.port

    def stop(self) -> None:
        httpd = self._httpd
        thread = self._thread
        self._httpd = None
        self._thread = None
        if httpd is not None:
            try:
                httpd.shutdown()
            except Exception:
                pass
            try:
                httpd.server_close()
            except Exception:
                pass
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)


# --------------------------------------------------- External OneBot Builders
def _download_file(
    url: str,
    dest_path: Path,
    *,
    http_get: Optional[Callable[..., Any]] = None,
    timeout: float = 60.0,
) -> Path:
    getter = http_get or requests.get
    resp = getter(url, stream=True, allow_redirects=True, timeout=timeout)
    status = getattr(resp, "status_code", None)
    if status != 200:
        raise RuntimeError(f"下载 OneBot 运行包失败 (HTTP {status}): {url}")
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    with dest_path.open("wb") as fp:
        iter_fn = getattr(resp, "iter_content", None)
        if callable(iter_fn):
            for chunk in iter_fn(chunk_size=65536):
                if chunk:
                    fp.write(chunk)
        else:
            fp.write(getattr(resp, "content", b""))
    return dest_path


def resolve_llbot_download_url(
    *,
    http_head: Optional[Callable[..., Any]] = None,
    timeout: float = 10.0,
) -> tuple[str, str]:
    """解析 LuckyLilliaBot 最新 Release tag 与 Win-x64 CLI 下载直链（不消耗 GitHub API 配额）。"""
    header = http_head or requests.head
    resp = header(LLBOT_RELEASE_LATEST_URL, allow_redirects=True, timeout=timeout)
    final_url = str(getattr(resp, "url", "") or "").rstrip("/")
    tag = final_url.split("/")[-1] if "/releases/tag/" in final_url else ""
    if not tag:
        raise RuntimeError(f"无法解析 LuckyLilliaBot 最新版本号（HTTP {getattr(resp, 'status_code', '?')}）")
    asset_url = f"https://github.com/LuckyLilliaDev/LuckyLilliaBot/releases/download/{tag}/{LLBOT_CLI_ASSET_NAME}"
    return tag, asset_url


def _find_first_exe(root_dir: Path, preferred_names: tuple[str, ...]) -> Optional[Path]:
    for name in preferred_names:
        cand = root_dir / name
        if cand.exists():
            return cand
    for path in sorted(root_dir.rglob("*.exe")):
        return path
    return None


def _write_batch_file(path: Path, lines: list[str]) -> None:
    content = "\r\n".join(lines) + "\r\n"
    path.write_bytes(content.encode("utf-8"))


def setup_llbot(
    *,
    install_dir: Optional[str | Path] = None,
    port: int = DEFAULT_ONEBOT_PORT,
    webui_port: int = DEFAULT_WEBUI_PORT,
    access_token: str = "",
    webui_token: str = "",
    auth_token: str = "",
    download_url: Optional[str] = None,
    force_download: bool = False,
    http_get: Optional[Callable[..., Any]] = None,
    http_head: Optional[Callable[..., Any]] = None,
    log_fn: Optional[Callable[[str], None]] = None,
) -> dict[str, Any]:
    """一键下载/构建 LuckyLilliaBot (LLOneBot CLI) 并写入 OneBot v11 HTTP 预设配置。"""
    target_dir = Path(install_dir).expanduser().resolve() if install_dir else (get_onebot_home() / "llbot")
    target_dir.mkdir(parents=True, exist_ok=True)
    log = log_fn or (lambda _m: None)

    exe_path = _find_first_exe(target_dir, ("LuckyLillia.exe", "LuckyLillia-CLI-win-x64.exe"))
    version_tag = "local"
    if exe_path is None or force_download:
        if download_url:
            dl_url = download_url
        else:
            version_tag, dl_url = resolve_llbot_download_url(http_head=http_head)
        archive_path = target_dir / LLBOT_CLI_ASSET_NAME
        log(f"正在下载 LuckyLilliaBot ({version_tag}) 至 {target_dir} ...")
        _download_file(dl_url, archive_path, http_get=http_get)
        log("正在安全解压 LuckyLilliaBot 安装包...")
        safe_extract_zip(archive_path, target_dir)
        exe_path = _find_first_exe(target_dir, ("LuckyLillia.exe", "LuckyLillia-CLI-win-x64.exe"))
        if exe_path is None:
            raise RuntimeError(f"解压完成但未在 {target_dir} 找到 LuckyLillia 可执行文件")

    tok = str(access_token or "").strip()
    ui_tok = str(webui_token or "").strip() or generate_access_token(16)
    ll_auth = str(auth_token or "").strip()

    data_dir = target_dir / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    webui_token_file = data_dir / "webui_token.txt"
    if str(webui_token or "").strip() or not webui_token_file.exists():
        webui_token_file.write_text(ui_tok, encoding="utf-8")
    else:
        ui_tok = webui_token_file.read_text(encoding="utf-8").strip() or ui_tok

    auth_token_file = data_dir / "auth_token.txt"
    if ll_auth:
        auth_token_file.write_text(ll_auth, encoding="utf-8")

    cfg_file = data_dir / "default_config.json"
    default_cfg = {
        "webui": {"enable": True, "host": "127.0.0.1", "port": int(webui_port)},
        "satori": {"enable": False, "host": "127.0.0.1", "port": 5600, "token": ""},
        "ob11": {
            "enable": True,
            "connect": [
                {
                    "type": "http",
                    "name": "qqdaily-http",
                    "enable": True,
                    "host": "127.0.0.1",
                    "port": int(port),
                    "token": tok,
                    "reportSelfMessage": False,
                    "reportOfflineMessage": False,
                    "messageFormat": "array",
                    "debug": False,
                }
            ],
        },
    }
    cfg_file.write_text(json.dumps(default_cfg, ensure_ascii=False, indent=2), encoding="utf-8")

    start_bat = target_dir / "start_llbot.bat"
    _write_batch_file(
        start_bat,
        [
            "@echo off",
            "setlocal EnableExtensions",
            "chcp 65001 >nul",
            'cd /d "%~dp0"',
            'set "LLBOT_WEBUI_HOST=127.0.0.1"',
            f'set "LLBOT_WEBUI_PORT={int(webui_port)}"',
            'set "ONEBOT_HTTP_HOST=127.0.0.1"',
            f'set "ONEBOT_HTTP_PORT={int(port)}"',
            f'set "ONEBOT_HTTP_TOKEN={tok}"',
            f'echo [QQDailyTool] WebUI 地址: http://127.0.0.1:{int(webui_port)}',
            f'echo [QQDailyTool] OneBot HTTP 地址: http://127.0.0.1:{int(port)}',
            f'"{exe_path}" --headless --webui-port {int(webui_port)} --plugin @luckylillia-dev/plugin-onebot11 %*',
            "pause",
        ],
    )
    log(f"LuckyLilliaBot 就绪：{target_dir}")
    return {
        "engine": "llbot",
        "version": version_tag,
        "install_dir": str(target_dir),
        "exe_path": str(exe_path),
        "config_path": str(cfg_file),
        "start_script": str(start_bat),
        "url": f"http://127.0.0.1:{int(port)}",
        "webui_url": f"http://127.0.0.1:{int(webui_port)}",
        "has_auth_token": auth_token_file.exists() and bool(auth_token_file.read_text(encoding="utf-8").strip()),
    }


def setup_lagrange(
    *,
    install_dir: Optional[str | Path] = None,
    port: int = DEFAULT_ONEBOT_PORT,
    access_token: str = "",
    sign_server_url: str = "",
    download_url: Optional[str] = None,
    force_download: bool = False,
    http_get: Optional[Callable[..., Any]] = None,
    log_fn: Optional[Callable[[str], None]] = None,
) -> dict[str, Any]:
    """一键下载/构建 Lagrange.OneBot（自包含包）并预写 HTTP 服务端配置。"""
    target_dir = Path(install_dir).expanduser().resolve() if install_dir else (get_onebot_home() / "lagrange")
    target_dir.mkdir(parents=True, exist_ok=True)
    log = log_fn or (lambda _m: None)

    exe_path = _find_first_exe(target_dir, ("Lagrange.OneBot.exe",))
    if exe_path is None or force_download:
        dl_url = download_url or LAGRANGE_NIGHTLY_ASSET_URL
        archive_path = target_dir / "Lagrange.OneBot_win-x64.zip"
        log(f"正在下载 Lagrange.OneBot 至 {target_dir} ...")
        _download_file(dl_url, archive_path, http_get=http_get)
        log("正在安全解压 Lagrange.OneBot 安装包...")
        safe_extract_zip(archive_path, target_dir)
        exe_path = _find_first_exe(target_dir, ("Lagrange.OneBot.exe",))
        if exe_path is None:
            raise RuntimeError(f"解压完成但未在 {target_dir} 找到 Lagrange.OneBot.exe")

    tok = str(access_token or "").strip()
    sign_url = str(sign_server_url or "").strip()
    app_cfg = {
        "Logging": {
            "LogLevel": {
                "Default": "Information",
                "Microsoft": "Warning",
                "Microsoft.Hosting.Lifetime": "Information",
            }
        },
        "SignServerUrl": sign_url,
        "SignProxyUrl": "",
        "MusicSignServerUrl": "",
        "Account": {
            "Uin": 0,
            "Protocol": "Linux",
            "AutoReconnect": True,
            "GetOptimumServer": True,
        },
        "Message": {"IgnoreSelf": True, "StringPost": False},
        "QrCode": {"ConsoleCompatibilityMode": False},
        "Implementations": [
            {
                "Type": "Http",
                "Host": "127.0.0.1",
                "Port": int(port),
                "AccessToken": tok,
            }
        ],
    }
    cfg_dir = exe_path.parent
    cfg_file = cfg_dir / "appsettings.json"
    cfg_file.write_text(json.dumps(app_cfg, ensure_ascii=False, indent=2), encoding="utf-8")

    start_bat = target_dir / "start_lagrange.bat"
    _write_batch_file(
        start_bat,
        [
            "@echo off",
            "setlocal EnableExtensions",
            "chcp 65001 >nul",
            f'cd /d "{cfg_dir}"',
            f'echo [QQDailyTool] Lagrange OneBot HTTP 地址: http://127.0.0.1:{int(port)}',
            f'"{exe_path}" %*',
            "pause",
        ],
    )
    log(f"Lagrange.OneBot 就绪：{target_dir}")
    return {
        "engine": "lagrange",
        "version": "nightly",
        "install_dir": str(target_dir),
        "exe_path": str(exe_path),
        "config_path": str(cfg_file),
        "start_script": str(start_bat),
        "url": f"http://127.0.0.1:{int(port)}",
        "has_sign_server": bool(sign_url),
    }


def _find_napcat_entry(root_dir: Path) -> Optional[Path]:
    """定位 NapCat 启动脚本或可执行程序（支持压缩包内一层子目录）。"""
    candidates = ("launcher-user.bat", "launcher.bat", "napcat.bat", "NapCatWinBootMain.exe")
    search_roots = [root_dir]
    if root_dir.exists():
        search_roots.extend(p for p in sorted(root_dir.iterdir()) if p.is_dir())
    for base in search_roots:
        for name in candidates:
            cand = base / name
            if cand.exists():
                return cand
    return None


def _napcat_base_dir(root_dir: Path) -> Path:
    entry = _find_napcat_entry(root_dir)
    return entry.parent if entry is not None else root_dir


def _napcat_config_dir(root_dir: Path) -> Path:
    """定位 NapCat 真实配置目录（Windows Node 包为 <base>/napcat/config）。"""
    base_dir = _napcat_base_dir(root_dir)
    nested_napcat = base_dir / "napcat"
    if (
        (nested_napcat / "config").is_dir()
        or (nested_napcat / "napcat.mjs").exists()
        or nested_napcat.is_dir()
    ):
        return nested_napcat / "config"
    return base_dir / "config"


def _upsert_napcat_http_server(
    cfg_data: Any,
    *,
    port: int,
    token: str,
) -> dict[str, Any]:
    """合并写入 NapCat `onebot11*.json` 的 `network.httpServers`，保留其余字段与用户自定义连接。"""
    base: dict[str, Any] = dict(cfg_data) if isinstance(cfg_data, dict) else {}
    net_raw = base.get("network")
    net: dict[str, Any] = dict(net_raw) if isinstance(net_raw, dict) else {}
    raw_servers = net.get("httpServers")
    kept: list[dict[str, Any]] = []
    if isinstance(raw_servers, list):
        for item in raw_servers:
            if not isinstance(item, dict):
                continue
            item_name = str(item.get("name") or "").strip()
            item_host = str(item.get("host") or "127.0.0.1").strip() or "127.0.0.1"
            try:
                item_port = int(item.get("port") or 0)
            except (TypeError, ValueError):
                item_port = 0
            if item_name == "qqdaily-http" or (
                item_host in ("127.0.0.1", "0.0.0.0") and item_port == int(port)
            ):
                continue
            kept.append(item)
    kept.append(
        {
            "name": "qqdaily-http",
            "enable": True,
            "host": "127.0.0.1",
            "port": int(port),
            "enableCors": True,
            "enableWebsocket": False,
            "messagePostFormat": "array",
            "token": str(token or ""),
            "debug": False,
        }
    )
    net["httpServers"] = kept
    for k in ("httpSseServers", "httpClients", "websocketServers", "websocketClients", "plugins"):
        if not isinstance(net.get(k), list):
            net[k] = []
    base["network"] = net
    base.setdefault("musicSignUrl", "")
    base.setdefault("enableLocalFile2Url", False)
    base.setdefault("parseMultMsg", False)
    return base


def setup_napcat(
    *,
    install_dir: Optional[str | Path] = None,
    port: int = DEFAULT_ONEBOT_PORT,
    webui_port: int = DEFAULT_NAPCAT_WEBUI_PORT,
    access_token: str = "",
    webui_token: str = "",
    download_url: Optional[str] = None,
    force_download: bool = False,
    import_dir: Optional[str | Path] = None,
    http_get: Optional[Callable[..., Any]] = None,
    log_fn: Optional[Callable[[str], None]] = None,
) -> dict[str, Any]:
    """一键构建或导入本机 NapCatQQ (v4.18.42 Windows Node 版)，并预写 onebot11.json 与 webui.json。"""
    log = log_fn or (lambda _m: None)
    if import_dir is not None and str(import_dir).strip():
        target_dir = Path(import_dir).expanduser().resolve()
        if not target_dir.exists():
            raise FileNotFoundError(f"指定的 NapCat 目录不存在: {target_dir}")
        entry = _find_napcat_entry(target_dir)
        if entry is None:
            raise FileNotFoundError(
                f"未在目录 {target_dir} 中找到 NapCat 启动文件 (launcher.bat / napcat.bat / NapCatWinBootMain.exe)"
            )
    else:
        target_dir = (
            Path(install_dir).expanduser().resolve()
            if install_dir
            else (get_onebot_home() / "napcat")
        )
        target_dir.mkdir(parents=True, exist_ok=True)
        entry = _find_napcat_entry(target_dir)
        if entry is None or force_download:
            dl_url = download_url or NAPCAT_WIN_NODE_URL
            archive_path = target_dir / "NapCat.Shell.Windows.Node.zip"
            log(f"正在下载 NapCatQQ ({NAPCAT_ARCHIVE_VERSION}) 至 {target_dir} ...")
            _download_file(dl_url, archive_path, http_get=http_get, timeout=180.0)
            log("正在安全解压 NapCatQQ 运行包...")
            safe_extract_zip(archive_path, target_dir)
            entry = _find_napcat_entry(target_dir)
            if entry is None:
                raise RuntimeError(f"解压完成但未在 {target_dir} 找到 NapCat 启动入口")

    entry_dir = entry.parent
    cfg_dir = _napcat_config_dir(target_dir)
    cfg_dir.mkdir(parents=True, exist_ok=True)

    tok = str(access_token or "").strip()
    ui_cfg_path = cfg_dir / "webui.json"
    existing_ui: dict[str, Any] = {}
    if ui_cfg_path.exists():
        try:
            loaded_ui = json.loads(ui_cfg_path.read_text(encoding="utf-8"))
            if isinstance(loaded_ui, dict):
                existing_ui = loaded_ui
        except Exception:
            existing_ui = {}
    existing_ui_tok = str(existing_ui.get("token") or "").strip()
    ui_tok = str(webui_token or "").strip() or existing_ui_tok or "napcat"
    ui_cfg = {
        **existing_ui,
        "host": str(existing_ui.get("host") or "127.0.0.1"),
        "port": int(webui_port),
        "token": ui_tok,
        "loginRate": int(existing_ui.get("loginRate") or 10),
        "autoLoginAccount": str(existing_ui.get("autoLoginAccount") or ""),
        "disableWebUI": False,
        "accessControlMode": str(existing_ui.get("accessControlMode") or "none"),
    }
    ui_cfg_path.write_text(json.dumps(ui_cfg, ensure_ascii=False, indent=2), encoding="utf-8")

    ob_cfg_path = cfg_dir / "onebot11.json"
    existing_ob: Any = {}
    if ob_cfg_path.exists():
        try:
            existing_ob = json.loads(ob_cfg_path.read_text(encoding="utf-8"))
        except Exception:
            existing_ob = {}
    ob_cfg = _upsert_napcat_http_server(existing_ob, port=int(port), token=tok)
    ob_cfg_path.write_text(json.dumps(ob_cfg, ensure_ascii=False, indent=2), encoding="utf-8")

    # 关键修复：NapCat 首次扫码登录后会生成按 QQ 号命名的 onebot11_<uin>.json（httpServers 默认为空），
    # 并优先读取该文件。此处同步为所有已登录账号配置启用 qqdaily-http 服务端，防止 3000 端口未监听。
    patched_files: list[str] = []
    for uin_ob_path in sorted(cfg_dir.glob("onebot11_*.json")):
        try:
            uin_ob_raw = json.loads(uin_ob_path.read_text(encoding="utf-8"))
        except Exception:
            uin_ob_raw = {}
        updated_uin_ob = _upsert_napcat_http_server(uin_ob_raw, port=int(port), token=tok)
        uin_ob_path.write_text(json.dumps(updated_uin_ob, ensure_ascii=False, indent=2), encoding="utf-8")
        patched_files.append(str(uin_ob_path))

    start_bat = target_dir / "start_napcat.bat"
    if entry.suffix.lower() == ".bat":
        launch_line = f'call "{entry}" %*'
    else:
        launch_line = f'"{entry}" %*'
    _write_batch_file(
        start_bat,
        [
            "@echo off",
            "setlocal EnableExtensions",
            "chcp 65001 >nul",
            f'cd /d "{entry_dir}"',
            f'echo [QQDailyTool] NapCat WebUI 地址: http://127.0.0.1:{int(webui_port)}',
            f'echo [QQDailyTool] WebUI Token 请查看: {ui_cfg_path}',
            f'echo [QQDailyTool] OneBot 11 HTTP 地址: http://127.0.0.1:{int(port)}',
            launch_line,
            "pause",
        ],
    )
    log(f"NapCatQQ 就绪：{target_dir}")
    return {
        "engine": "napcat",
        "version": NAPCAT_ARCHIVE_VERSION,
        "install_dir": str(target_dir),
        "entry_path": str(entry),
        "config_path": str(ob_cfg_path),
        "webui_config_path": str(ui_cfg_path),
        "patched_account_configs": patched_files,
        "start_script": str(start_bat),
        "url": f"http://127.0.0.1:{int(port)}",
        "webui_url": f"http://127.0.0.1:{int(webui_port)}",
    }


def read_napcat_webui_port(install_dir: Optional[str | Path] = None) -> int:
    """读取本机 NapCat 的 WebUI 监听端口（默认 6099）。"""
    target_dir = Path(install_dir).expanduser().resolve() if install_dir else (get_onebot_home() / "napcat")
    candidates = [
        _napcat_config_dir(target_dir) / "webui.json",
        _napcat_base_dir(target_dir) / "config" / "webui.json",
    ]
    for ui_cfg in candidates:
        if ui_cfg.exists():
            try:
                data = json.loads(ui_cfg.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("port"):
                    return int(data["port"])
            except Exception:
                pass
    return DEFAULT_NAPCAT_WEBUI_PORT


def inspect_installed_onebot(
    engine: str,
    *,
    install_dir: Optional[str | Path] = None,
) -> dict[str, Any]:
    """查询指定外置 OneBot 引擎在本机是否已就绪及其关键文件路径。"""
    eng = str(engine or "").strip().lower()
    if eng not in ("napcat", "llbot", "lagrange"):
        return {"engine": eng, "installed": False, "install_dir": "", "start_script": ""}

    target_dir = Path(install_dir).expanduser().resolve() if install_dir else (get_onebot_home() / eng)
    if eng == "napcat":
        entry = _find_napcat_entry(target_dir) if target_dir.exists() else None
        script = target_dir / "start_napcat.bat"
        if not script.exists() and entry is not None and entry.suffix.lower() == ".bat":
            script = entry
        return {
            "engine": eng,
            "installed": bool(entry and script.exists()),
            "install_dir": str(target_dir),
            "exe_path": str(entry) if entry else "",
            "start_script": str(script) if script.exists() else "",
            "webui_port": read_napcat_webui_port(target_dir) if target_dir.exists() else DEFAULT_NAPCAT_WEBUI_PORT,
        }
    if eng == "llbot":
        exe = _find_first_exe(target_dir, ("LuckyLillia.exe", "LuckyLillia-CLI-win-x64.exe")) if target_dir.exists() else None
        script = target_dir / "start_llbot.bat"
        auth_file = target_dir / "data" / "auth_token.txt"
        return {
            "engine": eng,
            "installed": bool(exe and script.exists()),
            "install_dir": str(target_dir),
            "exe_path": str(exe) if exe else "",
            "start_script": str(script) if script.exists() else "",
            "has_auth_token": auth_file.exists() and bool(auth_file.read_text(encoding="utf-8").strip()),
        }

    exe = _find_first_exe(target_dir, ("Lagrange.OneBot.exe",)) if target_dir.exists() else None
    script = target_dir / "start_lagrange.bat"
    return {
        "engine": eng,
        "installed": bool(exe and script.exists()),
        "install_dir": str(target_dir),
        "exe_path": str(exe) if exe else "",
        "start_script": str(script) if script.exists() else "",
    }


def launch_external_onebot(
    engine: str,
    *,
    install_dir: Optional[str | Path] = None,
    popen_fn: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    """在独立控制台窗口启动已构建的本地 OneBot 外置端。"""
    info = inspect_installed_onebot(engine, install_dir=install_dir)
    if not info.get("installed"):
        raise FileNotFoundError(
            f"尚未构建本地 {engine} 引擎，请先执行构建（目录：{info.get('install_dir')}）"
        )
    script = Path(info["start_script"])
    runner = popen_fn or subprocess.Popen
    kwargs: dict[str, Any] = {"cwd": str(script.parent)}
    if popen_fn is None and os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_CONSOLE", 0x00000010)
    proc = runner(["cmd", "/c", str(script)], **kwargs)
    return {
        "engine": info["engine"],
        "pid": getattr(proc, "pid", None),
        "start_script": str(script),
        "install_dir": info["install_dir"],
    }


def read_external_onebot_config(
    engine: str,
    *,
    install_dir: Optional[str | Path] = None,
) -> Optional[dict[str, Any]]:
    """读取本机已构建的 NapCatQQ、LuckyLilliaBot 或 Lagrange OneBot HTTP 地址与 Token。"""
    eng = str(engine or "").strip().lower()
    target_dir = (
        Path(install_dir).expanduser().resolve()
        if install_dir
        else (get_onebot_home() / eng)
    )
    if not target_dir.exists():
        return None

    if eng == "napcat":
        cfg_dirs = [_napcat_config_dir(target_dir), _napcat_base_dir(target_dir) / "config"]
        cfg_files: list[Path] = []
        for cfg_dir in cfg_dirs:
            if cfg_dir.exists() and cfg_dir not in [p.parent for p in cfg_files]:
                cfg_files.extend(sorted(cfg_dir.glob("onebot11_*.json")))
                ob_main = cfg_dir / "onebot11.json"
                if ob_main.exists():
                    cfg_files.append(ob_main)
        if not cfg_files:
            return None
        for cfg_file in cfg_files:
            try:
                data = json.loads(cfg_file.read_text(encoding="utf-8"))
            except Exception:
                continue
            net = data.get("network") if isinstance(data, dict) else None
            servers = (net.get("httpServers") or []) if isinstance(net, dict) else []
            for item in servers:
                if not isinstance(item, dict) or not item.get("enable", False):
                    continue
                host = str(item.get("host") or "127.0.0.1").strip() or "127.0.0.1"
                if host == "0.0.0.0":
                    host = "127.0.0.1"
                try:
                    port = int(item.get("port") or DEFAULT_ONEBOT_PORT)
                except (TypeError, ValueError):
                    port = DEFAULT_ONEBOT_PORT
                return {
                    "engine": "napcat",
                    "url": f"http://{host}:{port}",
                    "access_token": str(item.get("token") or "").strip(),
                    "port": port,
                }
        return None

    if eng == "llbot":
        cfg_file = target_dir / "data" / "default_config.json"
        if not cfg_file.exists():
            return None
        try:
            data = json.loads(cfg_file.read_text(encoding="utf-8"))
        except Exception:
            return None
        connects = ((data.get("ob11") or {}).get("connect") or []) if isinstance(data, dict) else []
        for item in connects:
            if not isinstance(item, dict):
                continue
            if str(item.get("type") or "").lower() == "http" and item.get("enable", True):
                host = str(item.get("host") or "127.0.0.1").strip() or "127.0.0.1"
                if host == "0.0.0.0":
                    host = "127.0.0.1"
                try:
                    port = int(item.get("port") or DEFAULT_ONEBOT_PORT)
                except (TypeError, ValueError):
                    port = DEFAULT_ONEBOT_PORT
                return {
                    "engine": "llbot",
                    "url": f"http://{host}:{port}",
                    "access_token": str(item.get("token") or "").strip(),
                    "port": port,
                }
        return None

    if eng == "lagrange":
        candidates = [target_dir / "appsettings.json"]
        exe = _find_first_exe(target_dir, ("Lagrange.OneBot.exe",))
        if exe is not None:
            candidates.insert(0, exe.parent / "appsettings.json")
        for cfg_file in candidates:
            if not cfg_file.exists():
                continue
            try:
                data = json.loads(cfg_file.read_text(encoding="utf-8"))
            except Exception:
                continue
            impls = (data.get("Implementations") or []) if isinstance(data, dict) else []
            for item in impls:
                if not isinstance(item, dict):
                    continue
                if str(item.get("Type") or "").lower() == "http":
                    host = str(item.get("Host") or "127.0.0.1").strip() or "127.0.0.1"
                    if host == "0.0.0.0":
                        host = "127.0.0.1"
                    try:
                        port = int(item.get("Port") or DEFAULT_ONEBOT_PORT)
                    except (TypeError, ValueError):
                        port = DEFAULT_ONEBOT_PORT
                    return {
                        "engine": "lagrange",
                        "url": f"http://{host}:{port}",
                        "access_token": str(item.get("AccessToken") or "").strip(),
                        "port": port,
                    }
        return None

    return None


def discover_running_onebot(
    *,
    configured_url: str = "",
    configured_token: str = "",
    default_port: int = DEFAULT_ONEBOT_PORT,
    onebot_home: Optional[str | Path] = None,
    probe_fn: Callable[..., dict[str, Any]] = probe_onebot_http,
) -> Optional[dict[str, Any]]:
    """自动探测本机或已配置地址中正在运行的 OneBot v11 HTTP 服务。"""
    home = get_onebot_home(onebot_home)
    candidates: list[tuple[str, str, str]] = []

    cfg_url = str(configured_url or "").strip().rstrip("/")
    cfg_tok = str(configured_token or "").strip()
    if cfg_url:
        candidates.append(("configured", cfg_url, cfg_tok))

    for eng in ("napcat", "llbot", "lagrange"):
        ext = read_external_onebot_config(eng, install_dir=home / eng)
        if ext:
            candidates.append((eng, str(ext["url"]).rstrip("/"), str(ext.get("access_token") or "")))

    fallback_url = f"http://127.0.0.1:{int(default_port)}"
    if cfg_tok:
        candidates.append(("default", fallback_url, cfg_tok))
    candidates.append(("default", fallback_url, ""))

    seen: set[tuple[str, str]] = set()
    for source, url, tok in candidates:
        if not url:
            continue
        dedup_key = (url, tok)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        probe = probe_fn(url, access_token=tok, timeout=2.0)
        if probe.get("ok"):
            return {
                "source": source,
                "url": url,
                "access_token": tok,
                "probe": probe,
            }
    return None


def auto_connect_and_fetch_onebot(
    *,
    store: Optional[AppStore] = None,
    preferred_uin: str = "",
    configured_url: str = "",
    configured_token: str = "",
    default_port: int = DEFAULT_ONEBOT_PORT,
    onebot_home: Optional[str | Path] = None,
    existing_server: Optional[LocalOneBotBridgeServer] = None,
    start_embedded_fn: Optional[Callable[[int, str, str], Any]] = None,
    probe_fn: Callable[..., dict[str, Any]] = probe_onebot_http,
    group_list_fn: Callable[..., list[dict[str, Any]]] = fetch_onebot_group_list,
    save_config: bool = True,
) -> dict[str, Any]:
    """自动连接已有或拉起内嵌 OneBot 服务，同步配置并一键拉取当前账号与群列表。"""
    uin_norm = str(preferred_uin or "").strip()
    cfg_url = str(configured_url or "").strip().rstrip("/")
    cfg_tok = str(configured_token or "").strip()

    if existing_server is not None and existing_server.is_running:
        existing_server.set_preferred_uin(uin_norm)
        if not cfg_url:
            cfg_url = existing_server.base_url
            if not cfg_tok:
                cfg_tok = existing_server.access_token

    found = discover_running_onebot(
        configured_url=cfg_url,
        configured_token=cfg_tok,
        default_port=default_port,
        onebot_home=onebot_home,
        probe_fn=probe_fn,
    )
    if found is None and existing_server is not None and existing_server.is_running:
        found = discover_running_onebot(
            configured_url=existing_server.base_url,
            configured_token=existing_server.access_token,
            default_port=existing_server.port,
            onebot_home=onebot_home,
            probe_fn=probe_fn,
        )

    created_server: Optional[LocalOneBotBridgeServer] = None
    if found is not None:
        url = found["url"]
        tok = found["access_token"]
        source = found["source"]
        probe = found["probe"]
        if (
            existing_server is not None
            and existing_server.is_running
            and url.rstrip("/") == existing_server.base_url.rstrip("/")
        ):
            source = "builtin"
    else:
        pref_port = find_available_port(default_port)
        if start_embedded_fn is not None:
            started = start_embedded_fn(pref_port, cfg_tok, uin_norm)
            if isinstance(started, LocalOneBotBridgeServer):
                created_server = started
                url = started.base_url
                tok = started.access_token
            elif isinstance(started, tuple) and len(started) >= 2:
                url = str(started[0]).rstrip("/")
                tok = str(started[1] or "")
                if len(started) >= 3 and isinstance(started[2], LocalOneBotBridgeServer):
                    created_server = started[2]
            else:
                raise RuntimeError("内嵌 OneBot 启动函数返回格式异常")
        else:
            srv = LocalOneBotBridgeServer(
                port=pref_port,
                access_token=cfg_tok,
                preferred_uin=uin_norm,
            )
            srv.start()
            created_server = srv
            url = srv.base_url
            tok = srv.access_token
        source = "builtin"
        probe = probe_fn(url, access_token=tok, timeout=2.0)

    if save_config and store is not None:
        parsed = urlparse(url)
        host_l = (parsed.hostname or "").lower()
        port_val = parsed.port or int(default_port)
        resolved_engine = source if source in ("builtin", "napcat", "llbot", "lagrange") else "builtin"
        if host_l in ("127.0.0.1", "localhost", "::1"):
            sync_onebot_config(store, port=port_val, access_token=tok, engine=resolved_engine)
        else:
            cur_cfg = store.load_config()
            cur_cfg["onebot_http_url"] = url
            cur_cfg["onebot_access_token"] = tok
            store.save_config(cur_cfg)

    groups: list[dict[str, Any]] = []
    groups_error = ""
    try:
        groups = group_list_fn(url, access_token=tok)
    except Exception as exc:
        groups_error = sanitize_onebot_error(exc)

    return {
        "ok": bool(probe.get("ok", True)),
        "online": bool(probe.get("online", False)),
        "source": source,
        "url": url,
        "access_token": tok,
        "user_id": str(probe.get("user_id") or "").strip(),
        "nickname": str(probe.get("nickname") or "").strip(),
        "app_name": str(probe.get("app_name") or "").strip(),
        "groups": groups,
        "groups_error": groups_error,
        "server": created_server,
    }
