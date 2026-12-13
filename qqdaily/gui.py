"""QQDailyTool 现代双栏桌面图形界面（深色侧边导航 + 卡片工作台 + 终端日志）。"""

from __future__ import annotations

import ctypes
import os
import queue
import re
import threading
import tkinter as tk
import webbrowser
from datetime import datetime
from tkinter import filedialog, messagebox, scrolledtext, ttk
from typing import Any, Optional
from urllib.parse import urlparse

from .desktop_qq import fetch_onebot_friend_list, probe_onebot_http
from .onebot_local import (
    DEFAULT_NAPCAT_WEBUI_PORT,
    DEFAULT_ONEBOT_PORT,
    DEFAULT_WEBUI_PORT,
    LLBOT_AUTH_PORTAL_URL,
    LocalOneBotBridgeServer,
    auto_connect_and_fetch_onebot,
    discover_running_onebot,
    find_available_port,
    generate_access_token,
    get_onebot_home,
    inspect_installed_onebot,
    is_port_open,
    launch_external_onebot,
    read_napcat_webui_port,
    setup_lagrange,
    setup_llbot,
    setup_napcat,
)
from .runner import TaskRunner
from .store import AppStore, today_str
from .tasks import ALL_TASKS, BaseTask, TaskResult
from .tasks.bodian import BodianAuthClient, generate_device_id
from .toolbox_ui import ToolboxView

VISIBILITY_LABELS: list[tuple[str, str]] = [
    ("private", "仅自己可见（推荐默认）"),
    ("friends", "QQ好友可见"),
    ("public", "所有人可见"),
]
LABEL_TO_VISIBILITY = {label: key for key, label in VISIBILITY_LABELS}
VISIBILITY_TO_LABEL = dict(VISIBILITY_LABELS)

FIRE_MODE_LABELS: list[tuple[str, str]] = [
    ("poke", "戳一戳(静默)"),
    ("message", "私聊续火"),
    ("both", "戳一戳+私聊"),
]
LABEL_TO_FIRE_MODE = {label: key for key, label in FIRE_MODE_LABELS}
FIRE_MODE_TO_LABEL = dict(FIRE_MODE_LABELS)

STATUS_BADGE_TEXT = {
    "pending": "待执行",
    "running": "执行中...",
    "success": "已完成",
    "skipped": "已跳过",
    "failed": "失败",
    "not_implemented": "需手Q原生协议",
}

_EXTENDED_DAILY_KEYS = (
    "ti_signin",
    "qzone_visit",
    "qzone_browse",
    "music",
    "bodian",
    "welfare",
    "vip_signin",
    "big_vip",
    "yellow_diamond",
    "tencent_video",
    "pet",
    "qun_checkin",
    "card_like",
    "friend_fire",
    "add_friend",
)

# 任务分类（用于工作台胶囊筛选）
_CATEGORY_TABS: list[tuple[str, str]] = [
    ("all", "全部任务"),
    ("qzone", "空间与日签"),
    ("vip", "会员与福利"),
    ("social", "音乐与互动"),
    ("limited", "受限只读"),
]

_TASK_CATEGORY_MAP: dict[str, str] = {
    "checkin": "qzone",
    "ti_signin": "qzone",
    "publish": "qzone",
    "like": "qzone",
    "qzone_visit": "qzone",
    "qzone_browse": "qzone",
    "welfare": "vip",
    "vip_signin": "vip",
    "big_vip": "vip",
    "yellow_diamond": "vip",
    "tencent_video": "vip",
    "music": "social",
    "bodian": "social",
    "pet": "social",
    "qun_checkin": "social",
    "card_like": "social",
    "friend_fire": "social",
    "add_friend": "social",
}

# 现代设计色板
PALETTE = {
    "sidebar_bg": "#0F172A",
    "sidebar_card": "#1E293B",
    "sidebar_hover": "#1E293B",
    "sidebar_active": "#1E3A5F",
    "sidebar_text": "#F8FAFC",
    "sidebar_muted": "#94A3B8",
    "accent": "#2563EB",
    "accent_hover": "#1D4ED8",
    "accent_soft": "#EFF6FF",
    "accent_border": "#93C5FD",
    "bg": "#F1F5F9",
    "surface": "#FFFFFF",
    "surface_muted": "#F8FAFC",
    "disabled_bg": "#F1F5F9",
    "border": "#E2E8F0",
    "text": "#0F172A",
    "text_secondary": "#475569",
    "text_muted": "#64748B",
    "success": "#16A34A",
    "success_bg": "#DCFCE7",
    "warning": "#D97706",
    "warning_bg": "#FEF3C7",
    "danger": "#DC2626",
    "danger_bg": "#FEE2E2",
    "info": "#2563EB",
    "info_bg": "#DBEAFE",
    "log_bg": "#0B1220",
    "log_fg": "#E2E8F0",
}

_FONT_UI = "Microsoft YaHei UI"


def _enable_hidpi_awareness() -> None:
    """在 Windows 下启用系统级高 DPI 缩放清晰渲染，非 Windows 静默跳过。"""
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass


def _parse_id_list(raw: str) -> list[str]:
    """解析逗号/中文逗号/空白分隔的 QQ 号或群号列表，去重并保持顺序。"""
    parts = re.split(r"[\s,，;；]+", (raw or "").strip())
    out: list[str] = []
    seen: set[str] = set()
    for item in parts:
        cleaned = item.strip()
        if cleaned and cleaned not in seen:
            out.append(cleaned)
            seen.add(cleaned)
    return out


class QQDailyApp:
    """QQDailyTool tkinter 现代双栏桌面主应用。"""

    def __init__(
        self,
        root: Optional[tk.Tk] = None,
        runner: Optional[TaskRunner] = None,
    ):
        _enable_hidpi_awareness()
        self.root = root or tk.Tk()
        try:
            self._dpi_scale = max(1.0, min(3.0, float(self.root.winfo_fpixels("1i")) / 96.0))
        except Exception:
            self._dpi_scale = 1.0
        self.runner = runner or TaskRunner()
        self.store: AppStore = self.runner.store

        self._ui_queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        self._cancel_event: Optional[threading.Event] = None
        self._worker_thread: Optional[threading.Thread] = None
        self._qr_stop_event: Optional[threading.Event] = None
        self._qr_dialog: Optional[tk.Toplevel] = None
        self._onebot_dialog: Optional[tk.Toplevel] = None
        self._local_onebot_server: Optional[LocalOneBotBridgeServer] = None
        self._accounts: list[dict[str, Any]] = []
        self._onebot_accounts: dict[str, dict[str, str]] = {}
        self._closed = False
        self._bodian_device_id: str = ""
        self._onebot_engine_var = tk.StringVar(value="builtin")
        self._onebot_port_var = tk.IntVar(value=DEFAULT_ONEBOT_PORT)
        self._onebot_webui_port_var = tk.IntVar(value=DEFAULT_WEBUI_PORT)
        self._onebot_napcat_webui_port_var = tk.IntVar(value=DEFAULT_NAPCAT_WEBUI_PORT)
        self.onebot_auto_embed_var = tk.BooleanVar(value=True)
        self.onebot_badge_var = tk.StringVar(value="OneBot 初始化中")
        self._active_view = "tasks"
        self._active_category = "all"
        self._log_lines = 0

        self.task_vars: dict[str, tk.BooleanVar] = {}
        self.task_status_vars: dict[str, tk.StringVar] = {}
        self._task_phase_map: dict[str, str] = {t.key: t.phase for t in ALL_TASKS}
        self._card_widgets: dict[str, dict[str, Any]] = {}
        self._nav_buttons: dict[str, dict[str, Any]] = {}
        self._filter_buttons: dict[str, tk.Button] = {}
        self._view_frames: dict[str, tk.Frame] = {}
        self._toolbox_view: Optional[ToolboxView] = None

        self.root.title("QQDailyTool - QQ 日常任务助手 (独立自用版)")
        sw = max(800, int(self.root.winfo_screenwidth() or 1280))
        sh = max(600, int(self.root.winfo_screenheight() or 800))
        win_w = min(self._px(1160), int(sw * 0.90))
        win_h = min(self._px(780), int(sh * 0.86))
        min_w = min(self._px(920), int(sw * 0.80))
        min_h = min(self._px(620), int(sh * 0.75))
        pos_x = max(0, (sw - win_w) // 2)
        pos_y = max(0, (sh - win_h) // 2)
        self.root.geometry(f"{win_w}x{win_h}+{pos_x}+{pos_y}")
        self.root.minsize(min_w, min_h)
        self.root.configure(bg=PALETTE["bg"])
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

        self._config = self.store.load_config()
        self._configure_styles()
        self._build_ui()
        self._load_config_into_ui()
        self._refresh_summary()
        self.switch_view("tasks")

        self._poll_job = self.root.after(100, self._poll_queue)
        self._sched_job = self.root.after(15000, self._tick_schedule)
        self._onebot_init_job = self.root.after(250, self._auto_embed_onebot_startup)

    def _px(self, value: int) -> int:
        """按当前系统 DPI 缩放换算像素尺寸。"""
        return max(1, int(round(value * self._dpi_scale)))

    def _dialog_geometry(self, logical_w: int, logical_h: int) -> str:
        """按系统 DPI 缩放弹窗尺寸并居中显示，避免超出屏幕边界。"""
        sw = max(800, int(self.root.winfo_screenwidth() or 1280))
        sh = max(600, int(self.root.winfo_screenheight() or 800))
        w = min(self._px(logical_w), int(sw * 0.88))
        h = min(self._px(logical_h), int(sh * 0.85))
        x = max(0, (sw - w) // 2)
        y = max(0, (sh - h) // 2)
        return f"{w}x{h}+{x}+{y}"

    def _fit_dialog_to_content(
        self,
        dlg: tk.Toplevel,
        body: tk.Widget,
        min_logical_w: int,
        min_logical_h: int,
    ) -> None:
        """根据内容实际所需尺寸自适应弹窗大小，防止高 DPI 下控件被裁切。"""
        dlg.update_idletasks()
        sw = max(800, int(self.root.winfo_screenwidth() or 1280))
        sh = max(600, int(self.root.winfo_screenheight() or 800))
        req_w = body.winfo_reqwidth() + self._px(16)
        req_h = body.winfo_reqheight() + self._px(20)
        w = min(max(self._px(min_logical_w), req_w), int(sw * 0.90))
        h = min(max(self._px(min_logical_h), req_h), int(sh * 0.86))
        x = max(0, (sw - w) // 2)
        y = max(0, (sh - h) // 2)
        dlg.geometry(f"{w}x{h}+{x}+{y}")
        dlg.minsize(min(w, self._px(min_logical_w)), min(h, self._px(min_logical_h)))

    # ------------------------------------------------------------------ styles
    def _configure_styles(self) -> None:
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        style.configure(".", font=(_FONT_UI, 9), background=PALETTE["bg"], foreground=PALETTE["text"])
        style.configure("Surface.TFrame", background=PALETTE["surface"])
        style.configure("Bg.TFrame", background=PALETTE["bg"])
        style.configure("Surface.TLabel", background=PALETTE["surface"], foreground=PALETTE["text"])
        style.configure("Muted.TLabel", background=PALETTE["surface"], foreground=PALETTE["text_muted"])

        style.configure(
            "Modern.TCheckbutton",
            background=PALETTE["surface"],
            foreground=PALETTE["text"],
            font=(_FONT_UI, 10, "bold"),
        )
        style.map(
            "Modern.TCheckbutton",
            background=[("active", PALETTE["surface"]), ("disabled", PALETTE["disabled_bg"])],
            foreground=[("disabled", PALETTE["text_muted"])],
        )

        style.configure(
            "DisabledCard.TCheckbutton",
            background=PALETTE["disabled_bg"],
            foreground=PALETTE["text_muted"],
            font=(_FONT_UI, 10),
        )
        style.map(
            "DisabledCard.TCheckbutton",
            background=[("disabled", PALETTE["disabled_bg"])],
            foreground=[("disabled", PALETTE["text_muted"])],
        )

        style.configure(
            "Setting.TCheckbutton",
            background=PALETTE["surface"],
            foreground=PALETTE["text"],
            font=(_FONT_UI, 9),
        )
        style.map("Setting.TCheckbutton", background=[("active", PALETTE["surface"])])

        style.configure(
            "Modern.TNotebook",
            background=PALETTE["surface"],
            borderwidth=0,
            tabmargins=(0, 0, 0, 6),
        )
        style.configure(
            "Modern.TNotebook.Tab",
            background=PALETTE["bg"],
            foreground=PALETTE["text_secondary"],
            padding=(self._px(14), self._px(7)),
            font=(_FONT_UI, 9, "bold"),
            borderwidth=0,
        )
        style.map(
            "Modern.TNotebook.Tab",
            background=[("selected", PALETTE["accent"]), ("active", "#E2E8F0")],
            foreground=[("selected", "#FFFFFF"), ("active", PALETTE["text"])],
        )

        style.configure(
            "Modern.TCombobox",
            fieldbackground=PALETTE["surface_muted"],
            background=PALETTE["surface"],
            foreground=PALETTE["text"],
            padding=4,
        )
        style.configure(
            "Modern.TEntry",
            fieldbackground=PALETTE["surface_muted"],
            foreground=PALETTE["text"],
            padding=4,
        )
        style.configure(
            "Modern.TSpinbox",
            fieldbackground=PALETTE["surface_muted"],
            foreground=PALETTE["text"],
            padding=3,
        )
        style.configure(
            "Modern.Treeview",
            background=PALETTE["surface"],
            fieldbackground=PALETTE["surface"],
            foreground=PALETTE["text"],
            rowheight=self._px(28),
            borderwidth=0,
            font=(_FONT_UI, 9),
        )
        style.map(
            "Modern.Treeview",
            background=[("selected", PALETTE["accent_soft"])],
            foreground=[("selected", PALETTE["text"])],
        )
        style.configure(
            "Modern.Treeview.Heading",
            background=PALETTE["surface_muted"],
            foreground=PALETTE["text"],
            font=(_FONT_UI, 9, "bold"),
            relief=tk.FLAT,
            padding=(6, 5),
        )

    def _make_flat_button(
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
        pady: int = 6,
        border_color: Optional[str] = None,
    ) -> tk.Button:
        btn = tk.Button(
            parent,
            text=text,
            command=command,
            bg=bg,
            fg=fg,
            activebackground=hover_bg or bg,
            activeforeground=fg,
            disabledforeground="#94A3B8",
            relief=tk.SOLID if border_color else tk.FLAT,
            bd=1 if border_color else 0,
            highlightthickness=1 if border_color else 0,
            highlightbackground=border_color or bg,
            cursor="hand2",
            font=font,
            padx=padx,
            pady=pady,
        )
        if hover_bg:
            btn.bind(
                "<Enter>",
                lambda _e, b=btn, hb=hover_bg: b.config(bg=hb)
                if str(b.cget("state")) != tk.DISABLED
                else None,
            )
            btn.bind(
                "<Leave>",
                lambda _e, b=btn, ob=bg: b.config(bg=ob)
                if str(b.cget("state")) != tk.DISABLED
                else None,
            )
        return btn

    # ------------------------------------------------------------------ build UI
    def _build_ui(self) -> None:
        shell = tk.Frame(self.root, bg=PALETTE["bg"])
        shell.pack(fill=tk.BOTH, expand=True)

        self._build_sidebar(shell)

        right_area = tk.Frame(shell, bg=PALETTE["bg"])
        right_area.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        self._build_topbar(right_area)

        self._content_host = tk.Frame(right_area, bg=PALETTE["bg"], padx=18, pady=14)
        self._content_host.pack(fill=tk.BOTH, expand=True)

        self._build_view_tasks()
        self._build_view_settings()
        self._build_view_toolbox()
        self._build_view_logs()

    def _build_view_toolbox(self) -> None:
        view = ToolboxView(self._content_host, app=self)
        self._toolbox_view = view
        self._view_frames["toolbox"] = view

    def _build_sidebar(self, parent: tk.Frame) -> None:
        sidebar_w = self._px(244)
        sidebar = tk.Frame(parent, bg=PALETTE["sidebar_bg"], width=sidebar_w)
        sidebar.pack(side=tk.LEFT, fill=tk.Y)
        sidebar.pack_propagate(False)

        # 品牌抬头
        brand = tk.Frame(sidebar, bg=PALETTE["sidebar_bg"], padx=self._px(14), pady=self._px(16))
        brand.pack(fill=tk.X)

        logo = tk.Label(
            brand,
            text="QQ",
            bg=PALETTE["accent"],
            fg="#FFFFFF",
            font=(_FONT_UI, 11, "bold"),
            width=3,
            pady=self._px(4),
        )
        logo.pack(side=tk.LEFT)

        title_box = tk.Frame(brand, bg=PALETTE["sidebar_bg"], padx=self._px(9))
        title_box.pack(side=tk.LEFT, fill=tk.X, expand=True)
        tk.Label(
            title_box,
            text="QQDailyTool",
            bg=PALETTE["sidebar_bg"],
            fg=PALETTE["sidebar_text"],
            font=(_FONT_UI, 12, "bold"),
            anchor="w",
        ).pack(anchor="w")
        tk.Label(
            title_box,
            text="日常任务与加速工作台",
            bg=PALETTE["sidebar_bg"],
            fg=PALETTE["sidebar_muted"],
            font=(_FONT_UI, 8),
            anchor="w",
        ).pack(anchor="w")

        tk.Frame(sidebar, bg="#1E293B", height=1).pack(fill=tk.X, padx=self._px(14), pady=(0, self._px(10)))

        nav_wrap = tk.Frame(sidebar, bg=PALETTE["sidebar_bg"], padx=self._px(10))
        nav_wrap.pack(fill=tk.X)

        self._log_nav_badge_var = tk.StringVar(value="0")
        nav_defs = [
            ("tasks", "🎯", "任务工作台", None),
            ("toolbox", "🧰", "群与社交工具", None),
            ("settings", "⚙️", "参数与定时", None),
            ("logs", "🧾", "运行日志", self._log_nav_badge_var),
        ]
        for key, icon, label, badge_var in nav_defs:
            row = tk.Frame(nav_wrap, bg=PALETTE["sidebar_bg"], cursor="hand2")
            row.pack(fill=tk.X, pady=self._px(3))
            ind = tk.Frame(row, bg=PALETTE["sidebar_bg"], width=self._px(4))
            ind.pack(side=tk.LEFT, fill=tk.Y)
            inner = tk.Frame(row, bg=PALETTE["sidebar_bg"], padx=self._px(10), pady=self._px(8))
            inner.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
            lbl = tk.Label(
                inner,
                text=f"{icon}  {label}",
                bg=PALETTE["sidebar_bg"],
                fg=PALETTE["sidebar_muted"],
                font=(_FONT_UI, 10),
                anchor="w",
            )
            lbl.pack(side=tk.LEFT, fill=tk.X, expand=True)
            badge_lbl = None
            if badge_var is not None:
                badge_lbl = tk.Label(
                    inner,
                    textvariable=badge_var,
                    bg="#334155",
                    fg="#E2E8F0",
                    font=(_FONT_UI, 8, "bold"),
                    padx=self._px(6),
                    pady=self._px(1),
                )
                badge_lbl.pack(side=tk.RIGHT)

            for w in (row, ind, inner, lbl) + ((badge_lbl,) if badge_lbl else ()):
                w.bind("<Button-1>", lambda _e, k=key: self.switch_view(k))
            self._nav_buttons[key] = {
                "row": row,
                "ind": ind,
                "inner": inner,
                "lbl": lbl,
                "badge": badge_lbl,
            }

        # 底部安全提示与今日进度卡
        card_wrap_w = max(160, sidebar_w - self._px(52))
        bottom_card = tk.Frame(
            sidebar,
            bg=PALETTE["sidebar_card"],
            padx=self._px(12),
            pady=self._px(10),
            highlightthickness=1,
            highlightbackground="#334155",
        )
        bottom_card.pack(side=tk.BOTTOM, fill=tk.X, padx=self._px(12), pady=self._px(12))

        self._sidebar_done_var = tk.StringVar(value="今日拓展进度：待查询")
        tk.Label(
            bottom_card,
            textvariable=self._sidebar_done_var,
            bg=PALETTE["sidebar_card"],
            fg="#93C5FD",
            font=(_FONT_UI, 9, "bold"),
            anchor="w",
            justify=tk.LEFT,
            wraplength=card_wrap_w,
        ).pack(fill=tk.X, pady=(0, self._px(5)))

        tk.Label(
            bottom_card,
            text=(
                "安全防风控守则：\n"
                "• 说说默认「仅自己可见」\n"
                "• 加好友仅限小号/机器人白名单\n"
                "• 日志与历史全程脱敏存储"
            ),
            bg=PALETTE["sidebar_card"],
            fg=PALETTE["sidebar_muted"],
            font=(_FONT_UI, 8),
            justify=tk.LEFT,
            anchor="w",
            wraplength=card_wrap_w,
        ).pack(fill=tk.X)

    def _build_topbar(self, parent: tk.Frame) -> None:
        topbar_wrap = tk.Frame(parent, bg=PALETTE["surface"])
        topbar_wrap.pack(fill=tk.X)

        topbar = tk.Frame(topbar_wrap, bg=PALETTE["surface"], padx=18, pady=11)
        topbar.pack(fill=tk.X)

        left = tk.Frame(topbar, bg=PALETTE["surface"])
        left.pack(side=tk.LEFT, fill=tk.X, expand=True)

        self._page_title_var = tk.StringVar(value="任务工作台")
        tk.Label(
            left,
            textvariable=self._page_title_var,
            bg=PALETTE["surface"],
            fg=PALETTE["text"],
            font=(_FONT_UI, 13, "bold"),
        ).pack(side=tk.LEFT)

        self.account_hint_var = tk.StringVar(value="请确保本机 QQ 客户端已登录")
        tk.Label(
            left,
            textvariable=self.account_hint_var,
            bg=PALETTE["accent_soft"],
            fg=PALETTE["accent"],
            font=(_FONT_UI, 8, "bold"),
            padx=8,
            pady=3,
        ).pack(side=tk.LEFT, padx=(12, 0))

        self._onebot_badge_lbl = tk.Label(
            left,
            textvariable=self.onebot_badge_var,
            bg=PALETTE["surface_muted"],
            fg=PALETTE["text_secondary"],
            font=(_FONT_UI, 8, "bold"),
            padx=8,
            pady=3,
            cursor="hand2",
        )
        self._onebot_badge_lbl.pack(side=tk.LEFT, padx=(8, 0))
        self._onebot_badge_lbl.bind("<Button-1>", lambda _e: self._open_onebot_manager_dialog())

        right = tk.Frame(topbar, bg=PALETTE["surface"])
        right.pack(side=tk.RIGHT)

        self.scan_btn = self._make_flat_button(
            right,
            text="扫描本机 QQ",
            command=self.on_scan_accounts,
            bg=PALETTE["surface_muted"],
            fg=PALETTE["text"],
            hover_bg="#E2E8F0",
            border_color=PALETTE["border"],
            padx=10,
            pady=4,
        )
        self.scan_btn.pack(side=tk.LEFT, padx=(0, 8))

        self.account_var = tk.StringVar()
        self.account_combo = ttk.Combobox(
            right,
            textvariable=self.account_var,
            state="readonly",
            width=24,
            style="Modern.TCombobox",
        )
        self.account_combo.pack(side=tk.LEFT, padx=(0, 8))
        self.account_combo.bind(
            "<<ComboboxSelected>>", lambda _e: self._on_account_changed()
        )

        self.level_btn = self._make_flat_button(
            right,
            text="查询QQ等级与加速",
            command=self.on_query_level,
            bg=PALETTE["accent_soft"],
            fg=PALETTE["accent"],
            hover_bg="#DBEAFE",
            border_color="#BFDBFE",
            font=(_FONT_UI, 9, "bold"),
            padx=10,
            pady=4,
        )
        self.level_btn.pack(side=tk.LEFT, padx=(0, 8))

        self.topbar_onebot_fetch_btn = self._make_flat_button(
            right,
            text="获取OneBot/群",
            command=self.on_auto_fetch_onebot,
            bg=PALETTE["success_bg"],
            fg=PALETTE["success"],
            hover_bg="#BBF7D0",
            border_color="#86EFAC",
            font=(_FONT_UI, 9, "bold"),
            padx=10,
            pady=4,
        )
        self.topbar_onebot_fetch_btn.pack(side=tk.LEFT)

        tk.Frame(topbar_wrap, bg=PALETTE["border"], height=1).pack(fill=tk.X)

    def _build_view_tasks(self) -> None:
        view = tk.Frame(self._content_host, bg=PALETTE["bg"])
        self._view_frames["tasks"] = view

        # 1. 顶部仪表概览卡
        hero = tk.Frame(
            view,
            bg=PALETTE["surface"],
            padx=16,
            pady=12,
            highlightthickness=1,
            highlightbackground=PALETTE["border"],
        )
        hero.pack(fill=tk.X, pady=(0, 10))

        hero_left = tk.Frame(hero, bg=PALETTE["surface"])
        hero_left.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 14))

        self.level_var = tk.StringVar(
            value="QQ 等级与加速：点击右上角「查询QQ等级与加速」获取实时状态"
        )
        tk.Label(
            hero_left,
            textvariable=self.level_var,
            bg=PALETTE["surface"],
            fg=PALETTE["accent"],
            font=(_FONT_UI, 10, "bold"),
            anchor="w",
            justify=tk.LEFT,
            wraplength=self._px(560),
        ).pack(fill=tk.X, anchor="w")

        self.summary_var = tk.StringVar(value="今日状态：暂无记录")
        tk.Label(
            hero_left,
            textvariable=self.summary_var,
            bg=PALETTE["surface"],
            fg=PALETTE["text_secondary"],
            font=(_FONT_UI, 9),
            anchor="w",
            justify=tk.LEFT,
            wraplength=self._px(560),
        ).pack(fill=tk.X, anchor="w", pady=(5, 0))

        hero_right = tk.Frame(hero, bg=PALETTE["surface"])
        hero_right.pack(side=tk.RIGHT)

        btn_row = tk.Frame(hero_right, bg=PALETTE["surface"])
        btn_row.pack(anchor="e")

        self.run_btn = self._make_flat_button(
            btn_row,
            text="▶ 执行选中任务",
            command=self.on_run_clicked,
            bg=PALETTE["accent"],
            fg="#FFFFFF",
            hover_bg=PALETTE["accent_hover"],
            font=(_FONT_UI, 10, "bold"),
            padx=16,
            pady=7,
        )
        self.run_btn.pack(side=tk.LEFT)

        self.stop_btn = self._make_flat_button(
            btn_row,
            text="■ 停止",
            command=self.on_stop_clicked,
            bg=PALETTE["danger_bg"],
            fg=PALETTE["danger"],
            hover_bg="#FECACA",
            font=(_FONT_UI, 9, "bold"),
            padx=12,
            pady=7,
        )
        self.stop_btn.config(state=tk.DISABLED)
        self.stop_btn.pack(side=tk.LEFT, padx=(8, 0))

        self.dry_run_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            hero_right,
            text="仅预演 (Dry-Run，不产生真实写入)",
            variable=self.dry_run_var,
            style="Setting.TCheckbutton",
        ).pack(anchor="e", pady=(6, 0))

        # 2. 分类筛选胶囊 + 快捷选择条
        toolbar = tk.Frame(view, bg=PALETTE["bg"])
        toolbar.pack(fill=tk.X, pady=(0, 8))

        filter_box = tk.Frame(toolbar, bg=PALETTE["bg"])
        filter_box.pack(side=tk.LEFT)
        for cat_key, cat_label in _CATEGORY_TABS:
            btn = tk.Button(
                filter_box,
                text=cat_label,
                command=lambda k=cat_key: self._set_category(k),
                relief=tk.FLAT,
                bd=0,
                cursor="hand2",
                font=(_FONT_UI, 9),
                padx=11,
                pady=4,
            )
            btn.pack(side=tk.LEFT, padx=(0, 6))
            self._filter_buttons[cat_key] = btn

        quick_box = tk.Frame(toolbar, bg=PALETTE["bg"])
        quick_box.pack(side=tk.RIGHT)
        for q_text, q_cmd in (
            ("全选可用", self._select_all_implemented),
            ("仅选常用P0", self._select_p0_only),
            ("清空勾选", self._clear_all_tasks),
        ):
            self._make_flat_button(
                quick_box,
                text=q_text,
                command=q_cmd,
                bg=PALETTE["surface"],
                fg=PALETTE["text_secondary"],
                hover_bg="#E2E8F0",
                border_color=PALETTE["border"],
                font=(_FONT_UI, 8),
                padx=9,
                pady=3,
            ).pack(side=tk.LEFT, padx=(6, 0))

        # 3. 可滚轮滚动的 3 列任务卡片容器
        canvas_wrap = tk.Frame(view, bg=PALETTE["bg"])
        canvas_wrap.pack(fill=tk.BOTH, expand=True)

        self._tasks_canvas = tk.Canvas(
            canvas_wrap,
            bg=PALETTE["bg"],
            highlightthickness=0,
            bd=0,
        )
        scrollbar = ttk.Scrollbar(
            canvas_wrap, orient=tk.VERTICAL, command=self._tasks_canvas.yview
        )
        self._tasks_canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self._tasks_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        self._cards_grid = tk.Frame(self._tasks_canvas, bg=PALETTE["bg"])
        self._cards_window_id = self._tasks_canvas.create_window(
            (0, 0), window=self._cards_grid, anchor="nw"
        )
        self._cards_grid.bind(
            "<Configure>",
            lambda _e: self._tasks_canvas.configure(
                scrollregion=self._tasks_canvas.bbox("all")
            ),
        )
        self._tasks_canvas.bind(
            "<Configure>",
            lambda e: self._tasks_canvas.itemconfigure(
                self._cards_window_id, width=e.width
            ),
        )
        self._mousewheel_bind_id = self.root.bind_all(
            "<MouseWheel>", self._on_mousewheel
        )

        for col in range(3):
            self._cards_grid.columnconfigure(col, weight=1, uniform="task_col")

        for task in ALL_TASKS:
            self._create_task_card(task)
        self._set_category("all")

        # 4. 底部实时动态栏
        ticker = tk.Frame(
            view,
            bg=PALETTE["surface"],
            padx=12,
            pady=7,
            highlightthickness=1,
            highlightbackground=PALETTE["border"],
        )
        ticker.pack(fill=tk.X, pady=(8, 0))

        tk.Label(
            ticker,
            text="实时动态",
            bg=PALETTE["info_bg"],
            fg=PALETTE["info"],
            font=(_FONT_UI, 8, "bold"),
            padx=6,
            pady=2,
        ).pack(side=tk.LEFT)

        self._latest_log_var = tk.StringVar(
            value="准备就绪：扫描账号后可先勾选「Dry-Run」预演验证。"
        )
        tk.Label(
            ticker,
            textvariable=self._latest_log_var,
            bg=PALETTE["surface"],
            fg=PALETTE["text_secondary"],
            font=(_FONT_UI, 9),
            anchor="w",
        ).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(10, 10))

        self._make_flat_button(
            ticker,
            text="查看完整日志 →",
            command=lambda: self.switch_view("logs"),
            bg=PALETTE["surface"],
            fg=PALETTE["accent"],
            hover_bg=PALETTE["accent_soft"],
            font=(_FONT_UI, 8, "bold"),
            padx=8,
            pady=2,
        ).pack(side=tk.RIGHT)

    def _create_task_card(self, task: BaseTask) -> None:
        is_ok = bool(task.implemented)
        card_bg = PALETTE["surface"] if is_ok else PALETTE["disabled_bg"]
        stripe_color = self._phase_color(task.phase) if is_ok else "#94A3B8"

        outer = tk.Frame(
            self._cards_grid,
            bg=card_bg,
            highlightthickness=1,
            highlightbackground=PALETTE["border"],
        )
        stripe = tk.Frame(outer, bg=stripe_color, width=4)
        stripe.pack(side=tk.LEFT, fill=tk.Y)

        body = tk.Frame(outer, bg=card_bg, padx=10, pady=8)
        body.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        top_row = tk.Frame(body, bg=card_bg)
        top_row.pack(fill=tk.X)

        var = tk.BooleanVar(value=False)
        self.task_vars[task.key] = var

        chk = ttk.Checkbutton(
            top_row,
            text=f"{task.icon} {task.name}",
            variable=var,
            state=tk.NORMAL if is_ok else tk.DISABLED,
            style="Modern.TCheckbutton" if is_ok else "DisabledCard.TCheckbutton",
        )
        chk.pack(side=tk.LEFT, fill=tk.X, expand=True)

        pill_text = task.phase if is_ok else "受限"
        pill_bg = PALETTE["accent_soft"] if is_ok else "#E2E8F0"
        pill_fg = PALETTE["accent"] if is_ok else PALETTE["text_muted"]
        if is_ok and task.phase == "P0":
            pill_bg, pill_fg = "#EEF2FF", "#4338CA"
        elif is_ok and task.phase == "P1":
            pill_bg, pill_fg = "#ECFEFF", "#0E7490"

        pill = tk.Label(
            top_row,
            text=pill_text,
            bg=pill_bg,
            fg=pill_fg,
            font=(_FONT_UI, 7, "bold"),
            padx=6,
            pady=1,
        )
        pill.pack(side=tk.RIGHT)

        if is_ok:
            badge_text = f"[{task.phase}] {STATUS_BADGE_TEXT['pending']}"
        else:
            badge_text = "[受限] 需手Q原生协议"

        badge_var = tk.StringVar(value=badge_text)
        self.task_status_vars[task.key] = badge_var
        status_lbl = tk.Label(
            body,
            textvariable=badge_var,
            bg=card_bg,
            fg=PALETTE["text_secondary"] if is_ok else PALETTE["text_muted"],
            font=(_FONT_UI, 8),
            anchor="w",
        )
        status_lbl.pack(fill=tk.X, padx=(22, 0), pady=(3, 0))

        sub_hint = self._short_risk_summary(task)
        hint_lbl = tk.Label(
            body,
            text=sub_hint,
            bg=card_bg,
            fg=PALETTE["text_muted"],
            font=(_FONT_UI, 8),
            anchor="w",
        )
        hint_lbl.pack(fill=tk.X, padx=(22, 0), pady=(2, 0))

        if is_ok:
            def _toggle(_e=None, k=task.key) -> None:
                self.task_vars[k].set(not self.task_vars[k].get())

            for widget in (body, top_row, pill, status_lbl, hint_lbl):
                widget.bind("<Button-1>", _toggle)
            outer.bind(
                "<Enter>",
                lambda _e, w=outer: w.config(highlightbackground=PALETTE["accent_border"]),
            )
            outer.bind(
                "<Leave>",
                lambda _e, w=outer: w.config(highlightbackground=PALETTE["border"]),
            )

        category = _TASK_CATEGORY_MAP.get(task.key, "limited") if is_ok else "limited"
        self._card_widgets[task.key] = {
            "task": task,
            "outer": outer,
            "stripe": stripe,
            "status_lbl": status_lbl,
            "category": category,
        }

    def _short_risk_summary(self, task: BaseTask) -> str:
        raw = (task.risk_note or "").strip()
        if not raw:
            return ""
        raw = re.sub(r"^\[受限\]\s*", "", raw)
        return raw if len(raw) <= 22 else raw[:21] + "…"

    def _phase_color(self, phase: str) -> str:
        if phase == "P0":
            return "#4F46E5"
        if phase == "P1":
            return "#0891B2"
        return "#2563EB"

    def _set_category(self, category: str) -> None:
        self._active_category = category
        for cat_key, btn in self._filter_buttons.items():
            active = cat_key == category
            btn.config(
                bg=PALETTE["accent"] if active else PALETTE["surface"],
                fg="#FFFFFF" if active else PALETTE["text_secondary"],
                font=(_FONT_UI, 9, "bold") if active else (_FONT_UI, 9),
            )

        for info in self._card_widgets.values():
            info["outer"].grid_forget()

        visible = [
            info
            for info in self._card_widgets.values()
            if category == "all" or info["category"] == category
        ]
        for idx, info in enumerate(visible):
            row, col = divmod(idx, 3)
            info["outer"].grid(row=row, column=col, sticky="nsew", padx=4, pady=4)

        self._cards_grid.update_idletasks()
        self._tasks_canvas.configure(scrollregion=self._tasks_canvas.bbox("all"))

    def _on_mousewheel(self, event: Any) -> None:
        if self._closed or self._active_view != "tasks":
            return
        try:
            delta = int(-1 * (event.delta / 120))
            if delta == 0:
                delta = -1 if event.delta > 0 else 1
            self._tasks_canvas.yview_scroll(delta, "units")
        except Exception:
            pass

    def _build_view_settings(self) -> None:
        view = tk.Frame(self._content_host, bg=PALETTE["bg"])
        self._view_frames["settings"] = view

        card = tk.Frame(
            view,
            bg=PALETTE["surface"],
            padx=16,
            pady=14,
            highlightthickness=1,
            highlightbackground=PALETTE["border"],
        )
        card.pack(fill=tk.BOTH, expand=True)

        header = tk.Frame(card, bg=PALETTE["surface"])
        header.pack(fill=tk.X, pady=(0, 10))
        tk.Label(
            header,
            text="运行参数、安全白名单与定时配置",
            bg=PALETTE["surface"],
            fg=PALETTE["text"],
            font=(_FONT_UI, 11, "bold"),
        ).pack(side=tk.LEFT)
        tk.Label(
            header,
            text="所有改动点击「保存设置」后实时写入本地 data/config.json",
            bg=PALETTE["surface"],
            fg=PALETTE["text_muted"],
            font=(_FONT_UI, 8),
        ).pack(side=tk.LEFT, padx=(10, 0))

        self.config_notebook = ttk.Notebook(card, style="Modern.TNotebook")
        self.config_notebook.pack(fill=tk.BOTH, expand=True)

        self._build_tab_common()
        self._build_tab_social()
        self._build_tab_music_bodian()

    def _build_view_logs(self) -> None:
        view = tk.Frame(self._content_host, bg=PALETTE["bg"])
        self._view_frames["logs"] = view

        card = tk.Frame(
            view,
            bg=PALETTE["surface"],
            padx=14,
            pady=12,
            highlightthickness=1,
            highlightbackground=PALETTE["border"],
        )
        card.pack(fill=tk.BOTH, expand=True)

        tools = tk.Frame(card, bg=PALETTE["surface"])
        tools.pack(fill=tk.X, pady=(0, 8))
        tk.Label(
            tools,
            text="安全日志终端（已自动脱敏，绝不输出 skey / p_skey / musickey / token 等凭据）",
            bg=PALETTE["surface"],
            fg=PALETTE["text_muted"],
            font=(_FONT_UI, 9),
        ).pack(side=tk.LEFT)

        self._make_flat_button(
            tools,
            text="清空日志",
            command=self._clear_log,
            bg=PALETTE["surface_muted"],
            fg=PALETTE["text_secondary"],
            hover_bg="#E2E8F0",
            border_color=PALETTE["border"],
            padx=10,
            pady=3,
        ).pack(side=tk.RIGHT)

        self._make_flat_button(
            tools,
            text="复制全部日志",
            command=self._copy_all_logs,
            bg=PALETTE["accent_soft"],
            fg=PALETTE["accent"],
            hover_bg="#DBEAFE",
            border_color="#BFDBFE",
            padx=10,
            pady=3,
        ).pack(side=tk.RIGHT, padx=(0, 8))

        self.log_text = scrolledtext.ScrolledText(
            card,
            height=18,
            state=tk.DISABLED,
            font=("Consolas", 9),
            bg=PALETTE["log_bg"],
            fg=PALETTE["log_fg"],
            insertbackground="#FFFFFF",
            relief=tk.FLAT,
            padx=10,
            pady=8,
        )
        self.log_text.tag_configure("ok", foreground="#4ADE80")
        self.log_text.tag_configure("warn", foreground="#FBBF24")
        self.log_text.tag_configure("err", foreground="#F87171")
        self.log_text.tag_configure("head", foreground="#60A5FA")
        self.log_text.pack(fill=tk.BOTH, expand=True)

    def switch_view(self, view_key: str) -> None:
        """切换主界面右侧内容视图（保留所有控件实例，兼容后台更新与单元测试）。"""
        if view_key not in self._view_frames:
            return
        self._active_view = view_key
        titles = {
            "tasks": "任务工作台",
            "toolbox": "群与社交工具箱",
            "settings": "参数与定时设置",
            "logs": "运行日志终端",
        }
        self._page_title_var.set(titles.get(view_key, "任务工作台"))

        for k, frame in self._view_frames.items():
            if k == view_key:
                frame.pack(fill=tk.BOTH, expand=True)
            else:
                frame.pack_forget()

        for k, parts in self._nav_buttons.items():
            active = k == view_key
            bg = PALETTE["sidebar_active"] if active else PALETTE["sidebar_bg"]
            fg = PALETTE["sidebar_text"] if active else PALETTE["sidebar_muted"]
            parts["row"].config(bg=bg)
            parts["inner"].config(bg=bg)
            parts["ind"].config(bg="#3B82F6" if active else PALETTE["sidebar_bg"])
            parts["lbl"].config(
                bg=bg,
                fg=fg,
                font=(_FONT_UI, 10, "bold") if active else (_FONT_UI, 10),
            )

    def _build_tab_common(self) -> None:
        tab = tk.Frame(self.config_notebook, bg=PALETTE["surface"], padx=14, pady=14)
        self.config_notebook.add(tab, text="常用与空间")

        row1 = tk.Frame(tab, bg=PALETTE["surface"])
        row1.pack(fill=tk.X, pady=(0, 12))
        tk.Label(row1, text="说说随机文案:", bg=PALETTE["surface"], fg=PALETTE["text"]).pack(side=tk.LEFT)
        self.publish_text_var = tk.StringVar()
        ttk.Entry(row1, textvariable=self.publish_text_var, width=34, style="Modern.TEntry").pack(
            side=tk.LEFT, padx=(6, 12), fill=tk.X, expand=True
        )
        tk.Label(row1, text="可见范围:", bg=PALETTE["surface"], fg=PALETTE["text"]).pack(side=tk.LEFT)
        self.visibility_var = tk.StringVar(value=VISIBILITY_TO_LABEL["private"])
        ttk.Combobox(
            row1,
            textvariable=self.visibility_var,
            values=[label for _, label in VISIBILITY_LABELS],
            state="readonly",
            width=20,
            style="Modern.TCombobox",
        ).pack(side=tk.LEFT, padx=(6, 10))
        self.cleanup_btn = self._make_flat_button(
            row1,
            text="清理今日测试说说",
            command=self.on_delete_test_post,
            bg=PALETTE["warning_bg"],
            fg="#92400E",
            hover_bg="#FDE68A",
            border_color="#FCD34D",
            padx=10,
            pady=4,
        )
        self.cleanup_btn.pack(side=tk.LEFT)

        row2 = tk.Frame(tab, bg=PALETTE["surface"])
        row2.pack(fill=tk.X, pady=(0, 14))
        tk.Label(row2, text="点赞上限:", bg=PALETTE["surface"], fg=PALETTE["text"]).pack(side=tk.LEFT)
        self.max_likes_var = tk.IntVar(value=3)
        ttk.Spinbox(
            row2, from_=1, to=20, textvariable=self.max_likes_var, width=5, style="Modern.TSpinbox"
        ).pack(side=tk.LEFT, padx=(6, 16))
        self.headless_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            row2, text="无头浏览器运行", variable=self.headless_var, style="Setting.TCheckbutton"
        ).pack(side=tk.LEFT, padx=(0, 16))
        self.force_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            row2,
            text="忽略今日幂等(强制执行)",
            variable=self.force_var,
            style="Setting.TCheckbutton",
        ).pack(side=tk.LEFT, padx=(0, 16))
        self.schedule_enabled_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            row2, text="每日定时执行", variable=self.schedule_enabled_var, style="Setting.TCheckbutton"
        ).pack(side=tk.LEFT)
        self.schedule_time_var = tk.StringVar(value="09:00")
        ttk.Entry(row2, textvariable=self.schedule_time_var, width=7, style="Modern.TEntry").pack(
            side=tk.LEFT, padx=(6, 12)
        )
        self._make_flat_button(
            row2,
            text="保存设置",
            command=self._save_ui_config,
            bg=PALETTE["accent"],
            fg="#FFFFFF",
            hover_bg=PALETTE["accent_hover"],
            font=(_FONT_UI, 9, "bold"),
            padx=14,
            pady=5,
        ).pack(side=tk.RIGHT)

        tip_box = tk.Frame(tab, bg=PALETTE["surface_muted"], padx=12, pady=10, highlightthickness=1, highlightbackground=PALETTE["border"])
        tip_box.pack(fill=tk.X)
        tk.Label(
            tip_box,
            text="提示：定时调度开启后，需保持程序开启（可最小化），每天到达设定时间且当前空闲时将自动执行已勾选任务。",
            bg=PALETTE["surface_muted"],
            fg=PALETTE["text_secondary"],
            font=(_FONT_UI, 8),
            anchor="w",
        ).pack(fill=tk.X)

    def _build_tab_social(self) -> None:
        tab = tk.Frame(self.config_notebook, bg=PALETTE["surface"], padx=14, pady=12)
        self.config_notebook.add(tab, text="互访/群/加好友")

        row1 = tk.Frame(tab, bg=PALETTE["surface"])
        row1.pack(fill=tk.X, pady=(0, 8))
        tk.Label(row1, text="空间互访白名单(逗号分隔):", bg=PALETTE["surface"], fg=PALETTE["text"]).pack(side=tk.LEFT)
        self.visit_targets_var = tk.StringVar()
        ttk.Entry(row1, textvariable=self.visit_targets_var, width=26, style="Modern.TEntry").pack(
            side=tk.LEFT, padx=(6, 10), fill=tk.X, expand=True
        )
        tk.Label(row1, text="互访上限:", bg=PALETTE["surface"], fg=PALETTE["text"]).pack(side=tk.LEFT)
        self.visit_max_var = tk.IntVar(value=5)
        ttk.Spinbox(
            row1, from_=1, to=20, textvariable=self.visit_max_var, width=5, style="Modern.TSpinbox"
        ).pack(side=tk.LEFT, padx=(6, 10))

        tk.Label(row1, text="群消息白名单(群号):", bg=PALETTE["surface"], fg=PALETTE["text"]).pack(side=tk.LEFT)
        self.qun_groups_var = tk.StringVar()
        ttk.Entry(row1, textvariable=self.qun_groups_var, width=16, style="Modern.TEntry").pack(
            side=tk.LEFT, padx=(6, 6)
        )
        self.onebot_auto_fetch_btn = self._make_flat_button(
            row1,
            text="批量选群",
            command=self.on_auto_fetch_onebot,
            bg=PALETTE["success_bg"],
            fg=PALETTE["success"],
            hover_bg="#BBF7D0",
            font=(_FONT_UI, 8, "bold"),
            padx=8,
            pady=3,
        )
        self.onebot_auto_fetch_btn.pack(side=tk.LEFT)

        row_qun = tk.Frame(tab, bg=PALETTE["surface"])
        row_qun.pack(fill=tk.X, pady=(0, 8))
        tk.Label(row_qun, text="群打卡自定义消息:", bg=PALETTE["surface"], fg=PALETTE["text"]).pack(side=tk.LEFT)
        self.qun_msg_var = tk.StringVar(value="每日打卡")
        ttk.Entry(row_qun, textvariable=self.qun_msg_var, width=22, style="Modern.TEntry").pack(
            side=tk.LEFT, padx=(6, 12), fill=tk.X, expand=True
        )
        self.qun_napcat_sign_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            row_qun,
            text="同步原生打卡(NapCat)",
            variable=self.qun_napcat_sign_var,
            style="Setting.TCheckbutton",
        ).pack(side=tk.LEFT)

        row_onebot = tk.Frame(tab, bg=PALETTE["surface"])
        row_onebot.pack(fill=tk.X, pady=(0, 8))
        tk.Label(row_onebot, text="OneBot HTTP:", bg=PALETTE["surface"], fg=PALETTE["text"]).pack(side=tk.LEFT)
        self.onebot_url_var = tk.StringVar()
        ttk.Entry(row_onebot, textvariable=self.onebot_url_var, width=24, style="Modern.TEntry").pack(
            side=tk.LEFT, padx=(6, 10), fill=tk.X, expand=True
        )
        tk.Label(row_onebot, text="Token:", bg=PALETTE["surface"], fg=PALETTE["text"]).pack(side=tk.LEFT)
        self.onebot_token_var = tk.StringVar()
        ttk.Entry(row_onebot, textvariable=self.onebot_token_var, width=16, show="*", style="Modern.TEntry").pack(
            side=tk.LEFT, padx=(6, 10)
        )
        self.onebot_probe_btn = self._make_flat_button(
            row_onebot,
            text="检测连通",
            command=self._on_probe_onebot,
            bg=PALETTE["surface_muted"],
            fg=PALETTE["text"],
            hover_bg=PALETTE["accent_soft"],
            font=(_FONT_UI, 8, "bold"),
            padx=10,
            pady=4,
        )
        self.onebot_probe_btn.pack(side=tk.LEFT, padx=(0, 6))
        self.onebot_mgr_btn = self._make_flat_button(
            row_onebot,
            text="本地 OneBot",
            command=self._open_onebot_manager_dialog,
            bg=PALETTE["accent_soft"],
            fg=PALETTE["accent"],
            hover_bg=PALETTE["accent_border"],
            font=(_FONT_UI, 8, "bold"),
            padx=12,
            pady=4,
        )
        self.onebot_mgr_btn.pack(side=tk.LEFT)

        row2 = tk.Frame(tab, bg=PALETTE["surface"])
        row2.pack(fill=tk.X, pady=(0, 8))
        tk.Label(row2, text="加好友白名单(小号/机器人):", bg=PALETTE["surface"], fg=PALETTE["text"]).pack(side=tk.LEFT)
        self.add_friend_whitelist_var = tk.StringVar()
        ttk.Entry(
            row2, textvariable=self.add_friend_whitelist_var, width=24, style="Modern.TEntry"
        ).pack(side=tk.LEFT, padx=(6, 10), fill=tk.X, expand=True)
        tk.Label(row2, text="单日上限(1-3):", bg=PALETTE["surface"], fg=PALETTE["text"]).pack(side=tk.LEFT)
        self.add_friend_max_var = tk.IntVar(value=1)
        ttk.Spinbox(
            row2, from_=1, to=3, textvariable=self.add_friend_max_var, width=4, style="Modern.TSpinbox"
        ).pack(side=tk.LEFT, padx=(6, 10))
        tk.Label(row2, text="验证附言:", bg=PALETTE["surface"], fg=PALETTE["text"]).pack(side=tk.LEFT)
        self.add_friend_msg_var = tk.StringVar(value="日常互加验证")
        ttk.Entry(row2, textvariable=self.add_friend_msg_var, width=14, style="Modern.TEntry").pack(
            side=tk.LEFT, padx=(6, 10)
        )
        self._make_flat_button(
            row2,
            text="保存设置",
            command=self._save_ui_config,
            bg=PALETTE["accent"],
            fg="#FFFFFF",
            hover_bg=PALETTE["accent_hover"],
            font=(_FONT_UI, 9, "bold"),
            padx=14,
            pady=5,
        ).pack(side=tk.RIGHT)

        row_bot = tk.Frame(tab, bg=PALETTE["surface"])
        row_bot.pack(fill=tk.X, pady=(0, 8))
        self.add_friend_use_official_bots_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            row_bot,
            text="白名单留空时自动从官方 QQ 机器人名单筛选添加",
            variable=self.add_friend_use_official_bots_var,
            style="Setting.TCheckbutton",
        ).pack(side=tk.LEFT, padx=(0, 16))
        self.add_friend_auto_delete_bot_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            row_bot,
            text="成功添加官方机器人后自动删除（仅删本次新增官方机器人）",
            variable=self.add_friend_auto_delete_bot_var,
            style="Setting.TCheckbutton",
        ).pack(side=tk.LEFT)

        row_like = tk.Frame(tab, bg=PALETTE["surface"])
        row_like.pack(fill=tk.X, pady=(0, 6))
        tk.Label(row_like, text="名片赞白名单:", bg=PALETTE["surface"], fg=PALETTE["text"]).pack(side=tk.LEFT)
        self.card_like_targets_var = tk.StringVar()
        ttk.Entry(row_like, textvariable=self.card_like_targets_var, width=22, style="Modern.TEntry").pack(
            side=tk.LEFT, padx=(6, 6), fill=tk.X, expand=True
        )
        self._make_flat_button(
            row_like,
            text="选好友",
            command=lambda: self._on_pick_friends_for(self.card_like_targets_var, "选择名片点赞白名单好友"),
            bg=PALETTE["surface_muted"],
            fg=PALETTE["accent"],
            hover_bg=PALETTE["accent_soft"],
            font=(_FONT_UI, 8, "bold"),
            padx=8,
            pady=3,
        ).pack(side=tk.LEFT, padx=(0, 10))
        self.card_like_auto_reply_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            row_like,
            text="自动回赞(NapCat)",
            variable=self.card_like_auto_reply_var,
            style="Setting.TCheckbutton",
        ).pack(side=tk.LEFT, padx=(0, 10))
        tk.Label(row_like, text="赞数(1-10):", bg=PALETTE["surface"], fg=PALETTE["text"]).pack(side=tk.LEFT)
        self.card_like_times_var = tk.IntVar(value=10)
        ttk.Spinbox(row_like, from_=1, to=10, textvariable=self.card_like_times_var, width=4, style="Modern.TSpinbox").pack(
            side=tk.LEFT, padx=(6, 0)
        )

        row_fire = tk.Frame(tab, bg=PALETTE["surface"])
        row_fire.pack(fill=tk.X, pady=(0, 8))
        tk.Label(row_fire, text="好友续火白名单:", bg=PALETTE["surface"], fg=PALETTE["text"]).pack(side=tk.LEFT)
        self.friend_fire_targets_var = tk.StringVar()
        ttk.Entry(row_fire, textvariable=self.friend_fire_targets_var, width=20, style="Modern.TEntry").pack(
            side=tk.LEFT, padx=(6, 6), fill=tk.X, expand=True
        )
        self._make_flat_button(
            row_fire,
            text="选好友",
            command=lambda: self._on_pick_friends_for(self.friend_fire_targets_var, "选择好友续火白名单"),
            bg=PALETTE["surface_muted"],
            fg=PALETTE["accent"],
            hover_bg=PALETTE["accent_soft"],
            font=(_FONT_UI, 8, "bold"),
            padx=8,
            pady=3,
        ).pack(side=tk.LEFT, padx=(0, 10))
        tk.Label(row_fire, text="续火方式:", bg=PALETTE["surface"], fg=PALETTE["text"]).pack(side=tk.LEFT)
        self.friend_fire_mode_var = tk.StringVar(value=FIRE_MODE_TO_LABEL["poke"])
        ttk.Combobox(
            row_fire,
            textvariable=self.friend_fire_mode_var,
            values=[lbl for _, lbl in FIRE_MODE_LABELS],
            state="readonly",
            width=12,
            style="Modern.TCombobox",
        ).pack(side=tk.LEFT, padx=(6, 10))
        tk.Label(row_fire, text="文案:", bg=PALETTE["surface"], fg=PALETTE["text"]).pack(side=tk.LEFT)
        self.friend_fire_msg_var = tk.StringVar(value="每日续火 {date}")
        ttk.Entry(row_fire, textvariable=self.friend_fire_msg_var, width=14, style="Modern.TEntry").pack(
            side=tk.LEFT, padx=(6, 0)
        )

        warn_box = tk.Frame(tab, bg=PALETTE["danger_bg"], padx=12, pady=8)
        warn_box.pack(fill=tk.X)
        tk.Label(
            warn_box,
            text=(
                "安全提示：群消息打卡、好友续火白名单留空均不打扰任何人；接入 NapCatQQ 后解锁名片赞/自动回赞、"
                "好友续火与原生群打卡，官方机器人加删仅限本次新添加的官方号段机器人，绝不触碰真人好友。"
            ),
            bg=PALETTE["danger_bg"],
            fg="#991B1B",
            font=(_FONT_UI, 8),
            anchor="w",
            justify=tk.LEFT,
            wraplength=self._px(760),
        ).pack(fill=tk.X)

    def _build_tab_music_bodian(self) -> None:
        tab = tk.Frame(self.config_notebook, bg=PALETTE["surface"], padx=14, pady=14)
        self.config_notebook.add(tab, text="音乐与波点")

        row1 = tk.Frame(tab, bg=PALETTE["surface"])
        row1.pack(fill=tk.X, pady=(0, 12))
        self.music_auto_exchange_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            row1,
            text="QQ 音乐自动兑换 0.5 天等级加速（需消耗金币，默认关闭）",
            variable=self.music_auto_exchange_var,
            style="Setting.TCheckbutton",
        ).pack(side=tk.LEFT)
        tk.Label(
            row1,
            text="（仅在金币充足且显式勾选时才会消耗金币兑换）",
            bg=PALETTE["surface"],
            fg=PALETTE["text_muted"],
            font=(_FONT_UI, 8),
        ).pack(side=tk.LEFT, padx=(10, 0))

        row2 = tk.Frame(tab, bg=PALETTE["surface"])
        row2.pack(fill=tk.X)
        tk.Label(row2, text="波点音乐 UID:", bg=PALETTE["surface"], fg=PALETTE["text"]).pack(side=tk.LEFT)
        self.bodian_uid_var = tk.StringVar()
        ttk.Entry(row2, textvariable=self.bodian_uid_var, width=16, style="Modern.TEntry").pack(
            side=tk.LEFT, padx=(6, 12)
        )
        tk.Label(row2, text="Token:", bg=PALETTE["surface"], fg=PALETTE["text"]).pack(side=tk.LEFT)
        self.bodian_token_var = tk.StringVar()
        ttk.Entry(
            row2, textvariable=self.bodian_token_var, width=26, show="*", style="Modern.TEntry"
        ).pack(side=tk.LEFT, padx=(6, 12), fill=tk.X, expand=True)
        self.bodian_qr_btn = self._make_flat_button(
            row2,
            text="波点扫码登录",
            command=self.on_bodian_qr_login,
            bg=PALETTE["accent_soft"],
            fg=PALETTE["accent"],
            hover_bg="#DBEAFE",
            border_color="#BFDBFE",
            font=(_FONT_UI, 9, "bold"),
            padx=12,
            pady=5,
        )
        self.bodian_qr_btn.pack(side=tk.LEFT, padx=(0, 8))
        self._make_flat_button(
            row2,
            text="保存设置",
            command=self._save_ui_config,
            bg=PALETTE["accent"],
            fg="#FFFFFF",
            hover_bg=PALETTE["accent_hover"],
            font=(_FONT_UI, 9, "bold"),
            padx=14,
            pady=5,
        ).pack(side=tk.RIGHT)

    # ------------------------------------------------------------ config sync
    def _load_config_into_ui(self) -> None:
        cfg = self._config
        enabled = set(cfg.get("enabled_tasks") or [])
        for task in ALL_TASKS:
            if task.implemented:
                self.task_vars[task.key].set(task.key in enabled)
            else:
                self.task_vars[task.key].set(False)

        texts = cfg.get("publish_texts") or []
        self.publish_text_var.set(texts[0] if texts else "")
        vis_key = cfg.get("publish_visibility", "private")
        self.visibility_var.set(
            VISIBILITY_TO_LABEL.get(vis_key, VISIBILITY_TO_LABEL["private"])
        )
        self.max_likes_var.set(int(cfg.get("like_max_count", 3)))
        self.headless_var.set(bool(cfg.get("headless", True)))
        self.schedule_enabled_var.set(bool(cfg.get("schedule_enabled", False)))
        self.schedule_time_var.set(str(cfg.get("schedule_time", "09:00")))

        self.visit_targets_var.set(
            ", ".join(str(x) for x in (cfg.get("qzone_visit_targets") or []))
        )
        self.visit_max_var.set(max(1, int(cfg.get("qzone_visit_max_count", 5))))
        self.qun_groups_var.set(
            ", ".join(str(x) for x in (cfg.get("qun_checkin_groups") or []))
        )
        self.qun_msg_var.set(str(cfg.get("qun_checkin_message") or "每日打卡"))
        self.qun_napcat_sign_var.set(cfg.get("qun_checkin_napcat_sign", True) is not False)
        self.card_like_targets_var.set(", ".join(str(x) for x in (cfg.get("card_like_targets") or [])))
        self.card_like_auto_reply_var.set(cfg.get("card_like_auto_reply", True) is not False)
        self.card_like_times_var.set(max(1, min(10, int(cfg.get("card_like_times", 10)))))
        self.friend_fire_targets_var.set(", ".join(str(x) for x in (cfg.get("friend_fire_targets") or [])))
        self.friend_fire_mode_var.set(
            FIRE_MODE_TO_LABEL.get(str(cfg.get("friend_fire_mode") or "poke"), FIRE_MODE_TO_LABEL["poke"])
        )
        self.friend_fire_msg_var.set(str(cfg.get("friend_fire_message") or "每日续火 {date}"))
        self.onebot_url_var.set(str(cfg.get("onebot_http_url") or ""))
        self.onebot_token_var.set(str(cfg.get("onebot_access_token") or ""))
        self._onebot_engine_var.set(str(cfg.get("onebot_local_engine") or "builtin"))
        self._onebot_port_var.set(int(cfg.get("onebot_local_port") or DEFAULT_ONEBOT_PORT))
        self._onebot_webui_port_var.set(int(cfg.get("onebot_local_webui_port") or DEFAULT_WEBUI_PORT))
        self._onebot_napcat_webui_port_var.set(int(cfg.get("onebot_napcat_webui_port") or DEFAULT_NAPCAT_WEBUI_PORT))
        self.onebot_auto_embed_var.set(cfg.get("onebot_auto_embed", True) is not False)
        if not self.onebot_auto_embed_var.get():
            self._set_onebot_badge("OneBot 未自动嵌入", "warn")
        self.add_friend_whitelist_var.set(
            ", ".join(str(x) for x in (cfg.get("add_friend_whitelist") or []))
        )
        af_max = max(1, min(3, int(cfg.get("add_friend_max_count", 1))))
        self.add_friend_max_var.set(af_max)
        self.add_friend_msg_var.set(
            str(cfg.get("add_friend_message") or "日常互加验证")
        )
        self.add_friend_use_official_bots_var.set(
            cfg.get("add_friend_use_official_bots", True) is True
        )
        self.add_friend_auto_delete_bot_var.set(
            cfg.get("add_friend_auto_delete_bot", True) is True
        )

        self.music_auto_exchange_var.set(
            cfg.get("music_auto_exchange_level") is True
        )
        self.bodian_uid_var.set(str(cfg.get("bodian_uid") or ""))
        self.bodian_token_var.set(str(cfg.get("bodian_token") or ""))
        self._bodian_device_id = str(cfg.get("bodian_device_id") or "")

        saved_uin = str(cfg.get("selected_uin") or "")
        if saved_uin:
            self.account_combo["values"] = [saved_uin]
            self.account_var.set(saved_uin)
            self._sync_bodian_creds_from_store(saved_uin)
        if getattr(self, "_toolbox_view", None) is not None:
            self._toolbox_view.on_account_changed()

    def _sync_bodian_creds_from_store(self, uin: str) -> None:
        """若 config 未填波点凭证但 store 已保存该账号的扫码凭证，则自动回填。"""
        if not uin:
            return
        if self.bodian_uid_var.get().strip() and self.bodian_token_var.get().strip():
            return
        getter = getattr(self.store, "get_bodian_credentials", None)
        if not callable(getter):
            return
        creds = getter(uin)
        if not isinstance(creds, dict):
            return
        uid = str(creds.get("bodian_uid") or creds.get("uid") or "").strip()
        tok = str(creds.get("bodian_token") or creds.get("token") or "").strip()
        dev = str(
            creds.get("bodian_device_id") or creds.get("device_id") or ""
        ).strip()
        if uid and not self.bodian_uid_var.get().strip():
            self.bodian_uid_var.set(uid)
        if tok and not self.bodian_token_var.get().strip():
            self.bodian_token_var.set(tok)
        if dev and not self._bodian_device_id:
            self._bodian_device_id = dev

    def _save_ui_config(self, silent: bool = False) -> dict[str, Any]:
        vis_label = self.visibility_var.get()
        vis_key = LABEL_TO_VISIBILITY.get(vis_label, "private")
        text_val = self.publish_text_var.get().strip()
        existing_texts = [
            t for t in self._config.get("publish_texts", []) if t != text_val
        ]
        texts = ([text_val] + existing_texts) if text_val else existing_texts

        try:
            max_likes = max(1, int(self.max_likes_var.get()))
        except Exception:
            max_likes = 3

        try:
            visit_max = max(1, int(self.visit_max_var.get()))
        except Exception:
            visit_max = 5

        try:
            af_max = max(1, min(3, int(self.add_friend_max_var.get())))
        except Exception:
            af_max = 1

        visit_targets = _parse_id_list(self.visit_targets_var.get())
        qun_groups = _parse_id_list(self.qun_groups_var.get())
        qun_msg = self.qun_msg_var.get().strip() or "每日打卡"
        onebot_url = self.onebot_url_var.get().strip()
        onebot_token = self.onebot_token_var.get().strip()
        af_whitelist = _parse_id_list(self.add_friend_whitelist_var.get())
        af_msg = self.add_friend_msg_var.get().strip() or "日常互加验证"
        af_use_bots = bool(self.add_friend_use_official_bots_var.get())
        af_auto_del = bool(self.add_friend_auto_delete_bot_var.get())

        bodian_uid = self.bodian_uid_var.get().strip()
        bodian_token = self.bodian_token_var.get().strip()
        if bodian_uid and bodian_token and not self._bodian_device_id:
            self._bodian_device_id = generate_device_id()

        try:
            ob_port = int(self._onebot_port_var.get())
        except Exception:
            ob_port = DEFAULT_ONEBOT_PORT
        try:
            ob_webui_port = int(self._onebot_webui_port_var.get())
        except Exception:
            ob_webui_port = DEFAULT_WEBUI_PORT
        try:
            nc_webui_port = int(self._onebot_napcat_webui_port_var.get())
        except Exception:
            nc_webui_port = DEFAULT_NAPCAT_WEBUI_PORT
        try:
            card_times = max(1, min(10, int(self.card_like_times_var.get())))
        except Exception:
            card_times = 10
        fire_mode_key = LABEL_TO_FIRE_MODE.get(self.friend_fire_mode_var.get(), "poke")

        uin = self._current_uin()
        updated = dict(self._config)
        updated.update(
            {
                "selected_uin": uin,
                "enabled_tasks": self._selected_task_keys(),
                "publish_texts": texts,
                "publish_visibility": vis_key,
                "like_max_count": max_likes,
                "headless": bool(self.headless_var.get()),
                "schedule_enabled": bool(self.schedule_enabled_var.get()),
                "schedule_time": self.schedule_time_var.get().strip() or "09:00",
                "music_auto_exchange_level": bool(self.music_auto_exchange_var.get()),
                "bodian_uid": bodian_uid,
                "bodian_token": bodian_token,
                "bodian_device_id": self._bodian_device_id,
                "add_friend_whitelist": af_whitelist,
                "add_friend_max_count": af_max,
                "add_friend_message": af_msg,
                "add_friend_use_official_bots": af_use_bots,
                "add_friend_auto_delete_bot": af_auto_del,
                "qzone_visit_targets": visit_targets,
                "qzone_visit_max_count": visit_max,
                "qun_checkin_groups": qun_groups,
                "qun_checkin_message": qun_msg,
                "qun_checkin_napcat_sign": bool(self.qun_napcat_sign_var.get()),
                "card_like_targets": _parse_id_list(self.card_like_targets_var.get()),
                "card_like_auto_reply": bool(self.card_like_auto_reply_var.get()),
                "card_like_times": card_times,
                "friend_fire_targets": _parse_id_list(self.friend_fire_targets_var.get()),
                "friend_fire_mode": fire_mode_key,
                "friend_fire_message": self.friend_fire_msg_var.get().strip() or "每日续火 {date}",
                "onebot_http_url": onebot_url,
                "onebot_access_token": onebot_token,
                "onebot_local_engine": self._onebot_engine_var.get().strip() or "builtin",
                "onebot_local_port": ob_port,
                "onebot_local_webui_port": ob_webui_port,
                "onebot_napcat_webui_port": nc_webui_port,
                "onebot_auto_embed": bool(self.onebot_auto_embed_var.get()),
            }
        )
        self._config = self.store.save_config(updated)

        if uin and bodian_uid and bodian_token:
            saver = getattr(self.store, "save_bodian_credentials", None)
            if callable(saver):
                saver(
                    uin,
                    {
                        "bodian_uid": bodian_uid,
                        "bodian_token": bodian_token,
                        "bodian_device_id": self._bodian_device_id,
                    },
                )

        if not silent:
            self._append_log("配置已保存")
        return self._config

    def _current_uin(self) -> str:
        raw = self.account_var.get().strip()
        if not raw:
            return ""
        if "(" in raw and raw.endswith(")"):
            return raw.rsplit("(", 1)[1][:-1].strip()
        return raw

    @staticmethod
    def _format_onebot_source(source: str) -> str:
        low = str(source or "").strip().lower()
        if "napcat" in low:
            return "NapCat"
        if "llbot" in low or "luckylillia" in low:
            return "LLBot"
        if "lagrange" in low:
            return "Lagrange"
        if "builtin" in low or "qqdailytool" in low:
            return "内置OneBot"
        return "OneBot"

    def _merge_onebot_account(
        self,
        uid: str,
        nickname: str = "",
        source: str = "onebot",
        *,
        auto_select: bool = False,
    ) -> None:
        """将已登录的 NapCat / OneBot QQ 账号并入顶部下拉框，确保随时可选中执行任务。"""
        clean_uid = str(uid or "").strip()
        if not clean_uid or not clean_uid.isdigit():
            return
        self._onebot_accounts[clean_uid] = {
            "uin": clean_uid,
            "nickname": str(nickname or "").strip() or clean_uid,
            "source": self._format_onebot_source(source),
        }
        self._rebuild_account_dropdown(preferred_uin=(clean_uid if auto_select else ""))

    def _rebuild_account_dropdown(self, *, preferred_uin: str = "") -> None:
        """合并去重本机桌面 QQ 与 NapCat/OneBot 在线账号并刷新顶部账号下拉列表。"""
        entries: list[tuple[str, str]] = []
        seen_uins: set[str] = set()
        desk_count = 0
        for a in self._accounts:
            u = str(a.get("uin") or "").strip()
            if not u or u in seen_uins:
                continue
            seen_uins.add(u)
            desk_count += 1
            nick = str(a.get("nickname") or u).strip() or u
            entries.append((u, f"{nick} ({u})"))

        ob_only_count = 0
        for u, info in self._onebot_accounts.items():
            if not u or u in seen_uins:
                continue
            seen_uins.add(u)
            ob_only_count += 1
            nick = info.get("nickname") or u
            src = info.get("source") or "OneBot"
            entries.append((u, f"{nick} [{src}] ({u})"))

        labels = [lbl for _, lbl in entries]
        self.account_combo["values"] = labels
        if not entries:
            self.account_hint_var.set("未发现已登录 QQ")
            return

        label_by_uin = {u: lbl for u, lbl in entries}
        target_uin = str(preferred_uin or "").strip()
        if target_uin not in label_by_uin:
            cur_u = self._current_uin()
            if cur_u in label_by_uin:
                target_uin = cur_u
            elif str(self._config.get("selected_uin") or "").strip() in label_by_uin:
                target_uin = str(self._config.get("selected_uin") or "").strip()
            else:
                target_uin = entries[0][0]

        self.account_var.set(label_by_uin[target_uin])

        hint_parts: list[str] = []
        if desk_count:
            hint_parts.append(f"{desk_count} 个本机 QQ")
        if ob_only_count:
            sources = list(
                dict.fromkeys(
                    self._onebot_accounts[u].get("source") or "OneBot"
                    for u, _ in entries
                    if u in self._onebot_accounts
                    and u not in {str(a.get("uin") or "").strip() for a in self._accounts}
                )
            )
            hint_parts.append(f"{ob_only_count} 个 {'/'.join(sources) or 'OneBot'}")
        elif self._onebot_accounts:
            hint_parts.append("NapCat/OneBot 已联动")
        self.account_hint_var.set(f"已连接 {' + '.join(hint_parts)}" if hint_parts else "已就绪")

        self._sync_bodian_creds_from_store(target_uin)
        if self._local_onebot_server is not None and self._local_onebot_server.is_running:
            self._local_onebot_server.set_accounts_cache(self._accounts)
            self._local_onebot_server.set_preferred_uin(target_uin)
        self._save_ui_config(silent=True)
        self._refresh_summary()
        if getattr(self, "_toolbox_view", None) is not None:
            self._toolbox_view.on_account_changed()

    def _selected_task_keys(self) -> list[str]:
        return [
            t.key
            for t in ALL_TASKS
            if t.implemented and self.task_vars[t.key].get()
        ]

    def _select_all_implemented(self) -> None:
        for task in ALL_TASKS:
            if task.implemented:
                self.task_vars[task.key].set(True)

    def _select_p0_only(self) -> None:
        for task in ALL_TASKS:
            if task.implemented:
                self.task_vars[task.key].set(task.phase == "P0")

    def _clear_all_tasks(self) -> None:
        for task in ALL_TASKS:
            if task.implemented:
                self.task_vars[task.key].set(False)

    # --------------------------------------------------------------- actions
    def _is_busy(self) -> bool:
        return bool(self._worker_thread and self._worker_thread.is_alive())

    def _set_running_state(self, running: bool) -> None:
        self.run_btn.config(state=tk.DISABLED if running else tk.NORMAL)
        self.cleanup_btn.config(state=tk.DISABLED if running else tk.NORMAL)
        self.scan_btn.config(state=tk.DISABLED if running else tk.NORMAL)
        self.level_btn.config(state=tk.DISABLED if running else tk.NORMAL)
        self.stop_btn.config(state=tk.NORMAL if running else tk.DISABLED)

    def _set_card_visual_state(self, key: str, status: str) -> None:
        card = self._card_widgets.get(key)
        if not card:
            return
        task: BaseTask = card["task"]
        if not task.implemented:
            return
        stripe: tk.Frame = card["stripe"]
        lbl: tk.Label = card["status_lbl"]
        if status == "running":
            stripe.config(bg=PALETTE["info"])
            lbl.config(fg=PALETTE["info"])
        elif status == "success":
            stripe.config(bg=PALETTE["success"])
            lbl.config(fg=PALETTE["success"])
        elif status == "skipped":
            stripe.config(bg=PALETTE["warning"])
            lbl.config(fg=PALETTE["warning"])
        elif status == "failed":
            stripe.config(bg=PALETTE["danger"])
            lbl.config(fg=PALETTE["danger"])
        else:
            stripe.config(bg=self._phase_color(task.phase))
            lbl.config(fg=PALETTE["text_secondary"])

    def on_scan_accounts(self) -> None:
        if self._is_busy():
            return
        self.scan_btn.config(state=tk.DISABLED)
        self.account_hint_var.set("正在扫描本机/OneBot QQ...")
        cfg_url = self.onebot_url_var.get().strip()
        cfg_tok = self.onebot_token_var.get().strip()
        pref_port = int(self._onebot_port_var.get() or DEFAULT_ONEBOT_PORT)

        def _work() -> None:
            try:
                accounts = self.runner.scan_accounts()
                onebot_acct: Optional[dict[str, str]] = None
                try:
                    found = discover_running_onebot(
                        configured_url=cfg_url,
                        configured_token=cfg_tok,
                        default_port=pref_port,
                    )
                    if found is not None:
                        pr = found.get("probe") or {}
                        ob_uid = str(pr.get("user_id") or "").strip()
                        if ob_uid and ob_uid.isdigit():
                            src = str(found.get("source") or "")
                            if src in ("configured", "default", ""):
                                src = str(pr.get("app_name") or self._onebot_engine_var.get() or "onebot")
                            onebot_acct = {
                                "uin": ob_uid,
                                "nickname": str(pr.get("nickname") or "").strip() or ob_uid,
                                "source": src,
                            }
                except Exception:
                    onebot_acct = None
                self._ui_queue.put(("accounts", (accounts, onebot_acct)))
            except Exception as exc:
                self._ui_queue.put(("scan_error", str(exc)))

        threading.Thread(target=_work, daemon=True).start()

    def on_query_level(self) -> None:
        """后台查询当前 QQ 账号的实时等级与每日加速任务列表。"""
        if self._is_busy():
            return
        uin = self._current_uin()
        if not uin:
            messagebox.showwarning("提示", "请先点击「扫描本机 QQ」并选择账号。")
            return
        self.level_btn.config(state=tk.DISABLED)
        self.level_var.set(f"QQ 等级与加速：正在查询账号 {uin} ...")

        def _work() -> None:
            try:
                info = self.runner.fetch_qq_level(
                    uin, log_fn=lambda m: self._ui_queue.put(("log", m))
                )
                self._ui_queue.put(("level_info", info))
            except Exception as exc:
                self._ui_queue.put(("level_error", str(exc)))

        threading.Thread(target=_work, daemon=True).start()

    def _set_onebot_badge(self, text: str, state: str = "starting") -> None:
        self.onebot_badge_var.set(text)
        lbl = getattr(self, "_onebot_badge_lbl", None)
        if lbl is None:
            return
        colors = {
            "ok": (PALETTE["success_bg"], PALETTE["success"]),
            "starting": (PALETTE["accent_soft"], PALETTE["accent"]),
            "warn": (PALETTE["warning_bg"], PALETTE["warning"]),
        }
        bg, fg = colors.get(state, (PALETTE["surface_muted"], PALETTE["text_secondary"]))
        lbl.config(bg=bg, fg=fg)

    def _auto_embed_onebot_startup(self) -> None:
        if self._closed or not self.onebot_auto_embed_var.get():
            return
        self._set_onebot_badge("OneBot 启动中...", "starting")
        cfg_url = self.onebot_url_var.get().strip()
        cfg_tok = self.onebot_token_var.get().strip()
        pref_port = int(self._onebot_port_var.get() or DEFAULT_ONEBOT_PORT)
        pref_eng = str(self._onebot_engine_var.get() or "builtin").strip().lower()
        uin = self._current_uin()

        def _work() -> None:
            found = discover_running_onebot(
                configured_url=cfg_url,
                configured_token=cfg_tok,
                default_port=pref_port,
            )
            if found is not None:
                self._ui_queue.put(
                    ("onebot_embedded_ready", (found["url"], found["access_token"], found["source"], None, found["probe"]))
                )
                return
            if pref_eng in ("napcat", "llbot", "lagrange"):
                self._ui_queue.put(("onebot_external_not_running", pref_eng))
                return
            try:
                use_port = find_available_port(pref_port)
                srv = LocalOneBotBridgeServer(
                    port=use_port,
                    access_token=cfg_tok,
                    preferred_uin=uin,
                    warm_cache=True,
                    log_fn=lambda msg: self._ui_queue.put(("log", msg)),
                )
                if self._accounts:
                    srv.set_accounts_cache(self._accounts)
                actual = srv.start()
                probe = probe_onebot_http(f"http://127.0.0.1:{actual}", access_token=cfg_tok, timeout=2.5)
                self._ui_queue.put(
                    ("onebot_embedded_ready", (f"http://127.0.0.1:{actual}", cfg_tok, "builtin", srv, probe))
                )
            except Exception as exc:
                self._ui_queue.put(("onebot_embedded_error", str(exc)))

        threading.Thread(target=_work, daemon=True).start()

    def on_auto_fetch_onebot(self) -> None:
        """登录后一键自动连接/拉起内嵌 OneBot 并拉取当前 QQ 与群列表。"""
        if self._closed:
            return
        self.topbar_onebot_fetch_btn.config(state=tk.DISABLED)
        self.onebot_auto_fetch_btn.config(state=tk.DISABLED)
        self._set_onebot_badge("OneBot 获取中...", "starting")
        self._latest_log_var.set("正在自动连接本地 OneBot 并拉取 QQ 与群列表...")

        cfg_url = self.onebot_url_var.get().strip()
        cfg_tok = self.onebot_token_var.get().strip()
        pref_port = int(self._onebot_port_var.get() or DEFAULT_ONEBOT_PORT)
        uin = self._current_uin()
        existing_srv = self._local_onebot_server

        def _start_srv(p: int, tok_str: str, uin_str: str) -> LocalOneBotBridgeServer:
            srv = LocalOneBotBridgeServer(
                port=p,
                access_token=tok_str,
                preferred_uin=uin_str,
                warm_cache=True,
                log_fn=lambda msg: self._ui_queue.put(("log", msg)),
            )
            if self._accounts:
                srv.set_accounts_cache(self._accounts)
            srv.start()
            return srv

        def _work() -> None:
            try:
                res = auto_connect_and_fetch_onebot(
                    store=None,
                    preferred_uin=uin,
                    configured_url=cfg_url,
                    configured_token=cfg_tok,
                    default_port=pref_port,
                    existing_server=existing_srv,
                    start_embedded_fn=_start_srv,
                    save_config=False,
                )
                self._ui_queue.put(("onebot_auto_fetch_result", res))
            except Exception as exc:
                self._ui_queue.put(("onebot_auto_fetch_error", str(exc)))

        threading.Thread(target=_work, daemon=True).start()

    def _apply_auto_fetch_result(
        self,
        res: dict[str, Any],
        *,
        open_picker: bool = True,
    ) -> None:
        """在主线程应用自动获取到的 OneBot 服务、账号信息与群列表（零敏感凭据输出）。"""
        self.topbar_onebot_fetch_btn.config(state=tk.NORMAL)
        self.onebot_auto_fetch_btn.config(state=tk.NORMAL)

        new_srv = res.get("server")
        if new_srv is not None and new_srv is not self._local_onebot_server:
            self._stop_builtin_onebot(silent=True)
            self._local_onebot_server = new_srv

        url = str(res.get("url") or "").strip()
        tok = str(res.get("access_token") or "").strip()
        raw_source = str(res.get("source") or "builtin").strip()
        app_hint = str(res.get("app_name") or (res.get("probe") or {}).get("app_name") or "").strip()
        source = (
            (app_hint or self._onebot_engine_var.get() or raw_source)
            if raw_source in ("configured", "default", "")
            else raw_source
        )
        if url:
            self.onebot_url_var.set(url)
            parsed = urlparse(url)
            if parsed.port and parsed.port >= 1024:
                self._onebot_port_var.set(int(parsed.port))
        self.onebot_token_var.set(tok)
        if raw_source in ("builtin", "napcat", "llbot", "lagrange"):
            self._onebot_engine_var.set(raw_source)
        elif "napcat" in source.lower():
            self._onebot_engine_var.set("napcat")

        uid = str(res.get("user_id") or "").strip()
        nick = str(res.get("nickname") or "").strip()
        if uid:
            is_ext_engine = any(k in source.lower() for k in ("napcat", "llbot", "lagrange"))
            self._merge_onebot_account(
                uid,
                nick,
                source=source,
                auto_select=(not self._current_uin() or is_ext_engine),
            )
            self._set_onebot_badge(f"OneBot 在线 ({uid})", "ok")
        elif res.get("online"):
            self._set_onebot_badge("OneBot 已连接", "ok")
        else:
            self._set_onebot_badge("OneBot 已嵌入 (待登录QQ)", "warn")

        self._save_ui_config(silent=True)

        groups = list(res.get("groups") or [])
        groups_err = str(res.get("groups_error") or "").strip()
        tok_label = "已启用" if tok else "未启用"
        acct_note = f" | QQ: {nick}({uid})" if uid else ""
        self._append_log(
            f"OneBot 自动获取完成 [{source}]: {url}（鉴权 Token: {tok_label}{acct_note}，获取到 {len(groups)} 个群）"
        )
        if groups_err and not groups:
            self._append_log(f"群列表暂未获取到: {groups_err}；请先登录本机 QQ 或在 WebUI 扫码后再次点击「获取OneBot/群」。")
            return

        if groups and open_picker:
            self._show_group_picker_dialog(groups)

    def _apply_selected_groups(self, group_ids: list[str]) -> None:
        """将勾选后的群号同步到白名单输入框并立即持久化。"""
        cleaned: list[str] = []
        seen: set[str] = set()
        for gid in group_ids:
            s = str(gid).strip()
            if s and s not in seen:
                seen.add(s)
                cleaned.append(s)
        self.qun_groups_var.set(", ".join(cleaned))
        self._save_ui_config(silent=True)
        self._append_log(f"已更新并保存群消息白名单（共 {len(cleaned)} 个群）")

    def _on_pick_friends_for(self, target_var: tk.StringVar, title: str) -> None:
        """从已连接的 NapCat / OneBot 服务后台拉取好友列表并弹出勾友框。"""
        url = self.onebot_url_var.get().strip() or (
            self._local_onebot_server.base_url if self._local_onebot_server and self._local_onebot_server.is_running else ""
        )
        tok = self.onebot_token_var.get().strip()
        if not url:
            messagebox.showwarning("提示", "请先点击顶部「获取OneBot/群」或在「本地 OneBot」中启动 NapCat。")
            return
        self._latest_log_var.set("正在从 OneBot/NapCat 拉取好友列表...")

        def _work() -> None:
            try:
                friends = fetch_onebot_friend_list(url, access_token=tok)
                self._ui_queue.put(("onebot_friends_fetched", (friends, target_var, title)))
            except Exception as exc:
                self._ui_queue.put(("onebot_friends_error", str(exc)))

        threading.Thread(target=_work, daemon=True).start()

    def _show_friend_picker_dialog(
        self,
        friends: list[dict[str, Any]],
        target_var: tk.StringVar,
        title: str,
    ) -> None:
        if not friends:
            messagebox.showinfo("提示", "当前 OneBot 返回的好友列表为空；请确认 NapCat 已扫码登录，或直接在输入框填写 QQ 号。")
            return
        dlg = tk.Toplevel(self.root)
        dlg.title(f"{title}（共 {len(friends)} 位）")
        dlg.geometry(self._dialog_geometry(580, 480))
        dlg.resizable(True, True)
        dlg.configure(bg=PALETTE["surface"])
        dlg.transient(self.root)

        wrap = tk.Frame(dlg, bg=PALETTE["surface"], padx=16, pady=14)
        wrap.pack(fill=tk.BOTH, expand=True)

        search_row = tk.Frame(wrap, bg=PALETTE["surface"])
        search_row.pack(fill=tk.X, pady=(0, 8))
        tk.Label(search_row, text="筛选昵称/备注/QQ号:", bg=PALETTE["surface"], fg=PALETTE["text"]).pack(side=tk.LEFT)
        search_var = tk.StringVar()
        ttk.Entry(search_row, textvariable=search_var, style="Modern.TEntry").pack(
            side=tk.LEFT, padx=(6, 0), fill=tk.X, expand=True
        )

        list_host = tk.Frame(wrap, bg=PALETTE["surface"], highlightthickness=1, highlightbackground=PALETTE["border"])
        list_host.pack(fill=tk.BOTH, expand=True, pady=(0, 10))
        canvas = tk.Canvas(list_host, bg=PALETTE["surface"], highlightthickness=0, bd=0)
        sb = ttk.Scrollbar(list_host, orient=tk.VERTICAL, command=canvas.yview)
        canvas.configure(yscrollcommand=sb.set)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        inner = tk.Frame(canvas, bg=PALETTE["surface"], padx=8, pady=6)
        win_id = canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(win_id, width=e.width))
        dlg.bind(
            "<MouseWheel>",
            lambda e: canvas.yview_scroll(int(-1 * (e.delta / 120)), "units") if e.delta else None,
        )

        existing_set = set(_parse_id_list(target_var.get()))
        item_vars: list[tuple[str, str, tk.BooleanVar, ttk.Checkbutton]] = []
        for f in friends:
            uid = str(f.get("user_id") or "").strip()
            nick = str(f.get("nickname") or uid).strip()
            remark = str(f.get("remark") or "").strip()
            if not uid:
                continue
            disp = f"{remark} ({nick} · {uid})" if remark and remark != nick else f"{nick} ({uid})"
            var = tk.BooleanVar(value=(uid in existing_set))
            chk = ttk.Checkbutton(inner, text=disp, variable=var, style="Setting.TCheckbutton")
            chk.pack(anchor="w", fill=tk.X, pady=2)
            item_vars.append((uid, f"{nick} {remark}".lower(), var, chk))

        def _apply_filter(*_args: Any) -> None:
            kw = search_var.get().strip().lower()
            for uid, text_l, _v, chk in item_vars:
                chk.pack_forget()
                if not kw or kw in uid or kw in text_l:
                    chk.pack(anchor="w", fill=tk.X, pady=2)

        search_var.trace_add("write", _apply_filter)

        bar = tk.Frame(wrap, bg=PALETTE["surface"])
        bar.pack(fill=tk.X)

        def _confirm() -> None:
            picked = [uid for uid, _, v, _ in item_vars if v.get()]
            target_var.set(", ".join(picked))
            self._save_ui_config(silent=True)
            self._append_log(f"已更新并保存好友白名单（共 {len(picked)} 人）")
            try:
                dlg.destroy()
            except Exception:
                pass

        self._make_flat_button(
            bar, text="取消", command=dlg.destroy, bg=PALETTE["surface_muted"], fg=PALETTE["text_secondary"],
            hover_bg=PALETTE["accent_soft"], font=(_FONT_UI, 9), padx=12, pady=5
        ).pack(side=tk.RIGHT, padx=(8, 0))
        self._make_flat_button(
            bar, text="确认填入并保存", command=_confirm, bg=PALETTE["accent"], fg="#FFFFFF",
            hover_bg=PALETTE["accent_hover"], font=(_FONT_UI, 9, "bold"), padx=14, pady=5
        ).pack(side=tk.RIGHT)

    def _show_group_picker_dialog(self, groups: list[dict[str, Any]]) -> tk.Toplevel:
        """弹出可多关键词检索与批量操作的选群弹窗，勾好后一键填入白名单并保存。"""
        dlg = tk.Toplevel(self.root)
        dlg.title(f"批量选择群打卡白名单（共获取到 {len(groups)} 个群）")
        dlg.geometry(self._dialog_geometry(680, 580))
        dlg.resizable(True, True)
        dlg.configure(bg=PALETTE["surface"])
        dlg.transient(self.root)

        wrap = tk.Frame(dlg, bg=PALETTE["surface"], padx=16, pady=14)
        wrap.pack(fill=tk.BOTH, expand=True)

        tk.Label(
            wrap,
            text="可输入多个关键词（空格或逗号分隔）筛选后点击「全选当前筛选」，也可点「批量粘贴群号」一次勾选：",
            bg=PALETTE["danger_bg"],
            fg="#991B1B",
            font=(_FONT_UI, 8, "bold"),
            padx=10,
            pady=6,
            anchor="w",
        ).pack(fill=tk.X, pady=(0, 8))

        search_row = tk.Frame(wrap, bg=PALETTE["surface"])
        search_row.pack(fill=tk.X, pady=(0, 6))
        tk.Label(search_row, text="筛选群名/群号:", bg=PALETTE["surface"], fg=PALETTE["text"]).pack(side=tk.LEFT)
        search_var = tk.StringVar()
        ttk.Entry(search_row, textvariable=search_var, style="Modern.TEntry").pack(
            side=tk.LEFT, padx=(6, 10), fill=tk.X, expand=True
        )
        only_selected_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            search_row,
            text="仅看已选",
            variable=only_selected_var,
            style="Setting.TCheckbutton",
        ).pack(side=tk.LEFT)

        batch_row = tk.Frame(wrap, bg=PALETTE["surface"])
        batch_row.pack(fill=tk.X, pady=(0, 8))

        list_host = tk.Frame(wrap, bg=PALETTE["surface"], highlightthickness=1, highlightbackground=PALETTE["border"])
        list_host.pack(fill=tk.BOTH, expand=True, pady=(0, 8))
        canvas = tk.Canvas(list_host, bg=PALETTE["surface"], highlightthickness=0, bd=0)
        sb = ttk.Scrollbar(list_host, orient=tk.VERTICAL, command=canvas.yview)
        canvas.configure(yscrollcommand=sb.set)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        inner = tk.Frame(canvas, bg=PALETTE["surface"], padx=8, pady=6)
        win_id = canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(win_id, width=e.width))
        dlg.bind(
            "<MouseWheel>",
            lambda e: canvas.yview_scroll(int(-1 * (e.delta / 120)), "units") if e.delta else None,
        )

        existing_list = _parse_id_list(self.qun_groups_var.get())
        existing_set = set(existing_list)
        listed_gids: set[str] = set()
        item_vars: list[tuple[str, str, tk.BooleanVar, ttk.Checkbutton]] = []
        extra_pasted_ids: list[str] = []

        count_var = tk.StringVar()
        confirm_btn_box: dict[str, Any] = {}

        def _row_matches(gid: str, gname_l: str, checked: bool) -> bool:
            if only_selected_var.get() and not checked:
                return False
            raw_kw = search_var.get().strip().lower()
            if not raw_kw:
                return True
            tokens = [t for t in re.split(r"[\s,，;；]+", raw_kw) if t]
            if not tokens:
                return True
            return any((tok in gid.lower() or tok in gname_l) for tok in tokens)

        def _update_counts() -> int:
            visible_cnt = 0
            selected_cnt = len(extra_pasted_ids)
            for gid, gname_l, var, _ in item_vars:
                checked = bool(var.get())
                if checked:
                    selected_cnt += 1
                if _row_matches(gid, gname_l, checked):
                    visible_cnt += 1
            count_var.set(f"已选 {selected_cnt} / 共 {len(item_vars)} 个群（当前显示 {visible_cnt} 个）")
            btn = confirm_btn_box.get("btn")
            if btn is not None:
                try:
                    btn.config(text=f"确认填入并保存 (已选 {selected_cnt} 个)")
                except tk.TclError:
                    pass
            return selected_cnt

        def _apply_filter(*_args: Any) -> None:
            for gid, gname_l, var, chk in item_vars:
                chk.pack_forget()
                if _row_matches(gid, gname_l, bool(var.get())):
                    chk.pack(anchor="w", fill=tk.X, pady=2)
            _update_counts()

        for g in groups:
            gid = str(g.get("group_id") or "").strip()
            gname = str(g.get("group_name") or gid).strip()
            if not gid or gid in listed_gids:
                continue
            listed_gids.add(gid)
            var = tk.BooleanVar(value=(gid in existing_set))
            chk = ttk.Checkbutton(
                inner,
                text=f"{gname}  ({gid})",
                variable=var,
                command=_update_counts,
                style="Setting.TCheckbutton",
            )
            chk.pack(anchor="w", fill=tk.X, pady=2)
            item_vars.append((gid, gname.lower(), var, chk))

        for gid in existing_list:
            if gid not in listed_gids and re.match(r"^[1-9]\d{4,11}$", gid):
                extra_pasted_ids.append(gid)

        def _select_visible() -> None:
            for gid, gname_l, var, _ in item_vars:
                if _row_matches(gid, gname_l, bool(var.get())):
                    var.set(True)
            _apply_filter()

        def _unselect_visible() -> None:
            for gid, gname_l, var, _ in item_vars:
                if _row_matches(gid, gname_l, bool(var.get())):
                    var.set(False)
            _apply_filter()

        def _invert_visible() -> None:
            for gid, gname_l, var, _ in item_vars:
                if _row_matches(gid, gname_l, bool(var.get())):
                    var.set(not bool(var.get()))
            _apply_filter()

        def _clear_all() -> None:
            extra_pasted_ids.clear()
            for _, _, var, _ in item_vars:
                var.set(False)
            _apply_filter()

        def _open_paste_dialog() -> None:
            sub = tk.Toplevel(dlg)
            sub.title("批量粘贴群号")
            sub.geometry(self._dialog_geometry(460, 300))
            sub.configure(bg=PALETTE["surface"])
            sub.transient(dlg)
            box = tk.Frame(sub, bg=PALETTE["surface"], padx=14, pady=12)
            box.pack(fill=tk.BOTH, expand=True)
            tk.Label(
                box,
                text="粘贴包含群号的文本（支持换行、空格、逗号或群聊列表复制文本）：",
                bg=PALETTE["surface"],
                fg=PALETTE["text"],
                font=(_FONT_UI, 9),
                anchor="w",
            ).pack(fill=tk.X, pady=(0, 6))
            txt_w = tk.Text(box, height=8, font=("Consolas", 10), relief=tk.SOLID, bd=1)
            txt_w.pack(fill=tk.BOTH, expand=True, pady=(0, 10))
            sub_bar = tk.Frame(box, bg=PALETTE["surface"])
            sub_bar.pack(fill=tk.X)

            def _apply_paste() -> None:
                raw_txt = txt_w.get("1.0", tk.END)
                found_ids = list(dict.fromkeys(re.findall(r"(?<!\d)[1-9]\d{4,11}(?!\d)", raw_txt)))
                found_set = set(found_ids)
                for gid, _, var, _ in item_vars:
                    if gid in found_set:
                        var.set(True)
                for gid in found_ids:
                    if gid not in listed_gids and gid not in extra_pasted_ids:
                        extra_pasted_ids.append(gid)
                _apply_filter()
                sub.destroy()

            self._make_flat_button(
                sub_bar,
                text="取消",
                command=sub.destroy,
                bg=PALETTE["surface_muted"],
                fg=PALETTE["text_secondary"],
                hover_bg=PALETTE["accent_soft"],
                font=(_FONT_UI, 9),
                padx=10,
                pady=4,
            ).pack(side=tk.RIGHT, padx=(8, 0))
            self._make_flat_button(
                sub_bar,
                text="识别并勾选",
                command=_apply_paste,
                bg=PALETTE["accent"],
                fg="#FFFFFF",
                hover_bg=PALETTE["accent_hover"],
                font=(_FONT_UI, 9, "bold"),
                padx=12,
                pady=4,
            ).pack(side=tk.RIGHT)

        for label_txt, fn in (
            ("全选当前筛选", _select_visible),
            ("取消当前筛选", _unselect_visible),
            ("反选当前", _invert_visible),
            ("清空全部", _clear_all),
        ):
            self._make_flat_button(
                batch_row,
                text=label_txt,
                command=fn,
                bg=PALETTE["surface_muted"],
                fg=PALETTE["text"],
                hover_bg=PALETTE["accent_soft"],
                font=(_FONT_UI, 8, "bold"),
                padx=9,
                pady=4,
            ).pack(side=tk.LEFT, padx=(0, 6))

        self._make_flat_button(
            batch_row,
            text="批量粘贴群号",
            command=_open_paste_dialog,
            bg=PALETTE["accent_soft"],
            fg=PALETTE["accent"],
            hover_bg="#DBEAFE",
            font=(_FONT_UI, 8, "bold"),
            padx=9,
            pady=4,
        ).pack(side=tk.RIGHT)

        search_var.trace_add("write", _apply_filter)
        only_selected_var.trace_add("write", _apply_filter)

        bar = tk.Frame(wrap, bg=PALETTE["surface"])
        bar.pack(fill=tk.X)
        tk.Label(
            bar,
            textvariable=count_var,
            bg=PALETTE["surface"],
            fg=PALETTE["accent"],
            font=(_FONT_UI, 9, "bold"),
        ).pack(side=tk.LEFT)

        def _confirm() -> None:
            picked = [gid for gid, _, v, _ in item_vars if v.get()]
            for gid in extra_pasted_ids:
                if gid not in picked:
                    picked.append(gid)
            self._apply_selected_groups(picked)
            try:
                dlg.destroy()
            except Exception:
                pass

        self._make_flat_button(
            bar,
            text="取消",
            command=dlg.destroy,
            bg=PALETTE["surface_muted"],
            fg=PALETTE["text_secondary"],
            hover_bg=PALETTE["accent_soft"],
            font=(_FONT_UI, 9),
            padx=12,
            pady=5,
        ).pack(side=tk.RIGHT, padx=(8, 0))
        confirm_btn = self._make_flat_button(
            bar,
            text="确认填入并保存",
            command=_confirm,
            bg=PALETTE["accent"],
            fg="#FFFFFF",
            hover_bg=PALETTE["accent_hover"],
            font=(_FONT_UI, 9, "bold"),
            padx=14,
            pady=5,
        )
        confirm_btn.pack(side=tk.RIGHT)
        confirm_btn_box["btn"] = confirm_btn
        _update_counts()

        dlg._picker_actions = {  # type: ignore[attr-defined]
            "search_var": search_var,
            "only_selected_var": only_selected_var,
            "select_visible": _select_visible,
            "unselect_visible": _unselect_visible,
            "invert_visible": _invert_visible,
            "clear_all": _clear_all,
            "confirm": _confirm,
            "item_vars": item_vars,
            "count_var": count_var,
        }
        return dlg

    def _start_builtin_onebot(
        self,
        *,
        port: Optional[int] = None,
        access_token: Optional[str] = None,
    ) -> int:
        """启动内置零下载 OneBot v11 HTTP 服务并自动同步地址与配置。"""
        self._stop_builtin_onebot(silent=True)
        use_port = int(self._onebot_port_var.get() if port is None else port)
        use_tok = str(self.onebot_token_var.get() if access_token is None else access_token).strip()
        srv = LocalOneBotBridgeServer(
            port=use_port,
            access_token=use_tok,
            preferred_uin=self._current_uin(),
            warm_cache=True,
            log_fn=lambda msg: self._ui_queue.put(("log", msg)),
        )
        if self._accounts:
            srv.set_accounts_cache(self._accounts)
        actual_port = srv.start()
        self._local_onebot_server = srv
        self._onebot_engine_var.set("builtin")
        if actual_port >= 1024:
            self._onebot_port_var.set(actual_port)
        self.onebot_url_var.set(f"http://127.0.0.1:{actual_port}")
        self.onebot_token_var.set(use_tok)
        self._save_ui_config(silent=True)
        self._set_onebot_badge(
            f"OneBot 已嵌入 (:{actual_port})",
            "ok" if self._current_uin() else "starting",
        )
        tok_label = "已启用" if use_tok else "未启用"
        self._append_log(
            f"内置本地 OneBot v11 服务已启动: http://127.0.0.1:{actual_port}（鉴权 Token: {tok_label}）"
        )
        return actual_port

    def _stop_builtin_onebot(self, *, silent: bool = False) -> None:
        srv = getattr(self, "_local_onebot_server", None)
        self._local_onebot_server = None
        if srv is not None:
            srv.stop()
            if not silent and not self._closed:
                self._set_onebot_badge("OneBot 已停止", "warn")
                self._append_log("已停止内置本地 OneBot HTTP 服务")

    def _on_probe_onebot(self) -> None:
        url = (
            self.onebot_url_var.get().strip()
            or f"http://127.0.0.1:{int(self._onebot_port_var.get() or DEFAULT_ONEBOT_PORT)}"
        )
        tok = self.onebot_token_var.get().strip()
        self.onebot_probe_btn.config(state=tk.DISABLED)
        self._latest_log_var.set(f"正在检测 OneBot 连通状态: {url}...")

        def _work() -> None:
            res = probe_onebot_http(url, access_token=tok)
            self._ui_queue.put(("onebot_probe_result", res))

        threading.Thread(target=_work, daemon=True).start()

    def _open_onebot_manager_dialog(self) -> None:
        """弹出本地 OneBot 一键构建与启动中心弹窗。"""
        if self._onebot_dialog is not None and self._onebot_dialog.winfo_exists():
            self._onebot_dialog.lift()
            return

        dlg = tk.Toplevel(self.root)
        dlg.title("本地 OneBot v11 一键构建与启动")
        dlg.geometry(self._dialog_geometry(760, 560))
        dlg.configure(bg=PALETTE["surface"])
        dlg.resizable(True, True)
        dlg.transient(self.root)
        self._onebot_dialog = dlg

        status_var = tk.StringVar()
        auth_tok_var = tk.StringVar()
        sign_url_var = tk.StringVar()
        napcat_import_var = tk.StringVar()

        body = tk.Frame(dlg, bg=PALETTE["surface"], padx=self._px(16), pady=self._px(14))
        body.pack(fill=tk.BOTH, expand=True)

        tk.Label(
            body,
            text="选择最简本地 OneBot 方案（自动配置至纯英文目录并同步到群消息与互动设置）",
            bg=PALETTE["surface"],
            fg=PALETTE["text"],
            font=(_FONT_UI, 10, "bold"),
            anchor="w",
            justify=tk.LEFT,
            wraplength=self._px(700),
        ).pack(fill=tk.X, pady=(0, self._px(10)))

        eng_box = tk.Frame(
            body,
            bg=PALETTE["surface_muted"],
            padx=self._px(12),
            pady=self._px(10),
            highlightthickness=1,
            highlightbackground=PALETTE["border"],
        )
        eng_box.pack(fill=tk.X, pady=(0, self._px(10)))
        engines = [
            ("builtin", "内置零下载服务（秒启：无需下载任何包，直接复用本机 QQ 暴露 http://127.0.0.1:3000）"),
            ("napcat", "NapCatQQ v4.18.42（推荐扩展：解锁名片赞/回赞、好友续火、原生群打卡，支持导入已有目录）"),
            ("llbot", "LuckyLilliaBot (LLOneBot CLI)：自动下载+预配 WebUI 与 OB11 HTTP（支持独立后台挂机）"),
            ("lagrange", "Lagrange.OneBot：自动下载自包含协议端并预配 Http 3000"),
        ]
        for val, label in engines:
            ttk.Radiobutton(
                eng_box,
                text=label,
                value=val,
                variable=self._onebot_engine_var,
                command=lambda: _refresh_mode_ui(),
                style="Setting.TCheckbutton",
            ).pack(anchor="w", pady=self._px(2))

        ttk.Checkbutton(
            body,
            text="启动程序时自动内嵌运行 OneBot（推荐，点击顶部「获取OneBot/群」即可直接同步账号与群列表）",
            variable=self.onebot_auto_embed_var,
            command=lambda: self._save_ui_config(silent=True),
            style="Setting.TCheckbutton",
        ).pack(anchor="w", pady=(0, self._px(8)))

        row_net = tk.Frame(body, bg=PALETTE["surface"])
        row_net.pack(fill=tk.X, pady=(0, self._px(8)))
        tk.Label(row_net, text="HTTP 端口:", bg=PALETTE["surface"], fg=PALETTE["text"]).pack(side=tk.LEFT)
        ttk.Spinbox(row_net, from_=1024, to=65535, textvariable=self._onebot_port_var, width=7, style="Modern.TSpinbox").pack(
            side=tk.LEFT, padx=(6, 12)
        )
        tk.Label(row_net, text="WebUI(NapCat/LLBot):", bg=PALETTE["surface"], fg=PALETTE["text"]).pack(side=tk.LEFT)
        webui_spin = ttk.Spinbox(
            row_net, from_=1024, to=65535, textvariable=self._onebot_webui_port_var, width=7, style="Modern.TSpinbox"
        )
        webui_spin.pack(side=tk.LEFT, padx=(6, 12))
        tk.Label(row_net, text="Token:", bg=PALETTE["surface"], fg=PALETTE["text"]).pack(side=tk.LEFT)
        ttk.Entry(row_net, textvariable=self.onebot_token_var, width=16, show="*", style="Modern.TEntry").pack(
            side=tk.LEFT, padx=(6, 6), fill=tk.X, expand=True
        )
        self._make_flat_button(
            row_net,
            text="随机生成",
            command=lambda: self.onebot_token_var.set(generate_access_token(20)),
            bg=PALETTE["surface_muted"],
            fg=PALETTE["text"],
            hover_bg=PALETTE["accent_soft"],
            font=(_FONT_UI, 8),
            padx=self._px(8),
            pady=self._px(3),
        ).pack(side=tk.LEFT)

        extra_frame = tk.Frame(body, bg=PALETTE["surface"])
        extra_frame.pack(fill=tk.X, pady=(0, self._px(8)))
        extra_hint_var = tk.StringVar()
        extra_lbl = tk.Label(
            extra_frame,
            textvariable=extra_hint_var,
            bg=PALETTE["surface"],
            fg=PALETTE["text_secondary"],
            font=(_FONT_UI, 8),
            anchor="w",
            justify=tk.LEFT,
            wraplength=self._px(680),
        )
        ll_row = tk.Frame(extra_frame, bg=PALETTE["surface"])
        tk.Label(ll_row, text="LLBot Auth Token(选填):", bg=PALETTE["surface"], fg=PALETTE["text"]).pack(side=tk.LEFT)
        ttk.Entry(ll_row, textvariable=auth_tok_var, width=28, show="*", style="Modern.TEntry").pack(side=tk.LEFT, padx=(6, 8), fill=tk.X, expand=True)
        self._make_flat_button(
            ll_row,
            text="打开获取页",
            command=lambda: webbrowser.open(LLBOT_AUTH_PORTAL_URL),
            bg=PALETTE["surface_muted"],
            fg=PALETTE["accent"],
            hover_bg=PALETTE["accent_soft"],
            font=(_FONT_UI, 8),
            padx=8,
            pady=3,
        ).pack(side=tk.LEFT)

        lg_row = tk.Frame(extra_frame, bg=PALETTE["surface"])
        tk.Label(lg_row, text="SignServerUrl(选填):", bg=PALETTE["surface"], fg=PALETTE["text"]).pack(side=tk.LEFT)
        ttk.Entry(lg_row, textvariable=sign_url_var, width=40, style="Modern.TEntry").pack(side=tk.LEFT, padx=(6, 0), fill=tk.X, expand=True)

        nc_row = tk.Frame(extra_frame, bg=PALETTE["surface"])
        tk.Label(nc_row, text="导入已有 NapCat 目录(留空则自动下载 v4.18.42):", bg=PALETTE["surface"], fg=PALETTE["text"]).pack(side=tk.LEFT)
        ttk.Entry(nc_row, textvariable=napcat_import_var, width=24, style="Modern.TEntry").pack(side=tk.LEFT, padx=(6, 8), fill=tk.X, expand=True)
        self._make_flat_button(
            nc_row,
            text="浏览...",
            command=lambda: (lambda p: napcat_import_var.set(p) if p else None)(filedialog.askdirectory(parent=dlg, title="选择已有 NapCatQQ 目录")),
            bg=PALETTE["surface_muted"],
            fg=PALETTE["text"],
            hover_bg=PALETTE["accent_soft"],
            font=(_FONT_UI, 8),
            padx=8,
            pady=3,
        ).pack(side=tk.LEFT)

        status_box = tk.Frame(
            body,
            bg=PALETTE["surface_muted"],
            padx=self._px(12),
            pady=self._px(8),
            highlightthickness=1,
            highlightbackground=PALETTE["border"],
        )
        status_box.pack(fill=tk.X, pady=(self._px(4), self._px(12)))
        tk.Label(
            status_box,
            textvariable=status_var,
            bg=PALETTE["surface_muted"],
            fg=PALETTE["accent"],
            font=(_FONT_UI, 9),
            anchor="w",
            wraplength=self._px(680),
            justify=tk.LEFT,
        ).pack(fill=tk.X)

        btn_row = tk.Frame(body, bg=PALETTE["surface"])
        btn_row.pack(fill=tk.X)

        def _sync_status_text() -> None:
            eng = self._onebot_engine_var.get()
            if eng == "builtin":
                running = self._local_onebot_server is not None and self._local_onebot_server.is_running
                txt = (
                    f"内置服务运行中：{self._local_onebot_server.base_url}"
                    if running and self._local_onebot_server is not None
                    else f"内置服务未启动；点击「一键构建并启动」即可在 127.0.0.1:{int(self._onebot_port_var.get() or 3000)} 启动。"
                )
            else:
                info = inspect_installed_onebot(eng)
                txt = (
                    f"[{eng}] 已就绪，目录：{info['install_dir']}（点击启动将打开独立窗口并同步配置）"
                    if info.get("installed")
                    else f"[{eng}] 尚未下载，点击「一键构建并启动」将自动下载并配置到：{info['install_dir']}"
                )
            status_var.set(txt)

        def _refresh_mode_ui() -> None:
            for w in (extra_lbl, ll_row, lg_row, nc_row):
                w.pack_forget()
            eng = self._onebot_engine_var.get()
            if eng == "builtin":
                p_cur = int(self._onebot_port_var.get() or DEFAULT_ONEBOT_PORT)
                extra_hint_var.set(f"内置方案无需下载，开放 /get_login_info、/get_group_list、/send_group_msg 与 WebUI (http://127.0.0.1:{p_cur}/)。")
                extra_lbl.pack(fill=tk.X)
                webui_spin.config(state=tk.DISABLED)
            elif eng == "napcat":
                nc_row.pack(fill=tk.X)
                webui_spin.config(textvariable=self._onebot_napcat_webui_port_var, state=tk.NORMAL)
            elif eng == "llbot":
                ll_row.pack(fill=tk.X)
                webui_spin.config(textvariable=self._onebot_webui_port_var, state=tk.NORMAL)
            else:
                lg_row.pack(fill=tk.X)
                webui_spin.config(state=tk.DISABLED)
            _sync_status_text()

        def _on_start_or_build() -> None:
            eng = self._onebot_engine_var.get()
            port = int(self._onebot_port_var.get() or DEFAULT_ONEBOT_PORT)
            webui_port = int(
                (self._onebot_napcat_webui_port_var.get() if eng == "napcat" else self._onebot_webui_port_var.get())
                or (DEFAULT_NAPCAT_WEBUI_PORT if eng == "napcat" else DEFAULT_WEBUI_PORT)
            )
            tok = self.onebot_token_var.get().strip()

            if eng == "builtin":
                try:
                    actual = self._start_builtin_onebot(port=port, access_token=tok)
                    status_var.set(f"内置 OneBot 已运行在 http://127.0.0.1:{actual}，已自动填入设置。")
                except Exception as exc:
                    status_var.set(f"启动内置 OneBot 失败: {exc}")
                return

            start_btn.config(state=tk.DISABLED)
            self._stop_builtin_onebot(silent=False)
            status_var.set(f"正在后台构建/准备 {eng}（首次需下载独立运行包，可能耗时 1~2 分钟），请稍候...")

            def _work() -> None:
                try:
                    imp_dir = napcat_import_var.get().strip() or None
                    if eng == "napcat":
                        info = setup_napcat(
                            port=port,
                            webui_port=webui_port,
                            access_token=tok,
                            import_dir=imp_dir,
                            log_fn=lambda m: self._ui_queue.put(("log", m)),
                        )
                        launch_res = launch_external_onebot("napcat", install_dir=info["install_dir"])
                    elif eng == "llbot":
                        info = setup_llbot(
                            port=port,
                            webui_port=webui_port,
                            access_token=tok,
                            auth_token=auth_tok_var.get().strip(),
                            log_fn=lambda m: self._ui_queue.put(("log", m)),
                        )
                        launch_res = launch_external_onebot("llbot")
                    else:
                        info = setup_lagrange(
                            port=port,
                            access_token=tok,
                            sign_server_url=sign_url_var.get().strip(),
                            log_fn=lambda m: self._ui_queue.put(("log", m)),
                        )
                        launch_res = launch_external_onebot("lagrange")
                    self._ui_queue.put(
                        ("onebot_setup_done", (dlg, status_var, start_btn, info, launch_res, port, webui_port, tok))
                    )
                except Exception as exc:
                    self._ui_queue.put(("onebot_setup_error", (dlg, status_var, start_btn, str(exc))))

            threading.Thread(target=_work, daemon=True).start()

        start_btn = self._make_flat_button(
            btn_row,
            text="一键构建并启动",
            command=_on_start_or_build,
            bg=PALETTE["accent"],
            fg="#FFFFFF",
            hover_bg=PALETTE["accent_hover"],
            font=(_FONT_UI, 9, "bold"),
            padx=12,
            pady=6,
        )
        start_btn.pack(side=tk.LEFT, padx=(0, 8))

        self._make_flat_button(
            btn_row,
            text="停止内置服务",
            command=lambda: (self._stop_builtin_onebot(), _sync_status_text()),
            bg=PALETTE["danger_bg"],
            fg=PALETTE["danger"],
            hover_bg="#FEE2E2",
            font=(_FONT_UI, 9, "bold"),
            padx=10,
            pady=6,
        ).pack(side=tk.LEFT, padx=(0, 8))

        self._make_flat_button(
            btn_row,
            text="检测连通",
            command=self._on_probe_onebot,
            bg=PALETTE["surface_muted"],
            fg=PALETTE["text"],
            hover_bg=PALETTE["accent_soft"],
            font=(_FONT_UI, 9),
            padx=10,
            pady=6,
        ).pack(side=tk.LEFT, padx=(0, 8))

        def _on_open_webui() -> None:
            eng = self._onebot_engine_var.get()
            if eng == "builtin":
                if self._local_onebot_server is None or not self._local_onebot_server.is_running:
                    try:
                        self._start_builtin_onebot(
                            port=int(self._onebot_port_var.get() or DEFAULT_ONEBOT_PORT),
                            access_token=self.onebot_token_var.get().strip(),
                        )
                    except Exception as exc:
                        status_var.set(f"启动内置服务失败，无法打开 WebUI: {exc}")
                        return
                target_url = f"{self._local_onebot_server.base_url}/"
                webbrowser.open(target_url)
                status_var.set(f"已打开内置 OneBot WebUI：{target_url}")
                return
            if eng == "napcat":
                w_port = int(self._onebot_napcat_webui_port_var.get() or read_napcat_webui_port())
                if is_port_open("127.0.0.1", w_port):
                    target_url = f"http://127.0.0.1:{w_port}"
                    webbrowser.open(target_url)
                    status_var.set(f"已打开 NapCat WebUI：{target_url}（Token 见 napcat\\config\\webui.json）")
                else:
                    status_var.set(f"NapCat WebUI (端口 {w_port}) 尚未启动，请先点击「一键构建并启动」。")
                return
            if eng == "llbot":
                w_port = int(self._onebot_webui_port_var.get() or DEFAULT_WEBUI_PORT)
                if is_port_open("127.0.0.1", w_port):
                    target_url = f"http://127.0.0.1:{w_port}"
                    webbrowser.open(target_url)
                    status_var.set(f"已打开 LuckyLilliaBot WebUI：{target_url}")
                else:
                    status_var.set(f"LuckyLilliaBot WebUI (端口 {w_port}) 尚未启动，请先点击「一键构建并启动」。")
                return
            status_var.set("Lagrange.OneBot 使用控制台扫码登录，无独立 WebUI；请点击「一键构建并启动」。")

        self._make_flat_button(
            btn_row,
            text="打开 WebUI",
            command=_on_open_webui,
            bg=PALETTE["surface_muted"],
            fg=PALETTE["accent"],
            hover_bg=PALETTE["accent_soft"],
            font=(_FONT_UI, 9),
            padx=10,
            pady=6,
        ).pack(side=tk.LEFT, padx=(0, 8))

        self._make_flat_button(
            btn_row,
            text="打开部署目录",
            command=lambda: os.startfile(str(get_onebot_home())) if os.name == "nt" else None,
            bg=PALETTE["surface_muted"],
            fg=PALETTE["text_secondary"],
            hover_bg=PALETTE["accent_soft"],
            font=(_FONT_UI, 9),
            padx=10,
            pady=6,
        ).pack(side=tk.RIGHT)

        def _close_ob_dlg() -> None:
            self._onebot_dialog = None
            try:
                dlg.destroy()
            except Exception:
                pass

        dlg.protocol("WM_DELETE_WINDOW", _close_ob_dlg)
        _refresh_mode_ui()
        self._fit_dialog_to_content(dlg, body, 760, 540)

    def on_bodian_qr_login(self) -> None:
        """弹出波点音乐扫码登录对话框并在后台轮询扫码状态。"""
        if self._qr_dialog is not None and self._qr_dialog.winfo_exists():
            self._qr_dialog.lift()
            return

        dlg = tk.Toplevel(self.root)
        dlg.title("波点音乐扫码登录")
        dlg.geometry(self._dialog_geometry(540, 260))
        dlg.configure(bg=PALETTE["surface"])
        dlg.resizable(True, True)
        dlg.transient(self.root)
        self._qr_dialog = dlg

        active_stop: list[threading.Event] = [threading.Event()]
        self._qr_stop_event = active_stop[0]

        status_var = tk.StringVar(value="正在向波点音乐申请登录二维码...")
        qr_url_var = tk.StringVar(value="")

        body = tk.Frame(dlg, bg=PALETTE["surface"], padx=self._px(16), pady=self._px(16))
        body.pack(fill=tk.BOTH, expand=True)

        tk.Label(
            body,
            text="请使用手机「波点音乐 App」扫码或打开以下登录链接确认登录：",
            bg=PALETTE["surface"],
            fg=PALETTE["text"],
            font=(_FONT_UI, 9, "bold"),
            wraplength=self._px(490),
            anchor="w",
        ).pack(anchor="w", pady=(0, 8))

        url_entry = ttk.Entry(body, textvariable=qr_url_var, state="readonly", style="Modern.TEntry")
        url_entry.pack(fill=tk.X, pady=(0, 10))

        tk.Label(
            body,
            textvariable=status_var,
            bg=PALETTE["surface"],
            fg=PALETTE["accent"],
            font=(_FONT_UI, 9),
            anchor="w",
        ).pack(anchor="w", pady=(0, 12))

        btn_bar = tk.Frame(body, bg=PALETTE["surface"])
        btn_bar.pack(fill=tk.X)

        def _copy_url() -> None:
            val = qr_url_var.get().strip()
            if val:
                self.root.clipboard_clear()
                self.root.clipboard_append(val)
                status_var.set("已复制扫码链接到剪贴板，等待扫码确认...")

        def _close_dlg() -> None:
            active_stop[0].set()
            self._qr_dialog = None
            try:
                dlg.destroy()
            except Exception:
                pass

        def _start_qr_worker() -> None:
            active_stop[0].set()
            my_stop = threading.Event()
            active_stop[0] = my_stop
            self._qr_stop_event = my_stop

            status_var.set("正在向波点音乐申请登录二维码...")
            qr_url_var.set("")

            def _work() -> None:
                try:
                    dev_id = self._bodian_device_id or generate_device_id()
                    client = BodianAuthClient(device_id=dev_id)
                    qr_info = client.create_qr_code()
                    if my_stop.is_set() or self._closed:
                        return
                    qr_code = qr_info["qr_code"]
                    qr_url = qr_info["qr_url"]
                    self._ui_queue.put(
                        ("bodian_qr_ready", (dlg, qr_url_var, status_var, qr_url))
                    )

                    deadline = datetime.now().timestamp() + float(
                        qr_info.get("expires_in") or 300
                    )
                    while not my_stop.is_set() and not self._closed:
                        if datetime.now().timestamp() > deadline:
                            self._ui_queue.put(
                                (
                                    "bodian_qr_status",
                                    (dlg, status_var, "二维码已过期，请点击刷新重试"),
                                )
                            )
                            return
                        res = client.poll_qr_status(qr_code)
                        if my_stop.is_set() or self._closed:
                            return
                        state = res.get("state")
                        if state == "confirmed":
                            self._ui_queue.put(
                                (
                                    "bodian_qr_confirmed",
                                    (
                                        dlg,
                                        status_var,
                                        {
                                            "uid": str(res.get("uid") or ""),
                                            "token": str(res.get("token") or ""),
                                            "device_id": str(
                                                res.get("device_id") or dev_id
                                            ),
                                            "nickname": str(res.get("nickname") or ""),
                                        },
                                    ),
                                )
                            )
                            return
                        if state == "expired":
                            self._ui_queue.put(
                                (
                                    "bodian_qr_status",
                                    (dlg, status_var, "二维码已过期，请点击刷新重试"),
                                )
                            )
                            return
                        msg = str(res.get("message") or "等待波点音乐 App 扫码...")
                        self._ui_queue.put(("bodian_qr_status", (dlg, status_var, msg)))
                        my_stop.wait(2.5)
                except Exception as exc:
                    if not my_stop.is_set() and not self._closed:
                        self._ui_queue.put(
                            ("bodian_qr_status", (dlg, status_var, f"扫码登录异常: {exc}"))
                        )

            threading.Thread(target=_work, daemon=True).start()

        self._make_flat_button(
            btn_bar,
            text="复制扫码链接",
            command=_copy_url,
            bg=PALETTE["accent"],
            fg="#FFFFFF",
            hover_bg=PALETTE["accent_hover"],
            padx=12,
            pady=4,
        ).pack(side=tk.LEFT)
        self._make_flat_button(
            btn_bar,
            text="刷新二维码",
            command=_start_qr_worker,
            bg=PALETTE["surface_muted"],
            fg=PALETTE["text"],
            hover_bg="#E2E8F0",
            border_color=PALETTE["border"],
            padx=12,
            pady=4,
        ).pack(side=tk.LEFT, padx=(8, 0))
        self._make_flat_button(
            btn_bar,
            text="关闭",
            command=_close_dlg,
            bg=PALETTE["surface_muted"],
            fg=PALETTE["text_secondary"],
            hover_bg="#E2E8F0",
            border_color=PALETTE["border"],
            padx=12,
            pady=4,
        ).pack(side=tk.RIGHT)

        dlg.protocol("WM_DELETE_WINDOW", _close_dlg)
        _start_qr_worker()

    def on_run_clicked(self) -> None:
        if self._is_busy():
            messagebox.showwarning("提示", "当前已有任务正在执行中。")
            return
        uin = self._current_uin()
        if not uin:
            messagebox.showwarning("提示", "请先点击「扫描本机 QQ」并选择账号。")
            return
        tasks = self._selected_task_keys()
        if not tasks:
            messagebox.showwarning("提示", "请至少勾选一个任务。")
            return

        cfg = self._save_ui_config(silent=True)
        vis_label = VISIBILITY_TO_LABEL.get(cfg["publish_visibility"], "仅自己可见")
        dry_tag = "（Dry-Run 预演）" if self.dry_run_var.get() else ""
        extra_lines: list[str] = []
        if "qun_checkin" in tasks:
            qg = cfg.get("qun_checkin_groups") or []
            ch = "OneBot HTTP" if cfg.get("onebot_http_url") else "本机 QQ 窗口"
            extra_lines.append(
                f"- 群消息打卡（{ch}）：{len(qg)} 个白名单群，消息「{cfg.get('qun_checkin_message') or '每日打卡'}」"
            )
        if "add_friend" in tasks:
            wl = cfg.get("add_friend_whitelist") or []
            src = f"{len(wl)} 个白名单" if wl else ("自动筛选官方机器人池" if cfg.get("add_friend_use_official_bots", True) else "未配置")
            del_txt = "，添加后自动删除" if cfg.get("add_friend_auto_delete_bot", True) else ""
            extra_lines.append(
                f"- 官方机器人加删：{src}（单日上限 {cfg.get('add_friend_max_count', 1)}{del_txt}）"
            )
        if ("qun_checkin" in tasks and not cfg.get("onebot_http_url")) or (
            "add_friend" in tasks and cfg.get("add_friend_channel", "desktop") == "desktop"
        ):
            extra_lines.append("- 注意：桌面窗口通道将短暂使用本机 QQ 窗口与剪贴板，请勿移动键鼠")
        if "music" in tasks and cfg.get("music_auto_exchange_level") is True:
            extra_lines.append("- QQ 音乐：已开启自动消耗金币兑换 0.5 天等级加速")
        extra_block = ("\n" + "\n".join(extra_lines)) if extra_lines else ""

        confirm_msg = (
            f"即将为 QQ 账号 {uin} 执行以下操作{dry_tag}：\n\n"
            f"- 选中任务（{len(tasks)}项）：{', '.join(tasks)}\n"
            f"- 说说可见范围：{vis_label}\n"
            f"- 点赞上限：{cfg['like_max_count']} 条"
            f"{extra_block}\n\n"
            "请确认操作真实账号并留意频率风险，是否继续？"
        )
        if not messagebox.askyesno("二次确认", confirm_msg):
            return

        self._start_task_worker(uin, tasks, cfg)

    def on_delete_test_post(self) -> None:
        if self._is_busy():
            return
        uin = self._current_uin()
        if not uin:
            messagebox.showwarning("提示", "请先选择 QQ 账号。")
            return
        last_pub = self.store.get_last_publish(uin)
        if not last_pub:
            messagebox.showinfo("提示", "本地没有记录到未清理的测试说说。")
            return
        if not messagebox.askyesno(
            "确认清理",
            f"确认删除账号 {uin} 最近发布的说说吗？\n内容：{last_pub.get('content', '')}",
        ):
            return

        self._set_running_state(True)

        def _work() -> None:
            try:
                res = self.runner.delete_post(
                    uin,
                    headless=bool(self.headless_var.get()),
                    log_fn=lambda m: self._ui_queue.put(("log", m)),
                )
                self._ui_queue.put(("log", f"[{res.status.upper()}] {res.message}"))
            except Exception as exc:
                self._ui_queue.put(("log", f"[FAILED] 清理说说异常: {exc}"))
            finally:
                self._ui_queue.put(("done", None))

        self._worker_thread = threading.Thread(target=_work, daemon=True)
        self._worker_thread.start()

    def on_stop_clicked(self) -> None:
        if self._cancel_event:
            self._cancel_event.set()
            self._append_log("已请求停止后续任务...")

    def _start_task_worker(
        self,
        uin: str,
        tasks: list[str],
        cfg: dict[str, Any],
    ) -> None:
        self._cancel_event = threading.Event()
        self._set_running_state(True)
        for key in tasks:
            phase = self._task_phase_map.get(key, "P0")
            if key in self.task_status_vars:
                self.task_status_vars[key].set(f"[{phase}] 排队中")
                self._set_card_visual_state(key, "pending")

        overrides = {
            "visibility": cfg["publish_visibility"],
            "text": self.publish_text_var.get().strip() or None,
            "max_likes": cfg["like_max_count"],
        }
        dry_run = bool(self.dry_run_var.get())
        force = bool(self.force_var.get())
        headless = bool(self.headless_var.get())

        def _work() -> None:
            try:
                self.runner.run_tasks(
                    uin,
                    tasks,
                    config=cfg,
                    overrides=overrides,
                    dry_run=dry_run,
                    force=force,
                    headless=headless,
                    log_fn=lambda m: self._ui_queue.put(("log", m)),
                    on_task_start=lambda k: self._ui_queue.put(("task_start", k)),
                    on_task_done=lambda r: self._ui_queue.put(("task_done", r)),
                    cancel_event=self._cancel_event,
                )
            except Exception as exc:
                self._ui_queue.put(("log", f"[ERROR] 任务运行失败: {exc}"))
            finally:
                self._ui_queue.put(("done", None))

        self._worker_thread = threading.Thread(target=_work, daemon=True)
        self._worker_thread.start()

    # -------------------------------------------------------------- callbacks
    def _poll_queue(self) -> None:
        if self._closed:
            return
        while True:
            try:
                kind, payload = self._ui_queue.get_nowait()
            except queue.Empty:
                break

            if kind == "log":
                self._append_log(str(payload))
            elif kind == "ui_call" and callable(payload):
                try:
                    payload()
                except tk.TclError:
                    pass
            elif kind == "accounts":
                if isinstance(payload, tuple) and len(payload) == 2:
                    desk_list, ob_acct = payload
                else:
                    desk_list, ob_acct = payload, None
                self._accounts = desk_list or []
                if isinstance(ob_acct, dict) and ob_acct.get("uin"):
                    self._merge_onebot_account(
                        ob_acct["uin"],
                        ob_acct.get("nickname") or "",
                        source=ob_acct.get("source") or "onebot",
                        auto_select=(not self._accounts),
                    )
                else:
                    self._rebuild_account_dropdown()
                if self._local_onebot_server is not None and self._local_onebot_server.is_running and self._current_uin():
                    self._set_onebot_badge(f"OneBot 在线 ({self._current_uin()})", "ok")
                self.scan_btn.config(state=tk.NORMAL)
            elif kind == "scan_error":
                self.account_hint_var.set("扫描失败")
                self._append_log(f"扫描账号失败: {payload}")
                self.scan_btn.config(state=tk.NORMAL)
            elif kind == "level_info":
                self._handle_level_info(payload)
                self.level_btn.config(state=tk.NORMAL)
            elif kind == "level_error":
                self.level_var.set(f"QQ 等级与加速：查询失败（{payload}）")
                self._append_log(f"查询 QQ 等级失败: {payload}")
                self.level_btn.config(state=tk.NORMAL)
            elif kind == "bodian_qr_ready":
                dlg, url_var, st_var, qr_url = payload
                try:
                    if dlg.winfo_exists():
                        url_var.set(qr_url)
                        st_var.set("二维码已生成，请使用波点音乐 App 扫码确认...")
                except tk.TclError:
                    pass
            elif kind == "bodian_qr_status":
                dlg, st_var, msg = payload
                try:
                    if dlg.winfo_exists():
                        st_var.set(msg)
                except tk.TclError:
                    pass
            elif kind == "bodian_qr_confirmed":
                dlg, st_var, creds = payload
                uid = creds["uid"]
                tok = creds["token"]
                dev_id = creds["device_id"]
                self.bodian_uid_var.set(uid)
                self.bodian_token_var.set(tok)
                self._bodian_device_id = dev_id
                self._save_ui_config(silent=True)
                self._append_log(f"波点音乐扫码登录成功（uid={uid}），凭证已安全保存")
                try:
                    if dlg.winfo_exists():
                        st_var.set(f"登录成功（uid={uid}），凭证已保存！")
                        dlg.after(800, dlg.destroy)
                except tk.TclError:
                    pass
                self._qr_dialog = None
            elif kind == "onebot_embedded_ready":
                url, tok, source, srv, probe = payload
                if srv is not None:
                    self._stop_builtin_onebot(silent=True)
                    self._local_onebot_server = srv
                    if self._accounts:
                        srv.set_accounts_cache(self._accounts)
                    if self._current_uin():
                        srv.set_preferred_uin(self._current_uin())
                if url:
                    self.onebot_url_var.set(url)
                self.onebot_token_var.set(tok)
                if source in ("builtin", "napcat", "llbot", "lagrange"):
                    self._onebot_engine_var.set(source)
                uid = str((probe or {}).get("user_id") or "").strip()
                nick = str((probe or {}).get("nickname") or "").strip()
                app_hint = str((probe or {}).get("app_name") or "").strip()
                disp_src = (
                    (app_hint or self._onebot_engine_var.get() or source)
                    if source in ("configured", "default", "")
                    else source
                )
                if uid:
                    is_ext = any(k in disp_src.lower() for k in ("napcat", "llbot", "lagrange"))
                    self._merge_onebot_account(
                        uid,
                        nick,
                        source=disp_src,
                        auto_select=(not self._current_uin() or is_ext),
                    )
                if uid or (probe or {}).get("online"):
                    self._set_onebot_badge(f"OneBot 在线 ({uid or source})", "ok")
                else:
                    self._set_onebot_badge(f"OneBot 已嵌入 ({source})", "starting")
                self._save_ui_config(silent=True)
            elif kind == "onebot_external_not_running":
                ext_eng = str(payload or "napcat")
                self._set_onebot_badge(f"{ext_eng} 未启动 (点此启动)", "warn")
                self._append_log(
                    f"当前选择的外置引擎为 {ext_eng}，未检测到运行中的服务，已保留端口不启动内置桥接；请点「本地 OneBot」启动 {ext_eng}。"
                )
            elif kind == "onebot_embedded_error":
                self._set_onebot_badge("OneBot 未启动", "warn")
                self._append_log(f"自动内嵌 OneBot 启动失败: {payload}")
            elif kind == "onebot_auto_fetch_result":
                self._apply_auto_fetch_result(payload, open_picker=True)
            elif kind == "onebot_auto_fetch_error":
                self.topbar_onebot_fetch_btn.config(state=tk.NORMAL)
                self.onebot_auto_fetch_btn.config(state=tk.NORMAL)
                self._set_onebot_badge("OneBot 获取失败", "warn")
                self._append_log(f"OneBot 自动获取失败: {payload}")
            elif kind == "onebot_probe_result":
                res = payload or {}
                self.onebot_probe_btn.config(state=tk.NORMAL)
                if res.get("ok") and res.get("online"):
                    p_uid = str(res.get("user_id") or "").strip()
                    p_nick = str(res.get("nickname") or "").strip()
                    p_app = str(res.get("app_name") or self._onebot_engine_var.get() or "onebot").strip()
                    if p_uid:
                        self._merge_onebot_account(
                            p_uid,
                            p_nick,
                            source=p_app,
                            auto_select=(not self._current_uin()),
                        )
                    self._set_onebot_badge(f"OneBot 在线 ({p_uid or p_app})", "ok")
                    nick = f"{p_nick} ({p_uid})" if p_uid else "在线"
                    app = f" [{p_app}]" if p_app else ""
                    self._append_log(f"OneBot 连通检测成功{app}: {res.get('url')} | 登录账号: {nick}")
                elif res.get("ok"):
                    self._append_log(f"OneBot 服务在线但未登录 QQ: {res.get('url')} ({res.get('error')})")
                else:
                    self._append_log(f"OneBot 连通检测失败: {res.get('error') or '无法连接'}")
            elif kind == "onebot_friends_fetched":
                friends, target_var, title = payload
                self._show_friend_picker_dialog(friends, target_var, title)
            elif kind == "onebot_friends_error":
                self._append_log(f"拉取 OneBot 好友列表失败: {payload}")
            elif kind == "onebot_setup_done":
                dlg, st_var, btn, info, launch_res, port, webui_port, tok = payload
                self.onebot_url_var.set(info["url"])
                self.onebot_token_var.set(tok)
                self._onebot_engine_var.set(info["engine"])
                self._onebot_port_var.set(int(port))
                if info["engine"] == "napcat":
                    self._onebot_napcat_webui_port_var.set(int(webui_port))
                else:
                    self._onebot_webui_port_var.set(int(webui_port))
                self._save_ui_config(silent=True)
                self._append_log(
                    f"本地 OneBot [{info['engine']}] 构建并启动成功 (PID={launch_res.get('pid')}): {info['url']}"
                )
                try:
                    if dlg.winfo_exists():
                        btn.config(state=tk.NORMAL)
                        extra = f" | 请在 WebUI ({info['webui_url']}) 扫码登录" if info.get("webui_url") else ""
                        st_var.set(f"已启动 {info['engine']}，地址 {info['url']} 已同步保存{extra}")
                except tk.TclError:
                    pass
            elif kind == "onebot_setup_error":
                dlg, st_var, btn, err = payload
                self._append_log(f"本地 OneBot 构建或启动失败: {err}")
                try:
                    if dlg.winfo_exists():
                        btn.config(state=tk.NORMAL)
                        st_var.set(f"失败: {err}")
                except tk.TclError:
                    pass
            elif kind == "task_start":
                key = str(payload)
                if key in self.task_status_vars:
                    phase = self._task_phase_map.get(key, "P0")
                    self.task_status_vars[key].set(
                        f"[{phase}] {STATUS_BADGE_TEXT['running']}"
                    )
                    self._set_card_visual_state(key, "running")
            elif kind == "task_done":
                res: TaskResult = payload
                if res.task_key in self.task_status_vars:
                    phase = self._task_phase_map.get(res.task_key, "P0")
                    badge = STATUS_BADGE_TEXT.get(res.status, res.status)
                    self.task_status_vars[res.task_key].set(f"[{phase}] {badge}")
                    self._set_card_visual_state(res.task_key, res.status)
            elif kind == "done":
                self._set_running_state(False)
                self._refresh_summary()

        self._poll_job = self.root.after(100, self._poll_queue)

    def _handle_level_info(self, info: dict[str, Any]) -> None:
        lvl = info.get("level")
        rank = info.get("rank")
        up_days = info.get("upgrade_days")
        cur_days = info.get("cur_level_days")
        tot_days = info.get("cur_level_total_days")
        vip_rate = info.get("vip_speed_rate")
        nick = info.get("nickname") or ""
        tasks = info.get("tasks") or []
        done_cnt = sum(1 for t in tasks if t.get("status") == 1)

        nick_part = f"（{nick}）" if nick else ""
        self.level_var.set(
            f"QQ 等级：LV.{lvl}{nick_part} | 排名第{rank} | 进度 {cur_days}/{tot_days}天"
            f"（距升级{up_days}天）| 加速倍率 {vip_rate}% | 加速任务 {done_cnt}/{len(tasks)}"
        )
        self._append_log(
            f"=== QQ 等级加速状态：LV.{lvl}{nick_part}（距升级 {up_days} 天，加速任务 {done_cnt}/{len(tasks)}） ==="
        )
        for item in tasks:
            flag = "已完成" if item.get("status") == 1 else "未完成"
            title = item.get("title") or item.get("task_id") or ""
            sub = item.get("sub_title") or ""
            sub_note = f"（{sub}）" if sub else ""
            self._append_log(f"  [{flag}] {title}{sub_note}")

    def _tick_schedule(self) -> None:
        if self._closed:
            return
        if not self._is_busy() and self.schedule_enabled_var.get():
            uin = self._current_uin()
            sched_time = self.schedule_time_var.get().strip()
            if uin and self.store.should_run_schedule(uin, sched_time):
                tasks = self._selected_task_keys()
                if tasks:
                    cfg = self._save_ui_config(silent=True)
                    self.store.mark_schedule_run(uin)
                    self._append_log(
                        f"定时任务触发（{sched_time}），开始执行: {', '.join(tasks)}"
                    )
                    self._start_task_worker(uin, tasks, cfg)
        self._sched_job = self.root.after(15000, self._tick_schedule)

    def _on_account_changed(self) -> None:
        uin = self._current_uin()
        self._sync_bodian_creds_from_store(uin)
        if self._local_onebot_server is not None and self._local_onebot_server.is_running:
            self._local_onebot_server.set_preferred_uin(uin)
            if uin:
                self._set_onebot_badge(f"OneBot 在线 ({uin})", "ok")
        self._save_ui_config(silent=True)
        self._refresh_summary()
        if getattr(self, "_toolbox_view", None) is not None:
            self._toolbox_view.on_account_changed()

    def _refresh_summary(self) -> None:
        uin = self._current_uin()
        if not uin:
            self.summary_var.set("今日状态：未选择账号")
            self._sidebar_done_var.set("今日拓展进度：未选账号")
            return
        day = today_str()
        acc = self.store.get_account_state(uin)
        checkin = acc.get("checkin", {}).get(day)
        publish = acc.get("publish", {}).get(day)
        likes = acc.get("likes", {}).get(day, [])

        checkin_txt = (
            f"已签(第{checkin.get('user_rank')}次/排名{checkin.get('friend_rank')})"
            if checkin and checkin.get("success")
            else "未签到"
        )
        if publish:
            pub_txt = (
                "已清理"
                if publish.get("deleted")
                else f"已发({publish.get('visibility')})"
            )
        else:
            pub_txt = "未发说说"

        get_task_state = getattr(self.store, "get_task_state_today", None)
        ti_state = (
            get_task_state(uin, "ti_signin")
            if callable(get_task_state)
            else ((acc.get("daily_tasks") or {}).get("ti_signin") or {}).get(day, {})
        )
        ti_txt = "已打卡" if isinstance(ti_state, dict) and ti_state.get("success") else "未打卡"

        done_ext: list[str] = []
        for key in _EXTENDED_DAILY_KEYS:
            if key == "add_friend":
                get_af = getattr(self.store, "get_added_friends_today", None)
                af_set = get_af(uin) if callable(get_af) else set()
                if af_set:
                    done_ext.append(key)
                continue
            st = (
                get_task_state(uin, key)
                if callable(get_task_state)
                else ((acc.get("daily_tasks") or {}).get(key) or {}).get(day, {})
            )
            if isinstance(st, dict) and st.get("success"):
                done_ext.append(key)

        ext_note = f"{len(done_ext)}/{len(_EXTENDED_DAILY_KEYS)}项"
        self._sidebar_done_var.set(f"今日拓展进度：{ext_note}")
        if done_ext:
            preview = ",".join(done_ext[:4]) + ("..." if len(done_ext) > 4 else "")
            ext_note += f"({preview})"

        self.summary_var.set(
            f"今日状态 [{uin}]：空间签到={checkin_txt} | 日签卡={ti_txt} | "
            f"说说={pub_txt} | 点赞={len(likes)}条 | 拓展={ext_note}"
        )

    def _append_log(self, msg: str) -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        line = f"[{stamp}] {msg}"
        tag = None
        if "[SUCCESS]" in msg or "成功" in msg or "已完成" in msg:
            tag = "ok"
        elif "[FAILED]" in msg or "[ERROR]" in msg or "失败" in msg or "异常" in msg:
            tag = "err"
        elif "[SKIPPED]" in msg or "跳过" in msg:
            tag = "warn"
        elif "===" in msg or "开始执行" in msg:
            tag = "head"

        self.log_text.config(state=tk.NORMAL)
        if tag:
            self.log_text.insert(tk.END, line + "\n", tag)
        else:
            self.log_text.insert(tk.END, line + "\n")
        self.log_text.see(tk.END)
        self.log_text.config(state=tk.DISABLED)

        self._log_lines += 1
        self._log_nav_badge_var.set(str(self._log_lines))
        short_msg = msg.strip().replace("\n", " ")
        self._latest_log_var.set(short_msg if len(short_msg) <= 78 else short_msg[:77] + "…")

    def _clear_log(self) -> None:
        self.log_text.config(state=tk.NORMAL)
        self.log_text.delete("1.0", tk.END)
        self.log_text.config(state=tk.DISABLED)
        self._log_lines = 0
        self._log_nav_badge_var.set("0")
        self._latest_log_var.set("日志已清空")

    def _copy_all_logs(self) -> None:
        content = self.log_text.get("1.0", tk.END).strip()
        if content:
            self.root.clipboard_clear()
            self.root.clipboard_append(content)
            self._latest_log_var.set("已复制全部脱敏日志到剪贴板")

    def on_close(self) -> None:
        self._closed = True
        if getattr(self, "_toolbox_view", None) is not None:
            self._toolbox_view.cancel_active_work()
        self._stop_builtin_onebot(silent=True)
        if self._cancel_event:
            self._cancel_event.set()
        if self._qr_stop_event:
            self._qr_stop_event.set()
        try:
            self.root.unbind_all("<MouseWheel>")
        except Exception:
            pass
        for job in (
            getattr(self, "_poll_job", None),
            getattr(self, "_sched_job", None),
            getattr(self, "_onebot_init_job", None),
        ):
            if job:
                try:
                    self.root.after_cancel(job)
                except Exception:
                    pass
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()
