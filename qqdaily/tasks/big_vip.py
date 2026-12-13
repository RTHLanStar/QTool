"""QQ 大会员官网成长值任务模块（P2）。

覆盖页面：https://h5.qzone.qq.com/v2/vip/dhy/home
对应任务列表：
  - task_login_in_qq_big_vip_website        : 大会员官网签到（+5，ExecAct 102920_9822d87a）
  - task_qq_big_vip_relationship_sign_in    : 师徒打卡（+5，仅已绑定师徒时 ExecAct 102921_9d92dbdd）
  - task_browse_act_to_1_visitor            : 登录我的访客（+5，GET h5.qzone.qq.com/qzone/visitor?_wv=3）
  - task_share_qq_big_vip_website           : 分享官网（+5，需用户显式配置接收者，严禁打扰陌生好友）
  - task_use_qq_big_vip_qzone_praise        : 用大会员空间个性赞点赞（+5，仅在 state==1 时自动领奖）
  - task_open_qq_big_vip                    : 购买 QQ 大会员（+10，永不触发付费，仅 state==1 时自动领奖）
"""

from __future__ import annotations

import json
import re
import time
from typing import Any, Optional

import requests

from ..auth import cookie_header, g_tk, get_cookie_value
from .base import BaseTask, TaskContext, TaskResult, elapsed_ms
from .vip_diamond import MOBILE_QQ_UA, _has_done_today, _record_done_today

DHY_HOME_REFERER = "https://h5.qzone.qq.com/v2/vip/dhy/home"
DHY_TASK_LIST_URL = (
    "https://h5.qzone.qq.com/v2/vip/dhy/trpc/taskcenter/GetTaskInfos/TaskCenter"
)
DHY_EXPRESS_PRIZE_URL = (
    "https://h5.qzone.qq.com/v2/vip/dhy/trpc/taskcenter/ExpressPrize/Express"
)
DHY_EXEC_ACT_URL = "https://act.qzone.qq.com/v2/vip/tx/trpc/subact/ExecAct"
DHY_MENTOR_IDENTIFY_URL = (
    "https://h5.qzone.qq.com/webapp/json/bvip_mentor/SearchIdentify"
)
DHY_VISITOR_URL = "https://h5.qzone.qq.com/qzone/visitor?_wv=3"

SUBACT_CHECKIN = "102920_9822d87a"
SUBACT_MENTOR = "102921_9d92dbdd"
SUBACT_SHARE = "102872_eee28ac2"

_UIN_RE = re.compile(r"^[1-9]\d{4,14}$")


def _parse_nested_msg(raw_msg: Any) -> str:
    text = str(raw_msg or "").strip()
    if text.startswith("{"):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                inner = obj.get("Msg") or obj.get("msg") or obj.get("message")
                if inner:
                    return str(inner).strip()
        except ValueError:
            pass
    return text


def _normalize_receivers(raw: Any, self_uin: str) -> list[str]:
    if isinstance(raw, str):
        parts = re.split(r"[\s,;，；]+", raw.strip())
    elif isinstance(raw, (list, tuple, set)):
        parts = [str(x).strip() for x in raw if x is not None]
    else:
        return []
    out: list[str] = []
    seen: set[str] = set()
    self_str = str(self_uin or "").strip()
    for p in parts:
        s = p.strip()
        if not s or not _UIN_RE.match(s) or s == self_str or s in seen:
            continue
        seen.add(s)
        out.append(s)
    return out[:5]


class BigVipClient:
    """QQ 大会员官网成长任务纯 HTTP 客户端（基于 qzone 域登录态）。"""

    def __init__(
        self,
        uin: str,
        cookies: list[dict],
        *,
        timeout: float = 15.0,
    ):
        self.uin = str(uin).strip()
        self.cookies = cookies
        self.timeout = timeout
        p_skey = get_cookie_value(cookies, "p_skey", "qzone.qq.com")
        if not p_skey:
            raise RuntimeError("未获取到 qzone.qq.com 域的 p_skey，无法访问大会员接口")
        self.gtk = str(g_tk(p_skey))
        self.cookie_str = cookie_header(cookies, "qzone.qq.com")

    def _headers(self, *, json_body: bool = True) -> dict[str, str]:
        hdr = {
            "User-Agent": MOBILE_QQ_UA,
            "Cookie": self.cookie_str,
            "Referer": DHY_HOME_REFERER,
            "Origin": "https://h5.qzone.qq.com",
        }
        if json_body:
            hdr["Content-Type"] = "application/json"
        return hdr

    def get_task_infos(self) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        resp = requests.get(
            DHY_TASK_LIST_URL,
            params={
                "appID": "qq_big_vip",
                "sceneID": "scene_1",
                "clientPlat": "1",
                "g_tk": self.gtk,
            },
            headers=self._headers(json_body=False),
            timeout=self.timeout,
        )
        if resp.status_code != 200:
            raise RuntimeError(f"大会员任务列表返回 HTTP {resp.status_code}")
        body = resp.json()
        if not isinstance(body, dict) or body.get("code") != 0:
            msg = (body.get("message") if isinstance(body, dict) else "") or "未知错误"
            raise RuntimeError(f"查询大会员任务列表失败: {msg}")
        data = body.get("data") or {}
        infos = [x for x in (data.get("infos") or []) if isinstance(x, dict)]
        ext = data.get("extInfo") if isinstance(data.get("extInfo"), dict) else {}
        return infos, ext

    def exec_act(
        self,
        sub_act_id: str,
        act_req_data: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"SubActId": sub_act_id}
        if act_req_data is not None:
            payload["ActReqData"] = json.dumps(act_req_data, separators=(",", ":"))

        resp = requests.post(
            DHY_EXEC_ACT_URL,
            params={"g_tk": self.gtk},
            json=payload,
            headers=self._headers(json_body=True),
            timeout=self.timeout,
        )
        if resp.status_code != 200:
            raise RuntimeError(f"ExecAct({sub_act_id}) 返回 HTTP {resp.status_code}")
        body = resp.json()
        if not isinstance(body, dict):
            raise RuntimeError(f"ExecAct({sub_act_id}) 返回非预期 JSON 格式")

        code = body.get("Code") if "Code" in body else body.get("code")
        msg = _parse_nested_msg(
            body.get("Msg") if "Msg" in body else body.get("message")
        )
        bill_no = ""
        raw_data = body.get("Data") if "Data" in body else body.get("data")
        if isinstance(raw_data, str) and raw_data.strip().startswith("{"):
            try:
                parsed_data = json.loads(raw_data)
                if isinstance(parsed_data, dict):
                    bill_no = str(parsed_data.get("bill_no") or "")
            except ValueError:
                pass
        elif isinstance(raw_data, dict):
            bill_no = str(raw_data.get("bill_no") or "")

        return {
            "ok": code == 0,
            "code": code,
            "message": msg or ("成功" if code == 0 else "执行失败"),
            "bill_no": bill_no,
        }

    def get_mentor_type(self) -> int:
        resp = requests.get(
            DHY_MENTOR_IDENTIFY_URL,
            params={"strUid": self.uin, "g_tk": self.gtk},
            headers=self._headers(json_body=False),
            timeout=self.timeout,
        )
        if resp.status_code != 200:
            return 0
        body = resp.json()
        if not isinstance(body, dict) or body.get("ret") != 0:
            return 0
        try:
            return int((body.get("data") or {}).get("iIdentifyType") or 0)
        except (TypeError, ValueError):
            return 0

    def visit_my_visitors(self) -> bool:
        resp = requests.get(
            DHY_VISITOR_URL,
            headers={
                "User-Agent": MOBILE_QQ_UA,
                "Cookie": self.cookie_str,
                "Referer": DHY_HOME_REFERER,
            },
            timeout=self.timeout,
        )
        return resp.status_code == 200

    def express_prize(self, task_id: str) -> dict[str, Any]:
        resp = requests.post(
            DHY_EXPRESS_PRIZE_URL,
            params={"g_tk": self.gtk},
            json={
                "appID": "qq_big_vip",
                "taskID": task_id,
                "clientPlat": 1,
            },
            headers=self._headers(json_body=True),
            timeout=self.timeout,
        )
        if resp.status_code != 200:
            raise RuntimeError(f"ExpressPrize({task_id}) 返回 HTTP {resp.status_code}")
        body = resp.json()
        if not isinstance(body, dict):
            raise RuntimeError(f"ExpressPrize({task_id}) 返回非预期 JSON 格式")

        outer_code = body.get("code")
        inner = body.get("data") if isinstance(body.get("data"), dict) else {}
        inner_code = inner.get("code", outer_code)
        msg = str(
            inner.get("msg") or body.get("message") or ""
        ).strip()
        ok = outer_code == 0 and inner_code == 0
        return {
            "ok": ok,
            "code": inner_code,
            "outer_code": outer_code,
            "message": msg or ("领取成功" if ok else "领取失败"),
        }


class BigVipTask(BaseTask):
    """QQ 大会员官网成长值任务（签到 / 师徒打卡 / 访客 / 自动领奖）。"""

    key = "big_vip"
    name = "大会员成长任务"
    icon = "🔥"
    phase = "P2"
    implemented = True
    needs_browser = False
    risk_note = (
        "调用 h5.qzone.qq.com 大会员官网成长值接口（幂等）；"
        "不触发付费开通，分享任务未配置接收者时自动跳过，绝不打扰陌生好友。"
    )

    def __init__(self, *, client_factory: Any = BigVipClient):
        self.client_factory = client_factory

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

        if not ctx.force and _has_done_today(ctx.store, ctx.uin, self.key):
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message="今日大会员成长任务已完成，跳过重复执行",
                duration_ms=elapsed_ms(t0),
            )

        if ctx.dry_run:
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message="[Dry-Run] 将查询大会员任务状态并执行官网签到/师徒打卡/访客及待领成长值领取",
                duration_ms=elapsed_ms(t0),
            )

        if not get_cookie_value(ctx.cookies, "p_skey", "qzone.qq.com"):
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="failed",
                message="未获取到 qzone.qq.com 域的 p_skey，无法执行大会员任务",
                duration_ms=elapsed_ms(t0),
            )

        try:
            client = self.client_factory(ctx.uin, ctx.cookies)
            infos, ext_info = client.get_task_infos()
        except Exception as exc:
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="failed",
                message=f"获取大会员任务状态失败: {exc}",
                duration_ms=elapsed_ms(t0),
            )

        state_map = {str(t.get("taskID") or ""): t for t in infos if t.get("taskID")}
        if infos and all(int(t.get("state") or 0) == 2 for t in infos):
            summary = {
                "already_all_done": True,
                "task_count": len(infos),
                "ext_info": ext_info,
            }
            _record_done_today(ctx.store, ctx.uin, self.key, summary)
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message="今日大会员成长值任务均已领取，无需重复操作",
                details=summary,
                duration_ms=elapsed_ms(t0),
            )

        actions_done: list[str] = []
        claimed: list[str] = []
        skipped_subtasks: list[str] = []
        errors: list[str] = []

        # 1. 大会员官网签到
        t_checkin = state_map.get("task_login_in_qq_big_vip_website")
        if t_checkin and int(t_checkin.get("state") or 0) == 0:
            try:
                res = client.exec_act(SUBACT_CHECKIN)
                if res.get("ok"):
                    actions_done.append("大会员官网签到")
                    ctx.log("大会员官网签到已上报")
                else:
                    errors.append(f"官网签到: {res.get('message')}")
            except Exception as exc:
                errors.append(f"官网签到异常: {exc}")

        # 2. 登录我的访客
        t_visitor = state_map.get("task_browse_act_to_1_visitor")
        if t_visitor and int(t_visitor.get("state") or 0) == 0:
            try:
                if client.visit_my_visitors():
                    actions_done.append("登录我的访客")
                    ctx.log("已访问我的访客页面")
                else:
                    errors.append("登录我的访客: 页面返回非 200")
            except Exception as exc:
                errors.append(f"登录我的访客异常: {exc}")

        # 3. 师徒打卡（仅已加入师徒体系时调用，避免弹窗/报错）
        t_mentor = state_map.get("task_qq_big_vip_relationship_sign_in")
        if t_mentor and int(t_mentor.get("state") or 0) == 0:
            try:
                m_type = client.get_mentor_type()
                if m_type != 0:
                    res = client.exec_act(SUBACT_MENTOR)
                    if res.get("ok"):
                        actions_done.append("师徒打卡")
                        ctx.log("大会员师徒打卡已上报")
                    else:
                        errors.append(f"师徒打卡: {res.get('message')}")
                else:
                    skipped_subtasks.append("师徒打卡(未绑定师徒关系)")
                    ctx.log("账号未加入大会员师徒关系，跳过师徒打卡")
            except Exception as exc:
                errors.append(f"师徒打卡异常: {exc}")

        # 4. 分享官网（严格防骚扰：仅当显式配置 big_vip_share_receivers 时发送）
        t_share = state_map.get("task_share_qq_big_vip_website")
        if t_share and int(t_share.get("state") or 0) == 0:
            raw_receivers = (
                ctx.overrides.get("big_vip_share_receivers")
                if ctx.overrides.get("big_vip_share_receivers") is not None
                else ctx.config.get("big_vip_share_receivers")
            )
            receivers = _normalize_receivers(raw_receivers, ctx.uin)
            if receivers:
                try:
                    res = client.exec_act(SUBACT_SHARE, {"receivers": receivers})
                    if res.get("ok"):
                        actions_done.append("分享官网")
                        ctx.log("大会员分享官网已上报")
                    else:
                        errors.append(f"分享官网: {res.get('message')}")
                except Exception as exc:
                    errors.append(f"分享官网异常: {exc}")
            else:
                skipped_subtasks.append("分享官网(未配置接收者，防骚扰跳过)")

        # 5. 个性赞与付费项仅作只读记录，不强制操作
        t_praise = state_map.get("task_use_qq_big_vip_qzone_praise")
        if t_praise and int(t_praise.get("state") or 0) == 0:
            skipped_subtasks.append("个性赞点赞(需大会员空间个性赞)")

        # 6. 刷新任务状态，自动领取所有待领取（state == 1）奖励
        try:
            refreshed, _ = client.get_task_infos()
        except Exception:
            refreshed = infos

        for item in refreshed:
            tid = str(item.get("taskID") or "")
            title = str(item.get("title") or tid)
            if int(item.get("state") or 0) != 1:
                continue
            try:
                exp_res = client.express_prize(tid)
                if exp_res.get("ok"):
                    claimed.append(title)
                    ctx.log(f"已领取大会员成长值奖励：{title}")
                else:
                    errors.append(f"领取[{title}]: {exp_res.get('message')}")
            except Exception as exc:
                errors.append(f"领取[{title}]异常: {exc}")

        details = {
            "actions_done": actions_done,
            "claimed": claimed,
            "skipped_subtasks": skipped_subtasks,
            "errors": errors,
            "ext_info": ext_info,
        }

        if claimed or actions_done:
            _record_done_today(ctx.store, ctx.uin, self.key, details)
            parts: list[str] = []
            if actions_done:
                parts.append(f"执行 {', '.join(actions_done)}")
            if claimed:
                parts.append(f"领取 {', '.join(claimed)}")
            msg = "大会员任务完成：" + "；".join(parts)
            if errors:
                msg += f"（另有 {len(errors)} 项受限/失败）"
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="success",
                message=msg,
                details=details,
                duration_ms=elapsed_ms(t0),
            )

        if not errors:
            return TaskResult(
                task_key=self.key,
                task_name=self.name,
                status="skipped",
                message=f"无可执行的大会员子任务（已跳过：{', '.join(skipped_subtasks) or '暂无'}）",
                details=details,
                duration_ms=elapsed_ms(t0),
            )

        return TaskResult(
            task_key=self.key,
            task_name=self.name,
            status="failed",
            message=f"大会员任务未完成: {errors[0]}",
            details=details,
            duration_ms=elapsed_ms(t0),
        )
