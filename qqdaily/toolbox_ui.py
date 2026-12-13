"""QQDailyTool「群与社交工具箱」Tkinter 界面模块。

包含 5 个子标签页：
  1. 🏷️ 批量改群昵称（统一 / 模板 / 查找替换 / 清空 / 逐群覆写 / 自动备份与回滚）
  2. 📝 批量改好友备注（同套引擎与自动备份回滚）
  3. 📤 数据导出（群列表 / 好友列表 / 群成员列表 -> CSV/JSON）
  4. 🚪 批量退群助手（永久禁止解散群、跳过群主、白名单保护、强二次确认）
  5. 🟢 在线状态切换（基础状态 + 趣味扩展状态 + 电池电量 + 自定义状态码）
"""

from __future__ import annotations

import re
import threading
import tkinter as tk
from datetime import datetime
from tkinter import filedialog, messagebox, ttk
from typing import Any, Callable, Optional

from .desktop_qq import (
    fetch_onebot_group_list,
    fetch_onebot_group_member_list,
    probe_onebot_http,
    set_napcat_online_status,
)
from .toolbox import (
    FRIEND_EXPORT_COLUMNS,
    FRIEND_REMARK_MAX_BYTES,
    GROUP_CARD_MAX_BYTES,
    GROUP_EXPORT_COLUMNS,
    GROUP_MEMBER_EXPORT_COLUMNS,
    ONLINE_STATUS_PRESETS,
    ROLE_LABELS,
    build_friend_remark_plan,
    build_group_card_plan,
    build_rollback_plan,
    execute_batch_friend_remarks,
    execute_batch_group_cards,
    execute_batch_group_leave,
    export_rows_to_csv,
    export_rows_to_json,
    format_unix_ts,
    load_friends_list,
    load_groups_with_self_cards,
    resolve_onebot_self_uin,
)

_FONT_UI = "Microsoft YaHei UI"

PALETTE: dict[str, str] = {
    "bg": "#F1F5F9",
    "surface": "#FFFFFF",
    "surface_muted": "#F8FAFC",
    "border": "#E2E8F0",
    "text": "#0F172A",
    "text_secondary": "#475569",
    "text_muted": "#64748B",
    "accent": "#2563EB",
    "accent_hover": "#1D4ED8",
    "accent_soft": "#EFF6FF",
    "accent_border": "#93C5FD",
    "success": "#16A34A",
    "success_bg": "#DCFCE7",
    "warning": "#D97706",
    "warning_bg": "#FEF3C7",
    "danger": "#DC2626",
    "danger_bg": "#FEE2E2",
    "info": "#2563EB",
    "info_bg": "#DBEAFE",
}


def _extract_numeric_ids(raw_text: str, *, min_len: int = 5, max_len: int = 15) -> list[str]:
    pattern = rf"(?<!\d)[1-9]\d{{{min_len - 1},{max_len - 1}}}(?!\d)"
    return list(dict.fromkeys(re.findall(pattern, raw_text or "")))


class _BatchTextEditorTab(tk.Frame):
    """可复用的批量文本编辑标签页（同时服务「批量改群昵称」与「批量改好友备注」）。"""

    def __init__(self, parent: tk.Widget, *, toolbox: "ToolboxView", kind: str):
        super().__init__(parent, bg=PALETTE["surface"], padx=12, pady=10)
        self.toolbox = toolbox
        self.kind = kind  # "group_card" | "friend_remark"
        self.is_group = kind == "group_card"
        self.max_bytes = GROUP_CARD_MAX_BYTES if self.is_group else FRIEND_REMARK_MAX_BYTES

        self.rows: list[dict[str, Any]] = []
        self.selected_ids: set[str] = set()
        self.overrides: dict[str, str] = {}
        self.row_status: dict[str, str] = {}
        self.last_failed_ids: list[str] = []
        self._plan_by_id: dict[str, dict[str, Any]] = {}
        self._visible_ids: list[str] = []
        self._active_uin: str = ""

        self._build_ui()

    @property
    def id_field(self) -> str:
        return "group_id" if self.is_group else "user_id"

    @property
    def name_field(self) -> str:
        return "group_name" if self.is_group else "nickname"

    @property
    def value_field(self) -> str:
        return "card" if self.is_group else "remark"

    @property
    def item_label(self) -> str:
        return "群" if self.is_group else "好友"

    @property
    def value_label(self) -> str:
        return "群名片" if self.is_group else "好友备注"

    def _build_ui(self) -> None:
        # 1. 顶部操作条
        top_bar = tk.Frame(self, bg=PALETTE["surface"])
        top_bar.pack(fill=tk.X, pady=(0, 8))

        self.load_btn = self.toolbox.make_btn(
            top_bar,
            text=f"🔄 加载{self.item_label}与当前{self.value_label}",
            command=self._on_load_clicked,
            bg=PALETTE["accent"],
            fg="#FFFFFF",
            hover_bg=PALETTE["accent_hover"],
            font=(_FONT_UI, 9, "bold"),
            padx=12,
            pady=5,
        )
        self.load_btn.pack(side=tk.LEFT)

        if self.is_group:
            self.toolbox.make_btn(
                top_bar,
                text="⚡ 导入群打卡白名单",
                command=self._on_import_qun_whitelist,
                bg=PALETTE["success_bg"],
                fg=PALETTE["success"],
                hover_bg="#BBF7D0",
                font=(_FONT_UI, 8, "bold"),
                padx=10,
                pady=5,
            ).pack(side=tk.LEFT, padx=(8, 0))

        self.toolbox.make_btn(
            top_bar,
            text="📋 批量粘贴" + ("群号" if self.is_group else "QQ号"),
            command=self._on_paste_ids,
            bg=PALETTE["accent_soft"],
            fg=PALETTE["accent"],
            hover_bg="#DBEAFE",
            font=(_FONT_UI, 8, "bold"),
            padx=10,
            pady=5,
        ).pack(side=tk.LEFT, padx=(8, 0))

        self.toolbox.make_btn(
            top_bar,
            text="⏪ 备份与回滚",
            command=self._open_backup_dialog,
            bg=PALETTE["warning_bg"],
            fg=PALETTE["warning"],
            hover_bg="#FDE68A",
            font=(_FONT_UI, 8, "bold"),
            padx=10,
            pady=5,
        ).pack(side=tk.RIGHT)

        # 2. 筛选条与批量勾选操作
        filter_bar = tk.Frame(self, bg=PALETTE["surface"])
        filter_bar.pack(fill=tk.X, pady=(0, 8))

        tk.Label(filter_bar, text="搜索:", bg=PALETTE["surface"], fg=PALETTE["text"]).pack(side=tk.LEFT)
        self.search_var = tk.StringVar()
        ttk.Entry(filter_bar, textvariable=self.search_var, width=22, style="Modern.TEntry").pack(
            side=tk.LEFT, padx=(5, 8)
        )

        self.has_val_filter_var = tk.StringVar(value="全部")
        ttk.Combobox(
            filter_bar,
            textvariable=self.has_val_filter_var,
            values=["全部", f"仅已有{self.value_label}", f"仅未设{self.value_label}"],
            state="readonly",
            width=14,
            style="Modern.TCombobox",
        ).pack(side=tk.LEFT, padx=(0, 8))

        self.only_selected_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            filter_bar,
            text="仅看已选",
            variable=self.only_selected_var,
            style="Setting.TCheckbutton",
        ).pack(side=tk.LEFT, padx=(0, 8))

        for txt, fn in (
            ("全选当前筛选", self._select_visible),
            ("取消当前筛选", self._unselect_visible),
            ("反选当前", self._invert_visible),
            ("清空勾选", self._clear_selection),
        ):
            self.toolbox.make_btn(
                filter_bar,
                text=txt,
                command=fn,
                bg=PALETTE["surface_muted"],
                fg=PALETTE["text_secondary"],
                hover_bg=PALETTE["accent_soft"],
                font=(_FONT_UI, 8),
                padx=8,
                pady=3,
                border_color=PALETTE["border"],
            ).pack(side=tk.LEFT, padx=(0, 5))

        # 3. 规则配置卡片
        rule_card = tk.Frame(
            self,
            bg=PALETTE["surface_muted"],
            padx=10,
            pady=8,
            highlightthickness=1,
            highlightbackground=PALETTE["border"],
        )
        rule_card.pack(fill=tk.X, pady=(0, 8))

        mode_row = tk.Frame(rule_card, bg=PALETTE["surface_muted"])
        mode_row.pack(fill=tk.X, pady=(0, 6))

        tk.Label(
            mode_row,
            text="修改规则:",
            bg=PALETTE["surface_muted"],
            fg=PALETTE["text"],
            font=(_FONT_UI, 9, "bold"),
        ).pack(side=tk.LEFT, padx=(0, 8))

        self.mode_var = tk.StringVar(value="set")
        for val, lbl in (
            ("set", "统一/模板设置"),
            ("replace", "查找替换"),
            ("clear", "清空恢复默认"),
        ):
            tk.Radiobutton(
                mode_row,
                text=lbl,
                value=val,
                variable=self.mode_var,
                command=self._on_rule_mode_changed,
                bg=PALETTE["surface_muted"],
                fg=PALETTE["text"],
                activebackground=PALETTE["surface_muted"],
                selectcolor=PALETTE["surface"],
                font=(_FONT_UI, 9),
            ).pack(side=tk.LEFT, padx=(0, 12))

        self.skip_unchanged_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            mode_row,
            text="跳过未变化",
            variable=self.skip_unchanged_var,
            style="Setting.TCheckbutton",
        ).pack(side=tk.RIGHT, padx=(8, 0))

        self.auto_backup_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            mode_row,
            text="修改前自动备份",
            variable=self.auto_backup_var,
            style="Setting.TCheckbutton",
        ).pack(side=tk.RIGHT, padx=(8, 0))

        self.dry_run_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            mode_row,
            text="仅预演 (Dry-Run)",
            variable=self.dry_run_var,
            style="Setting.TCheckbutton",
        ).pack(side=tk.RIGHT)

        # 动态输入区：统一/模板
        self.set_input_row = tk.Frame(rule_card, bg=PALETTE["surface_muted"])
        self.set_input_row.pack(fill=tk.X)
        tk.Label(
            self.set_input_row,
            text=f"新{self.value_label}/模板:",
            bg=PALETTE["surface_muted"],
            fg=PALETTE["text"],
        ).pack(side=tk.LEFT)
        self.template_var = tk.StringVar()
        self.template_entry = ttk.Entry(
            self.set_input_row, textvariable=self.template_var, width=32, style="Modern.TEntry"
        )
        self.template_entry.pack(side=tk.LEFT, padx=(6, 10), fill=tk.X, expand=True)

        tk.Label(
            self.set_input_row,
            text="插入变量:",
            bg=PALETTE["surface_muted"],
            fg=PALETTE["text_muted"],
            font=(_FONT_UI, 8),
        ).pack(side=tk.LEFT)

        placeholders = (
            [("{old_card}", "原名片"), ("{group_name}", "群名"), ("{nickname}", "QQ昵称"), ("{date}", "日期")]
            if self.is_group
            else [("{old_remark}", "原备注"), ("{nickname}", "QQ昵称"), ("{user_id}", "QQ号"), ("{date}", "日期")]
        )
        for token, tip in placeholders:
            self.toolbox.make_btn(
                self.set_input_row,
                text=f"{token} {tip}",
                command=lambda t=token: self._insert_placeholder(t),
                bg=PALETTE["surface"],
                fg=PALETTE["accent"],
                hover_bg=PALETTE["accent_soft"],
                font=(_FONT_UI, 8),
                padx=6,
                pady=2,
                border_color=PALETTE["border"],
            ).pack(side=tk.LEFT, padx=(4, 0))

        # 动态输入区：查找替换
        self.replace_input_row = tk.Frame(rule_card, bg=PALETTE["surface_muted"])
        tk.Label(self.replace_input_row, text="查找:", bg=PALETTE["surface_muted"], fg=PALETTE["text"]).pack(
            side=tk.LEFT
        )
        self.find_var = tk.StringVar()
        ttk.Entry(self.replace_input_row, textvariable=self.find_var, width=22, style="Modern.TEntry").pack(
            side=tk.LEFT, padx=(6, 12), fill=tk.X, expand=True
        )
        tk.Label(self.replace_input_row, text="替换为:", bg=PALETTE["surface_muted"], fg=PALETTE["text"]).pack(
            side=tk.LEFT
        )
        self.replace_var = tk.StringVar()
        ttk.Entry(self.replace_input_row, textvariable=self.replace_var, width=22, style="Modern.TEntry").pack(
            side=tk.LEFT, padx=(6, 10), fill=tk.X, expand=True
        )
        self.regex_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            self.replace_input_row,
            text="正则表达式",
            variable=self.regex_var,
            style="Setting.TCheckbutton",
        ).pack(side=tk.LEFT)

        # 动态输入区：清空说明
        self.clear_hint_row = tk.Frame(rule_card, bg=PALETTE["surface_muted"])
        tk.Label(
            self.clear_hint_row,
            text=f"将把所有勾选{self.item_label}的{self.value_label}清空（恢复为默认）。若对某一行设置了「单行覆写」，仍优先使用单行覆写值。",
            bg=PALETTE["surface_muted"],
            fg=PALETTE["warning"],
            font=(_FONT_UI, 8, "bold"),
        ).pack(side=tk.LEFT)

        # 4. 实时预览表格
        table_wrap = tk.Frame(
            self,
            bg=PALETTE["surface"],
            highlightthickness=1,
            highlightbackground=PALETTE["border"],
        )
        table_wrap.pack(fill=tk.BOTH, expand=True, pady=(0, 8))

        cols = ("sel", "name", "target_id", "old_val", "new_val", "status")
        self.tree = ttk.Treeview(
            table_wrap,
            columns=cols,
            show="headings",
            selectmode="browse",
            style="Modern.Treeview",
        )
        self.tree.heading("sel", text="选")
        self.tree.heading("name", text="群名称" if self.is_group else "好友昵称")
        self.tree.heading("target_id", text="群号" if self.is_group else "QQ号")
        self.tree.heading("old_val", text=f"当前{self.value_label}")
        self.tree.heading("new_val", text=f"预览新{self.value_label}")
        self.tree.heading("status", text="字节 / 状态")

        self.tree.column("sel", width=self.toolbox.px(44), minwidth=self.toolbox.px(40), anchor="center", stretch=False)
        self.tree.column("name", width=self.toolbox.px(180), minwidth=self.toolbox.px(120), anchor="w")
        self.tree.column("target_id", width=self.toolbox.px(110), minwidth=self.toolbox.px(90), anchor="center", stretch=False)
        self.tree.column("old_val", width=self.toolbox.px(165), minwidth=self.toolbox.px(110), anchor="w")
        self.tree.column("new_val", width=self.toolbox.px(195), minwidth=self.toolbox.px(130), anchor="w")
        self.tree.column("status", width=self.toolbox.px(165), minwidth=self.toolbox.px(120), anchor="w")

        vsb = ttk.Scrollbar(table_wrap, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        vsb.pack(side=tk.RIGHT, fill=tk.Y)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        self.tree.tag_configure("over_limit", foreground=PALETTE["danger"])
        self.tree.tag_configure("override", foreground=PALETTE["accent"])
        self.tree.tag_configure("ok", foreground=PALETTE["success"])
        self.tree.tag_configure("failed", foreground=PALETTE["danger"], background="#FEF2F2")
        self.tree.tag_configure("muted", foreground=PALETTE["text_muted"])

        self.tree.bind("<Button-1>", self._on_tree_click)
        self.tree.bind("<Double-1>", self._on_tree_double_click)

        # 5. 底部执行栏
        bottom_bar = tk.Frame(self, bg=PALETTE["surface"])
        bottom_bar.pack(fill=tk.X)

        self.stats_var = tk.StringVar(value=f"请先点击「加载{self.item_label}与当前{self.value_label}」")
        tk.Label(
            bottom_bar,
            textvariable=self.stats_var,
            bg=PALETTE["surface"],
            fg=PALETTE["text_secondary"],
            font=(_FONT_UI, 8, "bold"),
        ).pack(side=tk.LEFT)

        self.toolbox.make_btn(
            bottom_bar,
            text="✏️ 单行覆写",
            command=self._on_edit_selected_override,
            bg=PALETTE["surface_muted"],
            fg=PALETTE["text"],
            hover_bg=PALETTE["accent_soft"],
            font=(_FONT_UI, 8),
            padx=9,
            pady=4,
            border_color=PALETTE["border"],
        ).pack(side=tk.LEFT, padx=(12, 4))

        self.toolbox.make_btn(
            bottom_bar,
            text="清除覆写",
            command=self._on_clear_selected_override,
            bg=PALETTE["surface_muted"],
            fg=PALETTE["text_muted"],
            hover_bg=PALETTE["accent_soft"],
            font=(_FONT_UI, 8),
            padx=8,
            pady=4,
            border_color=PALETTE["border"],
        ).pack(side=tk.LEFT)

        self.execute_btn = self.toolbox.make_btn(
            bottom_bar,
            text="▶ 开始批量修改",
            command=lambda: self._on_execute(retry_failed_only=False),
            bg=PALETTE["accent"],
            fg="#FFFFFF",
            hover_bg=PALETTE["accent_hover"],
            font=(_FONT_UI, 9, "bold"),
            padx=14,
            pady=5,
        )
        self.execute_btn.pack(side=tk.RIGHT)

        self.stop_btn = self.toolbox.make_btn(
            bottom_bar,
            text="■ 停止",
            command=self.toolbox.cancel_active_work,
            bg=PALETTE["danger_bg"],
            fg=PALETTE["danger"],
            hover_bg="#FECACA",
            font=(_FONT_UI, 8, "bold"),
            padx=10,
            pady=5,
        )
        self.stop_btn.config(state=tk.DISABLED)
        self.stop_btn.pack(side=tk.RIGHT, padx=(0, 6))

        self.retry_btn = self.toolbox.make_btn(
            bottom_bar,
            text="🔁 仅重试失败项",
            command=lambda: self._on_execute(retry_failed_only=True),
            bg=PALETTE["warning_bg"],
            fg=PALETTE["warning"],
            hover_bg="#FDE68A",
            font=(_FONT_UI, 8, "bold"),
            padx=10,
            pady=5,
        )
        self.retry_btn.config(state=tk.DISABLED)
        self.retry_btn.pack(side=tk.RIGHT, padx=(0, 6))

        # 变量监听 -> 自动刷新预览
        for var in (
            self.search_var,
            self.has_val_filter_var,
            self.only_selected_var,
            self.skip_unchanged_var,
            self.template_var,
            self.find_var,
            self.replace_var,
            self.regex_var,
        ):
            var.trace_add("write", lambda *_a: self.refresh_table())

        self._on_rule_mode_changed()

    def _on_rule_mode_changed(self) -> None:
        self.set_input_row.pack_forget()
        self.replace_input_row.pack_forget()
        self.clear_hint_row.pack_forget()
        mode = self.mode_var.get()
        if mode == "replace":
            self.replace_input_row.pack(fill=tk.X)
        elif mode == "clear":
            self.clear_hint_row.pack(fill=tk.X)
        else:
            self.set_input_row.pack(fill=tk.X)
        self.refresh_table()

    def _insert_placeholder(self, token: str) -> None:
        try:
            idx = self.template_entry.index(tk.INSERT)
            self.template_entry.insert(idx, token)
        except Exception:
            self.template_var.set(self.template_var.get() + token)
        self.template_entry.focus_set()

    def _compute_all_plans(self) -> tuple[dict[str, dict[str, Any]], str]:
        try:
            if self.is_group:
                items = build_group_card_plan(
                    self.rows,
                    mode=self.mode_var.get(),
                    template=self.template_var.get(),
                    find_text=self.find_var.get(),
                    replace_text=self.replace_var.get(),
                    use_regex=bool(self.regex_var.get()),
                    overrides=self.overrides,
                    skip_unchanged=bool(self.skip_unchanged_var.get()),
                )
            else:
                items = build_friend_remark_plan(
                    self.rows,
                    mode=self.mode_var.get(),
                    template=self.template_var.get(),
                    find_text=self.find_var.get(),
                    replace_text=self.replace_var.get(),
                    use_regex=bool(self.regex_var.get()),
                    overrides=self.overrides,
                    skip_unchanged=bool(self.skip_unchanged_var.get()),
                )
            return {it["target_id"]: it for it in items}, ""
        except ValueError as exc:
            return {}, str(exc)

    def _matches_filter(self, row: dict[str, Any]) -> bool:
        tid = str(row.get(self.id_field) or "")
        if self.only_selected_var.get() and tid not in self.selected_ids:
            return False

        val_filter = self.has_val_filter_var.get()
        old_val = str(row.get(self.value_field) or "")
        if val_filter.startswith("仅已有") and not old_val.strip():
            return False
        if val_filter.startswith("仅未设") and old_val.strip():
            return False

        raw_kw = self.search_var.get().strip().lower()
        if not raw_kw:
            return True
        tokens = [t for t in re.split(r"[\s,，;；]+", raw_kw) if t]
        if not tokens:
            return True
        hay = f"{tid} {row.get(self.name_field, '')} {old_val}".lower()
        return any(tok in hay for tok in tokens)

    def refresh_table(self) -> None:
        plan_map, plan_err = self._compute_all_plans()
        self._plan_by_id = plan_map
        for iid in self.tree.get_children():
            self.tree.delete(iid)

        self._visible_ids = []
        over_limit_selected = 0
        actionable_selected = 0

        for row in self.rows:
            tid = str(row.get(self.id_field) or "")
            if not tid:
                continue
            checked = tid in self.selected_ids
            plan = plan_map.get(tid)
            if checked and plan:
                if plan["over_limit"]:
                    over_limit_selected += 1
                if plan["action"] != "skip_unchanged":
                    actionable_selected += 1

            if not self._matches_filter(row):
                continue

            self._visible_ids.append(tid)
            name = str(row.get(self.name_field) or tid)
            old_val = str(row.get(self.value_field) or "")
            new_val = plan["new_value"] if plan else ("" if plan_err else old_val)
            b_len = plan["byte_len"] if plan else 0

            tags: list[str] = []
            if plan_err:
                status_txt = f"⚠ {plan_err}"
                tags.append("over_limit")
            elif row.get("fetch_error"):
                status_txt = f"读取失败: {row['fetch_error'][:20]}"
                tags.append("failed")
            elif tid in self.row_status:
                st = self.row_status[tid]
                status_txt = f"{b_len}B | {st}"
                if "失败" in st:
                    tags.append("failed")
                elif "已修改" in st or "已恢复" in st:
                    tags.append("ok")
            elif plan and plan["over_limit"]:
                status_txt = f"⚠ {b_len}/{self.max_bytes}B 超限"
                tags.append("over_limit")
            elif plan and plan["has_override"]:
                status_txt = f"✏️ {b_len}B (单行覆写)"
                tags.append("override")
            elif plan and plan["action"] == "skip_unchanged":
                status_txt = f"{b_len}B (未变化跳过)"
                tags.append("muted")
            elif plan and plan["action"] == "clear":
                status_txt = "0B (将清空)"
            else:
                status_txt = f"{b_len}/{self.max_bytes}B"

            self.tree.insert(
                "",
                tk.END,
                iid=tid,
                values=(
                    "☑" if checked else "☐",
                    name,
                    tid,
                    old_val if old_val else "(未设置)",
                    new_val if new_val else "(清空/默认)",
                    status_txt,
                ),
                tags=tuple(tags),
            )

        if plan_err:
            self.stats_var.set(f"规则错误：{plan_err}")
        elif not self.rows:
            self.stats_var.set(f"请先点击「加载{self.item_label}与当前{self.value_label}」")
        else:
            warn_txt = f" | ⚠ 超限 {over_limit_selected} 项" if over_limit_selected else ""
            self.stats_var.set(
                f"共 {len(self.rows)} {self.item_label}（显示 {len(self._visible_ids)}）"
                f" | 已选 {len(self.selected_ids)} | 待改 {actionable_selected}{warn_txt}"
            )

    def _on_tree_click(self, event: Any) -> None:
        region = self.tree.identify_region(event.x, event.y)
        if region != "cell":
            return
        col = self.tree.identify_column(event.x)
        iid = self.tree.identify_row(event.y)
        if not iid or col != "#1":
            return
        if iid in self.selected_ids:
            self.selected_ids.remove(iid)
        else:
            self.selected_ids.add(iid)
        self.refresh_table()

    def _on_tree_double_click(self, event: Any) -> None:
        iid = self.tree.identify_row(event.y)
        if iid:
            self._edit_override_for(iid)

    def _on_edit_selected_override(self) -> None:
        sel = self.tree.selection()
        if not sel:
            messagebox.showinfo("提示", f"请先在列表中单击选中一行{self.item_label}。", parent=self.toolbox)
            return
        self._edit_override_for(sel[0])

    def _on_clear_selected_override(self) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        tid = sel[0]
        if tid in self.overrides:
            self.overrides.pop(tid, None)
            self.refresh_table()

    def _edit_override_for(self, tid: str) -> None:
        row = next((r for r in self.rows if str(r.get(self.id_field)) == tid), None)
        if not row:
            return
        name = str(row.get(self.name_field) or tid)
        plan = self._plan_by_id.get(tid)
        initial = self.overrides.get(tid, plan["new_value"] if plan else str(row.get(self.value_field) or ""))

        dlg = tk.Toplevel(self.toolbox)
        dlg.title(f"单行覆写{self.value_label} - {name}")
        dlg.geometry(self.toolbox.dialog_geometry(440, 190))
        dlg.resizable(False, False)
        dlg.configure(bg=PALETTE["surface"])
        dlg.transient(self.toolbox.winfo_toplevel())

        box = tk.Frame(dlg, bg=PALETTE["surface"], padx=16, pady=14)
        box.pack(fill=tk.BOTH, expand=True)
        tk.Label(
            box,
            text=f"{name} ({tid}) 当前{self.value_label}：{row.get(self.value_field) or '(未设置)'}",
            bg=PALETTE["surface"],
            fg=PALETTE["text_secondary"],
            font=(_FONT_UI, 8),
            anchor="w",
        ).pack(fill=tk.X, pady=(0, 8))

        val_var = tk.StringVar(value=initial)
        entry = ttk.Entry(box, textvariable=val_var, style="Modern.TEntry")
        entry.pack(fill=tk.X, pady=(0, 6))
        entry.focus_set()

        byte_var = tk.StringVar()

        def _update_byte(*_a: Any) -> None:
            bl = len(val_var.get().encode("utf-8"))
            flag = "（⚠ 超出建议长度）" if bl > self.max_bytes else ""
            byte_var.set(f"UTF-8 字节数：{bl} / {self.max_bytes} {flag}（留空表示清空）")

        val_var.trace_add("write", _update_byte)
        _update_byte()
        tk.Label(box, textvariable=byte_var, bg=PALETTE["surface"], fg=PALETTE["text_muted"], font=(_FONT_UI, 8)).pack(
            anchor="w", pady=(0, 12)
        )

        bar = tk.Frame(box, bg=PALETTE["surface"])
        bar.pack(fill=tk.X)

        def _save() -> None:
            self.overrides[tid] = val_var.get()
            self.selected_ids.add(tid)
            self.refresh_table()
            dlg.destroy()

        def _reset() -> None:
            self.overrides.pop(tid, None)
            self.refresh_table()
            dlg.destroy()

        self.toolbox.make_btn(
            bar, text="取消", command=dlg.destroy, bg=PALETTE["surface_muted"], fg=PALETTE["text_secondary"], padx=10, pady=4
        ).pack(side=tk.RIGHT, padx=(6, 0))
        self.toolbox.make_btn(
            bar, text="清除覆写", command=_reset, bg=PALETTE["warning_bg"], fg=PALETTE["warning"], padx=10, pady=4
        ).pack(side=tk.RIGHT, padx=(6, 0))
        self.toolbox.make_btn(
            bar, text="保存覆写", command=_save, bg=PALETTE["accent"], fg="#FFFFFF", font=(_FONT_UI, 9, "bold"), padx=12, pady=4
        ).pack(side=tk.RIGHT)

    def _select_visible(self) -> None:
        self.selected_ids.update(self._visible_ids)
        self.refresh_table()

    def _unselect_visible(self) -> None:
        self.selected_ids.difference_update(self._visible_ids)
        self.refresh_table()

    def _invert_visible(self) -> None:
        for tid in self._visible_ids:
            if tid in self.selected_ids:
                self.selected_ids.remove(tid)
            else:
                self.selected_ids.add(tid)
        self.refresh_table()

    def _clear_selection(self) -> None:
        self.selected_ids.clear()
        self.refresh_table()

    def _on_import_qun_whitelist(self) -> None:
        raw = str(self.toolbox.app.qun_groups_var.get() or "")
        ids = _extract_numeric_ids(raw, min_len=5, max_len=12)
        if not ids:
            messagebox.showinfo("提示", "「参数与定时 -> 群消息白名单」当前为空。", parent=self.toolbox)
            return
        row_ids = {str(r.get(self.id_field)) for r in self.rows}
        matched = [gid for gid in ids if not row_ids or gid in row_ids]
        self.selected_ids.update(matched)
        self.refresh_table()
        self.toolbox.log(f"已从群打卡白名单导入勾选 {len(matched)} 个群")

    def _on_paste_ids(self) -> None:
        dlg = tk.Toplevel(self.toolbox)
        dlg.title("批量粘贴" + ("群号" if self.is_group else "QQ号"))
        dlg.geometry(self.toolbox.dialog_geometry(420, 270))
        dlg.configure(bg=PALETTE["surface"])
        dlg.transient(self.toolbox.winfo_toplevel())

        box = tk.Frame(dlg, bg=PALETTE["surface"], padx=14, pady=12)
        box.pack(fill=tk.BOTH, expand=True)
        tk.Label(
            box,
            text=f"粘贴包含{'群号' if self.is_group else 'QQ号'}的文本（自动提取并勾选列表内匹配项）：",
            bg=PALETTE["surface"],
            fg=PALETTE["text"],
            anchor="w",
        ).pack(fill=tk.X, pady=(0, 6))
        txt_w = tk.Text(box, height=8, font=("Consolas", 10), relief=tk.SOLID, bd=1)
        txt_w.pack(fill=tk.BOTH, expand=True, pady=(0, 10))
        bar = tk.Frame(box, bg=PALETTE["surface"])
        bar.pack(fill=tk.X)

        def _apply() -> None:
            ids = _extract_numeric_ids(txt_w.get("1.0", tk.END), min_len=5, max_len=15)
            row_ids = {str(r.get(self.id_field)) for r in self.rows}
            matched = [i for i in ids if not row_ids or i in row_ids]
            self.selected_ids.update(matched)
            self.refresh_table()
            self.toolbox.log(f"批量粘贴识别 {len(ids)} 个号码，已勾选 {len(matched)} 项")
            dlg.destroy()

        self.toolbox.make_btn(bar, text="取消", command=dlg.destroy, bg=PALETTE["surface_muted"], fg=PALETTE["text_secondary"], padx=10, pady=4).pack(
            side=tk.RIGHT, padx=(6, 0)
        )
        self.toolbox.make_btn(bar, text="识别并勾选", command=_apply, bg=PALETTE["accent"], fg="#FFFFFF", font=(_FONT_UI, 9, "bold"), padx=12, pady=4).pack(
            side=tk.RIGHT
        )

    def _on_load_clicked(self) -> None:
        base_url, token = self.toolbox.onebot_endpoint()
        if not base_url:
            messagebox.showwarning("提示", "请先在「参数与定时 -> 互访/群/加好友」配置或启动本地 OneBot/NapCat。", parent=self.toolbox)
            return

        pref_uin = self.toolbox.preferred_uin()
        self.load_btn.config(state=tk.DISABLED)
        self.toolbox.set_progress(f"正在通过 OneBot 加载{self.item_label}数据...")

        def _worker(cancel_ev: threading.Event) -> None:
            try:
                info = resolve_onebot_self_uin(base_url, preferred_uin=pref_uin, access_token=token)
                uid = info["uin"]
                if self.is_group:
                    data = load_groups_with_self_cards(
                        base_url,
                        uid,
                        access_token=token,
                        no_cache=True,
                        cancel_event=cancel_ev,
                        progress_cb=lambda done, total, gid: self.toolbox.post_ui(
                            lambda d=done, t=total, g=gid: self.toolbox.set_progress(
                                f"正在读取群名片进度：{d}/{t}（当前群 {g}）"
                            )
                        ),
                    )
                else:
                    data = load_friends_list(base_url, access_token=token)

                def _apply() -> None:
                    self._active_uin = uid
                    self.rows = data
                    self.row_status.clear()
                    self.last_failed_ids = []
                    self.retry_btn.config(state=tk.DISABLED)
                    valid_ids = {str(r.get(self.id_field)) for r in data}
                    self.selected_ids.intersection_update(valid_ids)
                    self.refresh_table()
                    self.load_btn.config(state=tk.NORMAL)
                    self.toolbox.set_progress(f"已加载 {len(data)} {self.item_label}（QQ: {uid}）")
                    self.toolbox.log(f"[{self.value_label}工具] 已加载 {len(data)} {self.item_label}（QQ: {uid}）")

                self.toolbox.post_ui(_apply)
            except Exception as exc:
                err_msg = str(exc)

                def _err() -> None:
                    self.load_btn.config(state=tk.NORMAL)
                    self.toolbox.set_progress(f"加载失败：{err_msg}")
                    self.toolbox.log(f"[{self.value_label}工具] 加载失败: {err_msg}")
                    messagebox.showerror("加载失败", err_msg, parent=self.toolbox)

                self.toolbox.post_ui(_err)

        self.toolbox.run_worker(_worker)

    def _on_execute(self, *, retry_failed_only: bool) -> None:
        base_url, token = self.toolbox.onebot_endpoint()
        if not base_url:
            messagebox.showwarning("提示", "OneBot HTTP 地址未配置。", parent=self.toolbox)
            return
        if not self.rows:
            messagebox.showinfo("提示", f"请先加载{self.item_label}列表。", parent=self.toolbox)
            return

        plan_map, plan_err = self._compute_all_plans()
        if plan_err:
            messagebox.showerror("规则错误", plan_err, parent=self.toolbox)
            return

        target_ids = list(self.last_failed_ids) if retry_failed_only else [
            tid for tid in [str(r.get(self.id_field)) for r in self.rows] if tid in self.selected_ids
        ]
        if not target_ids:
            messagebox.showinfo("提示", "没有可执行的勾选目标（或无失败项）。", parent=self.toolbox)
            return

        plan_items = [plan_map[tid] for tid in target_ids if tid in plan_map]
        over_cnt = sum(1 for p in plan_items if p["over_limit"] and p["action"] != "skip_unchanged")
        dry_run = bool(self.dry_run_var.get())
        if over_cnt > 0 and not dry_run:
            if not messagebox.askyesno(
                "字节超限确认",
                f"共有 {over_cnt} 项新{self.value_label}超过 {self.max_bytes} 字节，QQ 客户端可能会自动截断。\n是否仍继续执行？",
                parent=self.toolbox,
            ):
                return

        self._run_plan_items(
            base_url=base_url,
            token=token,
            plan_items=plan_items,
            dry_run=dry_run,
            auto_backup=bool(self.auto_backup_var.get()),
            backup_note=f"批量修改{self.value_label}前自动备份",
            is_rollback=False,
        )

    def _run_plan_items(
        self,
        *,
        base_url: str,
        token: str,
        plan_items: list[dict[str, Any]],
        dry_run: bool,
        auto_backup: bool,
        backup_note: str,
        is_rollback: bool,
    ) -> None:
        pref_uin = self._active_uin or self.toolbox.preferred_uin()
        self.execute_btn.config(state=tk.DISABLED)
        self.stop_btn.config(state=tk.NORMAL)

        def _worker(cancel_ev: threading.Event) -> None:
            try:
                info = resolve_onebot_self_uin(base_url, preferred_uin=pref_uin, access_token=token)
                uid = info["uin"]
                executor = execute_batch_group_cards if self.is_group else execute_batch_friend_remarks
                res = executor(
                    base_url,
                    uid,
                    plan_items,
                    access_token=token,
                    store=self.toolbox.app.store,
                    auto_backup=auto_backup,
                    backup_note=backup_note,
                    dry_run=dry_run,
                    cancel_event=cancel_ev,
                    progress_cb=lambda done, total, tid, st: self.toolbox.post_ui(
                        lambda d=done, t=total, i=tid, s=st: self._on_item_progress(d, t, i, s, is_rollback)
                    ),
                    log_fn=lambda msg: self.toolbox.log(f"[{self.value_label}] {msg}"),
                )

                def _finish() -> None:
                    self.execute_btn.config(state=tk.NORMAL)
                    self.stop_btn.config(state=tk.DISABLED)
                    if res["dry_run"]:
                        msg = (
                            f"[Dry-Run 预演] 计划修改 {res['planned']} 项，"
                            f"跳过未变化 {len(res['skipped'])} 项（未产生真实写入）。"
                        )
                        self.toolbox.set_progress(msg)
                        self.toolbox.log(msg)
                        messagebox.showinfo("Dry-Run 预演结果", msg, parent=self.toolbox)
                        return

                    # 将成功项同步更新到当前行缓存，避免旧值滞后
                    succ_map = {str(x["target_id"]): str(x["new_value"]) for x in res["succeeded"]}
                    for row in self.rows:
                        tid = str(row.get(self.id_field) or "")
                        if tid in succ_map:
                            row[self.value_field] = succ_map[tid]
                            self.row_status[tid] = "已恢复" if is_rollback else "已修改"
                    self.last_failed_ids = [str(x["target_id"]) for x in res["failed"]]
                    for fail in res["failed"]:
                        self.row_status[str(fail["target_id"])] = f"失败: {fail.get('error', '')[:18]}"
                    self.retry_btn.config(state=tk.NORMAL if self.last_failed_ids else tk.DISABLED)
                    self.refresh_table()

                    summary = (
                        f"{'回滚' if is_rollback else '批量修改'}完成：成功 {len(res['succeeded'])} 项，"
                        f"跳过 {len(res['skipped'])} 项，失败 {len(res['failed'])} 项"
                        + (f"（快照: {res['backup_id']}）" if res.get("backup_id") else "")
                        + (" [已手动中止]" if res.get("cancelled") else "")
                    )
                    self.toolbox.set_progress(summary)
                    self.toolbox.log(summary)
                    messagebox.showinfo("执行完成", summary, parent=self.toolbox)

                self.toolbox.post_ui(_finish)
            except Exception as exc:
                err = str(exc)

                def _err() -> None:
                    self.execute_btn.config(state=tk.NORMAL)
                    self.stop_btn.config(state=tk.DISABLED)
                    self.toolbox.set_progress(f"执行失败：{err}")
                    self.toolbox.log(f"[{self.value_label}] 执行异常: {err}")
                    messagebox.showerror("执行失败", err, parent=self.toolbox)

                self.toolbox.post_ui(_err)

        self.toolbox.run_worker(_worker)

    def _on_item_progress(self, done: int, total: int, tid: str, st: str, is_rollback: bool) -> None:
        self.toolbox.set_progress(f"{'回滚' if is_rollback else '批量修改'}进度：{done}/{total}（{tid}）")
        if st == "ok":
            self.row_status[tid] = "已恢复" if is_rollback else "已修改"
        elif st.startswith("error:"):
            self.row_status[tid] = f"失败: {st[6:24]}"

    def _open_backup_dialog(self) -> None:
        uin = self._active_uin or self.toolbox.preferred_uin()
        if not uin:
            messagebox.showinfo("提示", "请先选择账号或加载列表后再查看快照备份。", parent=self.toolbox)
            return

        dlg = tk.Toplevel(self.toolbox)
        dlg.title(f"{self.value_label}备份与一键回滚（QQ: {uin}）")
        dlg.geometry(self.toolbox.dialog_geometry(760, 540))
        dlg.configure(bg=PALETTE["surface"])
        dlg.transient(self.toolbox.winfo_toplevel())

        wrap = tk.Frame(dlg, bg=PALETTE["surface"], padx=14, pady=12)
        wrap.pack(fill=tk.BOTH, expand=True)

        tk.Label(
            wrap,
            text=f"选择历史快照后可在下方预览恢复明细（把快照中的「修改前原{self.value_label}」重新写回）：",
            bg=PALETTE["surface"],
            fg=PALETTE["text_secondary"],
            anchor="w",
        ).pack(fill=tk.X, pady=(0, 8))

        snap_tree = ttk.Treeview(
            wrap,
            columns=("created_at", "count", "note", "id"),
            show="headings",
            height=6,
            style="Modern.Treeview",
        )
        snap_tree.heading("created_at", text="备份时间")
        snap_tree.heading("count", text="包含条数")
        snap_tree.heading("note", text="备注")
        snap_tree.heading("id", text="快照 ID")
        snap_tree.column("created_at", width=self.toolbox.px(160), anchor="center", stretch=False)
        snap_tree.column("count", width=self.toolbox.px(80), anchor="center", stretch=False)
        snap_tree.column("note", width=self.toolbox.px(280), anchor="w")
        snap_tree.column("id", width=self.toolbox.px(180), anchor="center", stretch=False)
        snap_tree.pack(fill=tk.X, pady=(0, 10))

        detail_tree = ttk.Treeview(
            wrap,
            columns=("name", "tid", "old_val", "new_val"),
            show="headings",
            style="Modern.Treeview",
        )
        detail_tree.heading("name", text=self.item_label + "名称")
        detail_tree.heading("tid", text="群号" if self.is_group else "QQ号")
        detail_tree.heading("old_val", text=f"将恢复为（原{self.value_label}）")
        detail_tree.heading("new_val", text="快照记录的新值")
        detail_tree.column("name", width=self.toolbox.px(180), anchor="w")
        detail_tree.column("tid", width=self.toolbox.px(110), anchor="center", stretch=False)
        detail_tree.column("old_val", width=self.toolbox.px(200), anchor="w")
        detail_tree.column("new_val", width=self.toolbox.px(200), anchor="w")
        detail_tree.pack(fill=tk.BOTH, expand=True, pady=(0, 10))

        snaps_cache: dict[str, dict[str, Any]] = {}

        def _reload_snaps() -> None:
            for iid in snap_tree.get_children():
                snap_tree.delete(iid)
            for iid in detail_tree.get_children():
                detail_tree.delete(iid)
            snaps_cache.clear()
            snaps = self.toolbox.app.store.list_toolbox_backups(uin, self.kind)
            for s in snaps:
                bid = str(s.get("id") or "")
                snaps_cache[bid] = s
                snap_tree.insert(
                    "",
                    tk.END,
                    iid=bid,
                    values=(s.get("created_at", ""), s.get("count", 0), s.get("note", ""), bid),
                )
            if snaps:
                first_id = str(snaps[0].get("id") or "")
                snap_tree.selection_set(first_id)
                _on_snap_select()

        def _on_snap_select(_e: Any = None) -> None:
            for iid in detail_tree.get_children():
                detail_tree.delete(iid)
            sel = snap_tree.selection()
            if not sel:
                return
            snap = snaps_cache.get(sel[0])
            if not snap:
                return
            for item in snap.get("items") or []:
                detail_tree.insert(
                    "",
                    tk.END,
                    values=(
                        item.get("name", ""),
                        item.get("target_id", ""),
                        item.get("old_value") or "(清空/默认)",
                        item.get("new_value") or "(清空/默认)",
                    ),
                )

        snap_tree.bind("<<TreeviewSelect>>", _on_snap_select)

        bar = tk.Frame(wrap, bg=PALETTE["surface"])
        bar.pack(fill=tk.X)
        rb_dry_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(bar, text="仅预演回滚 (Dry-Run)", variable=rb_dry_var, style="Setting.TCheckbutton").pack(
            side=tk.LEFT
        )

        def _delete_snap() -> None:
            sel = snap_tree.selection()
            if not sel:
                return
            if self.toolbox.app.store.delete_toolbox_backup(uin, self.kind, sel[0]):
                _reload_snaps()

        def _restore_snap() -> None:
            sel = snap_tree.selection()
            if not sel:
                messagebox.showinfo("提示", "请先选择一份快照。", parent=dlg)
                return
            snap = snaps_cache.get(sel[0])
            if not snap:
                return
            base_url, token = self.toolbox.onebot_endpoint()
            if not base_url:
                messagebox.showwarning("提示", "OneBot HTTP 地址未配置。", parent=dlg)
                return
            current_map = {str(r.get(self.id_field)): str(r.get(self.value_field) or "") for r in self.rows}
            rb_plan = build_rollback_plan(snap, current_map=current_map or None, skip_unchanged=True)
            if not rb_plan:
                messagebox.showinfo("提示", "该快照无有效回滚记录。", parent=dlg)
                return
            if not rb_dry_var.get():
                if not messagebox.askyesno(
                    "确认回滚",
                    f"确认将快照 {snap.get('id')} 中的 {len(rb_plan)} 条记录恢复为原{self.value_label}？",
                    parent=dlg,
                ):
                    return
            dlg.destroy()
            self._run_plan_items(
                base_url=base_url,
                token=token,
                plan_items=rb_plan,
                dry_run=bool(rb_dry_var.get()),
                auto_backup=False,
                backup_note="",
                is_rollback=True,
            )

        self.toolbox.make_btn(bar, text="关闭", command=dlg.destroy, bg=PALETTE["surface_muted"], fg=PALETTE["text_secondary"], padx=10, pady=4).pack(
            side=tk.RIGHT, padx=(6, 0)
        )
        self.toolbox.make_btn(bar, text="🗑 删除快照", command=_delete_snap, bg=PALETTE["danger_bg"], fg=PALETTE["danger"], padx=10, pady=4).pack(
            side=tk.RIGHT, padx=(6, 0)
        )
        self.toolbox.make_btn(
            bar,
            text="⏪ 一键恢复此快照",
            command=_restore_snap,
            bg=PALETTE["accent"],
            fg="#FFFFFF",
            font=(_FONT_UI, 9, "bold"),
            padx=12,
            pady=4,
        ).pack(side=tk.RIGHT)

        _reload_snaps()


class _DataExportTab(tk.Frame):
    """📤 群与好友/群成员纯只读数据导出标签页（CSV UTF-8 BOM / JSON）。"""

    def __init__(self, parent: tk.Widget, *, toolbox: "ToolboxView"):
        super().__init__(parent, bg=PALETTE["surface"], padx=14, pady=12)
        self.toolbox = toolbox
        self._groups_cache: list[dict[str, Any]] = []
        self._build_ui()

    def _build_ui(self) -> None:
        tk.Label(
            self,
            text="纯只读数据导出：支持导出 UTF-8 BOM CSV（Windows Excel 直接打开中文不乱码）或格式化 JSON。",
            bg=PALETTE["info_bg"],
            fg=PALETTE["info"],
            font=(_FONT_UI, 9, "bold"),
            padx=10,
            pady=7,
            anchor="w",
        ).pack(fill=tk.X, pady=(0, 12))

        # 卡片 1：导出群列表
        c1 = self._make_card("1. 导出全部 QQ 群列表")
        self.include_self_card_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            c1,
            text="同步读取我在每个群的当前群名片与角色（群较多时需多几秒）",
            variable=self.include_self_card_var,
            style="Setting.TCheckbutton",
        ).pack(anchor="w", pady=(0, 8))
        r1 = tk.Frame(c1, bg=PALETTE["surface_muted"])
        r1.pack(fill=tk.X)
        self.toolbox.make_btn(
            r1, text="导出群列表 CSV (Excel)", command=lambda: self._export_groups("csv"),
            bg=PALETTE["accent"], fg="#FFFFFF", hover_bg=PALETTE["accent_hover"], font=(_FONT_UI, 9, "bold"), padx=12, pady=5
        ).pack(side=tk.LEFT, padx=(0, 8))
        self.toolbox.make_btn(
            r1, text="导出群列表 JSON", command=lambda: self._export_groups("json"),
            bg=PALETTE["surface"], fg=PALETTE["text"], border_color=PALETTE["border"], padx=12, pady=5
        ).pack(side=tk.LEFT)

        # 卡片 2：导出好友列表
        c2 = self._make_card("2. 导出全部好友列表")
        r2 = tk.Frame(c2, bg=PALETTE["surface_muted"])
        r2.pack(fill=tk.X)
        self.toolbox.make_btn(
            r2, text="导出好友列表 CSV (Excel)", command=lambda: self._export_friends("csv"),
            bg=PALETTE["accent"], fg="#FFFFFF", hover_bg=PALETTE["accent_hover"], font=(_FONT_UI, 9, "bold"), padx=12, pady=5
        ).pack(side=tk.LEFT, padx=(0, 8))
        self.toolbox.make_btn(
            r2, text="导出好友列表 JSON", command=lambda: self._export_friends("json"),
            bg=PALETTE["surface"], fg=PALETTE["text"], border_color=PALETTE["border"], padx=12, pady=5
        ).pack(side=tk.LEFT)

        # 卡片 3：导出指定群成员名单
        c3 = self._make_card("3. 导出指定群的全部成员名单（含群名片、角色、头衔、等级、最后发言时间）")
        r3_top = tk.Frame(c3, bg=PALETTE["surface_muted"])
        r3_top.pack(fill=tk.X, pady=(0, 8))
        self.toolbox.make_btn(
            r3_top, text="🔄 刷新可选群列表", command=self._load_group_choices,
            bg=PALETTE["accent_soft"], fg=PALETTE["accent"], font=(_FONT_UI, 8, "bold"), padx=10, pady=4
        ).pack(side=tk.LEFT, padx=(0, 8))
        tk.Label(r3_top, text="筛选:", bg=PALETTE["surface_muted"], fg=PALETTE["text"]).pack(side=tk.LEFT)
        self.group_filter_var = tk.StringVar()
        ttk.Entry(r3_top, textvariable=self.group_filter_var, width=16, style="Modern.TEntry").pack(
            side=tk.LEFT, padx=(4, 8)
        )
        tk.Label(r3_top, text="目标群:", bg=PALETTE["surface_muted"], fg=PALETTE["text"]).pack(side=tk.LEFT)
        self.target_group_var = tk.StringVar()
        self.target_group_combo = ttk.Combobox(
            r3_top, textvariable=self.target_group_var, state="readonly", width=34, style="Modern.TCombobox"
        )
        self.target_group_combo.pack(side=tk.LEFT, padx=(6, 0), fill=tk.X, expand=True)
        self.group_filter_var.trace_add("write", lambda *_a: self._refresh_group_combo())

        r3_btn = tk.Frame(c3, bg=PALETTE["surface_muted"])
        r3_btn.pack(fill=tk.X)
        self.toolbox.make_btn(
            r3_btn, text="导出群成员 CSV (Excel)", command=lambda: self._export_members("csv"),
            bg=PALETTE["accent"], fg="#FFFFFF", hover_bg=PALETTE["accent_hover"], font=(_FONT_UI, 9, "bold"), padx=12, pady=5
        ).pack(side=tk.LEFT, padx=(0, 8))
        self.toolbox.make_btn(
            r3_btn, text="导出群成员 JSON", command=lambda: self._export_members("json"),
            bg=PALETTE["surface"], fg=PALETTE["text"], border_color=PALETTE["border"], padx=12, pady=5
        ).pack(side=tk.LEFT)

    def _make_card(self, title: str) -> tk.Frame:
        card = tk.Frame(
            self,
            bg=PALETTE["surface_muted"],
            padx=14,
            pady=12,
            highlightthickness=1,
            highlightbackground=PALETTE["border"],
        )
        card.pack(fill=tk.X, pady=(0, 12))
        tk.Label(
            card,
            text=title,
            bg=PALETTE["surface_muted"],
            fg=PALETTE["text"],
            font=(_FONT_UI, 10, "bold"),
            anchor="w",
        ).pack(fill=tk.X, pady=(0, 8))
        return card

    def _ask_save_path(self, default_name: str, fmt: str) -> str:
        ext = ".csv" if fmt == "csv" else ".json"
        ftypes = [("CSV 文件 (UTF-8 BOM)", "*.csv")] if fmt == "csv" else [("JSON 文件", "*.json")]
        return filedialog.asksaveasfilename(
            parent=self.toolbox,
            title="选择导出文件保存位置",
            initialfile=f"{default_name}_{datetime.now().strftime('%Y%m%d_%H%M%S')}{ext}",
            defaultextension=ext,
            filetypes=ftypes,
        )

    def _load_group_choices(self) -> None:
        base_url, token = self.toolbox.onebot_endpoint()
        if not base_url:
            messagebox.showwarning("提示", "请先配置 OneBot HTTP 地址。", parent=self.toolbox)
            return
        self.toolbox.set_progress("正在获取可选群列表...")

        def _worker(_ev: threading.Event) -> None:
            try:
                groups = fetch_onebot_group_list(base_url, access_token=token)

                def _apply() -> None:
                    self._groups_cache = groups
                    self._refresh_group_combo()
                    self.toolbox.set_progress(f"已加载 {len(groups)} 个可选群")

                self.toolbox.post_ui(_apply)
            except Exception as exc:
                err = str(exc)
                self.toolbox.post_ui(lambda: messagebox.showerror("加载群列表失败", err, parent=self.toolbox))

        self.toolbox.run_worker(_worker)

    def _refresh_group_combo(self) -> None:
        kw = self.group_filter_var.get().strip().lower()
        labels: list[str] = []
        for g in self._groups_cache:
            gid = str(g.get("group_id") or "")
            gname = str(g.get("group_name") or gid)
            mc = g.get("member_count", 0)
            label = f"{gname} ({gid}) [{mc}人]"
            if not kw or kw in label.lower():
                labels.append(label)
        self.target_group_combo["values"] = labels
        if labels and self.target_group_var.get() not in labels:
            self.target_group_var.set(labels[0])

    def _export_groups(self, fmt: str) -> None:
        base_url, token = self.toolbox.onebot_endpoint()
        if not base_url:
            messagebox.showwarning("提示", "请先配置 OneBot HTTP 地址。", parent=self.toolbox)
            return
        out_path = self._ask_save_path("qq_groups", fmt)
        if not out_path:
            return
        with_cards = bool(self.include_self_card_var.get())
        pref_uin = self.toolbox.preferred_uin()
        self.toolbox.set_progress("正在拉取并导出群列表...")

        def _worker(cancel_ev: threading.Event) -> None:
            try:
                info = resolve_onebot_self_uin(base_url, preferred_uin=pref_uin, access_token=token)
                uid = info["uin"]
                if with_cards:
                    raw_rows = load_groups_with_self_cards(base_url, uid, access_token=token, cancel_event=cancel_ev)
                    rows = [
                        {
                            **r,
                            "self_card": r.get("card", ""),
                            "self_role_label": r.get("role_label") or r.get("role", ""),
                        }
                        for r in raw_rows
                    ]
                else:
                    raw_rows = fetch_onebot_group_list(base_url, access_token=token)
                    rows = [{**r, "self_card": "", "self_role_label": ""} for r in raw_rows]

                if fmt == "csv":
                    export_rows_to_csv(out_path, rows, GROUP_EXPORT_COLUMNS)
                else:
                    export_rows_to_json(out_path, rows, meta={"uin": uid, "type": "groups"})

                self.toolbox.post_ui(
                    lambda: (
                        self.toolbox.set_progress(f"已导出 {len(rows)} 个群 -> {out_path}"),
                        self.toolbox.log(f"[数据导出] 成功导出 {len(rows)} 个群到 {out_path}"),
                        messagebox.showinfo("导出成功", f"已导出 {len(rows)} 条群数据到：\n{out_path}", parent=self.toolbox),
                    )
                )
            except Exception as exc:
                err = str(exc)
                self.toolbox.post_ui(lambda: messagebox.showerror("导出失败", err, parent=self.toolbox))

        self.toolbox.run_worker(_worker)

    def _export_friends(self, fmt: str) -> None:
        base_url, token = self.toolbox.onebot_endpoint()
        if not base_url:
            messagebox.showwarning("提示", "请先配置 OneBot HTTP 地址。", parent=self.toolbox)
            return
        out_path = self._ask_save_path("qq_friends", fmt)
        if not out_path:
            return
        pref_uin = self.toolbox.preferred_uin()
        self.toolbox.set_progress("正在拉取并导出好友列表...")

        def _worker(_ev: threading.Event) -> None:
            try:
                info = resolve_onebot_self_uin(base_url, preferred_uin=pref_uin, access_token=token)
                rows = load_friends_list(base_url, access_token=token)
                if fmt == "csv":
                    export_rows_to_csv(out_path, rows, FRIEND_EXPORT_COLUMNS)
                else:
                    export_rows_to_json(out_path, rows, meta={"uin": info["uin"], "type": "friends"})
                self.toolbox.post_ui(
                    lambda: (
                        self.toolbox.set_progress(f"已导出 {len(rows)} 位好友 -> {out_path}"),
                        self.toolbox.log(f"[数据导出] 成功导出 {len(rows)} 位好友到 {out_path}"),
                        messagebox.showinfo("导出成功", f"已导出 {len(rows)} 条好友数据到：\n{out_path}", parent=self.toolbox),
                    )
                )
            except Exception as exc:
                err = str(exc)
                self.toolbox.post_ui(lambda: messagebox.showerror("导出失败", err, parent=self.toolbox))

        self.toolbox.run_worker(_worker)

    def _export_members(self, fmt: str) -> None:
        base_url, token = self.toolbox.onebot_endpoint()
        if not base_url:
            messagebox.showwarning("提示", "请先配置 OneBot HTTP 地址。", parent=self.toolbox)
            return
        label = self.target_group_var.get().strip()
        m = re.search(r"\(([1-9]\d{4,11})\)", label)
        if not m:
            messagebox.showinfo("提示", "请先点击「刷新可选群列表」并选择一个目标群。", parent=self.toolbox)
            return
        gid = m.group(1)
        out_path = self._ask_save_path(f"group_{gid}_members", fmt)
        if not out_path:
            return
        self.toolbox.set_progress(f"正在拉取群 {gid} 成员列表...")

        def _worker(_ev: threading.Event) -> None:
            try:
                members = fetch_onebot_group_member_list(base_url, gid, no_cache=True, access_token=token)
                rows = [
                    {
                        **mem,
                        "role_label": ROLE_LABELS.get(str(mem.get("role") or ""), str(mem.get("role") or "")),
                        "join_time_str": format_unix_ts(mem.get("join_time")),
                        "last_sent_time_str": format_unix_ts(mem.get("last_sent_time")),
                    }
                    for mem in members
                ]
                if fmt == "csv":
                    export_rows_to_csv(out_path, rows, GROUP_MEMBER_EXPORT_COLUMNS)
                else:
                    export_rows_to_json(out_path, rows, meta={"group_id": gid, "type": "group_members"})
                self.toolbox.post_ui(
                    lambda: (
                        self.toolbox.set_progress(f"已导出群 {gid} 共 {len(rows)} 名成员 -> {out_path}"),
                        self.toolbox.log(f"[数据导出] 成功导出群 {gid} 成员（{len(rows)} 人）到 {out_path}"),
                        messagebox.showinfo("导出成功", f"已导出群 {gid} 的 {len(rows)} 名成员数据到：\n{out_path}", parent=self.toolbox),
                    )
                )
            except Exception as exc:
                err = str(exc)
                self.toolbox.post_ui(lambda: messagebox.showerror("导出失败", err, parent=self.toolbox))

        self.toolbox.run_worker(_worker)


class _GroupLeaveTab(tk.Frame):
    """🚪 批量退群助手（严格防误退：禁止解散群、锁定跳过群主、白名单保护、强制二次确认）。"""

    def __init__(self, parent: tk.Widget, *, toolbox: "ToolboxView"):
        super().__init__(parent, bg=PALETTE["surface"], padx=12, pady=10)
        self.toolbox = toolbox
        self.rows: list[dict[str, Any]] = []
        self.selected_ids: set[str] = set()
        self.row_status: dict[str, str] = {}
        self._visible_selectable_ids: list[str] = []
        self._active_uin: str = ""
        self._build_ui()

    def _build_ui(self) -> None:
        tk.Label(
            self,
            text=(
                "高危操作严格防误退：本工具永久禁止解散群 (is_dismiss=False)、自动锁定跳过「我是群主」的群、"
                "默认保护「群打卡白名单」中的群，执行前需输入确认口令。"
            ),
            bg=PALETTE["danger_bg"],
            fg=PALETTE["danger"],
            font=(_FONT_UI, 8, "bold"),
            padx=10,
            pady=7,
            anchor="w",
            wraplength=self.toolbox.px(780),
            justify=tk.LEFT,
        ).pack(fill=tk.X, pady=(0, 8))

        bar1 = tk.Frame(self, bg=PALETTE["surface"])
        bar1.pack(fill=tk.X, pady=(0, 8))

        self.load_btn = self.toolbox.make_btn(
            bar1,
            text="🔄 加载群与我在群内角色",
            command=self._on_load,
            bg=PALETTE["accent"],
            fg="#FFFFFF",
            hover_bg=PALETTE["accent_hover"],
            font=(_FONT_UI, 9, "bold"),
            padx=12,
            pady=5,
        )
        self.load_btn.pack(side=tk.LEFT)

        self.exclude_whitelist_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            bar1,
            text="自动排除「群打卡白名单」中的群",
            variable=self.exclude_whitelist_var,
            style="Setting.TCheckbutton",
        ).pack(side=tk.LEFT, padx=(12, 8))

        self.dry_run_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            bar1,
            text="仅预演 (Dry-Run)",
            variable=self.dry_run_var,
            style="Setting.TCheckbutton",
        ).pack(side=tk.LEFT)

        bar2 = tk.Frame(self, bg=PALETTE["surface"])
        bar2.pack(fill=tk.X, pady=(0, 8))
        tk.Label(bar2, text="筛选:", bg=PALETTE["surface"], fg=PALETTE["text"]).pack(side=tk.LEFT)
        self.search_var = tk.StringVar()
        ttk.Entry(bar2, textvariable=self.search_var, width=24, style="Modern.TEntry").pack(
            side=tk.LEFT, padx=(6, 8)
        )
        self.only_selected_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(bar2, text="仅看已选", variable=self.only_selected_var, style="Setting.TCheckbutton").pack(
            side=tk.LEFT, padx=(0, 8)
        )
        for txt, fn in (
            ("全选可选筛选", self._select_visible),
            ("取消当前筛选", self._unselect_visible),
            ("清空勾选", self._clear_selection),
        ):
            self.toolbox.make_btn(
                bar2,
                text=txt,
                command=fn,
                bg=PALETTE["surface_muted"],
                fg=PALETTE["text_secondary"],
                hover_bg=PALETTE["accent_soft"],
                font=(_FONT_UI, 8),
                padx=8,
                pady=3,
                border_color=PALETTE["border"],
            ).pack(side=tk.LEFT, padx=(0, 5))

        wrap = tk.Frame(
            self,
            bg=PALETTE["surface"],
            highlightthickness=1,
            highlightbackground=PALETTE["border"],
        )
        wrap.pack(fill=tk.BOTH, expand=True, pady=(0, 8))

        cols = ("sel", "group_name", "group_id", "member_count", "role", "status")
        self.tree = ttk.Treeview(wrap, columns=cols, show="headings", selectmode="browse", style="Modern.Treeview")
        self.tree.heading("sel", text="状态/选")
        self.tree.heading("group_name", text="群名称")
        self.tree.heading("group_id", text="群号")
        self.tree.heading("member_count", text="成员数")
        self.tree.heading("role", text="我的角色")
        self.tree.heading("status", text="保护/执行状态")
        self.tree.column("sel", width=self.toolbox.px(95), anchor="center", stretch=False)
        self.tree.column("group_name", width=self.toolbox.px(230), anchor="w")
        self.tree.column("group_id", width=self.toolbox.px(115), anchor="center", stretch=False)
        self.tree.column("member_count", width=self.toolbox.px(75), anchor="center", stretch=False)
        self.tree.column("role", width=self.toolbox.px(85), anchor="center", stretch=False)
        self.tree.column("status", width=self.toolbox.px(170), anchor="w")

        vsb = ttk.Scrollbar(wrap, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        vsb.pack(side=tk.RIGHT, fill=tk.Y)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        self.tree.tag_configure("locked", foreground=PALETTE["text_muted"], background="#F8FAFC")
        self.tree.tag_configure("danger", foreground=PALETTE["danger"])
        self.tree.tag_configure("ok", foreground=PALETTE["success"])

        self.tree.bind("<Button-1>", self._on_tree_click)

        bottom = tk.Frame(self, bg=PALETTE["surface"])
        bottom.pack(fill=tk.X)
        self.stats_var = tk.StringVar(value="请先加载群列表与角色信息")
        tk.Label(bottom, textvariable=self.stats_var, bg=PALETTE["surface"], fg=PALETTE["text_secondary"], font=(_FONT_UI, 8, "bold")).pack(
            side=tk.LEFT
        )

        self.leave_btn = self.toolbox.make_btn(
            bottom,
            text="⚠️ 执行批量退群",
            command=self._on_leave_clicked,
            bg=PALETTE["danger"],
            fg="#FFFFFF",
            hover_bg="#B91C1C",
            font=(_FONT_UI, 9, "bold"),
            padx=14,
            pady=5,
        )
        self.leave_btn.pack(side=tk.RIGHT)

        self.stop_btn = self.toolbox.make_btn(
            bottom,
            text="■ 停止",
            command=self.toolbox.cancel_active_work,
            bg=PALETTE["danger_bg"],
            fg=PALETTE["danger"],
            hover_bg="#FECACA",
            font=(_FONT_UI, 8, "bold"),
            padx=10,
            pady=5,
        )
        self.stop_btn.config(state=tk.DISABLED)
        self.stop_btn.pack(side=tk.RIGHT, padx=(0, 6))

        self.search_var.trace_add("write", lambda *_a: self.refresh_table())
        self.only_selected_var.trace_add("write", lambda *_a: self.refresh_table())
        self.exclude_whitelist_var.trace_add("write", lambda *_a: self.refresh_table())

    def _whitelist_set(self) -> set[str]:
        if not self.exclude_whitelist_var.get():
            return set()
        return set(_extract_numeric_ids(str(self.toolbox.app.qun_groups_var.get() or ""), min_len=5, max_len=12))

    def _is_protected(self, row: dict[str, Any], wl_set: set[str]) -> str:
        role = str(row.get("role") or "").lower()
        gid = str(row.get("group_id") or "")
        if role == "owner":
            return "owner"
        if gid in wl_set:
            return "whitelist"
        return ""

    def refresh_table(self) -> None:
        wl_set = self._whitelist_set()
        for iid in self.tree.get_children():
            self.tree.delete(iid)
        self._visible_selectable_ids = []

        kw = self.search_var.get().strip().lower()
        only_sel = bool(self.only_selected_var.get())
        owner_cnt = 0
        wl_cnt = 0

        for row in self.rows:
            gid = str(row.get("group_id") or "")
            if not gid:
                continue
            prot = self._is_protected(row, wl_set)
            if prot == "owner":
                owner_cnt += 1
                self.selected_ids.discard(gid)
            elif prot == "whitelist":
                wl_cnt += 1
                self.selected_ids.discard(gid)

            checked = gid in self.selected_ids
            if only_sel and not checked:
                continue
            gname = str(row.get("group_name") or gid)
            if kw and kw not in gid.lower() and kw not in gname.lower():
                continue

            if not prot:
                self._visible_selectable_ids.append(gid)

            if prot == "owner":
                sel_txt, st_txt, tag = "🔒 群主锁定", "自动跳过（群主）", ("locked",)
            elif prot == "whitelist":
                sel_txt, st_txt, tag = "🛡 白名单", "已排除打卡白名单", ("locked",)
            else:
                sel_txt = "☑" if checked else "☐"
                st_txt = self.row_status.get(gid, "可退群")
                tag = ("ok",) if "已退出" in st_txt else (("danger",) if "失败" in st_txt else ())

            self.tree.insert(
                "",
                tk.END,
                iid=gid,
                values=(
                    sel_txt,
                    gname,
                    gid,
                    row.get("member_count", 0),
                    row.get("role_label") or row.get("role") or "-",
                    st_txt,
                ),
                tags=tag,
            )

        if self.rows:
            self.stats_var.set(
                f"共 {len(self.rows)} 群 | 已选待退 {len(self.selected_ids)} 群 | "
                f"群主锁定 {owner_cnt} | 白名单保护 {wl_cnt}"
            )

    def _on_tree_click(self, event: Any) -> None:
        if self.tree.identify_region(event.x, event.y) != "cell":
            return
        if self.tree.identify_column(event.x) != "#1":
            return
        iid = self.tree.identify_row(event.y)
        if not iid:
            return
        wl_set = self._whitelist_set()
        row = next((r for r in self.rows if str(r.get("group_id")) == iid), None)
        if not row or self._is_protected(row, wl_set):
            return
        if iid in self.selected_ids:
            self.selected_ids.remove(iid)
        else:
            self.selected_ids.add(iid)
        self.refresh_table()

    def _select_visible(self) -> None:
        self.selected_ids.update(self._visible_selectable_ids)
        self.refresh_table()

    def _unselect_visible(self) -> None:
        self.selected_ids.difference_update(self._visible_selectable_ids)
        self.refresh_table()

    def _clear_selection(self) -> None:
        self.selected_ids.clear()
        self.refresh_table()

    def _on_load(self) -> None:
        base_url, token = self.toolbox.onebot_endpoint()
        if not base_url:
            messagebox.showwarning("提示", "请先配置 OneBot HTTP 地址。", parent=self.toolbox)
            return
        pref_uin = self.toolbox.preferred_uin()
        self.load_btn.config(state=tk.DISABLED)
        self.toolbox.set_progress("正在加载群列表与我在各群的角色...")

        def _worker(cancel_ev: threading.Event) -> None:
            try:
                info = resolve_onebot_self_uin(base_url, preferred_uin=pref_uin, access_token=token)
                uid = info["uin"]
                data = load_groups_with_self_cards(base_url, uid, access_token=token, cancel_event=cancel_ev)

                def _apply() -> None:
                    self._active_uin = uid
                    self.rows = data
                    self.selected_ids.clear()
                    self.row_status.clear()
                    self.refresh_table()
                    self.load_btn.config(state=tk.NORMAL)
                    self.toolbox.set_progress(f"已加载 {len(data)} 个群与角色信息")

                self.toolbox.post_ui(_apply)
            except Exception as exc:
                err = str(exc)
                self.toolbox.post_ui(
                    lambda: (
                        self.load_btn.config(state=tk.NORMAL),
                        messagebox.showerror("加载失败", err, parent=self.toolbox),
                    )
                )

        self.toolbox.run_worker(_worker)

    def _on_leave_clicked(self) -> None:
        base_url, token = self.toolbox.onebot_endpoint()
        if not base_url:
            messagebox.showwarning("提示", "OneBot HTTP 地址未配置。", parent=self.toolbox)
            return
        wl_set = self._whitelist_set()
        targets = [
            r for r in self.rows if str(r.get("group_id")) in self.selected_ids and not self._is_protected(r, wl_set)
        ]
        if not targets:
            messagebox.showinfo("提示", "请先勾选需要退出的非群主群。", parent=self.toolbox)
            return

        if self.dry_run_var.get():
            self._run_leave(base_url, token, targets, confirm_token="", dry_run=True)
            return

        # 严格二次确认弹窗
        dlg = tk.Toplevel(self.toolbox)
        dlg.title("高危操作二次确认：批量退群")
        dlg.geometry(self.toolbox.dialog_geometry(540, 430))
        dlg.configure(bg=PALETTE["surface"])
        dlg.transient(self.toolbox.winfo_toplevel())

        wrap = tk.Frame(dlg, bg=PALETTE["surface"], padx=16, pady=14)
        wrap.pack(fill=tk.BOTH, expand=True)

        tk.Label(
            wrap,
            text=f"即将退出以下 {len(targets)} 个群聊（不可撤销，已自动排除群主群与白名单）：",
            bg=PALETTE["danger_bg"],
            fg=PALETTE["danger"],
            font=(_FONT_UI, 9, "bold"),
            padx=10,
            pady=6,
            anchor="w",
        ).pack(fill=tk.X, pady=(0, 8))

        lst = tk.Text(wrap, height=11, font=("Consolas", 9), relief=tk.SOLID, bd=1)
        lst.pack(fill=tk.BOTH, expand=True, pady=(0, 10))
        for g in targets:
            lst.insert(tk.END, f"- {g.get('group_name', g.get('group_id'))}  ({g.get('group_id')})\n")
        lst.config(state=tk.DISABLED)

        tk.Label(
            wrap,
            text=f"请输入待退群数量「{len(targets)}」或「CONFIRM」以解锁确认按钮：",
            bg=PALETTE["surface"],
            fg=PALETTE["text"],
            font=(_FONT_UI, 9, "bold"),
            anchor="w",
        ).pack(fill=tk.X, pady=(0, 4))

        confirm_var = tk.StringVar()
        ent = ttk.Entry(wrap, textvariable=confirm_var, style="Modern.TEntry")
        ent.pack(fill=tk.X, pady=(0, 10))
        ent.focus_set()

        bar = tk.Frame(wrap, bg=PALETTE["surface"])
        bar.pack(fill=tk.X)

        def _confirm() -> None:
            tok = confirm_var.get().strip()
            dlg.destroy()
            self._run_leave(base_url, token, targets, confirm_token=tok, dry_run=False)

        self.toolbox.make_btn(bar, text="取消", command=dlg.destroy, bg=PALETTE["surface_muted"], fg=PALETTE["text_secondary"], padx=12, pady=5).pack(
            side=tk.RIGHT, padx=(8, 0)
        )
        ok_btn = self.toolbox.make_btn(
            bar, text="确认执行退群", command=_confirm, bg=PALETTE["danger"], fg="#FFFFFF", font=(_FONT_UI, 9, "bold"), padx=14, pady=5
        )
        ok_btn.config(state=tk.DISABLED)
        ok_btn.pack(side=tk.RIGHT)

        def _check_input(*_a: Any) -> None:
            v = confirm_var.get().strip().upper()
            ok_btn.config(state=tk.NORMAL if v in (str(len(targets)), "CONFIRM") else tk.DISABLED)

        confirm_var.trace_add("write", _check_input)

    def _run_leave(
        self,
        base_url: str,
        token: str,
        targets: list[dict[str, Any]],
        *,
        confirm_token: str,
        dry_run: bool,
    ) -> None:
        pref_uin = self._active_uin or self.toolbox.preferred_uin()
        self.leave_btn.config(state=tk.DISABLED)
        self.stop_btn.config(state=tk.NORMAL)

        def _worker(cancel_ev: threading.Event) -> None:
            try:
                info = resolve_onebot_self_uin(base_url, preferred_uin=pref_uin, access_token=token)
                res = execute_batch_group_leave(
                    base_url,
                    info["uin"],
                    targets,
                    access_token=token,
                    confirm_token=confirm_token,
                    dry_run=dry_run,
                    cancel_event=cancel_ev,
                    progress_cb=lambda d, t, gid, _s: self.toolbox.post_ui(
                        lambda: self.toolbox.set_progress(f"批量退群进度：{d}/{t}（当前群 {gid}）")
                    ),
                    log_fn=lambda msg: self.toolbox.log(f"[批量退群] {msg}"),
                )

                def _done() -> None:
                    self.leave_btn.config(state=tk.NORMAL)
                    self.stop_btn.config(state=tk.DISABLED)
                    if res["dry_run"]:
                        msg = f"[Dry-Run 预演] 计划退出 {res['planned']} 个群（已跳过群主群 {len(res['skipped_owner'])} 个）。"
                        self.toolbox.set_progress(msg)
                        messagebox.showinfo("Dry-Run 预演", msg, parent=self.toolbox)
                        return
                    left_ids = {str(g.get("group_id")) for g in res["succeeded"]}
                    for gid in left_ids:
                        self.row_status[gid] = "已退出"
                        self.selected_ids.discard(gid)
                    for fail in res["failed"]:
                        self.row_status[str(fail.get("group_id"))] = f"失败: {fail.get('error', '')[:16]}"
                    self.refresh_table()
                    summary = f"批量退群完成：成功退出 {len(res['succeeded'])} 个群，失败 {len(res['failed'])} 个"
                    self.toolbox.set_progress(summary)
                    self.toolbox.log(summary)
                    messagebox.showinfo("退群完成", summary, parent=self.toolbox)

                self.toolbox.post_ui(_done)
            except Exception as exc:
                err = str(exc)
                self.toolbox.post_ui(
                    lambda: (
                        self.leave_btn.config(state=tk.NORMAL),
                        self.stop_btn.config(state=tk.DISABLED),
                        messagebox.showerror("退群失败", err, parent=self.toolbox),
                    )
                )

        self.toolbox.run_worker(_worker)


class _OnlineStatusTab(tk.Frame):
    """🟢 QQ 在线状态快捷切换标签页。"""

    def __init__(self, parent: tk.Widget, *, toolbox: "ToolboxView"):
        super().__init__(parent, bg=PALETTE["surface"], padx=14, pady=12)
        self.toolbox = toolbox
        self._build_ui()

    def _build_ui(self) -> None:
        self.feedback_var = tk.StringVar(value="点击下方任意状态按钮即可通过 NapCat 实时切换 QQ 在线状态。")
        tk.Label(
            self,
            textvariable=self.feedback_var,
            bg=PALETTE["info_bg"],
            fg=PALETTE["info"],
            font=(_FONT_UI, 9, "bold"),
            padx=10,
            pady=7,
            anchor="w",
        ).pack(fill=tk.X, pady=(0, 12))

        # 基础状态
        basic_card = self._make_section("基础在线状态")
        basic_grid = tk.Frame(basic_card, bg=PALETTE["surface_muted"])
        basic_grid.pack(fill=tk.X)
        basics = [p for p in ONLINE_STATUS_PRESETS if p["group"] == "basic"]
        for idx, preset in enumerate(basics):
            btn = self.toolbox.make_btn(
                basic_grid,
                text=preset["label"],
                command=lambda p=preset: self._apply_preset(p),
                bg=PALETTE["surface"],
                fg=PALETTE["text"],
                hover_bg=PALETTE["accent_soft"],
                font=(_FONT_UI, 9, "bold"),
                padx=14,
                pady=8,
                border_color=PALETTE["border"],
            )
            btn.grid(row=idx // 3, column=idx % 3, sticky="ew", padx=5, pady=5)
        for col in range(3):
            basic_grid.columnconfigure(col, weight=1)

        # 趣味扩展状态
        ext_card = self._make_section("趣味扩展状态（NapCat ext_status）")
        ext_grid = tk.Frame(ext_card, bg=PALETTE["surface_muted"])
        ext_grid.pack(fill=tk.X, pady=(0, 8))
        exts = [p for p in ONLINE_STATUS_PRESETS if p["group"] == "ext"]
        for idx, preset in enumerate(exts):
            btn = self.toolbox.make_btn(
                ext_grid,
                text=preset["label"],
                command=lambda p=preset: self._apply_preset(p),
                bg=PALETTE["surface"],
                fg=PALETTE["accent"],
                hover_bg=PALETTE["accent_soft"],
                font=(_FONT_UI, 9, "bold"),
                padx=12,
                pady=7,
                border_color=PALETTE["accent_border"],
            )
            btn.grid(row=idx // 5, column=idx % 5, sticky="ew", padx=4, pady=4)
        for col in range(5):
            ext_grid.columnconfigure(col, weight=1)

        bat_row = tk.Frame(ext_card, bg=PALETTE["surface_muted"])
        bat_row.pack(fill=tk.X)
        tk.Label(bat_row, text="「电池电量」状态电量百分比:", bg=PALETTE["surface_muted"], fg=PALETTE["text"]).pack(
            side=tk.LEFT
        )
        self.battery_var = tk.IntVar(value=85)
        tk.Scale(
            bat_row,
            from_=0,
            to=100,
            orient=tk.HORIZONTAL,
            variable=self.battery_var,
            bg=PALETTE["surface_muted"],
            highlightthickness=0,
            length=self.toolbox.px(220),
        ).pack(side=tk.LEFT, padx=8)

        # 自定义状态码
        custom_card = self._make_section("高级：自定义状态码")
        crow = tk.Frame(custom_card, bg=PALETTE["surface_muted"])
        crow.pack(fill=tk.X)
        self.custom_status_var = tk.StringVar(value="10")
        self.custom_ext_var = tk.StringVar(value="0")
        self.custom_bat_var = tk.StringVar(value="0")
        for lbl, var in (
            ("status:", self.custom_status_var),
            ("ext_status:", self.custom_ext_var),
            ("battery_status:", self.custom_bat_var),
        ):
            tk.Label(crow, text=lbl, bg=PALETTE["surface_muted"], fg=PALETTE["text"]).pack(side=tk.LEFT)
            ttk.Entry(crow, textvariable=var, width=8, style="Modern.TEntry").pack(side=tk.LEFT, padx=(4, 12))

        self.toolbox.make_btn(
            crow,
            text="应用自定义状态",
            command=self._apply_custom,
            bg=PALETTE["accent"],
            fg="#FFFFFF",
            hover_bg=PALETTE["accent_hover"],
            font=(_FONT_UI, 9, "bold"),
            padx=12,
            pady=5,
        ).pack(side=tk.LEFT)

    def _make_section(self, title: str) -> tk.Frame:
        card = tk.Frame(
            self,
            bg=PALETTE["surface_muted"],
            padx=12,
            pady=10,
            highlightthickness=1,
            highlightbackground=PALETTE["border"],
        )
        card.pack(fill=tk.X, pady=(0, 12))
        tk.Label(
            card, text=title, bg=PALETTE["surface_muted"], fg=PALETTE["text"], font=(_FONT_UI, 10, "bold"), anchor="w"
        ).pack(fill=tk.X, pady=(0, 8))
        return card

    def _apply_preset(self, preset: dict[str, Any]) -> None:
        bat = int(self.battery_var.get()) if preset.get("uses_battery") else 0
        self._send_status(
            status=int(preset["status"]),
            ext_status=int(preset["ext_status"]),
            battery_status=bat,
            label=str(preset["label"]),
        )

    def _apply_custom(self) -> None:
        try:
            st = int(self.custom_status_var.get().strip())
            ext = int(self.custom_ext_var.get().strip())
            bat = int(self.custom_bat_var.get().strip())
        except ValueError:
            messagebox.showwarning("参数错误", "status / ext_status / battery_status 必须为整数。", parent=self.toolbox)
            return
        self._send_status(status=st, ext_status=ext, battery_status=bat, label=f"自定义({st}/{ext}/{bat}%)")

    def _send_status(self, *, status: int, ext_status: int, battery_status: int, label: str) -> None:
        base_url, token = self.toolbox.onebot_endpoint()
        if not base_url:
            messagebox.showwarning("提示", "请先配置 OneBot HTTP 地址。", parent=self.toolbox)
            return
        self.feedback_var.set(f"正在切换在线状态为「{label}」...")

        def _worker(_ev: threading.Event) -> None:
            try:
                set_napcat_online_status(base_url, status, ext_status, battery_status, access_token=token)
                msg = f"已切换 QQ 在线状态为：{label}（status={status}, ext_status={ext_status}, battery={battery_status}）"
                self.toolbox.post_ui(
                    lambda: (
                        self.feedback_var.set(msg),
                        self.toolbox.set_progress(msg),
                        self.toolbox.log(f"[在线状态] {msg}"),
                    )
                )
            except Exception as exc:
                err = str(exc)
                self.toolbox.post_ui(
                    lambda: (
                        self.feedback_var.set(f"切换失败：{err}"),
                        messagebox.showerror("切换在线状态失败", err, parent=self.toolbox),
                    )
                )

        self.toolbox.run_worker(_worker)


class ToolboxView(tk.Frame):
    """「🧰 群与社交工具箱」主视图容器（嵌入主窗口右侧内容区）。"""

    def __init__(self, parent: tk.Widget, *, app: Any):
        super().__init__(parent, bg=PALETTE["bg"])
        self.app = app
        self._active_cancel: Optional[threading.Event] = None
        self._build_ui()

    def px(self, value: int) -> int:
        fn = getattr(self.app, "_px", None)
        if callable(fn):
            return int(fn(value))
        return int(value)

    def dialog_geometry(self, w: int, h: int) -> str:
        sw = max(800, int(self.winfo_screenwidth() or 1280))
        sh = max(600, int(self.winfo_screenheight() or 800))
        rw = min(self.px(w), int(sw * 0.88))
        rh = min(self.px(h), int(sh * 0.85))
        return f"{rw}x{rh}"

    def make_btn(
        self,
        parent: tk.Widget,
        *,
        text: str,
        command: Any,
        bg: str,
        fg: str,
        hover_bg: Optional[str] = None,
        font: tuple[Any, ...] = (_FONT_UI, 9),
        padx: int = 12,
        pady: int = 5,
        border_color: Optional[str] = None,
    ) -> tk.Button:
        return self.app._make_flat_button(
            parent,
            text=text,
            command=command,
            bg=bg,
            fg=fg,
            hover_bg=hover_bg,
            font=font,
            padx=padx,
            pady=pady,
            border_color=border_color,
        )

    def onebot_endpoint(self) -> tuple[str, str]:
        url_var = getattr(self.app, "onebot_url_var", None)
        tok_var = getattr(self.app, "onebot_token_var", None)
        url = str(url_var.get() if url_var is not None else "").strip().rstrip("/")
        tok = str(tok_var.get() if tok_var is not None else "").strip()
        return url, tok

    def preferred_uin(self) -> str:
        return str(self.app._current_uin() or "").strip()

    def log(self, message: str) -> None:
        self.app._ui_queue.put(("log", message))

    def post_ui(self, fn: Callable[[], None]) -> None:
        self.app._ui_queue.put(("ui_call", fn))

    def set_progress(self, text: str) -> None:
        self.progress_var.set(text)

    def run_worker(self, target: Callable[[threading.Event], None]) -> None:
        self.cancel_active_work()
        ev = threading.Event()
        self._active_cancel = ev
        threading.Thread(target=target, args=(ev,), daemon=True).start()

    def cancel_active_work(self) -> None:
        if self._active_cancel is not None:
            self._active_cancel.set()

    def on_account_changed(self) -> None:
        self._refresh_header_status()

    def _build_ui(self) -> None:
        header = tk.Frame(
            self,
            bg=PALETTE["surface"],
            padx=14,
            pady=10,
            highlightthickness=1,
            highlightbackground=PALETTE["border"],
        )
        header.pack(fill=tk.X, pady=(0, 10))

        self.header_status_var = tk.StringVar(value="OneBot 通道：待检测")
        tk.Label(
            header,
            textvariable=self.header_status_var,
            bg=PALETTE["surface"],
            fg=PALETTE["text"],
            font=(_FONT_UI, 9, "bold"),
        ).pack(side=tk.LEFT)

        self.progress_var = tk.StringVar(value="就绪：可先点击「加载列表」或开启 Dry-Run 预演")
        tk.Label(
            header,
            textvariable=self.progress_var,
            bg=PALETTE["surface"],
            fg=PALETTE["text_secondary"],
            font=(_FONT_UI, 9),
        ).pack(side=tk.LEFT, padx=(16, 10), fill=tk.X, expand=True)

        self.make_btn(
            header,
            text="检测 OneBot",
            command=self._on_probe,
            bg=PALETTE["accent_soft"],
            fg=PALETTE["accent"],
            hover_bg="#DBEAFE",
            font=(_FONT_UI, 8, "bold"),
            padx=10,
            pady=4,
        ).pack(side=tk.RIGHT)

        self.notebook = ttk.Notebook(self, style="Modern.TNotebook")
        self.notebook.pack(fill=tk.BOTH, expand=True)

        self.group_card_tab = _BatchTextEditorTab(self.notebook, toolbox=self, kind="group_card")
        self.friend_remark_tab = _BatchTextEditorTab(self.notebook, toolbox=self, kind="friend_remark")
        self.export_tab = _DataExportTab(self.notebook, toolbox=self)
        self.leave_tab = _GroupLeaveTab(self.notebook, toolbox=self)
        self.status_tab = _OnlineStatusTab(self.notebook, toolbox=self)

        self.notebook.add(self.group_card_tab, text="🏷️ 批量改群昵称")
        self.notebook.add(self.friend_remark_tab, text="📝 批量改好友备注")
        self.notebook.add(self.export_tab, text="📤 数据导出")
        self.notebook.add(self.leave_tab, text="🚪 批量退群助手")
        self.notebook.add(self.status_tab, text="🟢 在线状态切换")

        self._refresh_header_status()

    def _refresh_header_status(self) -> None:
        url, _ = self.onebot_endpoint()
        uin = self.preferred_uin() or "未指定"
        self.header_status_var.set(f"OneBot: {url or '未配置'} | 当前账号: {uin}")

    def _on_probe(self) -> None:
        base_url, token = self.onebot_endpoint()
        if not base_url:
            messagebox.showwarning("提示", "请先在「参数与定时」中配置或启动本地 OneBot/NapCat。", parent=self)
            return
        self.set_progress("正在探测 OneBot 连通状态...")

        def _worker(_ev: threading.Event) -> None:
            info = probe_onebot_http(base_url, access_token=token)
            if info.get("ok") and info.get("online"):
                txt = f"OneBot 在线：{info.get('nickname') or ''} ({info.get('user_id') or '-'})"
            else:
                txt = f"OneBot 未就绪：{info.get('error') or '离线'}"
            self.post_ui(lambda: (self.header_status_var.set(txt), self.set_progress(txt)))

        self.run_worker(_worker)
