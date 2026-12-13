"""QQDailyTool 命令行入口。

提供以下子命令：
  - scan        扫描本机已登录 QQ 账号
  - tasks       列出全部已注册任务（区分可用任务与受限项）
  - level       查询指定 QQ 实时等级、排名与每日加速任务进度
  - run         执行指定或全部可用日常任务（支持 dry-run、force 及参数覆盖）
  - delete-post 删除指定或最近一条未清理的测试说说
  - status      查看今日全部 P0/P1/P2 任务执行状态与最近历史（严格脱敏）
"""

from __future__ import annotations

import argparse
import re
import sys
import time
from typing import Any, Optional

from .desktop_qq import probe_onebot_http
from .onebot_local import (
    DEFAULT_NAPCAT_WEBUI_PORT,
    DEFAULT_ONEBOT_PORT,
    DEFAULT_WEBUI_PORT,
    LLBOT_AUTH_PORTAL_URL,
    LocalOneBotBridgeServer,
    auto_connect_and_fetch_onebot,
    inspect_installed_onebot,
    launch_external_onebot,
    setup_lagrange,
    setup_llbot,
    setup_napcat,
    sync_onebot_config,
)
from .runner import TaskRunner
from .store import AppStore, today_str
from .tasks import TASK_REGISTRY, list_tasks

# status 子命令展示的 P1/P2 扩展任务顺序
_EXTENDED_STATUS_KEYS: tuple[str, ...] = (
    "ti_signin",
    "music",
    "welfare",
    "vip_signin",
    "big_vip",
    "yellow_diamond",
    "tencent_video",
    "pet",
    "qzone_visit",
    "qzone_browse",
    "qun_checkin",
    "card_like",
    "friend_fire",
    "bodian",
    "add_friend",
)

# 严禁在 CLI 输出中打印的敏感字段关键词
_SENSITIVE_KEY_TOKENS: tuple[str, ...] = (
    "token",
    "key",
    "cookie",
    "secret",
    "openid",
    "unionid",
    "session",
    "credential",
    "auth",
)


def _parse_csv_list(raw: Optional[str]) -> list[str]:
    """解析逗号/分号/空白分隔的命令行列表参数并去重保序。"""
    if not raw:
        return []
    result: list[str] = []
    seen: set[str] = set()
    for part in re.split(r"[\s,;，；]+", raw):
        item = part.strip()
        if item and item not in seen:
            seen.add(item)
            result.append(item)
    return result


def _is_sensitive_key(key: str) -> bool:
    kl = str(key or "").lower()
    return any(tok in kl for tok in _SENSITIVE_KEY_TOKENS)


def _format_safe_record(rec: Any) -> str:
    """将当日任务状态字典脱敏格式化为简明单行摘要。"""
    if not isinstance(rec, dict) or not rec:
        return "未完成"
    parts: list[str] = []
    for k, v in rec.items():
        if _is_sensitive_key(k):
            continue
        if k in ("success",):
            continue
        if isinstance(v, list):
            parts.append(f"{k}={len(v)}项")
        elif isinstance(v, dict):
            parts.append(f"{k}=已记录")
        elif v is not None and v != "":
            parts.append(f"{k}={v}")
    prefix = "已完成" if rec.get("success") else "已记录"
    return f"{prefix}（{'，'.join(parts[:6])}）" if parts else prefix


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="qqdaily.cli",
        description="QQDailyTool 命令行工具（本机 QQ 快速登录 + 全量日常任务与等级加速查询）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("scan", help="扫描本机已登录 QQ 账号")
    sub.add_parser("tasks", help="列出全部已注册任务（可用任务与协议受限项）")

    level_p = sub.add_parser("level", help="查询 QQ 等级、排名与每日加速任务进度")
    level_p.add_argument("--uin", help="指定 QQ 号（默认读取配置或首个已登录账号）")

    run_p = sub.add_parser("run", help="执行日常任务")
    run_p.add_argument("--uin", help="指定 QQ 号（默认读取配置或首个已登录账号）")
    run_p.add_argument(
        "--tasks",
        help="逗号分隔的任务标识（支持 TASK_REGISTRY 任意键，默认读取 config.json）",
    )
    run_p.add_argument(
        "--all",
        action="store_true",
        help="运行全部已实现任务（list_tasks(implemented_only=True)）",
    )
    run_p.add_argument(
        "--visibility",
        choices=("private", "friends", "public"),
        help="发说说可见范围（默认 private：仅自己可见）",
    )
    run_p.add_argument("--text", help="覆盖本次发说说的文案")
    run_p.add_argument("--max-likes", type=int, help="本次点赞条数上限")
    run_p.add_argument(
        "--publish-mode",
        choices=("auto", "http", "browser"),
        default="auto",
        help="发说说执行通道（默认 auto：HTTP 优先、失败回退浏览器）",
    )
    run_p.add_argument(
        "--visit-targets",
        help="覆盖空间互访白名单（逗号分隔 QQ 号）",
    )
    run_p.add_argument(
        "--max-visits",
        type=int,
        help="覆盖本次空间互访人数上限",
    )
    run_p.add_argument(
        "--qun-groups",
        help="覆盖群打卡白名单（逗号分隔群号）",
    )
    run_p.add_argument(
        "--qun-message",
        help="覆盖群消息打卡自定义内容（支持 {date} 占位符，默认 每日打卡）",
    )
    run_p.add_argument(
        "--onebot-url",
        help="配置本地 OneBot v11 HTTP 地址（如 http://127.0.0.1:3000）",
    )
    run_p.add_argument(
        "--onebot-token",
        help="配置 OneBot HTTP Bearer Token（可选）",
    )
    run_p.add_argument(
        "--whitelist",
        help="覆盖加好友白名单（逗号分隔，仅限本人小号或公开 QQ 机器人 QQ 号）",
    )
    run_p.add_argument(
        "--no-official-bots",
        action="store_true",
        help="关闭官方 QQ 机器人名单自动筛选（仅使用 --whitelist 白名单）",
    )
    run_p.add_argument(
        "--no-auto-delete-bot",
        action="store_true",
        help="关闭添加官方机器人后的自动删除好友行为",
    )
    run_p.add_argument(
        "--add-friend-channel",
        choices=("desktop", "web"),
        help="加好友执行通道（默认 desktop：本机 QQ 窗口；web：Qzone 网页）",
    )
    run_p.add_argument(
        "--no-napcat-group-sign",
        action="store_true",
        help="关闭 NapCat 原生群打卡优先尝试，直接使用自定义消息",
    )
    run_p.add_argument(
        "--card-like-targets",
        help="名片赞白名单好友 QQ 号（逗号分隔，除自动回赞外额外点赞）",
    )
    run_p.add_argument(
        "--card-like-times",
        type=int,
        help="每位好友名片点赞次数（1~10，默认 10）",
    )
    run_p.add_argument(
        "--no-card-like-reply",
        action="store_true",
        help="关闭 NapCat 自动回赞近期给我点赞的好友",
    )
    run_p.add_argument(
        "--fire-targets",
        help="好友续火白名单 QQ 号（逗号分隔，仅限列表内好友）",
    )
    run_p.add_argument(
        "--fire-mode",
        choices=("poke", "message", "both"),
        help="好友续火模式（poke=静默戳一戳 / message=发私聊消息 / both）",
    )
    run_p.add_argument(
        "--fire-message",
        help="好友续火私聊文案（支持 {date} 占位符）",
    )
    run_p.add_argument(
        "--auto-exchange-level",
        action="store_true",
        help="显式开启 QQ 音乐金币自动兑换 0.5 天等级加速（不传则沿用配置默认 False）",
    )
    run_p.add_argument("--dry-run", action="store_true", help="仅预演，不执行真实写入")
    run_p.add_argument("--force", action="store_true", help="忽略今日已完成状态强制执行")
    run_p.add_argument("--headed", action="store_true", help="显示 Edge 浏览器窗口")

    del_p = sub.add_parser("delete-post", help="删除指定或最近一条未清理的测试说说")
    del_p.add_argument("--uin", help="指定 QQ 号")
    del_p.add_argument("--tid", help="目标说说 tid")
    del_p.add_argument("--match-text", help="按内容文本匹配空间动态")
    del_p.add_argument("--headed", action="store_true", help="显示 Edge 浏览器窗口")

    status_p = sub.add_parser("status", help="查看本地保存的任务状态与历史")
    status_p.add_argument("--uin", help="指定 QQ 号")

    ob_p = sub.add_parser("onebot", help="本地 OneBot v11 一键构建、运行与连通检测")
    ob_sub = ob_p.add_subparsers(dest="onebot_action", required=True)

    ob_st = ob_sub.add_parser("status", help="检测当前 OneBot HTTP 服务连通状态与本地安装情况")
    ob_st.add_argument("--url", help="覆盖检测的 OneBot HTTP 地址（默认读取配置或 http://127.0.0.1:3000）")
    ob_st.add_argument("--token", help="覆盖鉴权 Token")

    ob_sv = ob_sub.add_parser("serve", help="零下载秒启内置本地 OneBot v11 HTTP 服务")
    ob_sv.add_argument("--port", type=int, help=f"监听端口（默认读取配置或 {DEFAULT_ONEBOT_PORT}）")
    ob_sv.add_argument("--token", help="鉴权 Access Token（可选）")
    ob_sv.add_argument("--uin", help="绑定 QQ 号（可选，默认自动使用首个本机已登录 QQ）")
    ob_sv.add_argument("--no-save", action="store_true", help="启动时不自动写入 config.json")

    ob_su = ob_sub.add_parser("setup", help="一键下载/构建外置 OneBot（napcat / llbot / lagrange）至纯英文路径")
    ob_su.add_argument("--engine", choices=("napcat", "llbot", "lagrange"), default="napcat", help="外置引擎（默认 napcat）")
    ob_su.add_argument("--port", type=int, default=DEFAULT_ONEBOT_PORT, help=f"OneBot HTTP 端口（默认 {DEFAULT_ONEBOT_PORT}）")
    ob_su.add_argument("--webui-port", type=int, default=None, help=f"WebUI 端口（NapCat 默认 {DEFAULT_NAPCAT_WEBUI_PORT}，LLBot 默认 {DEFAULT_WEBUI_PORT}）")
    ob_su.add_argument("--token", default="", help="OneBot HTTP 鉴权 Token（可选）")
    ob_su.add_argument("--auth-token", default="", help=f"LuckyLilliaBot Auth Token（可在 {LLBOT_AUTH_PORTAL_URL} 获取）")
    ob_su.add_argument("--sign-url", default="", help="Lagrange SignServerUrl（可选）")
    ob_su.add_argument("--import-dir", dest="import_dir", help="导入本机已存在的 NapCat 目录（不重新下载）")
    ob_su.add_argument("--dir", dest="install_dir", help="自定义纯英文安装目录")
    ob_su.add_argument("--force", action="store_true", help="强制重新下载覆盖安装包")
    ob_su.add_argument("--no-save", action="store_true", help="构建完成后不自动同步到 config.json")

    ob_ln = ob_sub.add_parser("launch", help="启动已构建的外置 OneBot 服务")
    ob_ln.add_argument("--engine", choices=("napcat", "llbot", "lagrange"), default="napcat", help="外置引擎（默认 napcat）")
    ob_ln.add_argument("--dir", dest="install_dir", help="自定义安装目录")

    ob_ft = ob_sub.add_parser("fetch", help="自动连接或拉起内嵌 OneBot 并一键获取当前账号与 QQ 群列表")
    ob_ft.add_argument("--uin", help="绑定 QQ 号（可选）")
    ob_ft.add_argument("--port", type=int, help=f"优先端口（默认读取配置或 {DEFAULT_ONEBOT_PORT}）")
    ob_ft.add_argument("--no-save", action="store_true", help="获取后不自动写入 config.json")

    return parser


def _resolve_uin(
    runner: TaskRunner,
    store: AppStore,
    explicit_uin: Optional[str],
) -> str:
    if explicit_uin:
        return explicit_uin.strip()
    cfg = store.load_config()
    if cfg.get("selected_uin"):
        return str(cfg["selected_uin"])
    accounts = runner.scan_accounts()
    return str(accounts[0]["uin"])


def _cmd_tasks() -> int:
    all_tasks = list_tasks()
    runnable = [t for t in all_tasks if t.implemented]
    restricted = [t for t in all_tasks if not t.implemented]

    print(f"=== 已注册任务列表（共 {len(all_tasks)} 项：可用 {len(runnable)} 项，受限 {len(restricted)} 项）===")
    print("\n[可运行任务]")
    for t in runnable:
        note = (t.risk_note or "").strip()
        print(f"  {t.key:<16} [{t.phase}] {t.icon} {t.name:<12} | {note}")

    if restricted:
        print("\n[受限只读项（需手Q客户端原生协议）]")
        for t in restricted:
            note = (t.risk_note or "").strip()
            print(f"  {t.key:<16} [{t.phase}] {t.icon} {t.name:<12} | [受限] {note}")
    return 0


def _cmd_level(active_runner: TaskRunner, store: AppStore, explicit_uin: Optional[str]) -> int:
    try:
        uin = _resolve_uin(active_runner, store, explicit_uin)
        info = active_runner.fetch_qq_level(uin)
    except Exception as exc:
        print(f"查询 QQ 等级失败: {exc}")
        return 1

    nick = info.get("nickname") or ""
    level = info.get("level")
    rank = info.get("rank")
    upgrade_days = info.get("upgrade_days")
    cur_days = info.get("cur_level_days")
    total_days = info.get("cur_level_total_days")
    vip_rate = info.get("vip_speed_rate")

    print("=== QQ 等级与每日加速详情 ===")
    print(f"账号: {info.get('uin') or uin}" + (f" ({nick})" if nick else ""))
    print(
        f"当前等级: LV.{level} | 排名: {rank} | 距升级: {upgrade_days} 天 | "
        f"当前进度: {cur_days}/{total_days} | 会员加速倍率: {vip_rate}"
    )

    tasks = info.get("tasks") or []
    done_cnt = sum(1 for item in tasks if isinstance(item, dict) and item.get("status") == 1)
    print(f"\n每日加速任务（已完成 {done_cnt}/{len(tasks)} 项）：")
    for item in tasks:
        if not isinstance(item, dict):
            continue
        done = item.get("status") == 1
        mark = "已完成" if done else "未完成"
        tid = item.get("task_id") or ""
        title = item.get("title") or ""
        sub_title = item.get("sub_title") or ""
        btn = item.get("button_text") or ""
        extra_parts = [p for p in (sub_title, btn) if p]
        extra = f"（{' / '.join(extra_parts)}）" if extra_parts else ""
        print(f"  [{mark}] (id={tid}) {title}{extra}")
    return 0


def _cmd_status(store: AppStore, explicit_uin: Optional[str]) -> int:
    cfg = store.load_config()
    uin = (explicit_uin or "").strip() or str(cfg.get("selected_uin") or "")
    day = today_str()
    print(f"日期: {day} | 默认账号: {uin or '未选择'} | 说说默认可见: {cfg['publish_visibility']}")

    if uin:
        acc = store.get_account_state(uin)
        checkin = acc.get("checkin", {}).get(day)
        publish = acc.get("publish", {}).get(day)
        likes = acc.get("likes", {}).get(day, [])
        print("今日空间签到:", _format_safe_record(checkin) if checkin else "未签到")
        print("今日说说:", _format_safe_record(publish) if publish else "未发布")
        print(f"今日点赞: {len(likes)} 条")

        # 汇总 P1/P2 扩展任务当日执行情况（脱敏展示）
        daily_tasks_all = acc.get("daily_tasks") if isinstance(acc.get("daily_tasks"), dict) else {}
        extra_keys = [
            k for k in sorted(daily_tasks_all.keys()) if k not in _EXTENDED_STATUS_KEYS
        ]
        ordered_keys = [*_EXTENDED_STATUS_KEYS, *extra_keys]

        print("今日扩展任务状态:")
        for key in ordered_keys:
            task_obj = TASK_REGISTRY.get(key)
            label = f"{task_obj.name} ({key})" if task_obj else key
            if key == "add_friend":
                added_today = store.get_added_friends_today(uin, date_str=day)
                rec = store.get_task_state_today(uin, key, date_str=day)
                if added_today:
                    print(f"  - {label}: 已发送 {len(added_today)} 人")
                elif rec:
                    print(f"  - {label}: {_format_safe_record(rec)}")
                else:
                    print(f"  - {label}: 未执行")
                continue

            rec = store.get_task_state_today(uin, key, date_str=day)
            if rec:
                print(f"  - {label}: {_format_safe_record(rec)}")
            else:
                print(f"  - {label}: 未执行")

    history = store.get_history(limit=5)
    if history:
        print("最近执行记录:")
        for item in history:
            summary = ", ".join(
                f"{r['task']}={r['status']}" for r in item.get("results", [])
            )
            print(f"  {item.get('time')} uin={item.get('uin')}: {summary}")
    return 0


def _cmd_onebot(args: argparse.Namespace, store: AppStore) -> int:
    cfg = store.load_config()
    action = args.onebot_action

    if action == "status":
        target_url = (args.url or "").strip() or str(cfg.get("onebot_http_url") or "").strip() or f"http://127.0.0.1:{cfg.get('onebot_local_port', DEFAULT_ONEBOT_PORT)}"
        tok = args.token if args.token is not None else str(cfg.get("onebot_access_token") or "")
        probe = probe_onebot_http(target_url, access_token=tok)
        print("=== OneBot v11 状态检测 ===")
        print(f"目标地址: {probe.get('url') or target_url} | 鉴权 Token: {'已配置' if tok else '未设置'}")
        if probe.get("ok") and probe.get("online"):
            nick = f"{probe.get('nickname')} ({probe.get('user_id')})" if probe.get("user_id") else "在线"
            app = f" [{probe.get('app_name')}]" if probe.get("app_name") else ""
            print(f"连通状态: 在线{app} | 登录账号: {nick}")
        elif probe.get("ok"):
            print(f"连通状态: 服务已启动但未登录 ({probe.get('error')})")
        else:
            print(f"连通状态: 未连接 ({probe.get('error')})")

        for eng in ("napcat", "llbot", "lagrange"):
            info = inspect_installed_onebot(eng)
            mark = "已构建" if info.get("installed") else "未构建"
            print(f"本地引擎 [{eng}]: {mark} | 目录: {info.get('install_dir')}")
        return 0 if probe.get("ok") else 0

    if action == "serve":
        port = int(args.port if args.port is not None else cfg.get("onebot_local_port", DEFAULT_ONEBOT_PORT))
        tok = args.token if args.token is not None else str(cfg.get("onebot_access_token") or "")
        uin = (args.uin or "").strip() or str(cfg.get("selected_uin") or "")
        srv = LocalOneBotBridgeServer(port=port, access_token=tok, preferred_uin=uin, log_fn=print)
        actual_port = srv.start()
        if not args.no_save:
            sync_onebot_config(store, port=actual_port, access_token=tok, engine="builtin")
        print(f"=== 内置本地 OneBot v11 HTTP 服务已启动 ===")
        print(f"服务地址: http://127.0.0.1:{actual_port} | 鉴权 Token: {'已启用' if tok else '未启用'}")
        if not args.no_save:
            print("已自动写入 QQDailyTool 配置，可直接执行「群消息打卡」。按 Ctrl+C 停止服务。")
        try:
            while srv.is_running:
                time.sleep(0.5)
        except KeyboardInterrupt:
            print("\n正在停止内置 OneBot 服务...")
        finally:
            srv.stop()
        return 0

    if action == "setup":
        engine = args.engine
        webui_p = int(
            args.webui_port
            if args.webui_port is not None
            else (DEFAULT_NAPCAT_WEBUI_PORT if engine == "napcat" else DEFAULT_WEBUI_PORT)
        )
        try:
            if engine == "napcat":
                info = setup_napcat(
                    install_dir=args.install_dir,
                    import_dir=args.import_dir,
                    port=args.port,
                    webui_port=webui_p,
                    access_token=args.token,
                    force_download=bool(args.force),
                    log_fn=print,
                )
            elif engine == "llbot":
                info = setup_llbot(
                    install_dir=args.install_dir,
                    port=args.port,
                    webui_port=webui_p,
                    access_token=args.token,
                    auth_token=args.auth_token,
                    force_download=bool(args.force),
                    log_fn=print,
                )
            else:
                info = setup_lagrange(
                    install_dir=args.install_dir,
                    port=args.port,
                    access_token=args.token,
                    sign_server_url=args.sign_url,
                    force_download=bool(args.force),
                    log_fn=print,
                )
        except Exception as exc:
            print(f"构建 {engine} 失败: {exc}")
            return 1

        if not args.no_save:
            sync_onebot_config(
                store,
                port=args.port,
                access_token=args.token,
                engine=engine,
                webui_port=webui_p if engine == "llbot" else DEFAULT_WEBUI_PORT,
            )
        print(f"=== {engine} 本地构建完成 ===")
        print(f"安装目录: {info['install_dir']}")
        print(f"启动脚本: {info['start_script']}")
        print(f"OneBot 地址: {info['url']}")
        if info.get("webui_url"):
            print(f"WebUI 管理页: {info['webui_url']}")
        if engine == "llbot" and not info.get("has_auth_token"):
            print(f"提示: 若启动 LLBot 提示缺少 Auth Token，请前往 {LLBOT_AUTH_PORTAL_URL} 获取后重新传入 --auth-token。")
        return 0

    if action == "launch":
        try:
            res = launch_external_onebot(args.engine, install_dir=args.install_dir)
        except Exception as exc:
            print(f"启动 {args.engine} 失败: {exc}")
            return 1
        print(f"已在独立终端启动 {res['engine']} (PID={res.get('pid')})，目录: {res['install_dir']}")
        return 0

    if action == "fetch":
        port = int(args.port if args.port is not None else cfg.get("onebot_local_port", DEFAULT_ONEBOT_PORT))
        uin = (args.uin or "").strip() or str(cfg.get("selected_uin") or "")
        res: dict[str, Any] = {}
        try:
            res = auto_connect_and_fetch_onebot(
                store=store,
                preferred_uin=uin,
                configured_url=str(cfg.get("onebot_http_url") or ""),
                configured_token=str(cfg.get("onebot_access_token") or ""),
                default_port=port,
                save_config=not args.no_save,
            )
        finally:
            srv_obj = res.get("server") if isinstance(res, dict) else None
            if srv_obj is not None:
                srv_obj.stop()

        tok_flag = "已启用" if res.get("access_token") else "未启用"
        print("=== OneBot 自动连接与群列表获取 ===")
        print(f"接口地址: {res.get('url')} | 通道来源: {res.get('source')} | 鉴权 Token: {tok_flag}")
        if res.get("user_id"):
            print(f"当前账号: {res.get('nickname')} ({res.get('user_id')})")
        groups = res.get("groups") or []
        if groups:
            print(f"\n共获取 {len(groups)} 个 QQ 群：")
            for g in groups:
                print(f"  - {g['group_id']:<12} | {g['group_name']}")
        elif res.get("groups_error"):
            print(f"群列表获取未完成: {res['groups_error']}")
        else:
            print("未获取到群列表（请确认 QQ 客户端已登录）。")
        return 0

    return 1


def main(
    argv: Optional[list[str]] = None,
    runner: Optional[TaskRunner] = None,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    active_runner = runner or TaskRunner()
    store = active_runner.store

    if args.command == "scan":
        accounts = active_runner.scan_accounts()
        for acc in accounts:
            print(f"{acc['uin']}\t{acc.get('nickname', '')}\tport={acc.get('port')}")
        return 0

    if args.command == "tasks":
        return _cmd_tasks()

    if args.command == "level":
        return _cmd_level(active_runner, store, args.uin)

    if args.command == "status":
        return _cmd_status(store, args.uin)

    if args.command == "onebot":
        return _cmd_onebot(args, store)

    if args.command == "delete-post":
        uin = _resolve_uin(active_runner, store, args.uin)
        res = active_runner.delete_post(
            uin,
            tid=args.tid,
            match_text=args.match_text,
            headless=not args.headed,
            log_fn=print,
        )
        print(f"[{res.status}] {res.message}")
        return 0 if res.status != "failed" else 1

    if args.command == "run":
        cfg = store.load_config()
        uin = _resolve_uin(active_runner, store, args.uin)
        if args.all:
            task_keys = [t.key for t in list_tasks(implemented_only=True)]
        elif args.tasks:
            task_keys = _parse_csv_list(args.tasks)
        else:
            task_keys = list(cfg.get("enabled_tasks") or ["checkin", "publish", "like"])

        unknown = [k for k in task_keys if k not in TASK_REGISTRY]
        if unknown:
            print(f"错误：包含未知任务标识 {', '.join(unknown)}；请运行 `tasks` 查看全部可用任务。")
            return 1

        overrides: dict[str, Any] = {
            "visibility": args.visibility or cfg.get("publish_visibility", "private"),
            "text": args.text,
            "max_likes": args.max_likes,
            "publish_mode": args.publish_mode,
        }
        if args.visit_targets is not None:
            overrides["qzone_visit_targets"] = _parse_csv_list(args.visit_targets)
        if args.max_visits is not None:
            overrides["qzone_visit_max_count"] = args.max_visits
        if args.qun_groups is not None:
            overrides["qun_checkin_groups"] = _parse_csv_list(args.qun_groups)
        if args.qun_message is not None:
            overrides["qun_checkin_message"] = args.qun_message
        if args.onebot_url is not None:
            overrides["onebot_http_url"] = args.onebot_url
        if args.onebot_token is not None:
            overrides["onebot_access_token"] = args.onebot_token
        if args.whitelist is not None:
            overrides["add_friend_whitelist"] = _parse_csv_list(args.whitelist)
        if args.no_official_bots:
            overrides["add_friend_use_official_bots"] = False
        if args.no_auto_delete_bot:
            overrides["add_friend_auto_delete_bot"] = False
        if args.add_friend_channel is not None:
            overrides["add_friend_channel"] = args.add_friend_channel
        if args.no_napcat_group_sign:
            overrides["qun_checkin_napcat_sign"] = False
        if args.card_like_targets is not None:
            overrides["card_like_targets"] = _parse_csv_list(args.card_like_targets)
        if args.card_like_times is not None:
            overrides["card_like_times"] = args.card_like_times
        if args.no_card_like_reply:
            overrides["card_like_auto_reply"] = False
        if args.fire_targets is not None:
            overrides["friend_fire_targets"] = _parse_csv_list(args.fire_targets)
        if args.fire_mode is not None:
            overrides["friend_fire_mode"] = args.fire_mode
        if args.fire_message is not None:
            overrides["friend_fire_message"] = args.fire_message
        if args.auto_exchange_level:
            overrides["music_auto_exchange_level"] = True

        results = active_runner.run_tasks(
            uin,
            task_keys,
            config=cfg,
            overrides=overrides,
            dry_run=args.dry_run,
            force=args.force,
            headless=False if args.headed else bool(cfg.get("headless", True)),
            log_fn=print,
        )
        failed = [r for r in results if r.status == "failed"]
        print("\n=== 执行汇总 ===")
        for r in results:
            print(f"- {r.task_name} ({r.task_key}): [{r.status}] {r.message} ({r.duration_ms}ms)")
        return 1 if failed else 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
