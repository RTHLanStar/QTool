"""NapCatQQ 本地一键构建/导入、扩展 OneBot API 与 P2 社交任务离线单元测试。"""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from qqdaily.desktop_qq import (
    DesktopQQError,
    delete_napcat_friend,
    fetch_napcat_clientkey,
    fetch_napcat_profile_likes,
    fetch_onebot_friend_list,
    send_napcat_friend_poke,
    send_napcat_group_sign,
    send_onebot_like,
)
from qqdaily.onebot_local import (
    DEFAULT_NAPCAT_WEBUI_PORT,
    discover_running_onebot,
    read_external_onebot_config,
    read_napcat_webui_port,
    setup_napcat,
)
from qqdaily.runner import TaskRunner
from qqdaily.store import AppStore
from qqdaily.tasks.add_friend import delete_bot_friend_napcat
from qqdaily.tasks.base import TaskContext
from qqdaily.tasks.napcat_social import CardLikeTask, FriendFireTask
from qqdaily.tasks.qun_checkin import QunCheckinTask


def _build_fake_napcat_zip_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("NapCat.Shell/NapCatWinBootMain.exe", b"MZ-FAKE-BOOT")
        zf.writestr("NapCat.Shell/napcat.mjs", b"// fake napcat entry")
    return buf.getvalue()


class TestNapCatSetupAndConfig(unittest.TestCase):
    def test_setup_napcat_download_and_config(self):
        zip_bytes = _build_fake_napcat_zip_bytes()
        fake_resp = MagicMock()
        fake_resp.status_code = 200
        fake_resp.headers = {"content-length": str(len(zip_bytes))}
        fake_resp.iter_content = lambda chunk_size=65536: [zip_bytes]
        fake_resp.raise_for_status = lambda: None
        fake_resp.__enter__ = lambda s: s
        fake_resp.__exit__ = lambda s, *a: None

        with tempfile.TemporaryDirectory() as td:
            install_dir = Path(td) / "napcat"
            logs: list[str] = []
            res = setup_napcat(
                install_dir=install_dir,
                port=3011,
                webui_port=6098,
                access_token="SECRET_OB_123",
                webui_token="SECRET_UI_456",
                download_url="https://example.invalid/NapCat.Shell.Windows.Node.zip",
                http_get=lambda *a, **kw: fake_resp,
                log_fn=logs.append,
            )

            self.assertEqual(res["engine"], "napcat")
            self.assertEqual(res["url"], "http://127.0.0.1:3011")
            self.assertEqual(res["webui_url"], "http://127.0.0.1:6098")
            self.assertTrue(Path(res["entry_path"]).exists())
            self.assertTrue(Path(res["start_script"]).exists())

            launcher_raw = Path(res["start_script"]).read_bytes()
            self.assertIn(b"\r\n", launcher_raw)
            self.assertNotIn(b"\r\r\n", launcher_raw)

            ob_cfg = json.loads(Path(res["config_path"]).read_text(encoding="utf-8"))
            self.assertEqual(ob_cfg["network"]["httpServers"][0]["port"], 3011)
            self.assertEqual(ob_cfg["network"]["httpServers"][0]["token"], "SECRET_OB_123")

            ui_cfg = json.loads(Path(res["webui_config_path"]).read_text(encoding="utf-8"))
            self.assertEqual(ui_cfg["port"], 6098)
            self.assertEqual(ui_cfg["token"], "SECRET_UI_456")
            self.assertEqual(read_napcat_webui_port(install_dir), 6098)

            parsed = read_external_onebot_config("napcat", install_dir=install_dir)
            self.assertIsNotNone(parsed)
            self.assertEqual(parsed["url"], "http://127.0.0.1:3011")
            self.assertEqual(parsed["access_token"], "SECRET_OB_123")
            self.assertEqual(parsed["port"], 3011)

    def test_setup_napcat_import_dir(self):
        with tempfile.TemporaryDirectory() as td:
            src_dir = Path(td) / "existing_napcat"
            src_dir.mkdir(parents=True)
            (src_dir / "NapCatWinBootMain.exe").write_bytes(b"MZ-LOCAL")
            (src_dir / "napcat.mjs").write_text("// entry", encoding="utf-8")

            res = setup_napcat(
                port=3000,
                webui_port=DEFAULT_NAPCAT_WEBUI_PORT,
                import_dir=src_dir,
            )
            self.assertEqual(Path(res["install_dir"]), src_dir.resolve())
            self.assertTrue(Path(res["config_path"]).exists())
            self.assertTrue(Path(res["webui_config_path"]).exists())
            self.assertEqual(read_napcat_webui_port(src_dir), DEFAULT_NAPCAT_WEBUI_PORT)

    def test_setup_napcat_patches_nested_per_uin_configs_and_preserves_webui_theme(self):
        with tempfile.TemporaryDirectory() as td:
            root_dir = Path(td) / "napcat_real_layout"
            nested_cfg = root_dir / "napcat" / "config"
            nested_cfg.mkdir(parents=True)
            (root_dir / "napcat.bat").write_text("@echo off\r\n", encoding="utf-8")
            (root_dir / "napcat" / "napcat.mjs").write_text("// napcat", encoding="utf-8")
            (nested_cfg / "onebot11_10001.json").write_text(
                json.dumps({"network": {"httpServers": []}, "musicSignUrl": ""}),
                encoding="utf-8",
            )
            (nested_cfg / "webui.json").write_text(
                json.dumps(
                    {
                        "host": "::",
                        "port": 6099,
                        "token": "KEEP_UI_TOK",
                        "theme": {"fontMode": "system"},
                    }
                ),
                encoding="utf-8",
            )

            res = setup_napcat(
                install_dir=root_dir,
                port=3000,
                webui_port=6099,
                access_token="OB_TOK_999",
            )
            self.assertEqual(Path(res["config_path"]), nested_cfg / "onebot11.json")
            self.assertEqual(Path(res["webui_config_path"]), nested_cfg / "webui.json")
            self.assertEqual(len(res["patched_account_configs"]), 1)

            acct_ob = json.loads((nested_cfg / "onebot11_10001.json").read_text(encoding="utf-8"))
            self.assertEqual(len(acct_ob["network"]["httpServers"]), 1)
            srv = acct_ob["network"]["httpServers"][0]
            self.assertTrue(srv["enable"])
            self.assertEqual(srv["port"], 3000)
            self.assertEqual(srv["token"], "OB_TOK_999")

            ui_cfg = json.loads((nested_cfg / "webui.json").read_text(encoding="utf-8"))
            self.assertEqual(ui_cfg["token"], "KEEP_UI_TOK")
            self.assertEqual(ui_cfg["theme"], {"fontMode": "system"})

            parsed = read_external_onebot_config("napcat", install_dir=root_dir)
            self.assertIsNotNone(parsed)
            self.assertEqual(parsed["url"], "http://127.0.0.1:3000")
            self.assertEqual(parsed["access_token"], "OB_TOK_999")
            self.assertEqual(read_napcat_webui_port(root_dir), 6099)

    def test_discover_running_onebot_prefers_napcat(self):
        def fake_read(engine, install_dir=None):
            return {
                "engine": engine,
                "url": "http://127.0.0.1:3000" if engine == "napcat" else "http://127.0.0.1:3005",
                "access_token": f"TOK_{engine}",
                "port": 3000 if engine == "napcat" else 3005,
            }

        with patch("qqdaily.onebot_local.read_external_onebot_config", side_effect=fake_read):
            found = discover_running_onebot(
                probe_fn=lambda url, access_token="", timeout=2.0: {
                    "ok": True,
                    "user_id": "10001",
                    "nickname": "TestUser",
                }
            )
        self.assertIsNotNone(found)
        self.assertEqual(found["source"], "napcat")
        self.assertEqual(found["url"], "http://127.0.0.1:3000")
        self.assertEqual(found["probe"]["user_id"], "10001")


class TestDesktopQQNapCatAPIs(unittest.TestCase):
    def test_friend_list_likes_poke_sign_delete_helpers(self):
        calls: list[tuple[str, dict]] = []
        like_call_count = 0

        def fake_get(url, headers=None, timeout=None, proxies=None):
            return MagicMock(
                status_code=200,
                json=lambda: {
                    "status": "ok",
                    "retcode": 0,
                    "data": [
                        {"user_id": 200001, "nickname": "Alice", "remark": "A酱"},
                        {"user_id": 200002, "nickname": "Bob", "remark": ""},
                    ],
                },
            )

        def fake_post(url, headers=None, json=None, timeout=None, proxies=None):
            nonlocal like_call_count
            endpoint = url.rsplit("/", 1)[-1]
            calls.append((endpoint, dict(json or {})))
            if endpoint == "friend_poke":
                # Simulate older endpoint missing -> verify fallback to /send_poke
                return MagicMock(status_code=404, json=lambda: {"status": "failed", "retcode": 1404, "msg": "not found"})
            if endpoint == "get_profile_like":
                like_call_count += 1
                key = "voteInfo" if like_call_count == 1 else "favoriteInfo"
                uid_val = 300001 if like_call_count == 1 else 300002
                return MagicMock(
                    status_code=200,
                    json=lambda: {
                        "status": "ok",
                        "retcode": 0,
                        "data": {key: {"userInfos": [{"uid": str(uid_val), "uin": uid_val}]}},
                    },
                )
            return MagicMock(status_code=200, json=lambda: {"status": "ok", "retcode": 0, "data": {}})

        friends = fetch_onebot_friend_list("http://127.0.0.1:3000", http_get=fake_get)
        self.assertEqual(len(friends), 2)
        self.assertEqual(friends[0]["user_id"], "200001")
        self.assertEqual(friends[0]["remark"], "A酱")

        likes_vote = fetch_napcat_profile_likes("http://127.0.0.1:3000", http_post=fake_post)
        self.assertEqual(likes_vote[0]["user_id"], "300001")
        likes_fav = fetch_napcat_profile_likes("http://127.0.0.1:3000", http_post=fake_post)
        self.assertEqual(likes_fav[0]["user_id"], "300002")

        send_onebot_like("http://127.0.0.1:3000", "200001", times=10, http_post=fake_post)
        send_napcat_friend_poke("http://127.0.0.1:3000", "200001", http_post=fake_post)
        send_napcat_group_sign("http://127.0.0.1:3000", "900001", http_post=fake_post)
        delete_napcat_friend("http://127.0.0.1:3000", "2854196310", http_post=fake_post)

        endpoints = [ep for ep, _ in calls]
        self.assertIn("send_like", endpoints)
        self.assertIn("friend_poke", endpoints)
        self.assertIn("send_poke", endpoints)
        self.assertIn("set_group_sign", endpoints)
        self.assertIn("delete_friend", endpoints)

    def test_fetch_napcat_clientkey_and_quicklogin_integration(self):
        from qqdaily.auth import QuickLogin

        fake_get = MagicMock(
            return_value=MagicMock(
                status_code=200,
                json=lambda: {
                    "status": "ok",
                    "retcode": 0,
                    "data": {"user_id": 20002, "nickname": "NapQQ"},
                },
            )
        )
        fake_post = MagicMock(
            return_value=MagicMock(
                status_code=200,
                json=lambda: {"status": "ok", "retcode": 0, "data": {"clientkey": "FAKE_NAPCAT_CLIENTKEY_HEX"}},
            )
        )

        # Rejects mismatched UIN
        with self.assertRaises(DesktopQQError):
            fetch_napcat_clientkey(
                "http://127.0.0.1:3000",
                expected_uin="99999",
                http_get=fake_get,
                http_post=fake_post,
            )

        # Returns clientkey cleanly when UIN matches
        ck = fetch_napcat_clientkey(
            "http://127.0.0.1:3000",
            expected_uin="20002",
            http_get=fake_get,
            http_post=fake_post,
        )
        self.assertEqual(ck, "FAKE_NAPCAT_CLIENTKEY_HEX")

        # QuickLogin uses NapCat clientkey first without probing desktop ports
        ql = QuickLogin(onebot_url="http://127.0.0.1:3000")
        with (
            patch("qqdaily.desktop_qq.fetch_napcat_clientkey", return_value="NAP_CK_123") as m_nc,
            patch.object(ql, "_local_get") as m_lg,
        ):
            got = ql.get_clientkey("20002")
        self.assertEqual(got, "NAP_CK_123")
        m_nc.assert_called_once()
        m_lg.assert_not_called()

        # Falls back to desktop _local_get when NapCat returns error
        ql2 = QuickLogin(onebot_url="http://127.0.0.1:3000")
        ql2.pt_local_token = "PT_TOK"
        fake_resp = MagicMock(cookies={"clientkey": "DESK_CK_456"}, text="")
        with (
            patch("qqdaily.desktop_qq.fetch_napcat_clientkey", side_effect=DesktopQQError("offline")),
            patch.object(ql2, "_local_get", return_value=fake_resp) as m_lg2,
        ):
            got2 = ql2.get_clientkey("10001")
        self.assertEqual(got2, "DESK_CK_456")
        m_lg2.assert_called()


class TestNapCatTasks(unittest.TestCase):
    def _ctx(
        self,
        *,
        store: AppStore,
        cookies: list[dict] | None = None,
        dry_run: bool = False,
        force: bool = False,
        overrides: dict | None = None,
    ):
        return TaskContext(
            uin="10001",
            cookies=cookies if cookies is not None else [],
            config=store.load_config(),
            store=store,
            dry_run=dry_run,
            force=force,
            log_fn=lambda _m: None,
            overrides=overrides or {},
        )

    def test_card_like_auto_reply_and_whitelist(self):
        with tempfile.TemporaryDirectory() as td:
            store = AppStore(td)
            liked_calls: list[tuple[str, int]] = []

            def fake_like(url, uid, *, times=10, access_token=""):
                liked_calls.append((uid, times))
                return {"retcode": 0}

            task = CardLikeTask(
                like_sender=fake_like,
                profile_likes_fetcher=lambda *a, **kw: [{"user_id": "200001"}, {"user_id": "10001"}],
                sleep_fn=lambda _s: None,
            )
            res = task.run(
                self._ctx(
                    store=store,
                    overrides={
                        "onebot_http_url": "http://127.0.0.1:3000",
                        "card_like_targets": ["200001", "200002"],
                        "card_like_times": 10,
                    },
                )
            )
            self.assertEqual(res.status, "success")
            # self uin 10001 excluded, 200001 deduplicated
            self.assertEqual(liked_calls, [("200001", 10), ("200002", 10)])

            # Idempotent on same day
            res2 = task.run(
                self._ctx(
                    store=store,
                    overrides={
                        "onebot_http_url": "http://127.0.0.1:3000",
                        "card_like_targets": ["200001", "200002"],
                    },
                )
            )
            self.assertEqual(res2.status, "skipped")

    def test_friend_fire_whitelist_and_modes(self):
        with tempfile.TemporaryDirectory() as td:
            store = AppStore(td)
            pokes: list[str] = []
            msgs: list[tuple[str, str]] = []

            task = FriendFireTask(
                poke_sender=lambda url, uid, access_token="": pokes.append(uid) or {"retcode": 0},
                msg_sender=lambda url, uid, msg, access_token="": msgs.append((uid, msg)) or {"retcode": 0},
                sleep_fn=lambda _s: None,
            )

            # Empty whitelist must safely skip
            r_empty = task.run(self._ctx(store=store, overrides={"onebot_http_url": "http://127.0.0.1:3000"}))
            self.assertEqual(r_empty.status, "skipped")

            # Both poke + private message on whitelist only
            r_both = task.run(
                self._ctx(
                    store=store,
                    overrides={
                        "onebot_http_url": "http://127.0.0.1:3000",
                        "friend_fire_targets": ["200001", "10001"],
                        "friend_fire_mode": "both",
                        "friend_fire_message": "续火啦 {date}",
                    },
                )
            )
            self.assertEqual(r_both.status, "success")
            self.assertEqual(pokes, ["200001"])
            self.assertEqual(len(msgs), 1)
            self.assertNotIn("{date}", msgs[0][1])

    def test_qun_checkin_prefers_napcat_sign_then_falls_back_to_msg(self):
        with tempfile.TemporaryDirectory() as td:
            store = AppStore(td)
            sign_calls: list[str] = []

            qun_cookies = [
                {"name": "skey", "value": "@QUN_SKEY", "domain": ".qq.com"},
                {"name": "p_skey", "value": "QUN_PSKEY", "domain": ".qun.qq.com"},
            ]
            fake_groups = {
                "ok": True,
                "total": 1,
                "create_count": 0,
                "manage_count": 0,
                "join_count": 1,
                "groups": [{"gc": "900001", "gn": "测试群A", "role": "join"}],
            }
            fake_ok_post = MagicMock(
                return_value=MagicMock(status_code=200, json=lambda: {"status": "ok", "retcode": 0, "data": {"message_id": 12}})
            )

            # 1. qun_checkin_napcat_sign=True -> executes BOTH native set_group_sign AND send_group_msg
            t_both = QunCheckinTask(
                sleep_fn=lambda _s: None,
                napcat_sign_sender=lambda url, gid, access_token="": sign_calls.append(gid) or {"retcode": 0},
                http_post=fake_ok_post,
            )
            with patch("qqdaily.tasks.qun_checkin.fetch_group_list", return_value=fake_groups):
                r1 = t_both.run(
                    self._ctx(
                        store=store,
                        cookies=qun_cookies,
                        overrides={
                            "qun_checkin_groups": ["900001"],
                            "qun_checkin_message": "赞我",
                            "onebot_http_url": "http://127.0.0.1:3000",
                            "qun_checkin_napcat_sign": True,
                        },
                    )
                )
            self.assertEqual(r1.status, "success")
            self.assertEqual(sign_calls, ["900001"])
            self.assertTrue(fake_ok_post.called)
            self.assertEqual(r1.details["sign_ok_count"], 1)
            self.assertEqual(r1.details["msg_ok_count"], 1)
            self.assertIn("原生打卡", r1.message)
            self.assertIn("赞我", r1.message)

            # 2. Native set_group_sign fails -> still sends send_group_msg cleanly
            fake_post2 = MagicMock(
                return_value=MagicMock(status_code=200, json=lambda: {"status": "ok", "retcode": 0, "data": {"message_id": 13}})
            )
            t_fallback = QunCheckinTask(
                sleep_fn=lambda _s: None,
                napcat_sign_sender=MagicMock(side_effect=DesktopQQError("unsupported")),
                http_post=fake_post2,
            )
            with patch("qqdaily.tasks.qun_checkin.fetch_group_list", return_value=fake_groups):
                r2 = t_fallback.run(
                    self._ctx(
                        store=store,
                        cookies=qun_cookies,
                        force=True,
                        overrides={
                            "qun_checkin_groups": ["900001"],
                            "qun_checkin_message": "群打卡 {date}",
                            "onebot_http_url": "http://127.0.0.1:3000",
                            "qun_checkin_napcat_sign": True,
                        },
                    )
                )
            self.assertEqual(r2.status, "success")
            self.assertTrue(fake_post2.called)
            self.assertEqual(r2.details["sign_ok_count"], 0)
            self.assertEqual(r2.details["msg_ok_count"], 1)

            # 3. qun_checkin_napcat_sign=False -> skips set_group_sign, only sends message
            sign_calls3: list[str] = []
            fake_post3 = MagicMock(
                return_value=MagicMock(status_code=200, json=lambda: {"status": "ok", "retcode": 0, "data": {"message_id": 14}})
            )
            t_msg_only = QunCheckinTask(
                sleep_fn=lambda _s: None,
                napcat_sign_sender=lambda url, gid, access_token="": sign_calls3.append(gid) or {"retcode": 0},
                http_post=fake_post3,
            )
            with patch("qqdaily.tasks.qun_checkin.fetch_group_list", return_value=fake_groups):
                r3 = t_msg_only.run(
                    self._ctx(
                        store=store,
                        cookies=qun_cookies,
                        force=True,
                        overrides={
                            "qun_checkin_groups": ["900001"],
                            "qun_checkin_message": "只发消息",
                            "onebot_http_url": "http://127.0.0.1:3000",
                            "qun_checkin_napcat_sign": False,
                        },
                    )
                )
            self.assertEqual(r3.status, "success")
            self.assertEqual(sign_calls3, [])
            self.assertTrue(fake_post3.called)
            self.assertEqual(r3.details["sign_ok_count"], 0)
            self.assertEqual(r3.details["msg_ok_count"], 1)

    def test_qun_checkin_unlimited_and_batches_over_ten(self):
        with tempfile.TemporaryDirectory() as td:
            store = AppStore(td)
            sleeps: list[float] = []
            sign_calls: list[str] = []
            msg_calls: list[str] = []
            group_ids = [str(910001 + i) for i in range(23)]
            qun_cookies = [
                {"name": "skey", "value": "@QUN_SKEY", "domain": ".qq.com"},
                {"name": "p_skey", "value": "QUN_PSKEY", "domain": ".qun.qq.com"},
            ]
            fake_groups = {
                "ok": True,
                "total": len(group_ids),
                "create_count": 0,
                "manage_count": 0,
                "join_count": len(group_ids),
                "groups": [{"gc": gid, "gn": f"测试群{gid}", "role": "join"} for gid in group_ids],
            }

            def fake_post(url, **kw):
                msg_calls.append(str((kw.get("json") or {}).get("group_id") or ""))
                return MagicMock(status_code=200, json=lambda: {"status": "ok", "retcode": 0, "data": {"message_id": 1}})

            task = QunCheckinTask(
                sleep_fn=sleeps.append,
                napcat_sign_sender=lambda url, gid, access_token="": sign_calls.append(gid) or {"retcode": 0},
                http_post=fake_post,
            )
            with patch("qqdaily.tasks.qun_checkin.fetch_group_list", return_value=fake_groups):
                res = task.run(
                    self._ctx(
                        store=store,
                        cookies=qun_cookies,
                        overrides={
                            "qun_checkin_groups": group_ids,
                            "qun_checkin_message": "分批打卡",
                            "onebot_http_url": "http://127.0.0.1:3000",
                            "qun_checkin_napcat_sign": True,
                        },
                    )
                )

            self.assertEqual(res.status, "success")
            self.assertEqual(res.details["checked_count"], 23)
            self.assertEqual(res.details["sign_ok_count"], 23)
            self.assertEqual(res.details["msg_ok_count"], 23)
            self.assertEqual(res.details["batch_size"], 10)
            self.assertEqual(res.details["total_batches"], 3)
            self.assertEqual(len(sign_calls), 23)
            self.assertEqual(len(msg_calls), 23)
            self.assertIn("分 3 批防风控", res.message)

            inter_batch = [s for s in sleeps if s >= 18.0]
            intra_batch = [s for s in sleeps if s < 18.0]
            self.assertEqual(len(inter_batch), 2)
            # 3 batches: 9 + 9 + 2 = 20 intra-batch delays
            self.assertEqual(len(intra_batch), 20)

    def test_qun_checkin_onebot_uses_fast_group_list_without_quicklogin(self):
        with tempfile.TemporaryDirectory() as td:
            store = AppStore(td)
            fake_ql = MagicMock()
            fake_post = MagicMock(
                return_value=MagicMock(status_code=200, json=lambda: {"status": "ok", "retcode": 0, "data": {"message_id": 22}})
            )
            task = QunCheckinTask(
                quick_login_cls=fake_ql,
                sleep_fn=lambda _s: None,
                napcat_sign_sender=lambda url, gid, access_token="": {"retcode": 0},
                http_post=fake_post,
            )
            with patch(
                "qqdaily.tasks.qun_checkin.fetch_onebot_group_list",
                return_value=[{"group_id": "900001", "group_name": "NapCat测试群"}],
            ) as m_ob_groups:
                res = task.run(
                    self._ctx(
                        store=store,
                        cookies=[],
                        overrides={
                            "qun_checkin_groups": ["900001"],
                            "qun_checkin_message": "打卡",
                            "onebot_http_url": "http://127.0.0.1:3000",
                        },
                    )
                )
            self.assertEqual(res.status, "success")
            m_ob_groups.assert_called_once()
            fake_ql.assert_not_called()

    def test_add_friend_napcat_delete_dual_safety_guard(self):
        with tempfile.TemporaryDirectory() as td:
            store = AppStore(td)
            ctx = self._ctx(store=store)
            called: list[str] = []

            # Refuses non-official UIN even if in newly_added_bots
            with self.assertRaises(ValueError):
                delete_bot_friend_napcat(
                    ctx,
                    "123456789",
                    newly_added_bots={"123456789"},
                    onebot_url="http://127.0.0.1:3000",
                    napcat_deleter=lambda url, uid, access_token="": called.append(uid) or {"retcode": 0},
                )
            self.assertEqual(called, [])

            # Refuses official bot NOT in newly_added_bots
            with self.assertRaises(ValueError):
                delete_bot_friend_napcat(
                    ctx,
                    "2854196310",
                    newly_added_bots=set(),
                    onebot_url="http://127.0.0.1:3000",
                    napcat_deleter=lambda url, uid, access_token="": called.append(uid) or {"retcode": 0},
                )
            self.assertEqual(called, [])

            # Succeeds ONLY when BOTH official bot AND in newly_added_bots
            res_ok = delete_bot_friend_napcat(
                ctx,
                "2854196310",
                newly_added_bots={"2854196310"},
                onebot_url="http://127.0.0.1:3000",
                napcat_deleter=lambda url, uid, access_token="": called.append(uid) or {"retcode": 0},
            )
            self.assertEqual(res_ok["status"], "deleted")
            self.assertEqual(res_ok["channel"], "napcat")
            self.assertEqual(called, ["2854196310"])


@unittest.skipUnless(os.environ.get("DISPLAY") or os.name == "nt", "Requires display environment")
class TestGuiNapCatControls(unittest.TestCase):
    def test_gui_tab2_has_napcat_social_vars(self):
        import tkinter as tk
        from qqdaily.gui import QQDailyApp

        with tempfile.TemporaryDirectory() as td:
            store = AppStore(td)
            cfg = store.load_config()
            cfg["onebot_auto_embed"] = False
            store.save_config(cfg)

            root = tk.Tk()
            root.withdraw()
            app = QQDailyApp(root, runner=TaskRunner(store=store))
            try:
                self.assertTrue(app.qun_napcat_sign_var.get())
                self.assertTrue(app.card_like_auto_reply_var.get())
                self.assertEqual(app.card_like_times_var.get(), 10)
                self.assertTrue(bool(app.friend_fire_mode_var.get()))
                self.assertIn("card_like", app.task_vars)
                self.assertIn("friend_fire", app.task_vars)
            finally:
                app.on_close()

    def test_gui_group_picker_batch_operations_and_max_groups_cap(self):
        import tkinter as tk
        from qqdaily.gui import QQDailyApp
        from qqdaily.tasks.qun_checkin import resolve_max_groups

        self.assertIsNone(resolve_max_groups({}))
        self.assertIsNone(resolve_max_groups({"qun_checkin_max_count": 0}))
        self.assertEqual(resolve_max_groups({"qun_checkin_max_count": 20}), 20)
        self.assertEqual(resolve_max_groups({"qun_checkin_max_count": 120}), 120)

        with tempfile.TemporaryDirectory() as td:
            store = AppStore(td)
            cfg = store.load_config()
            cfg["onebot_auto_embed"] = False
            store.save_config(cfg)

            root = tk.Tk()
            root.withdraw()
            app = QQDailyApp(root, runner=TaskRunner(store=store))
            try:
                dlg = app._show_group_picker_dialog(
                    [
                        {"group_id": "900001", "group_name": "QQ互赞小群"},
                        {"group_id": "900002", "group_name": "每日打卡群"},
                        {"group_id": "900003", "group_name": "公司工作群"},
                        {"group_id": "900004", "group_name": "互赞福利二群"},
                    ]
                )
                actions = dlg._picker_actions

                # Multi-keyword OR filter + select_visible selects only matching groups
                actions["search_var"].set("互赞 打卡")
                actions["select_visible"]()
                selected_after_filter = [gid for gid, _, v, _ in actions["item_vars"] if v.get()]
                self.assertEqual(selected_after_filter, ["900001", "900002", "900004"])
                self.assertIn("已选 3 / 共 4 个群", actions["count_var"].get())

                # Invert visible deselects the 3 visible groups while keeping hidden unchecked
                actions["invert_visible"]()
                self.assertEqual([gid for gid, _, v, _ in actions["item_vars"] if v.get()], [])

                # Select visible again, then invert on single-token filter and clear_all
                actions["select_visible"]()
                actions["search_var"].set("900002")
                actions["unselect_visible"]()
                self.assertEqual([gid for gid, _, v, _ in actions["item_vars"] if v.get()], ["900001", "900004"])

                # Confirm persists picked IDs to UI var & store
                actions["confirm"]()
                self.assertEqual(app.qun_groups_var.get(), "900001, 900004")
                self.assertEqual(store.load_config()["qun_checkin_groups"], ["900001", "900004"])
            finally:
                app.on_close()

    def test_gui_napcat_account_selectable_alongside_desktop_and_survives_scan(self):
        import tkinter as tk
        from qqdaily.gui import QQDailyApp

        with tempfile.TemporaryDirectory() as td:
            store = AppStore(td)
            cfg = store.load_config()
            cfg["onebot_auto_embed"] = False
            store.save_config(cfg)

            root = tk.Tk()
            root.withdraw()
            app = QQDailyApp(root, runner=TaskRunner(store=store))
            try:
                # 1. Desktop QQ already scanned with account 10001
                app._ui_queue.put(("accounts", ([{"uin": "10001", "nickname": "DeskQQ"}], None)))
                app._poll_queue()
                self.assertEqual(app._current_uin(), "10001")

                # 2. User connects NapCat logged in with a different QQ 20002 -> added & auto-selected
                app._apply_auto_fetch_result(
                    {
                        "ok": True,
                        "online": True,
                        "source": "napcat",
                        "url": "http://127.0.0.1:3000",
                        "access_token": "",
                        "user_id": "20002",
                        "nickname": "NapQQ",
                        "groups": [],
                        "groups_error": "",
                        "server": None,
                    },
                    open_picker=False,
                )
                vals = list(app.account_combo["values"])
                self.assertTrue(any("10001" in v for v in vals))
                self.assertTrue(any("20002" in v and "NapCat" in v for v in vals))
                self.assertEqual(app._current_uin(), "20002")

                # 3. Switching back to 10001 and to 20002 via dropdown works cleanly
                desk_label = next(v for v in vals if "10001" in v)
                nap_label = next(v for v in vals if "20002" in v)
                app.account_var.set(desk_label)
                self.assertEqual(app._current_uin(), "10001")
                app.account_var.set(nap_label)
                self.assertEqual(app._current_uin(), "20002")

                # 4. Re-scanning desktop QQ without OneBot does NOT erase NapCat account 20002
                app._ui_queue.put(("accounts", ([{"uin": "10001", "nickname": "DeskQQ"}], None)))
                app._poll_queue()
                vals_after = list(app.account_combo["values"])
                self.assertTrue(any("20002" in v for v in vals_after))
                self.assertEqual(app._current_uin(), "20002")
            finally:
                app.on_close()


if __name__ == "__main__":
    unittest.main()
