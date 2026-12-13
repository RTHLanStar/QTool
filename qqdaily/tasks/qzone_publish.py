"""QQ 空间发表说说与测试说说删除清理模块。"""

from __future__ import annotations

import json
import random
import time
from typing import Any, Optional

import requests

from ..auth import UA, cookie_header, g_tk, get_cookie_value
from .base import BaseTask, TaskContext, TaskResult, elapsed_ms, parse_qzone_callback

PUBLISH_URL = (
    "https://user.qzone.qq.com/proxy/domain/taotao.qzone.qq.com"
    "/cgi-bin/emotion_cgi_publish_v6"
)
DELETE_URL = (
    "https://user.qzone.qq.com/proxy/domain/taotao.qzone.qq.com"
    "/cgi-bin/emotion_cgi_delete_v6"
)

VISIBILITY_CONFIG: dict[str, tuple[int, str]] = {
    "private": (64, "仅自己可见"),
    "friends": (4, "QQ好友可见"),
    "public": (1, "所有人可见"),
}


def resolve_visibility(key: Optional[str]) -> tuple[str, int, str]:
    """规范化可见范围键，默认返回仅自己可见。"""
    norm = (key or "private").strip().lower()
    if norm not in VISIBILITY_CONFIG:
        norm = "private"
    ugc_right, label = VISIBILITY_CONFIG[norm]
    return norm, ugc_right, label


class QzonePublishTask(BaseTask):
    """发表 QQ 空间说说（默认仅自己可见，支持 HTTP 直连与 Edge CDP 回退）。"""

    key = "publish"
    name = "发表说说"
    icon = "📝"
    phase = "P0"
    implemented = True
    needs_browser = False
    risk_note = "真实发布空间动态，默认仅自己可见；高频发布可能触发验证码或风控。"

    def run(self, ctx: TaskContext) -> TaskResult:
        t0 = time.monotonic()
        if not ctx.force and ctx.store.has_published_today(ctx.uin):
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message="今日已发布过说说，跳过重复发布",
                duration_ms=elapsed_ms(t0),
            )

        visibility_key, ugc_right, visibility_label = resolve_visibility(
            ctx.overrides.get("visibility") or ctx.config.get("publish_visibility")
        )
        text = self._pick_text(ctx)
        if not text:
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="failed",
                message="说说内容为空，请先配置或输入文案",
                duration_ms=elapsed_ms(t0),
            )

        if ctx.dry_run:
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message=f"[Dry-Run] 计划发布（{visibility_label}）: {text}",
                details={"visibility": visibility_key, "text": text},
                duration_ms=elapsed_ms(t0),
            )

        mode = str(ctx.overrides.get("publish_mode") or "auto").lower()
        tid = ""
        used_mode = "http"

        if mode in ("auto", "http"):
            try:
                tid = _publish_http(ctx, text, ugc_right)
            except Exception as exc:
                if mode == "http":
                    return TaskResult(
                        task_key=self.key,
                        task_name=self.name,
                        status="failed",
                        message=f"HTTP 直连发说说失败: {exc}",
                        duration_ms=elapsed_ms(t0),
                    )
                ctx.log(f"HTTP 直连发说说未成功（{exc}），切换至浏览器 UI 发布")
                used_mode = "browser"
        else:
            used_mode = "browser"

        if used_mode == "browser":
            try:
                tid = _publish_browser(ctx, text, visibility_key, visibility_label)
            except Exception as exc:
                return TaskResult(
                    task_key=self.key,
                    task_name=self.name,
                    status="failed",
                    message=f"浏览器发说说失败: {exc}",
                    duration_ms=elapsed_ms(t0),
                )

        ctx.store.record_publish(ctx.uin, tid, text, visibility_key)
        ctx.log(f"说说发布成功（模式={used_mode}, 可见={visibility_label}, tid={tid or '未知'}）")
        return TaskResult(
            task_key=self.key,
            task_name=self.name,
            status="success",
            message=f"说说发布成功（{visibility_label}，tid={tid or '未知'}）",
            details={
                "tid": tid,
                "text": text,
                "visibility": visibility_key,
                "visibility_label": visibility_label,
                "mode": used_mode,
            },
            duration_ms=elapsed_ms(t0),
        )

    @staticmethod
    def _pick_text(ctx: TaskContext) -> str:
        explicit = ctx.overrides.get("text")
        if isinstance(explicit, str) and explicit.strip():
            return explicit.strip()
        pool = [
            str(item).strip()
            for item in (ctx.config.get("publish_texts") or [])
            if str(item).strip()
        ]
        if not pool:
            return ""
        return random.choice(pool)


def _publish_http(ctx: TaskContext, text: str, ugc_right: int) -> str:
    p_skey = get_cookie_value(ctx.cookies, "p_skey", "qzone.qq.com")
    if not p_skey:
        raise RuntimeError("缺少 qzone.qq.com 的 p_skey")

    gtk = g_tk(p_skey)
    headers = {
        "Cookie": cookie_header(ctx.cookies, "qzone.qq.com"),
        "User-Agent": UA,
        "Referer": f"https://user.qzone.qq.com/{ctx.uin}",
        "Origin": "https://user.qzone.qq.com",
        "Content-Type": "application/x-www-form-urlencoded",
    }
    data = {
        "syn_tweet_verson": "1",
        "paramstr": "1",
        "pic_template": "",
        "richtype": "",
        "richval": "",
        "special_url": "",
        "subrichtype": "",
        "who": "1",
        "con": text,
        "feedversion": "1",
        "ver": "1",
        "ugc_right": str(ugc_right),
        "to_sign": "0",
        "hostuin": str(ctx.uin),
        "code_version": "1",
        "format": "fs",
        "qzreferrer": f"https://user.qzone.qq.com/{ctx.uin}",
    }

    resp = requests.post(
        PUBLISH_URL,
        params={"g_tk": str(gtk)},
        data=data,
        headers=headers,
        timeout=20.0,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"HTTP {resp.status_code}")

    parsed = parse_qzone_callback(resp.text)
    if not parsed:
        raise RuntimeError(f"无法解析发布响应: {resp.text[:160]}")

    code = parsed.get("code")
    if code != 0:
        msg = parsed.get("message") or parsed.get("msg") or "未知错误"
        raise RuntimeError(f"接口返回 code={code}: {msg}")

    tid = str(parsed.get("tid") or (parsed.get("data") or {}).get("tid") or "")
    return tid


def _publish_browser(
    ctx: TaskContext,
    text: str,
    visibility_key: str,
    visibility_label: str,
) -> str:
    browser = ctx.get_browser()
    browser.navigate(f"https://user.qzone.qq.com/{ctx.uin}", settle_seconds=3.0)
    browser.wait_for_selector('[id$="_substitutor_content"]', timeout=15.0)

    rect_raw = browser.eval_js(
        """(() => {
          const ed = document.querySelector('[id$="_substitutor_content"]');
          if (!ed) return null;
          ed.scrollIntoView({block: 'center'});
          const r = ed.getBoundingClientRect();
          return JSON.stringify([r.x, r.y, r.width, r.height]);
        })()"""
    )
    if not rect_raw:
        raise RuntimeError("未找到 QQ 空间说说编辑器")
    x, y, w, h = json.loads(rect_raw)
    browser.click_point(x + w / 2, y + h / 2)
    browser.wait_for_selector("#QM_Mood_Poster_Inner a.btn-post", timeout=10.0, visible=True)

    _ensure_browser_audience(browser, visibility_key, visibility_label)

    browser.insert_text(text)
    browser.drain_events(duration=0.8)
    browser.clear_events()

    clicked = browser.eval_js(
        """(() => {
          const btn = document.querySelector('#QM_Mood_Poster_Inner a.btn-post');
          if (!btn) return false;
          btn.scrollIntoView({block: 'center'});
          btn.click();
          return true;
        })()"""
    )
    if not clicked:
        raise RuntimeError("点击发表按钮失败")

    req_id = _wait_network_request(browser, "emotion_cgi_publish_v6", timeout=15.0)
    if not req_id:
        raise RuntimeError("未捕获到 emotion_cgi_publish_v6 网络请求")

    body = browser.get_response_body(req_id)
    parsed = parse_qzone_callback(body)
    if parsed and parsed.get("code") not in (None, 0):
        raise RuntimeError(f"发布失败 code={parsed.get('code')}: {parsed.get('message')}")
    return str(parsed.get("tid") or (parsed.get("data") or {}).get("tid") or "")


def _ensure_browser_audience(
    browser: Any,
    visibility_key: str,
    visibility_label: str,
) -> None:
    """在浏览器编辑器中设置并校验可见范围；私密模式绝不允许静默降级为公开。"""
    current = (
        browser.eval_js(
            "(() => { const e = document.querySelector('.set-audience .text-place'); return e ? e.innerText.trim() : ''; })()"
        )
        or ""
    )
    if visibility_label in current:
        return

    opened = browser.eval_js(
        """(() => {
          const a = document.querySelector('.set-audience a.audience');
          if (!a) return false;
          a.click();
          return true;
        })()"""
    )
    if not opened:
        if visibility_key == "private":
            raise RuntimeError("未能打开可见范围菜单，已中止以避免公开发布")
        return

    browser.drain_events(duration=0.5)
    label_json = json.dumps(visibility_label)
    selected = browser.eval_js(
        f"""(() => {{
          const target = {label_json};
          const roots = [...document.querySelectorAll('.set-audience-drop, .set-audience')];
          for (const root of roots) {{
            const items = [...root.querySelectorAll('a, li, span, div')].filter(el => {{
              const t = (el.innerText || '').trim();
              return el.offsetParent !== null && t.includes(target) && t.length <= 20;
            }});
            if (items.length) {{
              items[items.length - 1].click();
              return true;
            }}
          }}
          return false;
        }})()"""
    )
    browser.drain_events(duration=0.4)
    verified = (
        browser.eval_js(
            "(() => { const e = document.querySelector('.set-audience .text-place'); return e ? e.innerText.trim() : ''; })()"
        )
        or ""
    )
    if visibility_key == "private" and (not selected or visibility_label not in verified):
        raise RuntimeError(f"未能确认设置“{visibility_label}”（当前={verified!r}），已中止发布")


def _wait_network_request(browser: Any, url_part: str, timeout: float = 15.0) -> Optional[str]:
    deadline = time.monotonic() + timeout
    target_rid: Optional[str] = None
    finished = False

    def _inspect(events: list[dict]) -> bool:
        nonlocal target_rid, finished
        for evt in events:
            method = evt.get("method")
            params = evt.get("params") or {}
            if method == "Network.requestWillBeSent":
                url = (params.get("request") or {}).get("url") or ""
                if url_part in url:
                    target_rid = params.get("requestId")
            elif method == "Network.loadingFinished" and target_rid:
                if params.get("requestId") == target_rid:
                    finished = True
                    return True
        return False

    if _inspect(browser.events) and finished:
        return target_rid

    while time.monotonic() < deadline:
        chunk = browser.drain_events(
            duration=0.5,
            stop_when=lambda e: (
                e.get("method") == "Network.loadingFinished"
                and (e.get("params") or {}).get("requestId") == target_rid
            ),
        )
        _inspect(chunk)
        if target_rid and finished:
            return target_rid
    return target_rid


def delete_post(
    ctx: TaskContext,
    tid: Optional[str] = None,
    match_text: Optional[str] = None,
) -> TaskResult:
    """删除指定说说或最近一条未清理的测试说说（HTTP 直连优先，失败回退 UI 悬停删除）。"""
    t0 = time.monotonic()
    last_pub = ctx.store.get_last_publish(ctx.uin)
    target_tid = tid or (last_pub or {}).get("tid") or ""
    target_text = match_text or (last_pub or {}).get("content") or ""

    if not target_tid and not target_text:
        return TaskResult(
            task_key="delete_post",
            task_name="清理测试说说",
            status="skipped",
            message="未指定 tid 或匹配文案，且本地无未清理说说记录",
            duration_ms=elapsed_ms(t0),
        )

    if target_tid:
        try:
            _delete_http(ctx, target_tid)
            ctx.store.mark_publish_deleted(ctx.uin, tid=target_tid)
            ctx.log(f"HTTP 直连删除说说成功: tid={target_tid}")
            return TaskResult(
                task_key="delete_post",
                task_name="清理测试说说",
                status="success",
                message=f"已通过 HTTP 删除说说（tid={target_tid}）",
                details={"tid": target_tid, "mode": "http"},
                duration_ms=elapsed_ms(t0),
            )
        except Exception as exc:
            ctx.log(f"HTTP 直连删除未确认成功（{exc}），切换至浏览器 UI 悬停删除")

    try:
        removed_tid = _delete_browser(ctx, target_tid, target_text)
        ctx.store.mark_publish_deleted(ctx.uin, tid=removed_tid or target_tid or None)
        ctx.log("浏览器 UI 悬停删除说说成功，并已确认从列表消失")
        return TaskResult(
            task_key="delete_post",
            task_name="清理测试说说",
            status="success",
            message="已通过浏览器 UI 删除说说并确认移除",
            details={"tid": removed_tid or target_tid, "mode": "browser"},
            duration_ms=elapsed_ms(t0),
        )
    except Exception as exc:
        return TaskResult(
            task_key="delete_post",
            task_name="清理测试说说",
            status="failed",
            message=f"删除说说失败: {exc}",
            duration_ms=elapsed_ms(t0),
        )


def _delete_http(ctx: TaskContext, tid: str) -> None:
    p_skey = get_cookie_value(ctx.cookies, "p_skey", "qzone.qq.com")
    if not p_skey:
        raise RuntimeError("缺少 qzone.qq.com 的 p_skey")

    gtk = g_tk(p_skey)
    headers = {
        "Cookie": cookie_header(ctx.cookies, "qzone.qq.com"),
        "User-Agent": UA,
        "Referer": f"https://user.qzone.qq.com/{ctx.uin}",
        "Origin": "https://user.qzone.qq.com",
        "Content-Type": "application/x-www-form-urlencoded",
    }
    data = {
        "hostuin": str(ctx.uin),
        "tid": str(tid),
        "t1_source": "1",
        "code_version": "1",
        "format": "fs",
        "qzreferrer": f"https://user.qzone.qq.com/{ctx.uin}",
    }
    resp = requests.post(
        DELETE_URL,
        params={"g_tk": str(gtk)},
        data=data,
        headers=headers,
        timeout=20.0,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"HTTP {resp.status_code}")

    parsed = parse_qzone_callback(resp.text)
    if not parsed or parsed.get("code") != 0:
        msg = parsed.get("message") or parsed.get("msg") or resp.text[:160]
        raise RuntimeError(f"删除响应异常: {msg}")


def _delete_browser(ctx: TaskContext, tid: str, match_text: str) -> str:
    browser = ctx.get_browser()
    browser.navigate(f"https://user.qzone.qq.com/{ctx.uin}", settle_seconds=3.5)
    browser.wait_for_selector("li.f-single", timeout=15.0)

    tid_json = json.dumps(tid)
    text_json = json.dumps(match_text)
    locate_js = f"""(() => {{
      const tid = {tid_json};
      const text = {text_json};
      const items = [...document.querySelectorAll('li.f-single')];
      const match = items.find(li => {{
        const fd = li.querySelector('i[name="feed_data"]');
        const fi = li.querySelector('.f-item');
        const itemTid = (fd && (fd.getAttribute('data-tid') || fd.getAttribute('data-fkey')))
          || (fi && fi.getAttribute('data-key')) || '';
        if (tid && (itemTid === tid || (li.id || '').includes(tid))) return true;
        if (text && (li.innerText || '').includes(text)) return true;
        return false;
      }});
      if (!match) return null;
      const arrow = match.querySelector('a.arrow-down');
      if (!arrow) return JSON.stringify({{error: 'no arrow'}});
      arrow.scrollIntoView({{block: 'center'}});
      const r = arrow.getBoundingClientRect();
      const fd = match.querySelector('i[name="feed_data"]');
      const fi = match.querySelector('.f-item');
      const foundTid = (fd && (fd.getAttribute('data-tid') || fd.getAttribute('data-fkey')))
        || (fi && fi.getAttribute('data-key')) || '';
      return JSON.stringify({{id: match.id, tid: foundTid, rect: [r.x, r.y, r.width, r.height]}});
    }})()"""

    raw = browser.eval_js(locate_js)
    if not raw:
        raise RuntimeError("在空间动态列表中未找到目标说说")
    info = json.loads(raw)
    if "error" in info:
        raise RuntimeError(f"找到目标动态但缺少操作菜单按钮: {info['error']}")

    x, y, w, h = info["rect"]
    browser.hover_point(x + w / 2, y + h / 2)

    clicked_del = browser.wait_for(
        lambda: browser.eval_js(
            """(() => {
              const els = [...document.querySelectorAll('a,li,span,div')].filter(e =>
                e.offsetParent !== null && (e.innerText || '').trim() === '删除'
              );
              if (!els.length) return false;
              els[0].click();
              return true;
            })()"""
        ),
        timeout=6.0,
        interval=0.3,
    )
    if not clicked_del:
        raise RuntimeError("悬停后未出现“删除”菜单")

    confirmed = browser.wait_for(
        lambda: browser.eval_js(
            """(() => {
              const els = [...document.querySelectorAll('a,button,div,span')].filter(e =>
                e.offsetParent !== null && /^(确定|确认|删除)$/.test((e.innerText || '').trim())
              );
              if (!els.length) return false;
              els[els.length - 1].click();
              return true;
            })()"""
        ),
        timeout=6.0,
        interval=0.3,
    )
    if not confirmed:
        raise RuntimeError("未找到删除确认弹窗按钮")

    feed_id_json = json.dumps(info["id"])
    gone = browser.wait_for(
        lambda: browser.eval_js(
            f"!document.getElementById({feed_id_json})"
        ),
        timeout=8.0,
        interval=0.4,
    )
    if not gone:
        raise RuntimeError("点击删除确认后动态仍存在")
    return str(info.get("tid") or tid)
