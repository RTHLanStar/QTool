"""QQDailyTool 离线单元测试与 GUI 离屏冒烟测试。"""

from __future__ import annotations

import json
import tempfile
import threading
import tkinter as tk
import unittest
from datetime import datetime
from unittest.mock import MagicMock, patch

from qqdaily import auth
from qqdaily.browser import CDPConnection, CDPError, EdgeCDPClient, find_free_port
from qqdaily.cli import main as cli_main
from qqdaily.gui import QQDailyApp
from qqdaily.runner import TaskRunner
from qqdaily.store import AppStore
from qqdaily.tasks import (
    TaskContext,
    TaskResult,
    get_task,
    list_tasks,
    parse_qzone_callback,
)
from qqdaily.tasks.qzone_checkin import QzoneCheckinTask
from qqdaily.tasks.qzone_like import QzoneLikeTask
from qqdaily.tasks.qzone_publish import QzonePublishTask, delete_post, resolve_visibility


class TestAuthHelpers(unittest.TestCase):
    def test_g_tk_uses_standard_5381_seed(self):
        # 5381 + ((5381 << 5) + 5381 + ord('a')) ... manual check for 'a'
        expected_a = (5381 + (5381 << 5) + ord("a")) & 0x7FFFFFFF
        self.assertEqual(auth.g_tk("a"), expected_a)
        self.assertEqual(auth.g_tk(""), 5381)
        self.assertEqual(auth.g_tk("a", seed=0), ord("a"))

    def test_get_cookie_value_prefers_matching_domain(self):
        cookies = [
            {"name": "p_skey", "value": "vip_val", "domain": ".vip.qq.com"},
            {"name": "p_skey", "value": "root_val", "domain": ".qq.com"},
            {"name": "p_skey", "value": "qzone_val", "domain": ".qzone.qq.com"},
            {"name": "skey", "value": "skey_val", "domain": ".qq.com"},
        ]
        self.assertEqual(auth.get_cookie_value(cookies, "p_skey", "qzone.qq.com"), "qzone_val")
        self.assertEqual(auth.get_cookie_value(cookies, "p_skey", "vip.qq.com"), "vip_val")
        self.assertEqual(auth.get_cookie_value(cookies, "p_skey", "graph.qq.com"), "")

    def test_cookie_header_dedupes_and_prioritizes_target_domain(self):
        cookies = [
            {"name": "p_skey", "value": "vip_val", "domain": ".vip.qq.com"},
            {"name": "p_skey", "value": "qzone_val", "domain": ".qzone.qq.com"},
            {"name": "p_skey", "value": "root_val", "domain": ".qq.com"},
            {"name": "uin", "value": "o12345", "domain": ".qq.com"},
        ]
        header = auth.cookie_header(cookies, "qzone.qq.com")
        self.assertIn("uin=o12345", header)
        self.assertIn("p_skey=qzone_val", header)
        self.assertNotIn("vip_val", header)
        self.assertNotIn("root_val", header)

    def test_local_get_bypasses_proxy_and_sets_host(self):
        ql = auth.QuickLogin()
        with patch.object(ql.session, "get") as mock_get:
            ql._local_get(4301, "/pt_get_uins", {"r": "0.1"}, "tok", timeout=2.0)
        mock_get.assert_called_once()
        args, kwargs = mock_get.call_args
        self.assertEqual(args[0], "https://127.0.0.1:4301/pt_get_uins")
        self.assertEqual(kwargs["headers"]["Host"], "localhost.ptlogin2.qq.com:4301")
        self.assertEqual(kwargs["proxies"], {"http": None, "https": None})
        self.assertFalse(kwargs["verify"])


class TestAppStore(unittest.TestCase):
    def test_defaults_and_idempotent_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = AppStore(tmp)
            cfg = store.load_config()
            self.assertEqual(cfg["publish_visibility"], "private")

            cfg["selected_uin"] = "10001"
            store.save_config(cfg)
            self.assertEqual(store.load_config()["selected_uin"], "10001")

            self.assertFalse(store.has_checked_in_today("10001"))
            store.record_checkin("10001", 8, 15)
            self.assertTrue(store.has_checked_in_today("10001"))

            self.assertFalse(store.has_published_today("10001"))
            store.record_publish("10001", "tid_1", "hello", "private")
            self.assertTrue(store.has_published_today("10001"))
            self.assertEqual(store.get_last_publish("10001")["tid"], "tid_1")
            self.assertTrue(store.mark_publish_deleted("10001", "tid_1"))
            self.assertFalse(store.has_published_today("10001"))

            store.record_likes("10001", ["k1", "k2", "k1"])
            self.assertEqual(store.get_liked_keys_today("10001"), {"k1", "k2"})

            now = datetime(2026, 12, 3, 9, 5)
            self.assertTrue(store.should_run_schedule("10001", "09:00", now=now))
            store.mark_schedule_run("10001", "2026-12-03")
            self.assertFalse(store.should_run_schedule("10001", "09:00", now=now))

            for i in range(60):
                store.append_history({"uin": "10001", "i": i}, limit=50)
            self.assertEqual(len(store.get_history(limit=100)), 50)


class _FakeWS:
    def __init__(self, incoming: list[dict]):
        self._incoming = [json.dumps(m) for m in incoming]
        self.sent: list[dict] = []
        self._timeout = 30.0

    def settimeout(self, t: float) -> None:
        self._timeout = t

    def gettimeout(self) -> float:
        return self._timeout

    def send(self, raw: str) -> None:
        self.sent.append(json.loads(raw))

    def recv(self) -> str:
        if not self._incoming:
            raise TimeoutError("empty")
        return self._incoming.pop(0)

    def close(self) -> None:
        pass


class TestBrowserCDP(unittest.TestCase):
    def test_find_free_port(self):
        port = find_free_port()
        self.assertIsInstance(port, int)
        self.assertGreater(port, 0)

    def test_cdp_connection_buffers_events_and_raises_errors(self):
        ws = _FakeWS(
            [
                {"method": "Network.requestWillBeSent", "params": {"requestId": "r1"}},
                {"id": 1, "result": {"ok": True}},
                {"id": 2, "error": {"code": -32000, "message": "boom"}},
            ]
        )
        conn = CDPConnection(ws)
        res = conn.send("Page.enable")
        self.assertEqual(res, {"ok": True})
        self.assertEqual(len(conn.events), 1)
        self.assertEqual(conn.events[0]["method"], "Network.requestWillBeSent")

        with self.assertRaises(CDPError):
            conn.send("Runtime.evaluate", {"expression": "1+1"})

    def test_navigate_accepts_interactive_ready_state(self):
        client = EdgeCDPClient()
        client._conn = MagicMock()
        with (
            patch.object(client, "send") as mock_send,
            patch.object(client, "eval_js", return_value=True) as mock_eval,
            patch.object(client, "drain_events") as mock_drain,
        ):
            client.navigate("https://user.qzone.qq.com/12345", settle_seconds=0.0)
        mock_send.assert_called_once_with(
            "Page.navigate", {"url": "https://user.qzone.qq.com/12345"}
        )
        self.assertIn("interactive", mock_eval.call_args.args[0])
        mock_drain.assert_called()


class TestQzoneTasks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = AppStore(self.tmp.name)
        self.cookies = [
            {"name": "uin", "value": "o12345", "domain": ".qq.com"},
            {"name": "skey", "value": "@abc", "domain": ".qq.com"},
            {"name": "p_skey", "value": "qzone_pskey", "domain": ".qzone.qq.com"},
        ]

    def tearDown(self):
        self.tmp.cleanup()

    def _ctx(self, **kwargs) -> TaskContext:
        return TaskContext(
            uin="12345",
            cookies=self.cookies,
            store=self.store,
            config=self.store.load_config(),
            log_fn=lambda _m: None,
            **kwargs,
        )

    def test_parse_qzone_callback_variants(self):
        self.assertEqual(parse_qzone_callback('{"code":0,"tid":"abc"}')["tid"], "abc")
        self.assertEqual(
            parse_qzone_callback(
                '<script>frameElement.callback({"code":0,"message":"succ"});</script>'
            )["message"],
            "succ",
        )
        self.assertEqual(
            parse_qzone_callback('_Callback({"code":-3000,"msg":"no login"});')["code"],
            -3000,
        )

    def test_checkin_success_and_idempotent_skip(self):
        task = QzoneCheckinTask()
        fake_resp = MagicMock(status_code=200)
        fake_resp.json.return_value = {
            "ret": 0,
            "data": [{"Ret": 0, "Rank": {"UserRank": 8, "UserRankInFrds": 3}}],
        }
        with patch("qqdaily.tasks.qzone_checkin.requests.post", return_value=fake_resp) as post:
            res1 = task.run(self._ctx())
            self.assertEqual(res1.status, "success")
            self.assertEqual(res1.details["user_rank"], 8)
            post.assert_called_once()

        res2 = task.run(self._ctx())
        self.assertEqual(res2.status, "skipped")

    def test_publish_visibility_mapping_http_and_fallback(self):
        self.assertEqual(resolve_visibility(None), ("private", 64, "仅自己可见"))
        self.assertEqual(resolve_visibility("friends"), ("friends", 4, "QQ好友可见"))
        self.assertEqual(resolve_visibility("public"), ("public", 1, "所有人可见"))

        task = QzonePublishTask()
        fake_resp = MagicMock(
            status_code=200,
            text='<script>frameElement.callback({"code":0,"tid":"tid_999"});</script>',
        )
        with patch("qqdaily.tasks.qzone_publish.requests.post", return_value=fake_resp) as post:
            res = task.run(self._ctx(overrides={"text": "测试文本"}))
            self.assertEqual(res.status, "success")
            self.assertEqual(res.details["tid"], "tid_999")
            self.assertEqual(res.details["visibility"], "private")
            self.assertEqual(post.call_args.kwargs["data"]["ugc_right"], "64")

        # HTTP delete test
        del_resp = MagicMock(
            status_code=200,
            text='<script>frameElement.callback({"code":0});</script>',
        )
        with patch("qqdaily.tasks.qzone_publish.requests.post", return_value=del_resp):
            del_res = delete_post(self._ctx())
            self.assertEqual(del_res.status, "success")
            self.assertFalse(self.store.has_published_today("12345"))

    def test_like_filters_already_liked_and_succeeds(self):
        fake_browser = MagicMock()
        feeds = [
            {
                "feed_id": "fct_1",
                "fid": "fid1",
                "abstime": "1700000001",
                "appid": "311",
                "typeid": "0",
                "is_like": "1",
                "unikey": "http://u/1",
                "curkey": "http://u/1",
                "snippet": "already liked",
            },
            {
                "feed_id": "fct_2",
                "fid": "fid2",
                "abstime": "1700000002",
                "appid": "311",
                "typeid": "0",
                "is_like": "0",
                "unikey": "http://u/2",
                "curkey": "http://u/2",
                "snippet": "target post",
            },
        ]
        fake_browser.eval_js.return_value = json.dumps(feeds)

        task = QzoneLikeTask()
        like_resp = MagicMock(
            status_code=200,
            text='frameElement.callback({"code":0,"message":"succ"});',
        )
        ctx = self._ctx(browser_factory=lambda **_kw: fake_browser)
        with patch("qqdaily.tasks.qzone_like.requests.post", return_value=like_resp):
            res = task.run(ctx)

        self.assertEqual(res.status, "success")
        self.assertEqual(res.details["unikeys"], ["http://u/2"])
        self.assertEqual(self.store.get_liked_keys_today("12345"), {"http://u/2"})


class TestRunnerCLIAndGUI(unittest.TestCase):
    def test_runner_isolates_failure_and_closes_browser(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = AppStore(tmp)
            fake_browser = MagicMock()

            class FakeQuickLogin:
                def scan_accounts(self):
                    return [{"uin": "12345", "nickname": "Tester", "port": 4301}]

                def login(self, _uin, _site):
                    return [{"name": "p_skey", "value": "abc", "domain": ".qzone.qq.com"}]

            runner = TaskRunner(
                store=store,
                quick_login_cls=FakeQuickLogin,
                browser_cls=lambda **_kw: fake_browser,
            )

            failing = get_task("checkin")
            with patch.object(failing, "run", side_effect=RuntimeError("boom")):
                results = runner.run_tasks(
                    "12345",
                    ["checkin", "miniapp"],
                    dry_run=False,
                    cookies=[{"name": "p_skey", "value": "abc", "domain": ".qzone.qq.com"}],
                )
            self.assertEqual([r.status for r in results], ["failed", "not_implemented"])

            # Verify browser lazy close when created
            fake_browser.eval_js.return_value = "[]"
            runner.run_tasks(
                "12345",
                ["like"],
                cookies=[{"name": "p_skey", "value": "abc", "domain": ".qzone.qq.com"}],
            )
            fake_browser.close.assert_called_once()

            # Verify cancel stops subsequent tasks
            ev = threading.Event()
            ev.set()
            cancelled = runner.run_tasks(
                "12345",
                ["checkin", "publish"],
                dry_run=True,
                cancel_event=ev,
            )
            self.assertTrue(all(r.status == "skipped" for r in cancelled))

    def test_cli_dry_run_and_placeholders(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = AppStore(tmp)
            runner = TaskRunner(store=store)
            code = cli_main(
                ["run", "--uin", "12345", "--tasks", "checkin,publish", "--dry-run"],
                runner=runner,
            )
            self.assertEqual(code, 0)
            self.assertEqual(len(list_tasks()), 19)
            self.assertEqual(len(list_tasks(implemented_only=True)), 18)

    def test_gui_offscreen_smoke(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = AppStore(tmp)
            runner = TaskRunner(store=store)
            root = tk.Tk()
            root.withdraw()
            app = QQDailyApp(root=root, runner=runner)
            root.update_idletasks()
            self.assertEqual(len(app.task_vars), 19)
            self.assertIn("仅自己可见", app.visibility_var.get())
            self.assertEqual(len(app.config_notebook.tabs()), 3)
            for p2_key in ("card_like", "friend_fire"):
                self.assertIn("[P2]", app.task_status_vars[p2_key].get())
            for restricted_key in ("miniapp",):
                self.assertFalse(app.task_vars[restricted_key].get())
                self.assertIn("受限", app.task_status_vars[restricted_key].get())
            app.switch_view("settings")
            app.switch_view("logs")
            app._set_category("vip")
            app._set_category("all")
            app.switch_view("tasks")
            app.on_close()


if __name__ == "__main__":
    unittest.main()
