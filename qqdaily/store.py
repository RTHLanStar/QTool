"""本地配置与每日任务状态持久化存储。

将用户配置（data/config.json）与按账号/日期归档的执行状态（data/state.json）
通过线程锁与临时文件原子替换安全落盘，实现按日幂等去重、会话缓存与脱敏历史记录。
"""

from __future__ import annotations

import copy
import json
import os
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Optional

DEFAULT_DATA_DIR = Path(__file__).resolve().parent.parent / "data"

DEFAULT_CONFIG: dict[str, Any] = {
    "selected_uin": "",
    "enabled_tasks": ["checkin", "publish", "like"],
    "publish_texts": [
        "今天也要好好生活，按时打卡。",
        "日拱一卒，平安顺遂。",
        "保持好心情，继续前行。",
    ],
    "publish_visibility": "private",
    "like_max_count": 3,
    "like_delay_min": 1.5,
    "like_delay_max": 3.5,
    "headless": True,
    "schedule_enabled": False,
    "schedule_time": "09:00",
    # P1/P2 扩展任务安全默认值
    "music_auto_exchange_level": False,
    "bodian_uid": "",
    "bodian_token": "",
    "bodian_device_id": "",
    "add_friend_whitelist": [],
    "add_friend_max_count": 1,
    "add_friend_message": "日常互加验证",
    "add_friend_use_official_bots": True,
    "add_friend_auto_delete_bot": True,
    "add_friend_channel": "desktop",
    "qzone_visit_targets": [],
    "qzone_visit_max_count": 5,
    "qun_checkin_groups": [],
    "qun_checkin_message": "每日打卡",
    "qun_checkin_mode": "auto",
    "qun_checkin_napcat_sign": True,
    "card_like_targets": [],
    "card_like_auto_reply": True,
    "card_like_times": 10,
    "card_like_max_friends": 10,
    "friend_fire_targets": [],
    "friend_fire_mode": "poke",
    "friend_fire_message": "每日续火 {date}",
    "friend_fire_max_count": 5,
    "onebot_http_url": "",
    "onebot_access_token": "",
    "onebot_local_engine": "builtin",
    "onebot_local_port": 3000,
    "onebot_local_webui_port": 3080,
    "onebot_napcat_webui_port": 6099,
    "onebot_auto_embed": True,
}

# 禁止落盘到执行历史（history）与普通每日任务摘要（daily_tasks）中的敏感键名
_SENSITIVE_KEYS = frozenset(
    {
        "musickey",
        "refresh_key",
        "refresh_token",
        "qm_keyst",
        "qqmusic_key",
        "bodian_token",
        "onebot_access_token",
        "access_token",
        "auth_token",
        "webui_token",
        "token",
        "p_skey",
        "skey",
        "clientkey",
        "pt4_token",
        "cookies",
        "music_session",
        "bodian_credentials",
        "bodian_session",
        "bodian_auth",
    }
)


def today_str(now: Optional[datetime] = None) -> str:
    """返回本地日期 YYYY-MM-DD。"""
    return (now or datetime.now()).strftime("%Y-%m-%d")


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    content = json.dumps(data, ensure_ascii=False, indent=2)
    tmp_path.write_text(content, encoding="utf-8")
    os.replace(tmp_path, path)


def _read_json(path: Path, fallback: Any) -> Any:
    if not path.exists():
        return copy.deepcopy(fallback)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return copy.deepcopy(fallback)


def _strip_sensitive_fields(value: Any) -> Any:
    """递归移除历史记录与每日任务摘要中的敏感凭证键，防止明文泄漏。"""
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            if str(k).lower() in _SENSITIVE_KEYS:
                continue
            cleaned[k] = _strip_sensitive_fields(v)
        return cleaned
    if isinstance(value, list):
        return [_strip_sensitive_fields(item) for item in value]
    return value


def _normalize_config(cfg: dict[str, Any]) -> dict[str, Any]:
    if cfg.get("publish_visibility") not in ("private", "friends", "public"):
        cfg["publish_visibility"] = "private"
    if not cfg.get("publish_texts"):
        cfg["publish_texts"] = list(DEFAULT_CONFIG["publish_texts"])

    # 等级加速兑换必须显式为布尔 True，防字符串 "false" 误开启
    cfg["music_auto_exchange_level"] = cfg.get("music_auto_exchange_level") is True

    # 白名单与群号列表规范为 list
    for list_key in ("add_friend_whitelist", "qzone_visit_targets", "qun_checkin_groups", "card_like_targets", "friend_fire_targets"):
        val = cfg.get(list_key)
        if not isinstance(val, list):
            cfg[list_key] = []

    # 加好友单日上限硬性约束在 [1, 3]
    try:
        af_max = int(cfg.get("add_friend_max_count", 1))
    except (TypeError, ValueError):
        af_max = 1
    cfg["add_friend_max_count"] = max(1, min(3, af_max))

    # 空间互访单日上限保底 >= 1
    try:
        visit_max = int(cfg.get("qzone_visit_max_count", 5))
    except (TypeError, ValueError):
        visit_max = 5
    cfg["qzone_visit_max_count"] = max(1, visit_max)

    # NapCat 名片赞与好友续火参数规范化
    cfg["qun_checkin_napcat_sign"] = cfg.get("qun_checkin_napcat_sign", True) is not False
    cfg["card_like_auto_reply"] = cfg.get("card_like_auto_reply", True) is not False
    for int_key, dflt, lo, hi in (
        ("card_like_times", 10, 1, 10),
        ("card_like_max_friends", 10, 1, 20),
        ("friend_fire_max_count", 5, 1, 10),
    ):
        try:
            v = int(cfg.get(int_key, dflt))
        except (TypeError, ValueError):
            v = dflt
        cfg[int_key] = max(lo, min(hi, v))
    fmode = str(cfg.get("friend_fire_mode") or "poke").strip().lower()
    cfg["friend_fire_mode"] = fmode if fmode in ("poke", "message", "both") else "poke"

    # 本地 OneBot 引擎、自启内嵌与端口校验
    cfg["onebot_auto_embed"] = cfg.get("onebot_auto_embed", True) is not False
    engine = str(cfg.get("onebot_local_engine") or "builtin").strip().lower()
    cfg["onebot_local_engine"] = engine if engine in ("builtin", "napcat", "llbot", "lagrange") else "builtin"
    for port_key, default_port in (
        ("onebot_local_port", 3000),
        ("onebot_local_webui_port", 3080),
        ("onebot_napcat_webui_port", 6099),
    ):
        try:
            p = int(cfg.get(port_key, default_port))
        except (TypeError, ValueError):
            p = default_port
        cfg[port_key] = p if 1024 <= p <= 65535 else default_port

    return cfg


class AppStore:
    """线程安全的本地 JSON 配置与状态存储。"""

    def __init__(self, data_dir: Optional[Path | str] = None):
        self.data_dir = Path(data_dir) if data_dir else DEFAULT_DATA_DIR
        self.config_path = self.data_dir / "config.json"
        self.state_path = self.data_dir / "state.json"
        self.toolbox_backups_path = self.data_dir / "toolbox_backups.json"
        self._lock = threading.RLock()

    # ----------------------------------------------------------------- config
    def load_config(self) -> dict[str, Any]:
        with self._lock:
            raw = _read_json(self.config_path, {})
            cfg = copy.deepcopy(DEFAULT_CONFIG)
            if isinstance(raw, dict):
                for key, value in raw.items():
                    if key in cfg and value is not None:
                        cfg[key] = value
            return _normalize_config(cfg)

    def save_config(self, config: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            merged = copy.deepcopy(DEFAULT_CONFIG)
            if isinstance(config, dict):
                merged.update(config)
            merged = _normalize_config(merged)
            _atomic_write_json(self.config_path, merged)
            return merged

    # ------------------------------------------------------------------ state
    def _load_state_unlocked(self) -> dict[str, Any]:
        raw = _read_json(self.state_path, {"accounts": {}, "history": []})
        if not isinstance(raw, dict):
            raw = {"accounts": {}, "history": []}
        raw.setdefault("accounts", {})
        raw.setdefault("history", [])
        return raw

    def _save_state_unlocked(self, state: dict[str, Any]) -> None:
        _atomic_write_json(self.state_path, state)

    def _ensure_account(self, state: dict[str, Any], uin: str) -> dict[str, Any]:
        accounts = state.setdefault("accounts", {})
        acc = accounts.setdefault(str(uin), {})
        acc.setdefault("checkin", {})
        acc.setdefault("publish", {})
        acc.setdefault("likes", {})
        acc.setdefault("add_friend", {})
        acc.setdefault("daily_tasks", {})
        acc.setdefault("last_schedule_date", "")
        return acc

    def get_account_state(self, uin: str) -> dict[str, Any]:
        with self._lock:
            state = self._load_state_unlocked()
            acc = copy.deepcopy(state.get("accounts", {}).get(str(uin), {}))
            return acc

    # ------------------------------------------------------ generic daily tasks
    def get_task_state_today(
        self,
        uin: str,
        task_key: str,
        date_str: Optional[str] = None,
    ) -> dict[str, Any]:
        """获取指定任务在当日的状态记录（优先读取 daily_tasks，兼容旧顶层键）。"""
        day = date_str or today_str()
        key = str(task_key or "").strip()
        if not key:
            return {}
        with self._lock:
            acc = self.get_account_state(uin)
            daily_map = acc.get("daily_tasks")
            if isinstance(daily_map, dict):
                task_map = daily_map.get(key)
                if isinstance(task_map, dict) and isinstance(task_map.get(day), dict):
                    return copy.deepcopy(task_map[day])
            legacy_map = acc.get(key)
            if isinstance(legacy_map, dict) and isinstance(legacy_map.get(day), dict):
                return copy.deepcopy(legacy_map[day])
            return {}

    def has_task_done_today(
        self,
        uin: str,
        task_key: str,
        date_str: Optional[str] = None,
    ) -> bool:
        """检查指定任务今日是否已成功完成（通用按日幂等判断）。"""
        rec = self.get_task_state_today(uin, task_key, date_str=date_str)
        return bool(rec and rec.get("success"))

    def record_task_done(
        self,
        uin: str,
        task_key: str,
        payload: Optional[dict[str, Any]] = None,
        date_str: Optional[str] = None,
    ) -> None:
        """记录指定任务今日已完成（自动剔除敏感字段后写入 daily_tasks）。"""
        day = date_str or today_str()
        key = str(task_key or "").strip()
        if not key:
            return
        sanitized = _strip_sensitive_fields(dict(payload)) if isinstance(payload, dict) else {}
        sanitized["success"] = True
        sanitized.setdefault("updated_at", datetime.now().isoformat(timespec="seconds"))

        with self._lock:
            state = self._load_state_unlocked()
            acc = self._ensure_account(state, uin)
            daily_tasks = acc.setdefault("daily_tasks", {})
            task_bucket = daily_tasks.setdefault(key, {})
            task_bucket[day] = sanitized
            # 若旧版顶层节点已存在同日记录，同步刷新避免兼容读取命中旧缓存
            if isinstance(acc.get(key), dict) and day in acc[key]:
                acc[key][day] = copy.deepcopy(sanitized)
            self._save_state_unlocked(state)

    # --------------------------------------------------------------- checkin
    def has_checked_in_today(
        self, uin: str, date_str: Optional[str] = None
    ) -> bool:
        day = date_str or today_str()
        with self._lock:
            acc = self.get_account_state(uin)
            rec = acc.get("checkin", {}).get(day)
            return bool(rec and rec.get("success"))

    def record_checkin(
        self,
        uin: str,
        user_rank: Any,
        friend_rank: Any,
        date_str: Optional[str] = None,
    ) -> None:
        day = date_str or today_str()
        with self._lock:
            state = self._load_state_unlocked()
            acc = self._ensure_account(state, uin)
            acc["checkin"][day] = {
                "success": True,
                "user_rank": user_rank,
                "friend_rank": friend_rank,
                "updated_at": datetime.now().isoformat(timespec="seconds"),
            }
            self._save_state_unlocked(state)

    # --------------------------------------------------------------- publish
    def has_published_today(
        self, uin: str, date_str: Optional[str] = None
    ) -> bool:
        day = date_str or today_str()
        with self._lock:
            acc = self.get_account_state(uin)
            rec = acc.get("publish", {}).get(day)
            return bool(rec and not rec.get("deleted"))

    def record_publish(
        self,
        uin: str,
        tid: str,
        content: str,
        visibility: str,
        date_str: Optional[str] = None,
    ) -> None:
        day = date_str or today_str()
        with self._lock:
            state = self._load_state_unlocked()
            acc = self._ensure_account(state, uin)
            acc["publish"][day] = {
                "tid": tid,
                "content": content,
                "visibility": visibility,
                "deleted": False,
                "created_at": datetime.now().isoformat(timespec="seconds"),
            }
            self._save_state_unlocked(state)

    def get_last_publish(self, uin: str) -> Optional[dict[str, Any]]:
        with self._lock:
            acc = self.get_account_state(uin)
            pub_map = acc.get("publish", {})
            for day in sorted(pub_map.keys(), reverse=True):
                rec = pub_map[day]
                if rec and not rec.get("deleted"):
                    out = dict(rec)
                    out["date"] = day
                    return out
            return None

    def mark_publish_deleted(
        self, uin: str, tid: Optional[str] = None
    ) -> bool:
        with self._lock:
            state = self._load_state_unlocked()
            acc = self._ensure_account(state, uin)
            pub_map = acc.get("publish", {})
            updated = False
            for day in sorted(pub_map.keys(), reverse=True):
                rec = pub_map[day]
                if not rec or rec.get("deleted"):
                    continue
                if tid is None or rec.get("tid") == tid:
                    rec["deleted"] = True
                    rec["deleted_at"] = datetime.now().isoformat(timespec="seconds")
                    updated = True
                    break
            if updated:
                self._save_state_unlocked(state)
            return updated

    # ----------------------------------------------------------------- likes
    def get_liked_keys_today(
        self, uin: str, date_str: Optional[str] = None
    ) -> set[str]:
        day = date_str or today_str()
        with self._lock:
            acc = self.get_account_state(uin)
            return set(acc.get("likes", {}).get(day, []))

    def record_likes(
        self,
        uin: str,
        unikeys: Iterable[str],
        date_str: Optional[str] = None,
    ) -> None:
        day = date_str or today_str()
        with self._lock:
            state = self._load_state_unlocked()
            acc = self._ensure_account(state, uin)
            existing = list(acc["likes"].get(day, []))
            seen = set(existing)
            for key in unikeys:
                if key and key not in seen:
                    existing.append(key)
                    seen.add(key)
            acc["likes"][day] = existing
            self._save_state_unlocked(state)

    # ------------------------------------------------------------- ti_signin
    def has_ti_signed_today(
        self, uin: str, date_str: Optional[str] = None
    ) -> bool:
        return self.has_task_done_today(uin, "ti_signin", date_str=date_str)

    def record_ti_signin(
        self,
        uin: str,
        info: Optional[dict[str, Any]] = None,
        date_str: Optional[str] = None,
    ) -> None:
        self.record_task_done(uin, "ti_signin", info, date_str=date_str)

    # ----------------------------------------------------------------- music
    def get_music_session(self, uin: str) -> Optional[dict[str, Any]]:
        """读取指定 QQ 账号缓存的 QQ 音乐会话（music_session）。"""
        with self._lock:
            acc = self.get_account_state(uin)
            sess = acc.get("music_session")
            return copy.deepcopy(sess) if isinstance(sess, dict) else None

    def save_music_session(
        self, uin: str, music_session: dict[str, Any]
    ) -> None:
        """持久化 QQ 音乐会话到账号状态（仅存于账号会话字段，不写入执行历史）。"""
        if not isinstance(music_session, dict):
            return
        payload = copy.deepcopy(music_session)
        payload.setdefault("updated_at", datetime.now().isoformat(timespec="seconds"))
        with self._lock:
            state = self._load_state_unlocked()
            acc = self._ensure_account(state, uin)
            acc["music_session"] = payload
            self._save_state_unlocked(state)

    def has_music_done_today(
        self, uin: str, date_str: Optional[str] = None
    ) -> bool:
        return self.has_task_done_today(uin, "music", date_str=date_str)

    def record_music(
        self,
        uin: str,
        summary: Optional[dict[str, Any]] = None,
        date_str: Optional[str] = None,
    ) -> None:
        self.record_task_done(uin, "music", summary, date_str=date_str)

    # --------------------------------------------------------------- welfare
    def has_welfare_today(
        self, uin: str, date_str: Optional[str] = None
    ) -> bool:
        return self.has_task_done_today(uin, "welfare", date_str=date_str)

    def record_welfare(
        self,
        uin: str,
        info: Optional[dict[str, Any]] = None,
        date_str: Optional[str] = None,
    ) -> None:
        self.record_task_done(uin, "welfare", info, date_str=date_str)

    # ---------------------------------------------------------------- bodian
    def get_bodian_credentials(self, uin: str) -> Optional[dict[str, Any]]:
        """读取指定账号持久化的波点音乐独立凭据（uid/token/device_id）。"""
        with self._lock:
            acc = self.get_account_state(uin)
            for field_name in ("bodian_credentials", "bodian_session", "bodian_auth"):
                cand = acc.get(field_name)
                if isinstance(cand, dict) and cand:
                    return copy.deepcopy(cand)
            return None

    def save_bodian_credentials(
        self, uin: str, creds: dict[str, Any]
    ) -> None:
        """持久化波点音乐独立凭据到账号状态（仅存于账号凭据字段，不写入执行历史）。"""
        if not isinstance(creds, dict):
            return
        payload = {
            "bodian_uid": str(creds.get("bodian_uid") or creds.get("uid") or "").strip(),
            "bodian_token": str(
                creds.get("bodian_token") or creds.get("token") or ""
            ).strip(),
            "bodian_device_id": str(
                creds.get("bodian_device_id") or creds.get("device_id") or ""
            ).strip(),
            "nickname": str(creds.get("nickname") or ""),
            "updated_at": str(
                creds.get("updated_at")
                or datetime.now().isoformat(timespec="seconds")
            ),
        }
        with self._lock:
            state = self._load_state_unlocked()
            acc = self._ensure_account(state, uin)
            acc["bodian_credentials"] = payload
            self._save_state_unlocked(state)

    def has_bodian_done_today(
        self, uin: str, date_str: Optional[str] = None
    ) -> bool:
        return self.has_task_done_today(uin, "bodian", date_str=date_str)

    def record_bodian(
        self,
        uin: str,
        info: Optional[dict[str, Any]] = None,
        date_str: Optional[str] = None,
    ) -> None:
        self.record_task_done(uin, "bodian", info, date_str=date_str)

    # ------------------------------------------------------------ add_friend
    def get_added_friends_today(
        self, uin: str, date_str: Optional[str] = None
    ) -> set[str]:
        day = date_str or today_str()
        with self._lock:
            acc = self.get_account_state(uin)
            rec = (acc.get("add_friend") or {}).get(day)
            if isinstance(rec, list):
                return {str(x).strip() for x in rec if str(x).strip()}
            if isinstance(rec, dict):
                return {
                    str(x).strip()
                    for x in (rec.get("uins") or [])
                    if str(x).strip()
                }
            return set()

    def record_added_friends(
        self,
        uin: str,
        target_uins: Iterable[str],
        date_str: Optional[str] = None,
    ) -> None:
        targets = [str(x).strip() for x in target_uins if str(x).strip()]
        if not targets:
            return
        day = date_str or today_str()
        with self._lock:
            state = self._load_state_unlocked()
            acc = self._ensure_account(state, uin)
            af_map = acc.setdefault("add_friend", {})
            existing_rec = af_map.get(day)
            if isinstance(existing_rec, list):
                existing_list = [str(x).strip() for x in existing_rec if str(x).strip()]
            elif isinstance(existing_rec, dict):
                existing_list = [
                    str(x).strip()
                    for x in (existing_rec.get("uins") or [])
                    if str(x).strip()
                ]
            else:
                existing_list = []

            seen = set(existing_list)
            for item in targets:
                if item not in seen:
                    existing_list.append(item)
                    seen.add(item)

            af_map[day] = {
                "uins": existing_list,
                "count": len(existing_list),
                "updated_at": datetime.now().isoformat(timespec="seconds"),
            }
            self._save_state_unlocked(state)

    # -------------------------------------------------------------- schedule
    def should_run_schedule(
        self,
        uin: str,
        schedule_time: str,
        now: Optional[datetime] = None,
    ) -> bool:
        current = now or datetime.now()
        try:
            hh, mm = [int(part) for part in schedule_time.strip().split(":", 1)]
            if not (0 <= hh <= 23 and 0 <= mm <= 59):
                return False
        except Exception:
            return False

        target = current.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if current < target:
            return False

        day = today_str(current)
        with self._lock:
            acc = self.get_account_state(uin)
            return acc.get("last_schedule_date") != day

    def mark_schedule_run(
        self, uin: str, date_str: Optional[str] = None
    ) -> None:
        day = date_str or today_str()
        with self._lock:
            state = self._load_state_unlocked()
            acc = self._ensure_account(state, uin)
            acc["last_schedule_date"] = day
            self._save_state_unlocked(state)

    # --------------------------------------------------------------- history
    def append_history(self, entry: dict[str, Any], limit: int = 50) -> None:
        with self._lock:
            state = self._load_state_unlocked()
            history = list(state.get("history", []))
            record = _strip_sensitive_fields(dict(entry))
            record.setdefault("time", datetime.now().isoformat(timespec="seconds"))
            history.insert(0, record)
            state["history"] = history[:limit]
            self._save_state_unlocked(state)

    def get_history(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            state = self._load_state_unlocked()
            return copy.deepcopy(state.get("history", [])[:limit])

    # ------------------------------------------------------- toolbox backups
    @staticmethod
    def _validate_backup_kind(kind: str) -> str:
        k = str(kind or "").strip().lower()
        if k not in ("group_card", "friend_remark"):
            raise ValueError(f"不支持的快照类型: {kind!r}")
        return k

    def _load_toolbox_backups_unlocked(self) -> dict[str, Any]:
        raw = _read_json(self.toolbox_backups_path, {"accounts": {}})
        if not isinstance(raw, dict):
            raw = {"accounts": {}}
        if not isinstance(raw.get("accounts"), dict):
            raw["accounts"] = {}
        return raw

    def _save_toolbox_backups_unlocked(self, data: dict[str, Any]) -> None:
        _atomic_write_json(self.toolbox_backups_path, data)

    def save_toolbox_backup(
        self,
        uin: str,
        kind: str,
        items: list[dict[str, Any]],
        *,
        note: str = "",
        max_keep: int = 20,
    ) -> dict[str, Any]:
        """保存一次工具箱修改前的快照备份（按 uin + kind 隔离，保留最近 max_keep 份）。"""
        uid = str(uin or "").strip()
        if not uid:
            raise ValueError("保存快照备份时 QQ 号不能为空")
        valid_kind = self._validate_backup_kind(kind)
        keep_limit = max(1, int(max_keep))

        norm_items: list[dict[str, Any]] = []
        for item in items or []:
            if not isinstance(item, dict):
                continue
            tid = str(item.get("target_id") or "").strip()
            if not tid:
                continue
            norm_items.append(
                {
                    "target_id": tid,
                    "name": str(item.get("name") or tid),
                    "old_value": "" if item.get("old_value") is None else str(item.get("old_value")),
                    "new_value": "" if item.get("new_value") is None else str(item.get("new_value")),
                }
            )

        now = datetime.now()
        snapshot = _strip_sensitive_fields(
            {
                "id": f"{now.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}",
                "uin": uid,
                "kind": valid_kind,
                "created_at": now.isoformat(timespec="seconds"),
                "note": str(note or "").strip(),
                "count": len(norm_items),
                "items": norm_items,
            }
        )

        with self._lock:
            store_data = self._load_toolbox_backups_unlocked()
            acct_bucket = store_data["accounts"].setdefault(uid, {})
            if not isinstance(acct_bucket, dict):
                acct_bucket = {}
                store_data["accounts"][uid] = acct_bucket
            kind_list = acct_bucket.get(valid_kind)
            if not isinstance(kind_list, list):
                kind_list = []
            kind_list.insert(0, snapshot)
            acct_bucket[valid_kind] = kind_list[:keep_limit]
            self._save_toolbox_backups_unlocked(store_data)

        return copy.deepcopy(snapshot)

    def list_toolbox_backups(
        self, uin: str, kind: str, *, limit: int = 20
    ) -> list[dict[str, Any]]:
        """列出指定账号与类型的工具箱快照（按时间倒序）。"""
        uid = str(uin or "").strip()
        if not uid:
            return []
        valid_kind = self._validate_backup_kind(kind)
        lim = max(1, int(limit))
        with self._lock:
            store_data = self._load_toolbox_backups_unlocked()
            acct_bucket = store_data.get("accounts", {}).get(uid)
            if not isinstance(acct_bucket, dict):
                return []
            kind_list = acct_bucket.get(valid_kind)
            if not isinstance(kind_list, list):
                return []
            return copy.deepcopy([x for x in kind_list if isinstance(x, dict)][:lim])

    def get_toolbox_backup(
        self, uin: str, kind: str, backup_id: str
    ) -> Optional[dict[str, Any]]:
        """获取指定快照详情。"""
        bid = str(backup_id or "").strip()
        if not bid:
            return None
        for snap in self.list_toolbox_backups(uin, kind, limit=100):
            if snap.get("id") == bid:
                return snap
        return None

    def delete_toolbox_backup(self, uin: str, kind: str, backup_id: str) -> bool:
        """删除指定快照记录。"""
        uid = str(uin or "").strip()
        bid = str(backup_id or "").strip()
        if not uid or not bid:
            return False
        valid_kind = self._validate_backup_kind(kind)
        with self._lock:
            store_data = self._load_toolbox_backups_unlocked()
            acct_bucket = store_data.get("accounts", {}).get(uid)
            if not isinstance(acct_bucket, dict):
                return False
            kind_list = acct_bucket.get(valid_kind)
            if not isinstance(kind_list, list):
                return False
            new_list = [x for x in kind_list if not (isinstance(x, dict) and x.get("id") == bid)]
            if len(new_list) == len(kind_list):
                return False
            acct_bucket[valid_kind] = new_list
            self._save_toolbox_backups_unlocked(store_data)
            return True
