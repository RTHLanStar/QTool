"""QQ 空间好友动态点赞任务（DOM 提取 + HTTP 直连优先 + 浏览器点击回退）。"""

from __future__ import annotations

import json
import random
import time
from typing import Any

import requests

from ..auth import UA, cookie_header, g_tk, get_cookie_value
from .base import BaseTask, TaskContext, TaskResult, elapsed_ms, parse_qzone_callback
from .qzone_publish import _wait_network_request

LIKE_URL = (
    "https://user.qzone.qq.com/proxy/domain/w.qzone.qq.com"
    "/cgi-bin/likes/internal_dolike_app"
)

EXTRACT_FEEDS_JS = r"""(() => {
  const items = [...document.querySelectorAll('li.f-single')]
    .filter(li => !String(li.className || '').includes('biz'));
  return JSON.stringify(items.map(li => {
    const btn = li.querySelector('a.qz_like_btn_v3');
    const fd = li.querySelector('i[name="feed_data"]');
    const fItem = li.querySelector('.f-item');
    const idParts = ((fItem && fItem.id) || li.id || '').split('_');
    const appid = idParts.length >= 3 && /^\d+$/.test(idParts[2]) ? idParts[2] : '311';
    const typeid = idParts.length >= 4 && /^\d+$/.test(idParts[3]) ? idParts[3] : '0';
    return {
      feed_id: li.id || '',
      author_uin: (fd && fd.getAttribute('data-uin')) || '',
      fid: (fd && (fd.getAttribute('data-tid') || fd.getAttribute('data-fkey')))
           || (fItem && fItem.getAttribute('data-key')) || '',
      abstime: (fd && fd.getAttribute('data-abstime')) || '',
      appid: appid,
      typeid: typeid,
      is_like: btn ? (btn.getAttribute('data-islike') || '0') : '1',
      unikey: btn ? (btn.getAttribute('data-unikey') || '') : '',
      curkey: btn ? (btn.getAttribute('data-curkey') || '') : '',
      snippet: (li.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 60)
    };
  }));
})()"""


class QzoneLikeTask(BaseTask):
    """读取空间首页动态并按上限、间隔幂等点赞。"""

    key = "like"
    name = "空间点赞"
    icon = "👍"
    phase = "P0"
    implemented = True
    needs_browser = True
    risk_note = "将真实点赞好友或自己空间动态；建议控制单次条数并保留随机延迟。"

    def run(self, ctx: TaskContext) -> TaskResult:
        t0 = time.monotonic()
        max_likes = int(
            ctx.overrides.get("max_likes")
            if ctx.overrides.get("max_likes") is not None
            else ctx.config.get("like_max_count", 3)
        )
        max_likes = max(1, max_likes)
        delay_min = float(ctx.config.get("like_delay_min", 1.5))
        delay_max = max(delay_min, float(ctx.config.get("like_delay_max", 3.5)))

        try:
            browser = ctx.get_browser()
            browser.navigate(f"https://user.qzone.qq.com/{ctx.uin}", settle_seconds=3.5)
            browser.wait_for_selector("li.f-single", timeout=15.0)
            raw = browser.eval_js(EXTRACT_FEEDS_JS)
        except Exception as exc:
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="failed",
                message=f"读取 QQ 空间动态列表失败: {exc}",
                duration_ms=elapsed_ms(t0),
            )

        feeds: list[dict[str, Any]] = json.loads(raw or "[]")
        liked_today = set() if ctx.force else ctx.store.get_liked_keys_today(ctx.uin)
        candidates = [
            item
            for item in feeds
            if item.get("unikey")
            and item.get("is_like") != "1"
            and item.get("unikey") not in liked_today
        ][:max_likes]

        if not candidates:
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message=f"前排 {len(feeds)} 条动态均已点赞或无可赞条目",
                details={"scanned": len(feeds), "liked": 0},
                duration_ms=elapsed_ms(t0),
            )

        if ctx.dry_run:
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message=f"[Dry-Run] 扫描到 {len(candidates)} 条待点赞动态",
                details={"candidates": [c["unikey"] for c in candidates]},
                duration_ms=elapsed_ms(t0),
            )

        succeeded: list[str] = []
        errors: list[str] = []

        for idx, item in enumerate(candidates):
            if ctx.is_cancelled():
                ctx.log("收到停止信号，提前结束空间点赞任务")
                break
            if idx > 0:
                time.sleep(random.uniform(delay_min, delay_max))

            unikey = item["unikey"]
            ok = False
            mode = "http"

            try:
                _like_http(ctx, item)
                ok = True
            except Exception as exc:
                ctx.log(f"HTTP 点赞未成功（{exc}），尝试浏览器点击点赞")
                mode = "browser"
                try:
                    _like_browser(browser, unikey)
                    ok = True
                except Exception as browser_exc:
                    errors.append(f"{unikey}: {browser_exc}")

            if ok:
                ctx.store.record_likes(ctx.uin, [unikey])
                succeeded.append(unikey)
                ctx.log(
                    f"点赞成功 ({idx + 1}/{len(candidates)}, mode={mode}): {item.get('snippet', '')[:30]}"
                )

        if not succeeded and errors:
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="failed",
                message=f"空间点赞全部失败: {errors[0]}",
                details={"errors": errors},
                duration_ms=elapsed_ms(t0),
            )

        return TaskResult(
            task_key=self.key,
            task_name=self.name,
            status="success",
            message=f"本次点赞完成 {len(succeeded)}/{len(candidates)} 条",
            details={"liked_count": len(succeeded), "unikeys": succeeded, "errors": errors},
            duration_ms=elapsed_ms(t0),
        )


def _like_http(ctx: TaskContext, item: dict[str, Any]) -> None:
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
        "qzreferrer": f"https://user.qzone.qq.com/{ctx.uin}",
        "opuin": str(ctx.uin),
        "unikey": item["unikey"],
        "curkey": item.get("curkey") or item["unikey"],
        "from": "1",
        "appid": str(item.get("appid") or "311"),
        "typeid": str(item.get("typeid") or "0"),
        "abstime": str(item.get("abstime") or ""),
        "fid": str(item.get("fid") or ""),
        "active": "0",
        "fupdate": "1",
    }
    resp = requests.post(
        LIKE_URL,
        params={"g_tk": str(gtk)},
        data=data,
        headers=headers,
        timeout=20.0,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"HTTP {resp.status_code}")

    parsed = parse_qzone_callback(resp.text)
    if not parsed:
        raise RuntimeError(f"无法解析点赞响应: {resp.text[:160]}")

    code = parsed.get("code")
    msg = str(parsed.get("message") or parsed.get("msg") or "")
    if code != 0 and "succ" not in msg.lower():
        raise RuntimeError(f"点赞接口返回 code={code}: {msg}")


def _like_browser(browser: Any, unikey: str) -> None:
    browser.clear_events()
    unikey_json = json.dumps(unikey)
    clicked = browser.eval_js(
        f"""(() => {{
          const btn = [...document.querySelectorAll('a.qz_like_btn_v3')]
            .find(el => el.getAttribute('data-unikey') === {unikey_json});
          if (!btn) return false;
          btn.scrollIntoView({{block: 'center'}});
          btn.click();
          return true;
        }})()"""
    )
    if not clicked:
        raise RuntimeError("页面中未找到对应点赞按钮")

    req_id = _wait_network_request(browser, "internal_dolike_app", timeout=10.0)
    if not req_id:
        raise RuntimeError("未捕获到 internal_dolike_app 网络请求")

    body = browser.get_response_body(req_id)
    parsed = parse_qzone_callback(body)
    if parsed:
        code = parsed.get("code")
        msg = str(parsed.get("message") or "")
        if code not in (None, 0) and "succ" not in msg.lower():
            raise RuntimeError(f"浏览器点赞响应异常 code={code}: {msg}")
