"""OneBot / NapCat 群与社交工具箱核心业务层（零 GUI 依赖，纯可测试逻辑）。

包含五大功能域：
  1. 批量改群昵称（统一 / 模板 / 查找替换含正则 / 清空 / 逐群覆写 / 自动备份与回滚）
  2. 批量改好友备注（同套规则引擎、防风控节奏与备份回滚）
  3. 群与好友/群成员数据导出（UTF-8 BOM CSV 与 JSON 原子写入）
  4. 批量退群助手（永久禁止解散群、强制跳过群主群、二次确认口令校验）
  5. QQ 在线状态与趣味扩展状态快捷切换预设
"""

from __future__ import annotations

import csv
import io
import json
import os
import random
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

from .desktop_qq import (
    DesktopQQError,
    fetch_onebot_friend_list,
    fetch_onebot_group_list,
    fetch_onebot_group_member_info,
    probe_onebot_http,
    set_napcat_friend_remark,
    set_onebot_group_card,
    set_onebot_group_leave,
)
from .store import AppStore, today_str

GROUP_CARD_MAX_BYTES = 60
FRIEND_REMARK_MAX_BYTES = 60

ROLE_LABELS: dict[str, str] = {
    "owner": "群主",
    "admin": "管理员",
    "member": "成员",
}

ONLINE_STATUS_PRESETS: list[dict[str, Any]] = [
    # 基础在线状态
    {"key": "online", "label": "在线", "group": "basic", "status": 10, "ext_status": 0, "uses_battery": False},
    {"key": "qme", "label": "Q我吧", "group": "basic", "status": 60, "ext_status": 0, "uses_battery": False},
    {"key": "away", "label": "离开", "group": "basic", "status": 30, "ext_status": 0, "uses_battery": False},
    {"key": "busy", "label": "忙碌", "group": "basic", "status": 50, "ext_status": 0, "uses_battery": False},
    {"key": "dnd", "label": "请勿打扰", "group": "basic", "status": 70, "ext_status": 0, "uses_battery": False},
    {"key": "invisible", "label": "隐身", "group": "basic", "status": 40, "ext_status": 0, "uses_battery": False},
    # 趣味扩展状态（NapCat ext_status）
    {"key": "studying", "label": "学习中", "group": "ext", "status": 10, "ext_status": 1018, "uses_battery": False},
    {"key": "gaming", "label": "游戏中", "group": "ext", "status": 10, "ext_status": 1017, "uses_battery": False},
    {"key": "slacking", "label": "摸鱼中", "group": "ext", "status": 10, "ext_status": 1028, "uses_battery": False},
    {"key": "sleeping", "label": "睡觉中", "group": "ext", "status": 10, "ext_status": 1016, "uses_battery": False},
    {"key": "music", "label": "听歌中", "group": "ext", "status": 10, "ext_status": 1027, "uses_battery": False},
    {"key": "working", "label": "工作中", "group": "ext", "status": 10, "ext_status": 1021, "uses_battery": False},
    {"key": "eating", "label": "干饭中", "group": "ext", "status": 10, "ext_status": 1024, "uses_battery": False},
    {"key": "commuting", "label": "赶路中", "group": "ext", "status": 10, "ext_status": 1022, "uses_battery": False},
    {"key": "weak_signal", "label": "信号弱", "group": "ext", "status": 10, "ext_status": 1011, "uses_battery": False},
    {"key": "battery", "label": "电池电量", "group": "ext", "status": 10, "ext_status": 1000, "uses_battery": True},
]

GROUP_EXPORT_COLUMNS: list[tuple[str, str]] = [
    ("group_id", "群号"),
    ("group_name", "群名称"),
    ("member_count", "成员数"),
    ("max_member_count", "群上限"),
    ("self_card", "我的群名片"),
    ("self_role_label", "我的群角色"),
]

FRIEND_EXPORT_COLUMNS: list[tuple[str, str]] = [
    ("user_id", "QQ号"),
    ("nickname", "昵称"),
    ("remark", "备注"),
]

GROUP_MEMBER_EXPORT_COLUMNS: list[tuple[str, str]] = [
    ("group_id", "群号"),
    ("user_id", "QQ号"),
    ("nickname", "QQ昵称"),
    ("card", "群名片"),
    ("role_label", "群角色"),
    ("title", "专属头衔"),
    ("level", "群等级"),
    ("join_time_str", "加群时间"),
    ("last_sent_time_str", "最后发言时间"),
]

_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z0-9_]+)\}")


# --------------------------------------------------------------- text & plans
def utf8_byte_len(text: str) -> int:
    """计算字符串按 UTF-8 编码后的字节长度（QQ 群名片/备注通常限 60 字节）。"""
    return len(str(text or "").encode("utf-8"))


def render_template(template: str, variables: dict[str, str]) -> str:
    """安全替换已知 `{var}` 占位符，未知花括号片段保留原样不抛 KeyError。"""
    raw = "" if template is None else str(template)
    if "{" not in raw:
        return raw

    def _replace(match: re.Match[str]) -> str:
        key = match.group(1)
        if key in variables:
            return str(variables[key])
        return match.group(0)

    return _PLACEHOLDER_RE.sub(_replace, raw)


def compute_target_text(
    mode: str,
    *,
    old_value: str,
    variables: dict[str, str],
    template: str = "",
    find_text: str = "",
    replace_text: str = "",
    use_regex: bool = False,
    override: Optional[str] = None,
) -> str:
    """根据规则计算单条目标的期望文本（逐行手动覆写优先级最高）。"""
    if override is not None:
        return str(override)

    norm_mode = str(mode or "set").strip().lower()
    old_str = "" if old_value is None else str(old_value)

    if norm_mode == "clear":
        return ""
    if norm_mode == "replace":
        needle = "" if find_text is None else str(find_text)
        if not needle:
            return old_str
        repl = render_template(replace_text, variables)
        if use_regex:
            try:
                return re.sub(needle, repl, old_str)
            except re.error as exc:
                raise ValueError(f"正则表达式语法错误: {exc}") from exc
        return old_str.replace(needle, repl)

    return render_template(template, variables)


def _build_text_plan(
    rows: list[dict[str, Any]],
    *,
    id_field: str,
    name_field: str,
    old_field: str,
    max_bytes: int,
    var_builder: Callable[[dict[str, Any], str, str], dict[str, str]],
    mode: str,
    template: str = "",
    find_text: str = "",
    replace_text: str = "",
    use_regex: bool = False,
    overrides: Optional[dict[str, str]] = None,
    skip_unchanged: bool = True,
    date_str: Optional[str] = None,
) -> list[dict[str, Any]]:
    day = date_str or today_str()
    ov_map = overrides or {}
    plan: list[dict[str, Any]] = []

    for row in rows:
        if not isinstance(row, dict):
            continue
        tid = str(row.get(id_field) or "").strip()
        if not tid:
            continue
        name = str(row.get(name_field) or tid).strip() or tid
        old_val = "" if row.get(old_field) is None else str(row.get(old_field))
        variables = var_builder(row, old_val, day)
        override_val = ov_map[tid] if tid in ov_map else None
        new_val = compute_target_text(
            mode,
            old_value=old_val,
            variables=variables,
            template=template,
            find_text=find_text,
            replace_text=replace_text,
            use_regex=use_regex,
            override=override_val,
        )
        byte_len = utf8_byte_len(new_val)
        unchanged = new_val == old_val
        if skip_unchanged and unchanged:
            action = "skip_unchanged"
        elif new_val == "":
            action = "clear"
        else:
            action = "update"

        item: dict[str, Any] = {
            "target_id": tid,
            "name": name,
            "old_value": old_val,
            "new_value": new_val,
            "byte_len": byte_len,
            "over_limit": byte_len > max_bytes,
            "unchanged": unchanged,
            "has_override": tid in ov_map,
            "action": action,
        }
        if id_field == "group_id":
            item["group_id"] = tid
            item["group_name"] = name
            item["nickname"] = str(row.get("nickname") or "")
            item["role"] = str(row.get("role") or "")
        else:
            item["user_id"] = tid
            item["nickname"] = str(row.get("nickname") or "")
        plan.append(item)
    return plan


def build_group_card_plan(
    rows: list[dict[str, Any]],
    *,
    mode: str = "set",
    template: str = "",
    find_text: str = "",
    replace_text: str = "",
    use_regex: bool = False,
    overrides: Optional[dict[str, str]] = None,
    skip_unchanged: bool = True,
    date_str: Optional[str] = None,
) -> list[dict[str, Any]]:
    """生成批量修改群名片的预览/执行计划。"""
    return _build_text_plan(
        rows,
        id_field="group_id",
        name_field="group_name",
        old_field="card",
        max_bytes=GROUP_CARD_MAX_BYTES,
        var_builder=lambda r, old_val, day: {
            "old_card": old_val,
            "group_name": str(r.get("group_name") or ""),
            "group_id": str(r.get("group_id") or ""),
            "nickname": str(r.get("nickname") or ""),
            "date": day,
        },
        mode=mode,
        template=template,
        find_text=find_text,
        replace_text=replace_text,
        use_regex=use_regex,
        overrides=overrides,
        skip_unchanged=skip_unchanged,
        date_str=date_str,
    )


def build_friend_remark_plan(
    rows: list[dict[str, Any]],
    *,
    mode: str = "set",
    template: str = "",
    find_text: str = "",
    replace_text: str = "",
    use_regex: bool = False,
    overrides: Optional[dict[str, str]] = None,
    skip_unchanged: bool = True,
    date_str: Optional[str] = None,
) -> list[dict[str, Any]]:
    """生成批量修改好友备注的预览/执行计划。"""
    return _build_text_plan(
        rows,
        id_field="user_id",
        name_field="nickname",
        old_field="remark",
        max_bytes=FRIEND_REMARK_MAX_BYTES,
        var_builder=lambda r, old_val, day: {
            "old_remark": old_val,
            "nickname": str(r.get("nickname") or ""),
            "user_id": str(r.get("user_id") or ""),
            "date": day,
        },
        mode=mode,
        template=template,
        find_text=find_text,
        replace_text=replace_text,
        use_regex=use_regex,
        overrides=overrides,
        skip_unchanged=skip_unchanged,
        date_str=date_str,
    )


def build_rollback_plan(
    snapshot: dict[str, Any],
    current_map: Optional[dict[str, str]] = None,
    *,
    skip_unchanged: bool = True,
) -> list[dict[str, Any]]:
    """将历史备份快照转换为回滚执行计划（把 old_value 作为恢复目标）。"""
    kind = str(snapshot.get("kind") or "group_card")
    max_bytes = GROUP_CARD_MAX_BYTES if kind == "group_card" else FRIEND_REMARK_MAX_BYTES
    cur_lookup = current_map or {}
    plan: list[dict[str, Any]] = []

    for entry in snapshot.get("items") or []:
        if not isinstance(entry, dict):
            continue
        tid = str(entry.get("target_id") or "").strip()
        if not tid:
            continue
        name = str(entry.get("name") or tid).strip() or tid
        restore_val = "" if entry.get("old_value") is None else str(entry.get("old_value"))
        current_val = (
            "" if cur_lookup[tid] is None else str(cur_lookup[tid])
            if tid in cur_lookup
            else ("" if entry.get("new_value") is None else str(entry.get("new_value")))
        )
        unchanged = restore_val == current_val
        if skip_unchanged and unchanged:
            action = "skip_unchanged"
        elif restore_val == "":
            action = "clear"
        else:
            action = "update"
        byte_len = utf8_byte_len(restore_val)
        plan.append(
            {
                "target_id": tid,
                "name": name,
                "old_value": current_val,
                "new_value": restore_val,
                "byte_len": byte_len,
                "over_limit": byte_len > max_bytes,
                "unchanged": unchanged,
                "has_override": False,
                "action": action,
            }
        )
    return plan


# --------------------------------------------------------------- data loaders
def resolve_onebot_self_uin(
    base_url: str,
    *,
    preferred_uin: str = "",
    access_token: str = "",
    probe_fn: Callable[..., dict[str, Any]] = probe_onebot_http,
) -> dict[str, Any]:
    """探测 OneBot/NapCat 当前登录账号，并校对界面选定 QQ 防止串号。"""
    info = probe_fn(base_url, access_token=access_token, timeout=5.0)
    if not (info.get("ok") and info.get("online")):
        err = info.get("error") or "OneBot/NapCat 服务未在线"
        raise DesktopQQError(f"OneBot 未就绪：{err}")

    active_uin = str(info.get("user_id") or "").strip()
    want_uin = str(preferred_uin or "").strip()
    if want_uin and active_uin and active_uin != want_uin:
        raise DesktopQQError(
            f"OneBot 当前登录 QQ ({active_uin}) 与界面选定账号 ({want_uin}) 不一致，已中止以防串号"
        )
    resolved = active_uin or want_uin
    if not resolved:
        raise DesktopQQError("未能从 OneBot 获取当前登录 QQ 号")
    return {
        "uin": resolved,
        "nickname": str(info.get("nickname") or "").strip(),
        "app_name": str(info.get("app_name") or "").strip(),
    }


def load_groups_with_self_cards(
    base_url: str,
    self_uin: str,
    *,
    access_token: str = "",
    no_cache: bool = False,
    max_workers: int = 5,
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
    group_list_fn: Callable[..., list[dict[str, Any]]] = fetch_onebot_group_list,
    member_info_fn: Callable[..., dict[str, Any]] = fetch_onebot_group_member_info,
) -> list[dict[str, Any]]:
    """并发拉取全部群列表及当前账号在各群的群名片与角色，单群异常不中断整体。"""
    uid = str(self_uin or "").strip()
    if not uid:
        raise ValueError("当前 QQ 号不能为空")

    groups = group_list_fn(base_url, access_token=access_token)
    total = len(groups)
    if total == 0:
        return []

    ordered_rows: list[Optional[dict[str, Any]]] = [None] * total
    workers = max(1, min(8, int(max_workers)))
    done_count = 0

    def _fetch_one(idx: int, grp: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        gid = str(grp.get("group_id") or "").strip()
        row: dict[str, Any] = {
            "group_id": gid,
            "group_name": str(grp.get("group_name") or gid).strip() or gid,
            "member_count": int(grp.get("member_count") or 0),
            "max_member_count": int(grp.get("max_member_count") or 0),
            "card": "",
            "nickname": "",
            "role": "",
            "role_label": "",
            "fetch_error": "",
        }
        if cancel_event is not None and cancel_event.is_set():
            row["fetch_error"] = "已取消"
            return idx, row
        try:
            info = member_info_fn(
                base_url,
                gid,
                uid,
                no_cache=no_cache,
                access_token=access_token,
            )
            role = str(info.get("role") or "").strip().lower()
            row["card"] = str(info.get("card") or "")
            row["nickname"] = str(info.get("nickname") or "")
            row["role"] = role
            row["role_label"] = ROLE_LABELS.get(role, role)
        except Exception as exc:
            row["fetch_error"] = str(exc)
        return idx, row

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(_fetch_one, i, g) for i, g in enumerate(groups)]
        for fut in as_completed(futures):
            idx, row = fut.result()
            ordered_rows[idx] = row
            done_count += 1
            if progress_cb is not None:
                progress_cb(done_count, total, row["group_id"])

    return [r for r in ordered_rows if r is not None]


def load_friends_list(
    base_url: str,
    *,
    access_token: str = "",
    friend_list_fn: Callable[..., list[dict[str, Any]]] = fetch_onebot_friend_list,
) -> list[dict[str, Any]]:
    """拉取好友列表并规范字段。"""
    raw = friend_list_fn(base_url, access_token=access_token)
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        uid = str(item.get("user_id") or "").strip()
        if not uid:
            continue
        out.append(
            {
                "user_id": uid,
                "nickname": str(item.get("nickname") or uid).strip() or uid,
                "remark": "" if item.get("remark") is None else str(item.get("remark")),
            }
        )
    return out


# ------------------------------------------------------------ batch execution
def _sleep_cancellable(
    sleep_fn: Callable[[float], None],
    seconds: float,
    cancel_event: Optional[threading.Event],
) -> bool:
    """分片休眠以便快速响应停止信号；未取消返回 True，已取消返回 False。"""
    delay = max(0.0, float(seconds))
    if delay <= 0:
        return not (cancel_event is not None and cancel_event.is_set())
    if sleep_fn is time.sleep and cancel_event is not None:
        deadline = time.monotonic() + delay
        while time.monotonic() < deadline:
            if cancel_event.is_set():
                return False
            time.sleep(min(0.25, max(0.0, deadline - time.monotonic())))
        return not cancel_event.is_set()
    sleep_fn(delay)
    return not (cancel_event is not None and cancel_event.is_set())


def _execute_batch_text_updates(
    *,
    kind: str,
    self_uin: str,
    plan_items: list[dict[str, Any]],
    setter_fn: Callable[[str, str], Any],
    store: Optional[AppStore] = None,
    auto_backup: bool = True,
    backup_note: str = "",
    dry_run: bool = False,
    batch_size: int = 10,
    delay_range: tuple[float, float] = (1.0, 2.2),
    batch_cooldown_range: tuple[float, float] = (12.0, 22.0),
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[int, int, str, str], None]] = None,
    log_fn: Optional[Callable[[str], None]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    log = log_fn or (lambda _msg: None)
    skipped = [item for item in plan_items if item.get("action") == "skip_unchanged"]
    actionable = [item for item in plan_items if item.get("action") != "skip_unchanged"]

    if dry_run:
        return {
            "kind": kind,
            "dry_run": True,
            "total": len(plan_items),
            "planned": len(actionable),
            "succeeded": [],
            "skipped": skipped,
            "failed": [],
            "backup_id": "",
            "cancelled": False,
        }

    backup_id = ""
    if auto_backup and store is not None and actionable:
        snap = store.save_toolbox_backup(
            self_uin,
            kind,
            actionable,
            note=backup_note or f"批量修改前自动备份（{len(actionable)} 项）",
        )
        backup_id = str(snap.get("id") or "")
        log(f"已自动创建修改前快照备份：{backup_id}（{len(actionable)} 项）")

    succeeded: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    cancelled = False
    bsize = max(1, int(batch_size))
    total = len(actionable)

    for idx, item in enumerate(actionable):
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
            log("收到停止信号，已中止剩余批量修改")
            break

        if idx > 0:
            if idx % bsize == 0:
                cd = random.uniform(batch_cooldown_range[0], batch_cooldown_range[1])
                log(f"已完成 {idx}/{total} 项，防风控分批冷却 {cd:.1f}s...")
                if not _sleep_cancellable(sleep_fn, cd, cancel_event):
                    cancelled = True
                    log("冷却期间收到停止信号，已中止任务")
                    break
            else:
                gap = random.uniform(delay_range[0], delay_range[1])
                if not _sleep_cancellable(sleep_fn, gap, cancel_event):
                    cancelled = True
                    log("等待期间收到停止信号，已中止任务")
                    break

        tid = str(item.get("target_id") or "").strip()
        name = str(item.get("name") or tid)
        new_val = "" if item.get("new_value") is None else str(item.get("new_value"))
        try:
            setter_fn(tid, new_val)
            succeeded.append(item)
            if progress_cb is not None:
                progress_cb(idx + 1, total, tid, "ok")
        except Exception as exc:
            err_item = {**item, "error": str(exc)}
            failed.append(err_item)
            if progress_cb is not None:
                progress_cb(idx + 1, total, tid, f"error:{exc}")
            log(f"修改失败 [{name} ({tid})]: {exc}")

    return {
        "kind": kind,
        "dry_run": False,
        "total": len(plan_items),
        "planned": total,
        "succeeded": succeeded,
        "skipped": skipped,
        "failed": failed,
        "backup_id": backup_id,
        "cancelled": cancelled,
    }


def execute_batch_group_cards(
    base_url: str,
    self_uin: str,
    plan_items: list[dict[str, Any]],
    *,
    access_token: str = "",
    store: Optional[AppStore] = None,
    auto_backup: bool = True,
    backup_note: str = "",
    dry_run: bool = False,
    batch_size: int = 10,
    delay_range: tuple[float, float] = (1.0, 2.2),
    batch_cooldown_range: tuple[float, float] = (12.0, 22.0),
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[int, int, str, str], None]] = None,
    log_fn: Optional[Callable[[str], None]] = None,
    card_setter: Callable[..., dict[str, Any]] = set_onebot_group_card,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """执行跨群批量修改自己的群名片（含防风控分批冷却、Dry-Run 与修改前自动备份）。"""
    uid = str(self_uin or "").strip()
    if not uid:
        raise ValueError("当前 QQ 号不能为空")
    return _execute_batch_text_updates(
        kind="group_card",
        self_uin=uid,
        plan_items=plan_items,
        setter_fn=lambda gid, new_card: card_setter(
            base_url, gid, uid, new_card, access_token=access_token
        ),
        store=store,
        auto_backup=auto_backup,
        backup_note=backup_note,
        dry_run=dry_run,
        batch_size=batch_size,
        delay_range=delay_range,
        batch_cooldown_range=batch_cooldown_range,
        cancel_event=cancel_event,
        progress_cb=progress_cb,
        log_fn=log_fn,
        sleep_fn=sleep_fn,
    )


def execute_batch_friend_remarks(
    base_url: str,
    self_uin: str,
    plan_items: list[dict[str, Any]],
    *,
    access_token: str = "",
    store: Optional[AppStore] = None,
    auto_backup: bool = True,
    backup_note: str = "",
    dry_run: bool = False,
    batch_size: int = 10,
    delay_range: tuple[float, float] = (1.0, 2.2),
    batch_cooldown_range: tuple[float, float] = (12.0, 22.0),
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[int, int, str, str], None]] = None,
    log_fn: Optional[Callable[[str], None]] = None,
    remark_setter: Callable[..., dict[str, Any]] = set_napcat_friend_remark,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """执行批量修改好友备注（含防风控分批冷却、Dry-Run 与修改前自动备份）。"""
    uid = str(self_uin or "").strip()
    if not uid:
        raise ValueError("当前 QQ 号不能为空")
    return _execute_batch_text_updates(
        kind="friend_remark",
        self_uin=uid,
        plan_items=plan_items,
        setter_fn=lambda target_uid, new_remark: remark_setter(
            base_url, target_uid, new_remark, access_token=access_token
        ),
        store=store,
        auto_backup=auto_backup,
        backup_note=backup_note,
        dry_run=dry_run,
        batch_size=batch_size,
        delay_range=delay_range,
        batch_cooldown_range=batch_cooldown_range,
        cancel_event=cancel_event,
        progress_cb=progress_cb,
        log_fn=log_fn,
        sleep_fn=sleep_fn,
    )


def execute_batch_group_leave(
    base_url: str,
    self_uin: str,
    target_groups: list[dict[str, Any]],
    *,
    access_token: str = "",
    confirm_token: str = "",
    dry_run: bool = False,
    batch_size: int = 5,
    delay_range: tuple[float, float] = (2.5, 4.5),
    batch_cooldown_range: tuple[float, float] = (20.0, 35.0),
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[int, int, str, str], None]] = None,
    log_fn: Optional[Callable[[str], None]] = None,
    leave_fn: Callable[..., dict[str, Any]] = set_onebot_group_leave,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """执行严格防误退的批量退群：自动跳过群主群、永久禁止解散群、强制二次确认口令。"""
    del self_uin  # 保留统一签名，防串号已在入口校验
    log = log_fn or (lambda _msg: None)
    skipped_owner: list[dict[str, Any]] = []
    actionable: list[dict[str, Any]] = []

    for grp in target_groups or []:
        if not isinstance(grp, dict):
            continue
        gid = str(grp.get("group_id") or "").strip()
        if not gid:
            continue
        role = str(grp.get("role") or "").strip().lower()
        if role == "owner":
            skipped_owner.append(grp)
            continue
        actionable.append(grp)

    if dry_run:
        return {
            "dry_run": True,
            "total": len(target_groups or []),
            "planned": len(actionable),
            "succeeded": [],
            "skipped_owner": skipped_owner,
            "failed": [],
            "cancelled": False,
        }

    if not actionable:
        return {
            "dry_run": False,
            "total": len(target_groups or []),
            "planned": 0,
            "succeeded": [],
            "skipped_owner": skipped_owner,
            "failed": [],
            "cancelled": False,
        }

    tok = str(confirm_token or "").strip().upper()
    if tok not in (str(len(actionable)), "CONFIRM"):
        raise ValueError(
            f"批量退群二次确认口令无效：请输入待退群数 '{len(actionable)}' 或 'CONFIRM'"
        )

    succeeded: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    cancelled = False
    bsize = max(1, int(batch_size))
    total = len(actionable)

    for idx, grp in enumerate(actionable):
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
            log("收到停止信号，已中止剩余退群操作")
            break

        if idx > 0:
            if idx % bsize == 0:
                cd = random.uniform(batch_cooldown_range[0], batch_cooldown_range[1])
                log(f"已处理 {idx}/{total} 个群，退群防风控冷却 {cd:.1f}s...")
                if not _sleep_cancellable(sleep_fn, cd, cancel_event):
                    cancelled = True
                    log("冷却期间收到停止信号，已中止退群")
                    break
            else:
                gap = random.uniform(delay_range[0], delay_range[1])
                if not _sleep_cancellable(sleep_fn, gap, cancel_event):
                    cancelled = True
                    log("等待期间收到停止信号，已中止退群")
                    break

        gid = str(grp.get("group_id") or "").strip()
        gname = str(grp.get("group_name") or gid)
        try:
            leave_fn(base_url, gid, is_dismiss=False, access_token=access_token)
            succeeded.append(grp)
            if progress_cb is not None:
                progress_cb(idx + 1, total, gid, "ok")
        except Exception as exc:
            failed.append({**grp, "error": str(exc)})
            if progress_cb is not None:
                progress_cb(idx + 1, total, gid, f"error:{exc}")
            log(f"退群失败 [{gname} ({gid})]: {exc}")

    return {
        "dry_run": False,
        "total": len(target_groups or []),
        "planned": total,
        "succeeded": succeeded,
        "skipped_owner": skipped_owner,
        "failed": failed,
        "cancelled": cancelled,
    }


# --------------------------------------------------------------- data exports
def format_unix_ts(ts: Any) -> str:
    """将 Unix 秒级时间戳格式化为本地日期时间字符串；无效或 <=0 返回空串。"""
    try:
        val = int(ts or 0)
    except (TypeError, ValueError):
        return ""
    if val <= 0:
        return ""
    try:
        return datetime.fromtimestamp(val).strftime("%Y-%m-%d %H:%M:%S")
    except (OverflowError, OSError, ValueError):
        return ""


def _atomic_write_text(path: Path, content: str, *, encoding: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp_path.write_text(content, encoding=encoding)
    os.replace(tmp_path, path)
    return path


def export_rows_to_csv(
    path: str | Path,
    rows: list[dict[str, Any]],
    columns: list[tuple[str, str]],
) -> Path:
    """将结构化数据导出为 UTF-8 BOM CSV，确保 Windows Excel 直接双击不乱码。"""
    target = Path(path)
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow([header for _, header in columns])
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        writer.writerow(["" if row.get(key) is None else str(row.get(key)) for key, _ in columns])
    return _atomic_write_text(target, buf.getvalue(), encoding="utf-8-sig")


def export_rows_to_json(
    path: str | Path,
    rows: list[dict[str, Any]],
    *,
    meta: Optional[dict[str, Any]] = None,
) -> Path:
    """将结构化数据导出为格式化 UTF-8 JSON。"""
    target = Path(path)
    payload: dict[str, Any] = {
        "exported_at": datetime.now().isoformat(timespec="seconds"),
        "count": len(rows or []),
        "items": list(rows or []),
    }
    if meta:
        payload["meta"] = dict(meta)
    content = json.dumps(payload, ensure_ascii=False, indent=2)
    return _atomic_write_text(target, content, encoding="utf-8")
