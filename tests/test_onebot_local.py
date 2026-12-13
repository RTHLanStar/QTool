"""本地 OneBot v11 内置桥接服务、构建器、CLI 与 GUI 离线单元测试（零真实网络与窗口操作）。"""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import tkinter as tk
import unittest
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests

from qqdaily.cli import main as cli_main
from qqdaily.desktop_qq import DesktopQQError, fetch_onebot_group_list, probe_onebot_http, send_onebot_group_msg
from qqdaily.gui import QQDailyApp
from qqdaily.onebot_local import (
    LocalOneBotBridgeServer,
    auto_connect_and_fetch_onebot,
    discover_running_onebot,
    inspect_installed_onebot,
    launch_external_onebot,
    normalize_onebot_message,
    read_external_onebot_config,
    safe_extract_zip,
    setup_lagrange,
    setup_llbot,
    sync_onebot_config,
)
from qqdaily.runner import TaskRunner
from qqdaily.store import AppStore


def _make_zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


class TestOneBotLoopbackBridge(unittest.TestCase):
    def test_builtin_server_roundtrip_auth_segments_and_redaction(self):
        sent_calls: list[tuple[str, str]] = []

        def _fake_sender(gid: str, msg: str) -> dict:
            if msg == "TRIGGER_FAIL":
                raise DesktopQQError("access_token=BRIDGE_SECRET_888 发送受阻")
            sent_calls.append((gid, msg))
            return {"channel": "desktop", "group_id": gid, "sent": True}

        srv = LocalOneBotBridgeServer(
            port=0,
            access_token="OB_BRIDGE_SEC",
            preferred_uin="10001",
            account_provider=lambda: [{"uin": "10001", "nickname": "BotTester", "port": 4301}],
            group_list_provider=lambda _u: [{"gc": "900001", "gn": "测试群A"}],
            group_sender=_fake_sender,
        )
        port = srv.start()
        self.assertTrue(srv.is_running)
        self.assertGreater(port, 0)
        url = srv.base_url

        try:
            # 1. 错误或缺失 Token 返回 401 且不泄露 Token
            bad_probe = probe_onebot_http(url, access_token="WRONG")
            self.assertFalse(bad_probe["ok"])
            self.assertIn("401", bad_probe["error"])
            self.assertNotIn("OB_BRIDGE_SEC", bad_probe["error"])

            # 2. 正确 Token 探测登录信息与版本
            ok_probe = probe_onebot_http(url, access_token="OB_BRIDGE_SEC")
            self.assertTrue(ok_probe["ok"])
            self.assertTrue(ok_probe["online"])
            self.assertEqual(ok_probe["user_id"], "10001")
            self.assertEqual(ok_probe["nickname"], "BotTester")
            self.assertEqual(ok_probe["app_name"], "QQDailyTool-OneBot")

            # 3. fetch_onebot_group_list 鉴权拦截与正常拉取
            with self.assertRaises(DesktopQQError) as grp_err:
                fetch_onebot_group_list(url, access_token="WRONG")
            self.assertIn("401", str(grp_err.exception))
            self.assertNotIn("OB_BRIDGE_SEC", str(grp_err.exception))

            groups = fetch_onebot_group_list(url, access_token="OB_BRIDGE_SEC")
            self.assertEqual(len(groups), 1)
            self.assertEqual(groups[0]["group_id"], "900001")
            self.assertEqual(groups[0]["group_name"], "测试群A")

            # 4. send_onebot_group_msg 纯文本往返
            r_send = send_onebot_group_msg(url, "900001", "每日打卡 2026-12-04", access_token="OB_BRIDGE_SEC")
            self.assertTrue(r_send["sent"])
            self.assertEqual(r_send["retcode"], 0)
            self.assertEqual(sent_calls[-1], ("900001", "每日打卡 2026-12-04"))

            # 5. OneBot v11 消息段数组兼容
            hdr = {"Authorization": "Bearer OB_BRIDGE_SEC"}
            no_proxy = {"http": None, "https": None}
            r_arr = requests.post(
                f"{url}/send_group_msg",
                headers=hdr,
                proxies=no_proxy,
                json={"group_id": 900002, "message": [{"type": "text", "data": {"text": "数组打卡"}}]},
                timeout=3,
            )
            self.assertEqual(r_arr.json()["retcode"], 0)
            self.assertEqual(sent_calls[-1], ("900002", "数组打卡"))

            # 6. 发送器报错时返回标准 OneBot retcode=1400 且脱敏敏感字
            with self.assertRaises(DesktopQQError) as exc_ctx:
                send_onebot_group_msg(url, "900001", "TRIGGER_FAIL", access_token="OB_BRIDGE_SEC")
            self.assertNotIn("BRIDGE_SECRET_888", str(exc_ctx.exception))

            # 7. 内置 WebUI 页面 GET / 与 /webui 浏览器可直连且不泄露 Token
            for ui_path in ("/", "/webui"):
                r_ui = requests.get(f"{url}{ui_path}", proxies=no_proxy, timeout=3)
                self.assertEqual(r_ui.status_code, 200)
                self.assertIn("text/html", r_ui.headers.get("Content-Type", ""))
                self.assertIn("QQDailyTool-OneBot", r_ui.text)
                self.assertNotIn("OB_BRIDGE_SEC", r_ui.text)
        finally:
            srv.stop()

        self.assertFalse(srv.is_running)

    def test_builtin_server_account_cache_avoids_slow_rescan(self):
        calls = {"n": 0}

        def _slow_scan():
            calls["n"] += 1
            return [{"uin": "10002", "nickname": f"Fresh_{calls['n']}"}]

        srv = LocalOneBotBridgeServer(port=0, account_provider=_slow_scan, cache_ttl=60.0)
        srv.set_accounts_cache([{"uin": "10001", "nickname": "CachedQQ"}])
        srv.start()
        try:
            p1 = probe_onebot_http(srv.base_url)
            self.assertTrue(p1["ok"])
            self.assertEqual(p1["user_id"], "10001")
            self.assertEqual(p1["nickname"], "CachedQQ")
            self.assertEqual(calls["n"], 0)

            r_ref = requests.get(f"{srv.base_url}/get_login_info?refresh=1", proxies={"http": None, "https": None}, timeout=3)
            self.assertEqual(r_ref.json()["data"]["user_id"], 10002)
            self.assertEqual(calls["n"], 1)
        finally:
            srv.stop()

    def test_normalize_onebot_message_variants(self):
        self.assertEqual(normalize_onebot_message("  hello  "), "hello")
        self.assertEqual(normalize_onebot_message([{"type": "text", "data": {"text": "hi"}}, {"type": "face", "data": {"id": 1}}, {"type": "text", "data": {"text": "!"}}]), "hi!")


class TestOneBotBuildersAndSafety(unittest.TestCase):
    def test_safe_extract_zip_blocks_zip_slip(self):
        with tempfile.TemporaryDirectory() as tmp:
            zp = Path(tmp) / "bad.zip"
            zp.write_bytes(_make_zip_bytes({"../evil.txt": b"boom"}))
            with self.assertRaises(ValueError):
                safe_extract_zip(zp, Path(tmp) / "out")

    def test_setup_llbot_lagrange_launch_and_store_sync(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)

            # 1. setup_llbot（Mock 下载）
            ll_zip = _make_zip_bytes({"LuckyLillia-CLI-win-x64.exe": b"MZ_LL"})
            fake_head = MagicMock(return_value=MagicMock(status_code=200, url="https://github.com/LuckyLilliaDev/LuckyLilliaBot/releases/tag/v9.0.11"))
            fake_get_ll = MagicMock(return_value=MagicMock(status_code=200, iter_content=None, content=ll_zip))
            ll_dir = base / "llbot"
            info_ll = setup_llbot(
                install_dir=ll_dir,
                port=3011,
                webui_port=3088,
                access_token="TOK_LL",
                webui_token="UI_LL",
                auth_token="AUTH_LL",
                http_head=fake_head,
                http_get=fake_get_ll,
            )
            self.assertEqual(info_ll["version"], "v9.0.11")
            self.assertTrue((ll_dir / "data" / "default_config.json").exists())
            self.assertEqual((ll_dir / "data" / "webui_token.txt").read_text(encoding="utf-8"), "UI_LL")
            self.assertEqual((ll_dir / "data" / "auth_token.txt").read_text(encoding="utf-8"), "AUTH_LL")
            cfg_ll = json.loads((ll_dir / "data" / "default_config.json").read_text(encoding="utf-8"))
            self.assertEqual(cfg_ll["webui"]["port"], 3088)
            self.assertEqual(cfg_ll["ob11"]["connect"][0]["port"], 3011)
            self.assertEqual(cfg_ll["ob11"]["connect"][0]["token"], "TOK_LL")
            self.assertTrue((ll_dir / "start_llbot.bat").exists())
            self.assertTrue(inspect_installed_onebot("llbot", install_dir=ll_dir)["installed"])

            # 2. setup_lagrange（Mock 下载）
            lg_zip = _make_zip_bytes({"Lagrange.OneBot/Lagrange.OneBot.exe": b"MZ_LG"})
            fake_get_lg = MagicMock(return_value=MagicMock(status_code=200, iter_content=None, content=lg_zip))
            lg_dir = base / "lagrange"
            info_lg = setup_lagrange(
                install_dir=lg_dir,
                port=3012,
                access_token="TOK_LG",
                sign_server_url="https://sign.example/api",
                http_get=fake_get_lg,
            )
            self.assertTrue(Path(info_lg["config_path"]).exists())
            cfg_lg = json.loads(Path(info_lg["config_path"]).read_text(encoding="utf-8"))
            self.assertEqual(cfg_lg["Implementations"][0]["Type"], "Http")
            self.assertEqual(cfg_lg["Implementations"][0]["Port"], 3012)
            self.assertEqual(cfg_lg["SignServerUrl"], "https://sign.example/api")
            self.assertTrue(inspect_installed_onebot("lagrange", install_dir=lg_dir)["installed"])

            # 3. launch_external_onebot 检查
            popen_mock = MagicMock(return_value=MagicMock(pid=4321))
            ln_res = launch_external_onebot("llbot", install_dir=ll_dir, popen_fn=popen_mock)
            self.assertEqual(ln_res["pid"], 4321)
            popen_mock.assert_called_once()
            with self.assertRaises(FileNotFoundError):
                launch_external_onebot("lagrange", install_dir=base / "missing", popen_fn=popen_mock)

            # 4. sync_onebot_config 与 AppStore 敏感键脱敏
            store = AppStore(base / "data")
            saved = sync_onebot_config(store, port=3011, access_token="TOK_LL", engine="llbot", webui_port=3088)
            self.assertEqual(saved["onebot_http_url"], "http://127.0.0.1:3011")
            self.assertEqual(saved["onebot_local_engine"], "llbot")
            store.record_task_done("10001", "qun_checkin", {"auth_token": "AUTH_SEC", "webui_token": "UI_SEC", "ok": True})
            st = store.get_task_state_today("10001", "qun_checkin")
            self.assertNotIn("auth_token", st)
            self.assertNotIn("webui_token", st)

            # 5. read_external_onebot_config 与 discover_running_onebot 自动发现
            ext_ll = read_external_onebot_config("llbot", install_dir=ll_dir)
            ext_lg = read_external_onebot_config("lagrange", install_dir=lg_dir)
            self.assertEqual(ext_ll["port"], 3011)
            self.assertEqual(ext_ll["access_token"], "TOK_LL")
            self.assertEqual(ext_lg["port"], 3012)
            self.assertEqual(ext_lg["access_token"], "TOK_LG")

            def _fake_probe(u: str, access_token: str = "", **_kw):
                if u == "http://127.0.0.1:3011" and access_token == "TOK_LL":
                    return {"ok": True, "online": True, "url": u, "user_id": "10001", "nickname": "BotLL", "app_name": "LLBot", "error": ""}
                return {"ok": False, "online": False, "url": u, "user_id": "", "nickname": "", "app_name": "", "error": "down"}

            found = discover_running_onebot(onebot_home=base, probe_fn=_fake_probe)
            self.assertIsNotNone(found)
            self.assertEqual(found["source"], "llbot")
            self.assertEqual(found["access_token"], "TOK_LL")

    def test_auto_connect_and_fetch_starts_embedded_and_reuses_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = AppStore(tmp)

            def _start_emb(_p: int, tok: str, uin: str):
                s = LocalOneBotBridgeServer(
                    port=0,
                    access_token=tok,
                    preferred_uin=uin,
                    account_provider=lambda: [{"uin": "10001", "nickname": "EmbedQQ", "port": 4301}],
                    group_list_provider=lambda _u: [{"gc": "910001", "gn": "测试群1"}, {"gc": "910002", "gn": "测试群2"}],
                )
                s.start()
                return s

            res = auto_connect_and_fetch_onebot(
                store=store,
                preferred_uin="10001",
                configured_token="AUTO_TOK",
                default_port=0,
                onebot_home=Path(tmp) / "empty_ob",
                start_embedded_fn=_start_emb,
                save_config=True,
            )
            srv = res["server"]
            self.assertIsNotNone(srv)
            try:
                self.assertTrue(res["ok"])
                self.assertEqual(res["source"], "builtin")
                self.assertEqual(res["user_id"], "10001")
                self.assertEqual(res["nickname"], "EmbedQQ")
                self.assertEqual([g["group_id"] for g in res["groups"]], ["910001", "910002"])
                self.assertEqual(store.load_config()["onebot_http_url"], res["url"])

                # 再次调用时直接复用已运行的 srv，不新建 server
                res2 = auto_connect_and_fetch_onebot(
                    store=store,
                    preferred_uin="10001",
                    existing_server=srv,
                    onebot_home=Path(tmp) / "empty_ob",
                    save_config=False,
                )
                self.assertIsNone(res2["server"])
                self.assertEqual(res2["url"], res["url"])
                self.assertEqual(len(res2["groups"]), 2)
            finally:
                if srv is not None:
                    srv.stop()


class TestOneBotCLIAndGUI(unittest.TestCase):
    def test_cli_onebot_status_and_setup_without_secret_leak(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = AppStore(tmp)
            runner = TaskRunner(store=store)

            buf_st = io.StringIO()
            with (
                patch("qqdaily.cli.probe_onebot_http", return_value={"ok": False, "online": False, "url": "http://127.0.0.1:3000", "error": "连接被拒绝"}),
                contextlib.redirect_stdout(buf_st),
            ):
                code1 = cli_main(["onebot", "status", "--token", "CLI_TOP_SECRET"], runner=runner)
            self.assertEqual(code1, 0)
            self.assertNotIn("CLI_TOP_SECRET", buf_st.getvalue())
            self.assertIn("OneBot v11 状态检测", buf_st.getvalue())

            buf_su = io.StringIO()
            fake_info = {
                "engine": "llbot",
                "install_dir": str(Path(tmp) / "llbot"),
                "start_script": str(Path(tmp) / "llbot" / "start_llbot.bat"),
                "url": "http://127.0.0.1:3009",
                "webui_url": "http://127.0.0.1:3089",
                "has_auth_token": True,
            }
            with (
                patch("qqdaily.cli.setup_llbot", return_value=fake_info) as m_su,
                contextlib.redirect_stdout(buf_su),
            ):
                code2 = cli_main(
                    ["onebot", "setup", "--engine", "llbot", "--port", "3009", "--webui-port", "3089", "--token", "CLI_OB_SEC"],
                    runner=runner,
                )
            self.assertEqual(code2, 0)
            m_su.assert_called_once()
            self.assertNotIn("CLI_OB_SEC", buf_su.getvalue())
            self.assertEqual(store.load_config()["onebot_http_url"], "http://127.0.0.1:3009")

            buf_ft = io.StringIO()
            fake_fetch_res = {
                "ok": True,
                "online": True,
                "source": "builtin",
                "url": "http://127.0.0.1:3009",
                "access_token": "CLI_FETCH_SEC",
                "user_id": "10001",
                "nickname": "FetchTester",
                "groups": [{"group_id": "900001", "group_name": "打卡测试群"}],
                "groups_error": "",
                "server": None,
            }
            with (
                patch("qqdaily.cli.auto_connect_and_fetch_onebot", return_value=fake_fetch_res) as m_ft,
                contextlib.redirect_stdout(buf_ft),
            ):
                code3 = cli_main(["onebot", "fetch", "--uin", "10001"], runner=runner)
            self.assertEqual(code3, 0)
            m_ft.assert_called_once()
            self.assertNotIn("CLI_FETCH_SEC", buf_ft.getvalue())
            self.assertIn("900001", buf_ft.getvalue())
            self.assertIn("打卡测试群", buf_ft.getvalue())

    def test_gui_builtin_onebot_start_probe_sync_and_clean_close(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = AppStore(tmp)
            runner = TaskRunner(store=store)
            root = tk.Tk()
            root.withdraw()
            app = QQDailyApp(root=root, runner=runner)
            root.update_idletasks()

            closed_cleanly = False
            try:
                self.assertTrue(hasattr(app, "onebot_probe_btn"))
                self.assertTrue(hasattr(app, "onebot_mgr_btn"))
                self.assertTrue(hasattr(app, "topbar_onebot_fetch_btn"))
                self.assertTrue(hasattr(app, "onebot_auto_fetch_btn"))
                self.assertTrue(hasattr(app, "onebot_badge_var"))

                actual_port = app._start_builtin_onebot(port=0, access_token="GUI_BRIDGE_SEC")
                self.assertGreater(actual_port, 0)
                self.assertEqual(app.onebot_url_var.get(), f"http://127.0.0.1:{actual_port}")
                self.assertEqual(app.onebot_token_var.get(), "GUI_BRIDGE_SEC")
                self.assertEqual(store.load_config()["onebot_http_url"], f"http://127.0.0.1:{actual_port}")

                with patch("qqdaily.onebot_local.QuickLogin") as m_ql:
                    m_ql.return_value.scan_accounts.return_value = [{"uin": "10001", "nickname": "GuiBot", "port": 4301}]
                    probe = probe_onebot_http(app.onebot_url_var.get(), access_token="GUI_BRIDGE_SEC")
                self.assertTrue(probe["ok"])
                self.assertEqual(probe["app_name"], "QQDailyTool-OneBot")
                self.assertEqual(probe["user_id"], "10001")

                # 一键获取结果应用：自动回填账号、地址与状态徽章，且选群保存同步到 AppStore
                app.account_var.set("")
                app._apply_auto_fetch_result(
                    {
                        "ok": True,
                        "online": True,
                        "source": "builtin",
                        "url": f"http://127.0.0.1:{actual_port}",
                        "access_token": "GUI_BRIDGE_SEC",
                        "user_id": "10001",
                        "nickname": "GuiBot",
                        "groups": [{"group_id": "900001", "group_name": "打卡小群"}],
                        "groups_error": "",
                        "server": None,
                    },
                    open_picker=False,
                )
                self.assertIn("10001", app.onebot_badge_var.get())
                self.assertIn("10001", app.account_var.get())
                app._apply_selected_groups(["900001", "900002"])
                self.assertEqual(app.qun_groups_var.get(), "900001, 900002")
                self.assertEqual(store.load_config()["qun_checkin_groups"], ["900001", "900002"])

                log_content = app.log_text.get("1.0", tk.END)
                self.assertNotIn("GUI_BRIDGE_SEC", log_content)

                app.on_close()
                closed_cleanly = True
                self.assertIsNone(app._local_onebot_server)
            finally:
                if not closed_cleanly:
                    try:
                        app.on_close()
                    except Exception:
                        pass


if __name__ == "__main__":
    unittest.main()
