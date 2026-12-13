"""Phase 1 与 Phase 2A 全量离线单元测试（零真实网络、隔离临时目录）。"""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import threading
import tkinter as tk
import unittest
from unittest.mock import MagicMock, patch

import requests

from qqdaily import auth, sites
from qqdaily.cli import main as cli_main
from qqdaily.desktop_qq import (
    DesktopQQError,
    DesktopQQUnavailableError,
    WindowsQQAutomator,
    sanitize_onebot_error,
    send_onebot_group_msg,
)
from qqdaily.gui import QQDailyApp
from qqdaily.runner import TaskRunner, _task_requires_qzone_login
from qqdaily.store import AppStore, DEFAULT_CONFIG
from qqdaily.tasks.add_friend import (
    AddFriendTask,
    FriendRiskControlError,
    OFFICIAL_QQ_BOTS,
    check_friend_auth,
    delete_bot_friend_http,
    is_official_bot_uin,
    normalize_whitelist,
    resolve_daily_limit,
    select_official_bot_candidates,
    send_friend_request,
)
from qqdaily.tasks.base import TaskContext
from qqdaily.tasks.big_vip import BigVipClient, BigVipTask
from qqdaily.tasks.bodian import (
    BodianAuthClient,
    BodianTask,
    compute_bodian_sign,
    generate_device_id,
    save_bodian_credentials,
)
from qqdaily.tasks.pet_qzone import PetTask, QboxClient, QzoneFlowerClient
from qqdaily.tasks.qq_level import (
    TiDailySignTask,
    _daily_attendance_signin_browser,
    parse_qq_level_html,
)
from qqdaily.tasks.qq_music import QQMusicClient, QQMusicTask
from qqdaily.tasks.qun_checkin import QunCheckinTask
from qqdaily.tasks.qzone_browse import QzoneBrowseTask
from qqdaily.tasks.qzone_visit import QzoneVisitTask
from qqdaily.tasks.vip_diamond import (
    TencentVideoTask,
    VipSignTask,
    YellowDiamondTask,
    _sanitize_error as vip_sanitize_error,
)
from qqdaily.tasks.welfare import WelfareClient, WelfareTask, _try_mobile_cdp_signin


class TestSitesAndAuthP1(unittest.TestCase):
    def test_sites_ti_updated_params(self):
        ti = sites.get_site("ti")
        self.assertEqual(ti["pt_aid"], "809041606")
        self.assertEqual(ti["daid"], "338")
        self.assertEqual(ti["cookie_domain"], "ti.qq.com")
        self.assertTrue(ti["u1"].startswith("https://ti.qq.com/qqlevel/index"))

    def test_quick_login_jump_pt_3rd_aid_default_custom_and_whitespace(self):
        ql = auth.QuickLogin()
        ql.pt_local_token = "tok_local"
        ok_resp = MagicMock(text="ptui_qlogin_CB('0', 'https://ssl.ptlogin2.qq.com/check_sig?x=1', '');")

        with patch.object(ql.session, "get", return_value=ok_resp) as mget:
            ql.jump("10001", "ck123", "graph")
            self.assertEqual(mget.call_args.kwargs["params"]["pt_3rd_aid"], "0")

            ql.jump("10001", "ck123", "graph", pt_3rd_aid="100497308")
            self.assertEqual(mget.call_args.kwargs["params"]["pt_3rd_aid"], "100497308")

            ql.jump("10001", "ck123", "graph", pt_3rd_aid="   ")
            self.assertEqual(mget.call_args.kwargs["params"]["pt_3rd_aid"], "0")

    def test_login_qqmusic_oauth_flow_mocked(self):
        captured_calls: list[tuple] = []

        class FakeQL:
            def login(self, uin, site_key, port=None, pt_3rd_aid=None):
                captured_calls.append((uin, site_key, port, pt_3rd_aid))
                return [
                    {"name": "p_skey", "value": "graph_pskey_xyz", "domain": ".graph.qq.com"},
                    {"name": "ui", "value": "UUID-TEST-1", "domain": ".graph.qq.com"},
                ]

        auth_resp = MagicMock(
            status_code=302,
            headers={"Location": "https://y.qq.com/portal/wx_redirect.html?code=OAUTH_CODE_999&state=abc"},
        )
        music_resp = MagicMock(status_code=200, cookies=[])
        music_resp.json.return_value = {
            "code": 0,
            "req": {
                "code": 0,
                "data": {
                    "musicid": 12345678,
                    "str_musicid": "12345678",
                    "musickey": "Q_H_L_FAKE_MUSICKEY_123456",
                    "refresh_token": "REFRESH_FALLBACK_TOKEN",
                    "openid": "OPENID_1",
                    "unionid": "UNIONID_1",
                    "expired_at": 1999999999,
                },
            },
        }

        with patch("qqdaily.auth.requests.post", side_effect=[auth_resp, music_resp]) as mpost:
            sess = auth.login_qqmusic("10001", port=4301, quick_login_cls=FakeQL)

        self.assertEqual(captured_calls, [("10001", "graph", 4301, "100497308")])
        self.assertEqual(mpost.call_count, 2)
        self.assertEqual(sess["musicid"], 12345678)
        self.assertEqual(sess["str_musicid"], "12345678")
        self.assertEqual(sess["musickey"], "Q_H_L_FAKE_MUSICKEY_123456")
        self.assertEqual(sess["refresh_key"], "REFRESH_FALLBACK_TOKEN")
        self.assertEqual(sess["openid"], "OPENID_1")
        self.assertEqual(sess["unionid"], "UNIONID_1")
        self.assertEqual(sess["expired_at"], 1999999999)
        cookie_names = {c["name"] for c in sess["cookies"]}
        self.assertTrue({"qqmusic_key", "qm_keyst", "uin", "tmeLoginType"}.issubset(cookie_names))


class TestQQLevelAndTiSignIn(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = AppStore(self.tmp.name)
        self.ti_cookies = [
            {"name": "p_skey", "value": "ti_pskey_secret_123", "domain": ".ti.qq.com"},
            {"name": "skey", "value": "@skey_secret", "domain": ".qq.com"},
        ]

    def tearDown(self):
        self.tmp.cleanup()

    def _ctx(self, **kwargs) -> TaskContext:
        return TaskContext(
            uin="10001",
            cookies=self.ti_cookies,
            store=self.store,
            config=self.store.load_config(),
            log_fn=lambda _m: None,
            **kwargs,
        )

    def test_parse_qq_level_html_extracts_state_and_tasks(self):
        state = {
            "levelInfo": {
                "level": 84,
                "rank": 38,
                "upgradeDays": 130,
                "levelProgress": {"curLevelDays": 43.3, "curLevelTotalDays": 173},
            },
            "qqLevelInfo": {"iVipSpeedRate": 55, "sNickName": "测试用户"},
            "prizeInfo": {"text": "免费领取0.2天加速！", "jumpUrl": "https://act.qzone.qq.com/x"},
            "taskList": [
                {
                    "taskId": "3",
                    "status": 1,
                    "title": "去日签卡打一次卡+0.5天",
                    "subTitle": "每日上限0.5天",
                    "buttonText": "已完成",
                    "jumpSchema": "https://ti.qq.com/signin/public/index.html",
                }
            ],
        }
        html = f"<html><script>window.__INITIAL_STATE__ = {json.dumps(state, ensure_ascii=False)};</script></html>"
        parsed = parse_qq_level_html(html, uin="10001")
        self.assertEqual(parsed["level"], 84)
        self.assertEqual(parsed["rank"], 38)
        self.assertEqual(parsed["upgrade_days"], 130)
        self.assertEqual(parsed["cur_level_days"], 43.3)
        self.assertEqual(parsed["cur_level_total_days"], 173)
        self.assertEqual(parsed["vip_speed_rate"], 55)
        self.assertEqual(parsed["nickname"], "测试用户")
        self.assertEqual(len(parsed["tasks"]), 1)
        self.assertEqual(parsed["tasks"][0]["task_id"], "3")
        self.assertEqual(parsed["tasks"][0]["status"], 1)

        with self.assertRaises(ValueError):
            parse_qq_level_html("<html>no state</html>", uin="10001")

    def test_ti_signin_dry_run_idempotency_and_http_success(self):
        task = TiDailySignTask()
        r_dry = task.run(self._ctx(dry_run=True))
        self.assertEqual(r_dry.status, "skipped")
        self.assertIn("Dry-Run", r_dry.message)
        self.assertFalse(self.store.has_ti_signed_today("10001"))

        main_resp = MagicMock(status_code=200)
        main_resp.json.return_value = {
            "ret": 0,
            "data": {
                "retCode": 0,
                "vecSignInfo": {
                    "value": [{"type": 1, "signInResult": 0, "totalDays": 33, "signInCover": {"sId": "s1"}}]
                },
            },
        }
        sign_resp = MagicMock(status_code=200)
        sign_resp.json.return_value = {"ret": 0, "data": {"retCode": 0, "totalDays": 34}}
        qbox_page = MagicMock(status_code=200)
        qbox_page.json.return_value = {"errcode": 0, "data": {"sign_in_today": True, "total_login_day": 5}}

        with patch("qqdaily.tasks.qq_level.requests.post", side_effect=[main_resp, sign_resp, qbox_page]):
            r_ok = task.run(self._ctx())
        self.assertEqual(r_ok.status, "success")
        self.assertTrue(self.store.has_ti_signed_today("10001"))

        # 同日重复运行跳过
        r_rep = task.run(self._ctx())
        self.assertEqual(r_rep.status, "skipped")
        self.assertIn("跳过重复执行", r_rep.message)

    def test_ti_signin_cdp_event_race_buffered_events(self):
        fake_browser = MagicMock()
        fake_browser.eval_js.side_effect = [
            json.dumps({"hasSignBtn": True, "alreadyText": False, "days": 33}),
            True,
        ]
        # 事件在 eval_js 期间即已进入 browser.events，drain_events 返回空列表
        fake_browser.events = [
            {
                "method": "Network.requestWillBeSent",
                "params": {
                    "requestId": "rid_signin",
                    "request": {"url": "https://ti.qq.com/hybrid-h5/api/json/daily_attendance/SignIn?bkn=1"},
                },
            },
            {"method": "Network.loadingFinished", "params": {"requestId": "rid_signin"}},
        ]
        fake_browser.drain_events.return_value = []
        fake_browser.get_response_body.return_value = json.dumps({"ret": 0, "data": {"retCode": 0, "totalDays": 34}})

        res = _daily_attendance_signin_browser(
            self._ctx(browser_factory=lambda **_kw: fake_browser),
            self.ti_cookies,
        )
        self.assertEqual(res["ret_code"], 0)
        self.assertEqual(res["total_days"], 34)
        self.assertEqual(res["mode"], "browser")
        fake_browser.close.assert_called_once()


class TestQQMusicTask(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = AppStore(self.tmp.name)
        self.secret_mk = "Q_H_L_SECRET_MUSICKEY_987654321"
        self.secret_rk = "SECRET_REFRESH_KEY_123456789"
        self.valid_session = {
            "musicid": "10001",
            "str_musicid": "10001",
            "musickey": self.secret_mk,
            "refresh_key": self.secret_rk,
            "openid": "OPENID_M",
            "unionid": "UNIONID_M",
            "expired_at": 2999999999,
            "cookies": [{"name": "qqmusic_key", "value": self.secret_mk, "domain": ".y.qq.com"}],
        }

    def tearDown(self):
        self.tmp.cleanup()

    def _ctx(self, config_updates=None, **kwargs) -> TaskContext:
        cfg = self.store.load_config()
        if config_updates:
            cfg.update(config_updates)
        return TaskContext(
            uin="10001",
            cookies=[],
            store=self.store,
            config=cfg,
            **kwargs,
        )

    def test_music_session_cache_reuse_strict_exchange_off_and_zero_secret_leak(self):
        self.store.save_music_session("10001", self.valid_session)
        logs: list[str] = []

        def fail_oauth(_uin):
            raise AssertionError("缓存会话有效时不应重新触发 OAuth 登录")

        task = QQMusicTask(login_fn=fail_oauth)
        with (
            patch.object(QQMusicClient, "get_login_user_info", return_value={"ok": True, "nick": "音符测试", "musicid": "10001"}),
            patch.object(
                QQMusicClient,
                "get_sign_in_status",
                side_effect=[
                    {"ok": True, "is_signed_in": False, "continue_days": 0, "month_days": 0, "acc_days": 0, "claimable_prizes": []},
                    {"ok": True, "is_signed_in": True, "continue_days": 1, "month_days": 1, "acc_days": 1, "claimable_prizes": []},
                ],
            ),
            patch.object(QQMusicClient, "sign_in", return_value={"ok": True, "ret_code": 0}),
            patch.object(QQMusicClient, "get_coin_balance", return_value={"coins": 200, "zone_floors": []}),
            patch.object(QQMusicClient, "query_daily_tasks", return_value=[]),
            patch.object(
                QQMusicClient,
                "find_qq_level_exchange_gift",
                return_value={"task_id": "1084", "name": "QQ等级加速+0.5天", "cost": 100, "status": 1},
            ),
            patch.object(QQMusicClient, "exchange_qq_level") as m_exch,
        ):
            # 即使配置误传字符串 "false"，仍必须严格关闭兑换
            res = task.run(self._ctx(config_updates={"music_auto_exchange_level": "false"}, log_fn=logs.append))

        self.assertEqual(res.status, "success")
        self.assertEqual(res.details["music_session"]["source"], "cache")
        self.assertEqual(res.details["level_exchange"]["status"], "disabled")
        self.assertFalse(res.details["level_exchange"]["enabled"])
        m_exch.assert_not_called()
        self.assertTrue(self.store.has_music_done_today("10001"))

        # 确认无敏感密钥泄露至日志、details 或当日摘要
        blob = (
            json.dumps(res.details, ensure_ascii=False)
            + "\n".join(logs)
            + json.dumps(self.store.get_task_state_today("10001", "music"), ensure_ascii=False)
        )
        self.assertNotIn(self.secret_mk, blob)
        self.assertNotIn(self.secret_rk, blob)

        # 同日重复运行跳过
        res_rep = task.run(self._ctx(log_fn=lambda _m: None))
        self.assertEqual(res_rep.status, "skipped")

    def test_music_failed_signin_does_not_poison_idempotency(self):
        self.store.save_music_session("10001", self.valid_session)
        task = QQMusicTask(login_fn=lambda _u: self.valid_session)

        with (
            patch.object(QQMusicClient, "get_login_user_info", return_value={"ok": True, "nick": "音符测试", "musicid": "10001"}),
            patch.object(
                QQMusicClient,
                "get_sign_in_status",
                return_value={"ok": True, "is_signed_in": False, "continue_days": 0, "month_days": 0, "acc_days": 0, "claimable_prizes": []},
            ),
            patch.object(QQMusicClient, "sign_in", return_value={"ok": False, "ret_code": 50001, "ret_msg": "busy", "needs_mobile_fallback": False}),
            patch.object(QQMusicClient, "get_coin_balance", return_value={"coins": 10, "zone_floors": []}),
            patch.object(QQMusicClient, "query_daily_tasks", return_value=[]),
            patch.object(QQMusicClient, "find_qq_level_exchange_gift", return_value=None),
        ):
            res_fail = task.run(self._ctx(log_fn=lambda _m: None))

        self.assertEqual(res_fail.status, "failed")
        self.assertFalse(self.store.has_music_done_today("10001"))


class TestWelfareTask(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = AppStore(self.tmp.name)
        self.cookies = [
            {"name": "p_skey", "value": "SECRET_TI_PSKEY", "domain": ".ti.qq.com"},
            {"name": "p_skey", "value": "SECRET_VIP_PSKEY", "domain": ".vip.qq.com"},
            {"name": "p_skey", "value": "SECRET_QZ_PSKEY", "domain": ".qzone.qq.com"},
        ]

    def tearDown(self):
        self.tmp.cleanup()

    def _ctx(self, **kwargs) -> TaskContext:
        return TaskContext(
            uin="10001",
            cookies=self.cookies,
            store=self.store,
            config=self.store.load_config(),
            log_fn=lambda _m: None,
            **kwargs,
        )

    def test_welfare_bkn_protocol_and_cdp_filter(self):
        wc = WelfareClient()
        expected_bkn = str(auth.g_tk("SECRET_TI_PSKEY"))
        with patch("qqdaily.tasks.welfare.requests.post") as mpost:
            mpost.side_effect = [
                MagicMock(
                    status_code=200,
                    json=lambda: {
                        "ret": 0,
                        "data": {
                            "retCode": 0,
                            "vecSignInfo": {
                                "value": [{"type": 1, "signInResult": 0, "totalDays": 9, "signInCover": {"sId": "sid_9"}}]
                            },
                        },
                    },
                ),
                MagicMock(status_code=200, json=lambda: {"ret": 0, "data": {"retCode": 0, "totalDays": 10}}),
            ]
            out = wc.trigger_vip_sign_in_http(self.cookies, uin="10001")

        self.assertTrue(out["ok"])
        self.assertEqual(out["s_id"], "sid_9")
        self.assertEqual(mpost.call_args_list[0].kwargs["params"], {"bkn": expected_bkn})
        self.assertEqual(mpost.call_args_list[0].kwargs["json"]["QYY"], 2)
        self.assertEqual(mpost.call_args_list[1].kwargs["params"], {"bkn": expected_bkn})
        self.assertEqual(mpost.call_args_list[1].kwargs["json"]["sId"], "sid_9")

        # CDP 仅捕获写入接口，忽略 SignInMainPage 和 getVipSignInInfo
        fake_cdp = MagicMock()
        fake_cdp.eval_js.return_value = True
        fake_cdp.events = [
            {"method": "Network.requestWillBeSent", "params": {"requestId": "r1", "request": {"url": "https://ti.qq.com/hybrid-h5/api/json/daily_attendance/SignInMainPage?bkn=1"}}},
            {"method": "Network.loadingFinished", "params": {"requestId": "r1"}},
            {"method": "Network.requestWillBeSent", "params": {"requestId": "r2", "request": {"url": "https://club.vip.qq.com/mono/api/sign-in/getVipSignInInfo?g_tk=1"}}},
            {"method": "Network.loadingFinished", "params": {"requestId": "r2"}},
            {"method": "Network.requestWillBeSent", "params": {"requestId": "r3", "request": {"url": "https://ti.qq.com/hybrid-h5/api/json/daily_attendance/SignIn?bkn=1"}}},
            {"method": "Network.loadingFinished", "params": {"requestId": "r3"}},
        ]
        fake_cdp.drain_events.return_value = []
        fake_cdp.get_response_body.side_effect = lambda rid: '{"ret":0}' if rid == "r3" else (_ for _ in ()).throw(AssertionError(rid))
        cdp_res = _try_mobile_cdp_signin(self._ctx(browser_factory=lambda **_kw: fake_cdp), self.cookies)
        self.assertTrue(cdp_res["ok"])
        self.assertEqual(cdp_res["captured_count"], 1)
        self.assertEqual(fake_cdp.clear_events.call_count, 2)
        fake_cdp.close.assert_called_once()

    def test_welfare_dry_run_anti_poisoning_and_idempotency(self):
        client = MagicMock(spec=WelfareClient)
        client.get_vip_privileges.return_value = {"ok": True, "privileges": []}
        client.get_vip_sign_in_info.return_value = {"signed_today": False, "signed_days": 1, "current_day_status": 0}
        client.trigger_vip_sign_in_http.return_value = {"ok": False, "ret": -1}
        client.refresh_war_order_welfare.return_value = {"ok": True, "refreshed": True, "score": 1500, "rank": 10}
        task = WelfareTask(client=client)

        # dry_run 不触发写入
        r_dry = task.run(self._ctx(dry_run=True))
        self.assertEqual(r_dry.status, "skipped")
        client.trigger_vip_sign_in_http.assert_not_called()

        # 签到失败绝不毒化幂等
        r_fail = task.run(self._ctx(overrides={"welfare_allow_browser_fallback": False}))
        self.assertEqual(r_fail.status, "failed")
        self.assertFalse(self.store.has_welfare_today("10001"))

        # 成功签到后写入幂等，二次运行跳过
        client.get_vip_sign_in_info.side_effect = [
            {"signed_today": False, "signed_days": 1, "current_day_status": 0},
            {"signed_today": True, "signed_days": 2, "current_day_status": 1},
        ]
        client.trigger_vip_sign_in_http.return_value = {"ok": True, "ret": 0, "sub_ret": 0}
        r_ok = task.run(self._ctx())
        self.assertEqual(r_ok.status, "success")
        self.assertTrue(self.store.has_welfare_today("10001"))

        r_rep = task.run(self._ctx())
        self.assertEqual(r_rep.status, "skipped")


class TestBodianTask(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = AppStore(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _ctx(self, config_updates=None, **kwargs) -> TaskContext:
        cfg = self.store.load_config()
        if config_updates:
            cfg.update(config_updates)
        return TaskContext(
            uin="10001",
            cookies=[],
            store=self.store,
            config=cfg,
            log_fn=lambda _m: None,
            **kwargs,
        )

    def test_bodian_unauthenticated_exact_skip_message(self):
        res = BodianTask().run(self._ctx())
        self.assertEqual(res.status, "skipped")
        self.assertEqual(res.message, "波点音乐未登录，请先在设置中扫码登录或配置 uid/token")

    def test_bodian_qr_flow_and_daily_idempotency(self):
        devid = generate_device_id()
        self.assertEqual(len(devid), 36)
        self.assertEqual(len(compute_bodian_sign("/api/ucenter/login/qrCode", {})), 32)

        client = BodianAuthClient(device_id=devid)
        secret_tok = "SECRET_BD_TOK_888"
        with patch("qqdaily.tasks.bodian.requests.request") as mreq:
            mreq.side_effect = [
                MagicMock(status_code=200, json=lambda: {"code": 200, "data": {"qrCode": "qr_123"}}),
                MagicMock(status_code=200, json=lambda: {"code": 200, "data": {"status": 1}}),
                MagicMock(status_code=200, json=lambda: {"code": 200, "data": {"status": 3}}),
                MagicMock(status_code=200, json=lambda: {"code": 11027, "msg": "scanned"}),
                MagicMock(status_code=200, json=lambda: {"code": 200, "data": {"status": 3}}),
                MagicMock(status_code=200, json=lambda: {"code": 200, "data": {"uid": 888888, "token": secret_tok, "userInfo": {"id": 888888, "nickname": "波点号"}}}),
                MagicMock(status_code=200, json=lambda: {"code": 200, "data": {"status": 2}}),
            ]
            qr = client.create_qr_code()
            self.assertEqual(qr["qr_code"], "qr_123")
            self.assertEqual(client.poll_qr_status("qr_123")["state"], "waiting")
            self.assertEqual(client.poll_qr_status("qr_123")["state"], "scanned")
            conf = client.poll_qr_status("qr_123")
            self.assertEqual(conf["state"], "confirmed")
            self.assertEqual(conf["uid"], "888888")
            self.assertEqual(client.poll_qr_status("qr_123")["state"], "expired")

        save_bodian_credentials(self.store, "10001", uid="888888", token=secret_tok, device_id=devid, nickname="波点号")
        mc = MagicMock(spec=BodianAuthClient)
        mc.verify_session.return_value = {"valid": True, "uid": "888888", "nickname": "波点号", "sign_info": {"status": 6}}
        mc.execute_daily_task.return_value = {"ok": False, "watch_code": -1, "watch_msg": "err"}

        bt = BodianTask(client=mc)
        r_dry = bt.run(self._ctx(dry_run=True))
        self.assertEqual(r_dry.status, "skipped")
        mc.execute_daily_task.assert_not_called()

        r_fail = bt.run(self._ctx())
        self.assertEqual(r_fail.status, "failed")
        self.assertFalse(self.store.has_bodian_done_today("10001"))

        mc.execute_daily_task.return_value = {"ok": True, "watch_code": 200, "watch_msg": "success", "sign_info": {"status": 6}, "listening_ok": True}
        r_ok = bt.run(self._ctx())
        self.assertEqual(r_ok.status, "success")
        self.assertTrue(self.store.has_bodian_done_today("10001"))
        self.assertNotIn(secret_tok, json.dumps(r_ok.details, ensure_ascii=False))

        r_rep = bt.run(self._ctx())
        self.assertEqual(r_rep.status, "skipped")

    def test_bodian_network_exception_sanitizes_token_and_sign(self):
        raw_tok = "RAW_BD_SECRET+TOKEN/99"
        client = BodianAuthClient()
        exc = requests.ConnectionError(
            f"HTTPSConnectionPool: GET https://bd-api.kuwo.cn/api/ucenter/users/pub/123456"
            f"?uid=123456&token={raw_tok}&sign=abcdef0123456789"
        )
        with patch("qqdaily.tasks.bodian.requests.request", side_effect=exc):
            res = BodianTask(client=client).run(
                self._ctx(config_updates={"bodian_uid": "123456", "bodian_token": raw_tok})
            )

        self.assertEqual(res.status, "failed")
        self.assertNotIn(raw_tok, res.message)
        self.assertNotIn("abcdef0123456789", res.message)
        self.assertIn("token=***", res.message)
        self.assertIn("sign=***", res.message)


class TestAddFriendTask(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = AppStore(self.tmp.name)
        self.cookies = [{"name": "p_skey", "value": "SECRET_AF_PSKEY", "domain": ".qzone.qq.com"}]

    def tearDown(self):
        self.tmp.cleanup()

    def _ctx(self, config_updates=None, **kwargs) -> TaskContext:
        cfg = self.store.load_config()
        if config_updates:
            cfg.update(config_updates)
        return TaskContext(
            uin="10001",
            cookies=self.cookies,
            store=self.store,
            config=cfg,
            log_fn=lambda _m: None,
            **kwargs,
        )

    def test_add_friend_empty_whitelist_limit_clamp_and_defense_in_depth(self):
        af = AddFriendTask()
        r_empty = af.run(self._ctx(config_updates={"add_friend_use_official_bots": False}))
        self.assertEqual(r_empty.status, "skipped")
        self.assertEqual(
            r_empty.message,
            "未配置加好友白名单（为防风控，仅支持手动填写本人小号或开启官方 QQ 机器人自动筛选）",
        )

        # 官方 QQ 机器人号段识别
        self.assertTrue(is_official_bot_uin("66600000"))
        self.assertTrue(is_official_bot_uin("2854196310"))
        self.assertTrue(is_official_bot_uin("2854203313"))
        self.assertTrue(is_official_bot_uin("3889009441"))
        self.assertFalse(is_official_bot_uin("200001"))
        self.assertFalse(is_official_bot_uin("10001"))

        wl, ign = normalize_whitelist(
            ["10001", "not_qq", "123", "2854196310", "3889006679", "2854196310"],
            self_uin="10001",
        )
        self.assertEqual(wl, ["2854196310", "3889006679"])
        self.assertIn("10001", ign)
        self.assertEqual(resolve_daily_limit({"add_friend_max_count": 99}), 3)
        self.assertEqual(resolve_daily_limit({"add_friend_max_count": 0}), 1)

        with self.assertRaises(ValueError):
            send_friend_request(self._ctx(), "999999", allowed_whitelist={"200001"})
        with self.assertRaises(ValueError):
            send_friend_request(self._ctx(), "10001", allowed_whitelist={"10001"})

        with patch("qqdaily.tasks.add_friend.requests.get") as mg, patch("qqdaily.tasks.add_friend.requests.post") as mp:
            r_dry_official = af.run(self._ctx(dry_run=True))
            r_dry = af.run(
                self._ctx(
                    config_updates={
                        "add_friend_whitelist": ["2854196310", "3889006679", "200003", "200004"],
                        "add_friend_max_count": 10,
                    },
                    dry_run=True,
                )
            )
        self.assertEqual(r_dry_official.status, "skipped")
        self.assertEqual(r_dry_official.details["pool_source"], "official_bots")
        self.assertEqual(r_dry_official.details["candidates"], [OFFICIAL_QQ_BOTS[0][0]])
        self.assertEqual(r_dry.status, "skipped")
        self.assertEqual(r_dry.details["candidates"], ["2854196310", "3889006679", "200003"])
        self.assertEqual(r_dry.details["bot_targets"], ["2854196310", "3889006679"])
        self.assertEqual(r_dry.details["max_count"], 3)
        self.assertEqual(r_dry.details["verify_msg"], "日常互加验证")
        mg.assert_not_called()
        mp.assert_not_called()

    def test_add_friend_prefilter_existing_friends_dual_message_keys_and_captcha_abort(self):
        af = AddFriendTask()

        def _post_ok(url, **kwargs):
            if "friend_authfriend.cgi" in url:
                return MagicMock(status_code=200, text='frameElement.callback({"code":0,"data":{"state":1}});')
            return MagicMock(status_code=200, text='frameElement.callback({"code":0,"message":"ok"});')

        # 兼容 add_friend_message 与 add_friend_verify_msg 双键，校验官方 ouin/groupId 字段与前置过滤
        with patch("qqdaily.tasks.add_friend.requests.get") as mg, patch("qqdaily.tasks.add_friend.requests.post", side_effect=_post_ok) as mp:
            mg.return_value = MagicMock(status_code=200, text='_Callback({"code":0,"data":{"items":[{"uin":200001}]}});')
            r_ok = af.run(
                self._ctx(
                    config_updates={
                        "add_friend_whitelist": ["200001", "200002", "200003"],
                        "add_friend_max_count": 1,
                        "add_friend_channel": "web",
                        "add_friend_message": "来自store默认键的附言",
                        "add_friend_delay_min": 0.0,
                        "add_friend_delay_max": 0.0,
                    }
                )
            )
        self.assertEqual(r_ok.status, "success")
        self.assertEqual(r_ok.details["already_friends"], ["200001"])
        self.assertEqual(r_ok.details["sent"], ["200002"])
        self.assertEqual(mp.call_count, 2)
        add_call = [c for c in mp.call_args_list if "friend_addfriend.cgi" in c.args[0]][0]
        form = add_call.kwargs["data"]
        self.assertEqual(form["ouin"], "200002")
        self.assertEqual(form["groupId"], "0")
        self.assertEqual(form["sid"], "0")
        self.assertEqual(form["from_source"], "4")
        self.assertEqual(form["im"], "0")
        self.assertIn("rd", form)
        self.assertIn("qzreferrer", form)
        self.assertEqual(form["strmsg"], "来自store默认键的附言")
        self.assertNotIn("fuin", form)
        self.assertNotIn("group_id", form)
        self.assertEqual(self.store.get_added_friends_today("10001"), {"200002"})

        def _post_captcha(url, **kwargs):
            if "friend_authfriend.cgi" in url:
                return MagicMock(status_code=200, text='frameElement.callback({"code":0,"data":{"state":1}});')
            return MagicMock(status_code=200, text='frameElement.callback({"code":-100,"message":"需要验证码"});')

        # add_friend_verify_msg 兼容读取 + 触发验证码立即中止
        with patch("qqdaily.tasks.add_friend.requests.get") as mg, patch("qqdaily.tasks.add_friend.requests.post", side_effect=_post_captcha) as mp:
            mg.return_value = MagicMock(status_code=200, text='_Callback({"code":0,"data":{"items":[]}});')
            r_cap = af.run(
                self._ctx(
                    config_updates={
                        "add_friend_whitelist": ["200003", "200004"],
                        "add_friend_max_count": 3,
                        "add_friend_channel": "web",
                        "add_friend_verify_msg": "旧键附言验证",
                        "add_friend_delay_min": 0.0,
                        "add_friend_delay_max": 0.0,
                    }
                )
            )
        self.assertEqual(r_cap.status, "failed")
        self.assertTrue(r_cap.details["risk_aborted"])
        self.assertEqual(len([c for c in mp.call_args_list if "friend_addfriend.cgi" in c.args[0]]), 1)
        add_cap = [c for c in mp.call_args_list if "friend_addfriend.cgi" in c.args[0]][0]
        self.assertEqual(add_cap.kwargs["data"]["strmsg"], "旧键附言验证")
        self.assertEqual(self.store.get_added_friends_today("10001"), {"200002"})

    def test_add_friend_auth_states_and_bot_error_codes(self):
        af = AddFriendTask()

        # state=0 直接添加不带 strmsg；state=2 拒绝 / state=3 验证问题 不调用 friend_addfriend.cgi；-99997/-89851 识别为已是好友
        def _post_mixed(url, **kwargs):
            target = kwargs["data"]["ouin"]
            if "friend_authfriend.cgi" in url:
                if target == "2854196310":
                    return MagicMock(status_code=200, text='frameElement.callback({"code":-99997,"subcode":-89851,"message":"对方还未加您为QQ好友，请联系对方加您为好友."});')
                if target == "2854196301":
                    return MagicMock(status_code=200, text='frameElement.callback({"code":0,"data":{"state":2}});')
                if target == "2854196306":
                    return MagicMock(status_code=200, text='frameElement.callback({"code":0,"data":{"state":3,"question":"你是谁?"}});')
                if target == "3889006679":
                    return MagicMock(status_code=200, text='frameElement.callback({"code":0,"data":{"state":0}});')
            return MagicMock(status_code=200, text='frameElement.callback({"code":0,"subcode":0,"message":"ok"});')

        with patch("qqdaily.tasks.add_friend.requests.get") as mg, patch("qqdaily.tasks.add_friend.requests.post", side_effect=_post_mixed) as mp:
            mg.return_value = MagicMock(status_code=200, text='_Callback({"code":0,"data":{"items":[]}});')
            r_mix = af.run(
                self._ctx(
                    config_updates={
                        "add_friend_whitelist": ["2854196310", "2854196301", "3889006679"],
                        "add_friend_max_count": 3,
                        "add_friend_channel": "web",
                        "add_friend_auto_delete_bot": False,
                        "add_friend_delay_min": 0.0,
                        "add_friend_delay_max": 0.0,
                    },
                    force=True,
                )
            )
        self.assertEqual(r_mix.status, "success")
        self.assertEqual(r_mix.details["already_friends"], ["2854196310"])
        self.assertEqual(r_mix.details["sent"], ["3889006679"])
        self.assertEqual(len(r_mix.details["errors"]), 1)
        add_calls = [c for c in mp.call_args_list if "friend_addfriend.cgi" in c.args[0]]
        self.assertEqual(len(add_calls), 1)
        self.assertEqual(add_calls[0].kwargs["data"]["ouin"], "3889006679")
        self.assertNotIn("strmsg", add_calls[0].kwargs["data"])
        self.assertEqual(self.store.get_added_friends_today("10001"), {"3889006679"})

        # state=3 验证问题同样不调用 friend_addfriend.cgi
        with patch("qqdaily.tasks.add_friend.requests.get") as mg, patch("qqdaily.tasks.add_friend.requests.post", side_effect=_post_mixed) as mp_qa:
            mg.return_value = MagicMock(status_code=200, text='_Callback({"code":0,"data":{"items":[]}});')
            r_qa = af.run(
                self._ctx(
                    config_updates={
                        "add_friend_whitelist": ["2854196306"],
                        "add_friend_max_count": 1,
                        "add_friend_channel": "web",
                        "add_friend_auto_delete_bot": False,
                        "add_friend_delay_min": 0.0,
                        "add_friend_delay_max": 0.0,
                    },
                    force=True,
                )
            )
        self.assertEqual(r_qa.status, "failed")
        self.assertIn("验证问题", r_qa.message)
        self.assertEqual(len([c for c in mp_qa.call_args_list if "friend_addfriend.cgi" in c.args[0]]), 0)

        # check_friend_auth 单独返回值校验
        with patch("qqdaily.tasks.add_friend.requests.post") as mp:
            mp.return_value = MagicMock(status_code=200, text='frameElement.callback({"code":0,"data":{"state":1}});')
            a1 = check_friend_auth(self._ctx(), "3889006679", allowed_whitelist={"3889006679"})
            self.assertEqual(a1["status"], "verify")
            self.assertEqual(a1["state"], 1)

        # 官方数字验证码码值 (-99997/-87996, -3001) 与策略拦截码 (-99997/-5011) 均触发风控中止且不毒化状态
        for payload in (
            'frameElement.callback({"code":-99997,"subcode":-87996,"message":"//ptlogin2.qq.com/getimage?aid=1"});',
            'frameElement.callback({"code":-3001,"subcode":0,"message":"verify"});',
            'frameElement.callback({"code":-99997,"subcode":-5011,"message":"服务器繁忙"});',
        ):
            with patch("qqdaily.tasks.add_friend.requests.post") as mp:
                mp.return_value = MagicMock(status_code=200, text=payload)
                with self.assertRaises(FriendRiskControlError):
                    send_friend_request(
                        self._ctx(),
                        "2854196306",
                        allowed_whitelist={"2854196306"},
                    )
        self.assertEqual(self.store.get_added_friends_today("10001"), {"3889006679"})

    def test_add_friend_official_bot_desktop_add_and_auto_delete_safety(self):
        # 1. 删除好友双安全锁：非官方机器人拒删 + 未在本次新增集合中的官方机器人也拒删
        with self.assertRaises(ValueError):
            delete_bot_friend_http(self._ctx(), "200001", newly_added_bots={"200001"})
        with self.assertRaises(ValueError):
            delete_bot_friend_http(self._ctx(), "2854196310", newly_added_bots={"2854196306"})

        # 2. select_official_bot_candidates 过滤已有好友与当日已处理
        picked = select_official_bot_candidates(
            existing_friends={OFFICIAL_QQ_BOTS[0][0]},
            sent_today={OFFICIAL_QQ_BOTS[1][0]},
            limit=1,
            self_uin="10001",
        )
        self.assertEqual(picked, [OFFICIAL_QQ_BOTS[2][0]])

        # 3. 桌面加官方机器人 + 仅删除本次新增官方机器人
        fake_auto = MagicMock()
        fake_auto.add_bot_friend.return_value = {"channel": "desktop", "target_uin": OFFICIAL_QQ_BOTS[0][0], "status": "sent"}
        t_desk = AddFriendTask(
            sleep_fn=lambda _s: None,
            desktop_automator_factory=lambda: fake_auto,
        )
        with (
            patch("qqdaily.tasks.add_friend.fetch_existing_friend_uins", return_value={"200001", OFFICIAL_QQ_BOTS[1][0]}),
            patch("qqdaily.tasks.add_friend.requests.post") as mp_del,
        ):
            mp_del.return_value = MagicMock(status_code=200, text='frameElement.callback({"code":0,"data":{"fail_uins":[]}});')
            r_ok = t_desk.run(self._ctx(config_updates={"add_friend_max_count": 1}))
        self.assertEqual(r_ok.status, "success")
        self.assertEqual(r_ok.details["sent"], [OFFICIAL_QQ_BOTS[0][0]])
        self.assertEqual(r_ok.details["deleted_bots"], [OFFICIAL_QQ_BOTS[0][0]])
        fake_auto.add_bot_friend.assert_called_once()
        mp_del.assert_called_once()
        del_form = mp_del.call_args.kwargs["data"]
        self.assertEqual(del_form["fuin"], OFFICIAL_QQ_BOTS[0][0])
        self.assertEqual(del_form["fupdate"], "1")
        self.assertEqual(del_form["num"], "1")
        self.assertEqual(self.store.get_added_friends_today("10001"), {OFFICIAL_QQ_BOTS[0][0]})

        # 4. 桌面未开启无障碍树时中止且绝不触发删除或写入当日幂等
        bad_auto = WindowsQQAutomator(ps_runner=lambda _s, _a, _t: {"ok": False, "interactive_count": 0})
        t_bad = AddFriendTask(sleep_fn=lambda _s: None, desktop_automator_factory=lambda: bad_auto)
        with (
            patch("qqdaily.tasks.add_friend.fetch_existing_friend_uins", return_value=set()),
            patch("qqdaily.tasks.add_friend.requests.post") as mp_no_del,
        ):
            r_bad = t_bad.run(self._ctx(config_updates={"add_friend_max_count": 1}, force=True))
        self.assertEqual(r_bad.status, "failed")
        self.assertTrue(r_bad.details["unavailable_aborted"])
        self.assertIn("--force-renderer-accessibility", r_bad.message)
        mp_no_del.assert_not_called()
        self.assertEqual(self.store.get_added_friends_today("10001"), {OFFICIAL_QQ_BOTS[0][0]})


class TestStoreAndRunnerPhase2A(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = AppStore(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_store_defaults_generic_dedicated_methods_and_sensitive_redaction(self):
        cfg = self.store.load_config()
        self.assertEqual(cfg["publish_visibility"], "private")
        self.assertEqual(cfg["enabled_tasks"], ["checkin", "publish", "like"])
        self.assertIs(cfg["music_auto_exchange_level"], False)
        self.assertEqual(cfg["add_friend_whitelist"], [])
        self.assertEqual(cfg["add_friend_max_count"], 1)
        self.assertEqual(cfg["add_friend_message"], "日常互加验证")
        self.assertEqual(cfg["qzone_visit_targets"], [])
        self.assertEqual(cfg["qzone_visit_max_count"], 5)
        self.assertEqual(cfg["qun_checkin_groups"], [])
        self.assertEqual(DEFAULT_CONFIG["bodian_uid"], "")

        saved = self.store.save_config(
            {
                "music_auto_exchange_level": "true",
                "add_friend_max_count": 50,
                "qzone_visit_max_count": -2,
                "publish_visibility": "bogus",
            }
        )
        self.assertIs(saved["music_auto_exchange_level"], False)
        self.assertEqual(saved["add_friend_max_count"], 3)
        self.assertEqual(saved["qzone_visit_max_count"], 1)
        self.assertEqual(saved["publish_visibility"], "private")

        # 通用按日幂等 + 敏感键剔除
        self.assertFalse(self.store.has_task_done_today("10001", "pet"))
        self.store.record_task_done(
            "10001",
            "pet",
            {"watered": True, "musickey": "MK_LEAK", "bodian_token": "BD_LEAK", "p_skey": "PS_LEAK", "onebot_access_token": "OB_LEAK"},
        )
        self.assertTrue(self.store.has_task_done_today("10001", "pet"))
        st = self.store.get_task_state_today("10001", "pet")
        self.assertTrue(st["watered"])
        for sec_key in ("musickey", "bodian_token", "p_skey", "onebot_access_token"):
            self.assertNotIn(sec_key, st)

        # 专有方法与会话存储
        self.store.save_music_session("10001", music_session={"musicid": "10001", "musickey": "MK_S"})
        self.assertEqual(self.store.get_music_session("10001")["musickey"], "MK_S")
        self.store.save_bodian_credentials("10001", {"uid": "777", "token": "BD_T", "device_id": "dev1"})
        self.assertEqual(self.store.get_bodian_credentials("10001")["bodian_uid"], "777")

        # 历史记录绝不落盘敏感字段
        self.store.append_history(
            {
                "uin": "10001",
                "onebot_access_token": "OB_H_LEAK",
                "music_session": {"musickey": "MK_S"},
                "bodian_credentials": {"bodian_token": "BD_T"},
                "results": [{"task": "music", "status": "success", "message": "ok", "token": "T_LEAK"}],
            }
        )
        hist_str = json.dumps(self.store.get_history(5), ensure_ascii=False)
        for sec in ("MK_S", "BD_T", "T_LEAK", "OB_H_LEAK"):
            self.assertNotIn(sec, hist_str)

    def test_runner_fetch_qq_level_and_non_qzone_tasks_skip_qzone_login(self):
        class FailIfLoginQL:
            def scan_accounts(self):
                return [{"uin": "10001", "nickname": "Test", "port": 4301}]

            def login(self, _uin, site):
                raise AssertionError(f"不应为非 qzone 任务触发 {site} 登录")

        runner = TaskRunner(store=self.store, quick_login_cls=FailIfLoginQL)

        # 非 qzone 任务与空白名单 add_friend 均不触发 qzone 登录
        cfg = self.store.load_config()
        self.assertFalse(_task_requires_qzone_login(BodianTask(), dry_run=False, config=cfg, overrides={}))
        self.assertFalse(_task_requires_qzone_login(QQMusicTask(), dry_run=False, config=cfg, overrides={}))
        self.assertFalse(_task_requires_qzone_login(TiDailySignTask(), dry_run=False, config=cfg, overrides={}))
        self.assertFalse(_task_requires_qzone_login(WelfareTask(), dry_run=False, config=cfg, overrides={}))
        self.assertFalse(
            _task_requires_qzone_login(
                AddFriendTask(),
                dry_run=False,
                config={"add_friend_whitelist": ["   "], "add_friend_use_official_bots": False},
                overrides={},
            )
        )
        self.assertTrue(
            _task_requires_qzone_login(
                AddFriendTask(),
                dry_run=False,
                config={"add_friend_whitelist": ["   "], "add_friend_use_official_bots": True},
                overrides={},
            )
        )
        self.assertTrue(
            _task_requires_qzone_login(
                AddFriendTask(),
                dry_run=False,
                config={"add_friend_whitelist": ["200001"]},
                overrides={},
            )
        )

        # 通过 runner 实际运行 bodian 未登录任务，确认不触发 FailIfLoginQL.login
        with patch("qqdaily.runner.get_task", return_value=BodianTask()):
            results = runner.run_tasks("10001", ["bodian"], dry_run=False)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].status, "skipped")
        self.assertIn("波点音乐未登录", results[0].message)

        # fetch_qq_level 委托并透传 quick_login_cls
        logs: list[str] = []
        with patch(
            "qqdaily.runner.fetch_qq_level_info",
            return_value={"uin": "10001", "level": 84, "tasks": [{"task_id": "3"}]},
        ) as m_fetch:
            info = runner.fetch_qq_level("10001", log_fn=logs.append)
        self.assertEqual(info["level"], 84)
        m_fetch.assert_called_once_with("10001", cookies=None, quick_login_cls=FailIfLoginQL)
        self.assertTrue(any("LV.84" in line for line in logs))

        # 已提前取消的批次也不触发 qzone 登录
        ev = threading.Event()
        ev.set()
        cancelled = runner.run_tasks("10001", ["checkin"], dry_run=False, cancel_event=ev)
        self.assertEqual([r.status for r in cancelled], ["skipped"])


class TestVipDiamondTasks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = AppStore(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _ctx(self, cookies=None, **kwargs) -> TaskContext:
        return TaskContext(
            uin="10001",
            cookies=cookies or [],
            store=self.store,
            config=self.store.load_config(),
            log_fn=lambda _m: None,
            **kwargs,
        )

    def test_vip_sign_task_dry_run_success_and_idempotency(self):
        vip_cookies = [{"name": "p_skey", "value": "VIP_PSKEY_1", "domain": ".vip.qq.com"}]
        task = VipSignTask()

        with (
            patch.object(task, "_query_sign_info", return_value={"ok": True, "signed_days": 5}),
            patch.object(task, "_query_privileges", return_value={"ok": True, "privileges": []}),
            patch.object(task, "_exec_vip_score_signin") as m_exec,
        ):
            r_dry = task.run(self._ctx(cookies=vip_cookies, dry_run=True))
            self.assertEqual(r_dry.status, "skipped")
            m_exec.assert_not_called()

            m_exec.return_value = {"already_signed": False, "biz_code": 0, "rewards": ["积分+10"]}
            r_ok = task.run(self._ctx(cookies=vip_cookies))
            self.assertEqual(r_ok.status, "success")
            self.assertIn("积分+10", r_ok.message)
            self.assertTrue(self.store.has_task_done_today("10001", "vip_signin"))

        r_rep = task.run(self._ctx(cookies=vip_cookies))
        self.assertEqual(r_rep.status, "skipped")

    def test_yellow_diamond_task_dry_run_success_and_idempotency(self):
        qz_cookies = [{"name": "p_skey", "value": "QZ_PSKEY_1", "domain": ".qzone.qq.com"}]
        task = YellowDiamondTask()

        with (
            patch.object(task, "_query_growth_summary", return_value={"ok": True, "level": 9}),
            patch.object(task, "_do_checkin") as m_chk,
        ):
            r_dry = task.run(self._ctx(cookies=qz_cookies, dry_run=True))
            self.assertEqual(r_dry.status, "skipped")
            m_chk.assert_not_called()

            m_chk.return_value = {"already_signed": False, "add_growth": 5, "source": "mobile", "code": 0, "subcode": 0}
            r_ok = task.run(self._ctx(cookies=qz_cookies))
            self.assertEqual(r_ok.status, "success")
            self.assertIn("+5", r_ok.message)
            self.assertTrue(self.store.has_task_done_today("10001", "yellow_diamond"))

        r_rep = task.run(self._ctx(cookies=qz_cookies))
        self.assertEqual(r_rep.status, "skipped")

    def test_tencent_video_security_block_anti_poisoning_and_sanitize(self):
        sanitized = vip_sanitize_error("GET https://v.qq.com?vqq_vusession=SECRET_VUS&p_skey=SECRET_PS&code=CODE_1")
        self.assertNotIn("SECRET_VUS", sanitized)
        self.assertNotIn("SECRET_PS", sanitized)
        self.assertNotIn("CODE_1", sanitized)

        v_cookies = [
            {"name": "vqq_vusession", "value": "VUS_SECRET_999", "domain": ".v.qq.com"},
            {"name": "vqq_vuserid", "value": "123456", "domain": ".v.qq.com"},
        ]
        task = TencentVideoTask()
        sec_resp = MagicMock(status_code=200)
        sec_resp.json.return_value = {
            "ret": -110009,
            "msg": "security check",
            "security_verify": {"iRet": 1001, "sUserMsg": "请先绑定手机号", "sBusinessId": "biz1"},
        }
        with (
            patch.object(task, "_query_vip_status", return_value={"vip_level": 3, "vip_score": 500}),
            patch.object(task, "_read_task_list", return_value=[]),
            patch("qqdaily.tasks.vip_diamond.requests.get", return_value=sec_resp),
        ):
            r_blocked = task.run(self._ctx(cookies=v_cookies))

        self.assertEqual(r_blocked.status, "failed")
        self.assertEqual(r_blocked.details.get("ret"), -110009)
        self.assertEqual(r_blocked.details.get("security_verify", {}).get("sUserMsg"), "请先绑定手机号")
        self.assertFalse(self.store.has_task_done_today("10001", "tencent_video"))
        self.assertNotIn("VUS_SECRET_999", r_blocked.message + json.dumps(r_blocked.details, ensure_ascii=False))

        # 正常 ret=0 成功写入幂等
        ok_resp = MagicMock(status_code=200)
        ok_resp.json.return_value = {"ret": 0, "check_in_score": 10, "msg": "OK"}
        with (
            patch.object(task, "_query_vip_status", return_value={"vip_level": 3, "vip_score": 510}),
            patch.object(task, "_read_task_list", return_value=[]),
            patch("qqdaily.tasks.vip_diamond.requests.get", return_value=ok_resp),
        ):
            r_ok = task.run(self._ctx(cookies=v_cookies))
        self.assertEqual(r_ok.status, "success")
        self.assertTrue(self.store.has_task_done_today("10001", "tencent_video"))


class TestPetQzoneTask(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = AppStore(self.tmp.name)
        self.cookies = [
            {"name": "p_skey", "value": "TI_PSKEY_PET", "domain": ".ti.qq.com"},
            {"name": "p_skey", "value": "QZ_PSKEY_PET", "domain": ".qzone.qq.com"},
        ]

    def tearDown(self):
        self.tmp.cleanup()

    def _ctx(self, **kwargs) -> TaskContext:
        return TaskContext(
            uin="10001",
            cookies=self.cookies,
            store=self.store,
            config=self.store.load_config(),
            log_fn=lambda _m: None,
            **kwargs,
        )

    def test_pet_qbox_success_and_honest_flower_offline_status(self):
        qbox = MagicMock(spec=QboxClient)
        qbox.get_user_info.return_value = {"food_balance": 120}
        qbox.get_sign_in_page.return_value = {"sign_in_today": False, "pet_count": 1}
        qbox.sign_in.return_value = {"ok": True, "already_signed": False, "wording": "口粮+20"}
        qbox.get_task_list.return_value = [{"task_id": "1", "title": "每日登录", "claimable": True}]
        qbox.award_task.return_value = {"ok": True, "award_count": 60}
        qbox.interact.return_value = {"ok": True}

        flower = MagicMock(spec=QzoneFlowerClient)
        flower.get_flower_info.return_value = {"flower_id": 0, "user_level": 0, "raw_flower": {}}
        flower.get_giftpkg_status.return_value = {"ok": True, "continuous_days": 2}

        task = PetTask(qbox_client=qbox, flower_client=flower)
        r_dry = task.run(self._ctx(dry_run=True))
        self.assertEqual(r_dry.status, "skipped")
        qbox.sign_in.assert_not_called()
        flower.raise_flower.assert_not_called()

        r_ok = task.run(self._ctx())
        self.assertEqual(r_ok.status, "success")
        self.assertEqual(r_ok.details["flower"]["status"], "app_offline_or_no_flower")
        self.assertFalse(r_ok.details["flower"]["ok"])
        flower.raise_flower.assert_not_called()
        self.assertTrue(self.store.has_task_done_today("10001", "pet"))

        # 同日复跑跳过
        r_rep = task.run(self._ctx())
        self.assertEqual(r_rep.status, "skipped")

    def test_pet_qbox_signin_failure_and_offline_flower_does_not_poison(self):
        qbox = MagicMock(spec=QboxClient)
        qbox.get_user_info.return_value = {"food_balance": 10}
        qbox.get_sign_in_page.return_value = {"sign_in_today": False, "pet_count": 1}
        qbox.sign_in.return_value = {"ok": False, "errcode": -1, "errmsg": "busy"}
        qbox.get_task_list.return_value = []
        qbox.interact.return_value = {"ok": False}

        flower = MagicMock(spec=QzoneFlowerClient)
        flower.get_flower_info.return_value = {"flower_id": 0, "user_level": 0, "raw_flower": {}}
        flower.get_giftpkg_status.return_value = {"ok": False}

        res = PetTask(qbox_client=qbox, flower_client=flower).run(self._ctx())
        self.assertEqual(res.status, "failed")
        self.assertFalse(self.store.has_task_done_today("10001", "pet"))


class TestQzoneVisitTask(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = AppStore(self.tmp.name)
        self.cookies = [{"name": "p_skey", "value": "QZ_VISIT_SECRET", "domain": ".qzone.qq.com"}]

    def tearDown(self):
        self.tmp.cleanup()

    def _ctx(self, config_updates=None, **kwargs) -> TaskContext:
        cfg = self.store.load_config()
        if config_updates:
            cfg.update(config_updates)
        return TaskContext(
            uin="10001",
            cookies=self.cookies,
            store=self.store,
            config=cfg,
            log_fn=lambda _m: None,
            **kwargs,
        )

    def test_visit_whitelist_skips_4009_and_idempotency(self):
        task = QzoneVisitTask(sleep_fn=lambda _s: None)
        with patch("qqdaily.tasks.qzone_visit.visit_qzone_home_http") as m_visit:
            m_visit.side_effect = [
                {"status": "no_permission", "code": -4009, "message": "主人设置了权限", "mode": "http"},
                {"status": "visited", "code": 0, "message": "ok", "mode": "http"},
            ]
            res = task.run(
                self._ctx(
                    config_updates={
                        "qzone_visit_targets": ["10001", "200001", "200002"],
                        "qzone_visit_max_count": 1,
                    }
                )
            )
        self.assertEqual(res.status, "success")
        self.assertEqual(res.details["visited_uins"], ["200002"])
        self.assertEqual(res.details["no_permission_uins"], ["200001"])

        # 仅记录成功访问的 200002；再次运行 200002 被去重跳过
        with patch("qqdaily.tasks.qzone_visit.visit_qzone_home_http") as m_visit2:
            res_dry = task.run(
                self._ctx(
                    config_updates={"qzone_visit_targets": ["200002"]},
                    dry_run=True,
                )
            )
        self.assertEqual(res_dry.status, "skipped")
        m_visit2.assert_not_called()

    def test_visit_falls_back_to_friend_list_prioritizing_online(self):
        task = QzoneVisitTask(sleep_fn=lambda _s: None)
        friends = [
            {"uin": "300001", "name": "离线好友", "online": 0},
            {"uin": "300002", "name": "在线好友", "online": 1},
        ]
        with (
            patch("qqdaily.tasks.qzone_visit.fetch_qzone_friends", return_value=friends),
            patch(
                "qqdaily.tasks.qzone_visit.visit_qzone_home_http",
                return_value={"status": "visited", "code": 0, "message": "ok", "mode": "http"},
            ) as m_visit,
        ):
            res = task.run(self._ctx(config_updates={"qzone_visit_targets": [], "qzone_visit_max_count": 1}))
        self.assertEqual(res.status, "success")
        self.assertEqual(res.details["visited_uins"], ["300002"])
        self.assertEqual(m_visit.call_args.args[1], "300002")


class TestQunCheckinTask(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = AppStore(self.tmp.name)
        self.cookies = [
            {"name": "skey", "value": "@QUN_SKEY", "domain": ".qq.com"},
            {"name": "p_skey", "value": "QUN_PSKEY", "domain": ".qun.qq.com"},
        ]
        self.fake_groups = {
            "ok": True,
            "total": 2,
            "create_count": 1,
            "manage_count": 0,
            "join_count": 1,
            "groups": [
                {"gc": "900001", "gn": "测试群A", "role": "create"},
                {"gc": "900002", "gn": "测试群B", "role": "join"},
            ],
        }

    def tearDown(self):
        self.tmp.cleanup()

    def _ctx(self, config_updates=None, **kwargs) -> TaskContext:
        cfg = self.store.load_config()
        if config_updates:
            cfg.update(config_updates)
        return TaskContext(
            uin="10001",
            cookies=self.cookies,
            store=self.store,
            config=cfg,
            log_fn=lambda _m: None,
            **kwargs,
        )

    def test_qun_empty_whitelist_skips_with_group_preview(self):
        task = QunCheckinTask(sleep_fn=lambda _s: None)
        with patch("qqdaily.tasks.qun_checkin.fetch_group_list", return_value=self.fake_groups):
            res = task.run(self._ctx())
        self.assertEqual(res.status, "skipped")
        self.assertEqual(res.details["groups_total"], 2)
        self.assertEqual(len(res.details["groups_preview"]), 2)

    def test_qun_retcode2_restriction_short_circuits_without_poisoning(self):
        task = QunCheckinTask(sleep_fn=lambda _s: None)
        with (
            patch("qqdaily.tasks.qun_checkin.fetch_group_list", return_value=self.fake_groups),
            patch(
                "qqdaily.tasks.qun_checkin.probe_web_checkin_support",
                return_value={"supported": False, "retcode": 2, "reason": "restricted"},
            ),
            patch("qqdaily.tasks.qun_checkin.publish_qun_checkin") as m_pub,
        ):
            res = task.run(
                self._ctx(
                    config_updates={
                        "qun_checkin_groups": ["900001"],
                        "qun_checkin_mode": "web",
                    }
                )
            )

        self.assertEqual(res.status, "failed")
        self.assertFalse(res.details["web_checkin_supported"])
        m_pub.assert_not_called()
        self.assertFalse(self.store.has_task_done_today("10001", "qun_checkin"))

    def test_qun_mock_supported_success_and_idempotency(self):
        task = QunCheckinTask(sleep_fn=lambda _s: None)
        with (
            patch("qqdaily.tasks.qun_checkin.fetch_group_list", return_value=self.fake_groups),
            patch(
                "qqdaily.tasks.qun_checkin.probe_web_checkin_support",
                return_value={"supported": True, "retcode": 0},
            ),
            patch(
                "qqdaily.tasks.qun_checkin.publish_qun_checkin",
                return_value={"ok": True, "retcode": 0, "msg": "ok"},
            ),
        ):
            r_ok = task.run(
                self._ctx(
                    config_updates={
                        "qun_checkin_groups": ["900001"],
                        "qun_checkin_mode": "web",
                    }
                )
            )
            self.assertEqual(r_ok.status, "success")
            self.assertEqual(r_ok.details["checked_groups"], ["900001"])

            r_rep = task.run(
                self._ctx(
                    config_updates={
                        "qun_checkin_groups": ["900001"],
                        "qun_checkin_mode": "web",
                    }
                )
            )
            self.assertEqual(r_rep.status, "skipped")

    def test_qun_message_onebot_and_desktop_channels(self):
        # 1. OneBot HTTP 通道 + {date} 占位符 + token 脱敏 + 按日幂等
        fake_post = MagicMock(
            return_value=MagicMock(status_code=200, json=lambda: {"status": "ok", "retcode": 0, "data": {"message_id": 88}})
        )
        t_ob = QunCheckinTask(sleep_fn=lambda _s: None, http_post=fake_post)
        with patch("qqdaily.tasks.qun_checkin.fetch_group_list", return_value=self.fake_groups):
            r_ob = t_ob.run(
                self._ctx(
                    config_updates={
                        "qun_checkin_groups": ["900001"],
                        "qun_checkin_message": "打卡 {date}",
                        "qun_checkin_napcat_sign": False,
                        "onebot_http_url": "http://127.0.0.1:3000",
                        "onebot_access_token": "OB_SECRET_999",
                    }
                )
            )
        self.assertEqual(r_ob.status, "success")
        self.assertEqual(r_ob.details["channel"], "onebot")
        self.assertIn("打卡 ", r_ob.details["message_text"])
        self.assertNotIn("{date}", r_ob.details["message_text"])
        self.assertEqual(fake_post.call_args.kwargs["json"]["group_id"], 900001)
        self.assertEqual(fake_post.call_args.kwargs["headers"]["Authorization"], "Bearer OB_SECRET_999")

        # OneBot 异常脱敏校验
        err_post = MagicMock(side_effect=RuntimeError("Bearer OB_SECRET_999 connection refused"))
        with self.assertRaises(DesktopQQError) as exc_ctx:
            send_onebot_group_msg("http://127.0.0.1:3000", "900001", "hi", access_token="OB_SECRET_999", http_post=err_post)
        self.assertNotIn("OB_SECRET_999", str(exc_ctx.exception))

        # 2. 未配置 OneBot 时默认走 desktop 通道（本机 QQ 窗口）
        fake_auto = MagicMock()
        fake_auto.send_group_message.return_value = {"channel": "desktop", "group_id": "900002", "sent": True}
        t_desk = QunCheckinTask(sleep_fn=lambda _s: None, desktop_automator_factory=lambda: fake_auto)
        with patch("qqdaily.tasks.qun_checkin.fetch_group_list", return_value=self.fake_groups):
            r_desk = t_desk.run(
                self._ctx(
                    config_updates={
                        "qun_checkin_groups": ["900002"],
                        "qun_checkin_message": "早安签到",
                    }
                )
            )
        self.assertEqual(r_desk.status, "success")
        self.assertEqual(r_desk.details["channel"], "desktop")
        fake_auto.send_group_message.assert_called_once()

        # 3. 桌面未开启无障碍树时中止且不毒化幂等
        bad_auto = WindowsQQAutomator(ps_runner=lambda _s, _a, _t: {"ok": False, "interactive_count": 0})
        t_bad = QunCheckinTask(sleep_fn=lambda _s: None, desktop_automator_factory=lambda: bad_auto)
        with patch("qqdaily.tasks.qun_checkin.fetch_group_list", return_value=self.fake_groups):
            r_bad = t_bad.run(
                self._ctx(
                    config_updates={
                        "qun_checkin_groups": ["900002"],
                        "qun_checkin_message": "早安签到",
                    },
                    force=True,
                )
            )
        self.assertEqual(r_bad.status, "failed")
        self.assertTrue(r_bad.details["unavailable_aborted"])
        self.assertIn("--force-renderer-accessibility", r_bad.message)


class TestCLIExtended(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = AppStore(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_cli_tasks_level_run_all_overrides_and_status_redaction(self):
        runner = TaskRunner(store=self.store)

        # 1. tasks 子命令
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code_tasks = cli_main(["tasks"], runner=runner)
        self.assertEqual(code_tasks, 0)
        out_tasks = buf.getvalue()
        self.assertIn("18", out_tasks)
        self.assertIn("card_like", out_tasks)
        self.assertIn("ti_signin", out_tasks)
        self.assertIn("big_vip", out_tasks)
        self.assertIn("qzone_browse", out_tasks)

        # 2. level 子命令
        fake_lvl = {
            "uin": "12345",
            "level": 84,
            "rank": 38,
            "upgrade_days": 120,
            "cur_level_days": 53,
            "cur_level_total_days": 173,
            "vip_speed_rate": 55,
            "nickname": "测试号",
            "tasks": [{"task_id": "3", "status": 1, "title": "去日签卡打一次卡+0.5天", "sub_title": "每日上限0.5天"}],
        }
        buf_lvl = io.StringIO()
        with (
            patch.object(runner, "fetch_qq_level", return_value=fake_lvl) as m_lvl,
            contextlib.redirect_stdout(buf_lvl),
        ):
            code_lvl = cli_main(["level", "--uin", "12345"], runner=runner)
        self.assertEqual(code_lvl, 0)
        m_lvl.assert_called_once_with("12345")
        self.assertIn("LV.84", buf_lvl.getvalue())

        # 3. run --all + 全部 5 项新覆盖参数
        with patch.object(runner, "run_tasks", return_value=[]) as m_run:
            code_all = cli_main(
                [
                    "run",
                    "--uin",
                    "12345",
                    "--all",
                    "--dry-run",
                    "--visit-targets",
                    "20001,20002",
                    "--max-visits",
                    "3",
                    "--qun-groups",
                    "90001,90002",
                    "--whitelist",
                    "30001",
                    "--auto-exchange-level",
                ],
                runner=runner,
            )
        self.assertEqual(code_all, 0)
        self.assertEqual(len(m_run.call_args.args[1]), 18)
        ov = m_run.call_args.kwargs["overrides"]
        self.assertEqual(ov["qzone_visit_targets"], ["20001", "20002"])
        self.assertEqual(ov["qzone_visit_max_count"], 3)
        self.assertEqual(ov["qun_checkin_groups"], ["90001", "90002"])
        self.assertEqual(ov["add_friend_whitelist"], ["30001"])
        self.assertIs(ov["music_auto_exchange_level"], True)

        # 未传 --auto-exchange-level 时不写入覆盖
        with patch.object(runner, "run_tasks", return_value=[]) as m_run2:
            cli_main(["run", "--uin", "12345", "--tasks", "music", "--dry-run"], runner=runner)
        self.assertNotIn("music_auto_exchange_level", m_run2.call_args.kwargs["overrides"])

        # 4. status 扩展任务汇总与零敏感字段泄露
        self.store.save_music_session("12345", {"musicid": "12345", "musickey": "MK_CLI_SECRET"})
        self.store.save_bodian_credentials("12345", {"uid": "99", "token": "BD_CLI_SECRET", "device_id": "d1"})
        self.store.record_task_done("12345", "ti_signin", {"total_days": 34})
        self.store.record_added_friends("12345", ["30001"])
        buf_st = io.StringIO()
        with contextlib.redirect_stdout(buf_st):
            code_st = cli_main(["status", "--uin", "12345"], runner=runner)
        self.assertEqual(code_st, 0)
        st_text = buf_st.getvalue()
        self.assertIn("ti_signin", st_text)
        self.assertIn("add_friend", st_text)
        self.assertNotIn("MK_CLI_SECRET", st_text)
        self.assertNotIn("BD_CLI_SECRET", st_text)


class TestGUIExtended(unittest.TestCase):
    def test_gui_badges_three_tabs_save_clamp_level_and_bodian_qr_redaction(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = AppStore(tmp)
            runner = TaskRunner(store=store)
            root = tk.Tk()
            root.withdraw()
            app = QQDailyApp(root=root, runner=runner)
            root.update_idletasks()

            try:
                # 1. 阶段徽章与受限卡片检查
                self.assertIn("[P1]", app.task_status_vars["ti_signin"].get())
                self.assertIn("[P2]", app.task_status_vars["welfare"].get())
                self.assertIn("[P2]", app.task_status_vars["card_like"].get())
                self.assertIn("[P2]", app.task_status_vars["friend_fire"].get())
                self.assertIn("[受限]", app.task_status_vars["miniapp"].get())
                self.assertEqual(len(app.config_notebook.tabs()), 3)

                # 2. 三选项卡保存配置与 add_friend_max_count 硬封顶 3
                app.account_var.set("Tester (12345)")
                app.visit_targets_var.set("200001, 200002")
                app.visit_max_var.set(4)
                app.qun_groups_var.set("900001")
                app.qun_msg_var.set("每日自动报数 {date}")
                app.onebot_url_var.set("http://127.0.0.1:3000")
                app.onebot_token_var.set("GUI_OB_SECRET")
                app.add_friend_use_official_bots_var.set(True)
                app.add_friend_auto_delete_bot_var.set(False)
                app.add_friend_whitelist_var.set("300001, 300002")
                app.add_friend_max_var.set(9)
                app.add_friend_msg_var.set("测试小号附言")
                app.music_auto_exchange_var.set(False)
                saved = app._save_ui_config(silent=True)
                self.assertEqual(saved["add_friend_max_count"], 3)
                self.assertEqual(saved["add_friend_message"], "测试小号附言")
                self.assertEqual(saved["qzone_visit_targets"], ["200001", "200002"])
                self.assertEqual(saved["qun_checkin_groups"], ["900001"])
                self.assertEqual(saved["qun_checkin_message"], "每日自动报数 {date}")
                self.assertEqual(saved["onebot_http_url"], "http://127.0.0.1:3000")
                self.assertEqual(saved["onebot_access_token"], "GUI_OB_SECRET")
                self.assertTrue(saved["add_friend_use_official_bots"])
                self.assertFalse(saved["add_friend_auto_delete_bot"])

                # 3. _handle_level_info 更新状态与日志
                app._handle_level_info(
                    {
                        "level": 84,
                        "rank": 38,
                        "upgrade_days": 120,
                        "cur_level_days": 53,
                        "cur_level_total_days": 173,
                        "vip_speed_rate": 55,
                        "nickname": "GUI测试",
                        "tasks": [{"task_id": "3", "status": 1, "title": "去日签卡打一次卡+0.5天", "sub_title": "每日上限0.5天"}],
                    }
                )
                self.assertIn("LV.84", app.level_var.get())
                self.assertIn("1/1", app.level_var.get())

                # 4. bodian_qr_confirmed 队列事件落盘且日志零明文 token 泄露
                secret_bd_tok = "GUI_SECRET_BODIAN_TOKEN_777"
                fake_dlg = MagicMock()
                fake_dlg.winfo_exists.return_value = False
                st_var = tk.StringVar()
                app._ui_queue.put(
                    (
                        "bodian_qr_confirmed",
                        (
                            fake_dlg,
                            st_var,
                            {
                                "uid": "666888",
                                "token": secret_bd_tok,
                                "device_id": "dev_gui_1",
                                "nickname": "波点GUI",
                            },
                        ),
                    )
                )
                app._poll_queue()
                self.assertEqual(app.bodian_uid_var.get(), "666888")
                self.assertEqual(store.get_bodian_credentials("12345")["bodian_uid"], "666888")
                log_content = app.log_text.get("1.0", tk.END)
                self.assertIn("666888", log_content)
                self.assertNotIn(secret_bd_tok, log_content)
            finally:
                app.on_close()


class TestBigVipTask(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = AppStore(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _ctx(self, **kwargs):
        cookies = [{"name": "p_skey", "value": "psk_bv", "domain": ".qzone.qq.com"}]
        return TaskContext(
            uin="10001",
            cookies=cookies,
            store=self.store,
            config=self.store.load_config(),
            log_fn=lambda _m: None,
            **kwargs,
        )

    def test_big_vip_dry_run_signin_visitor_mentor_express_and_idempotency(self):
        task = BigVipTask()
        r_dry = task.run(self._ctx(dry_run=True))
        self.assertEqual(r_dry.status, "skipped")
        self.assertIn("Dry-Run", r_dry.message)

        # 初次拉取 -> 签到/访客/师徒(已绑定)执行 -> 刷新待领奖 -> ExpressPrize 全部成功
        task_list_initial = {
            "code": 0,
            "data": {
                "infos": [
                    {"taskID": "task_login_in_qq_big_vip_website", "title": "大会员官网签到", "state": 0},
                    {"taskID": "task_browse_act_to_1_visitor", "title": "登录我的访客", "state": 0},
                    {"taskID": "task_qq_big_vip_relationship_sign_in", "title": "师徒打卡", "state": 0},
                    {"taskID": "task_share_qq_big_vip_website", "title": "分享官网", "state": 0},
                ],
                "extInfo": {"maxGrowthScore": "35"},
            },
        }
        task_list_refreshed = {
            "code": 0,
            "data": {
                "infos": [
                    {"taskID": "task_login_in_qq_big_vip_website", "title": "大会员官网签到", "state": 1},
                    {"taskID": "task_browse_act_to_1_visitor", "title": "登录我的访客", "state": 1},
                    {"taskID": "task_qq_big_vip_relationship_sign_in", "title": "师徒打卡", "state": 1},
                    {"taskID": "task_share_qq_big_vip_website", "title": "分享官网", "state": 0},
                ],
            },
        }
        get_calls = {"list": 0, "visitor": 0}

        def _mock_get(url, **kwargs):
            if "GetTaskInfos" in url:
                get_calls["list"] += 1
                payload = task_list_initial if get_calls["list"] == 1 else task_list_refreshed
                return MagicMock(status_code=200, json=lambda p=payload: p)
            if "SearchIdentify" in url:
                return MagicMock(status_code=200, json=lambda: {"ret": 0, "data": {"iIdentifyType": 1}})
            if "qzone/visitor" in url:
                get_calls["visitor"] += 1
                return MagicMock(status_code=200, text="ok")
            raise AssertionError(f"unexpected GET {url}")

        post_bodies = []

        def _mock_post(url, **kwargs):
            post_bodies.append((url, kwargs.get("json")))
            if "ExecAct" in url:
                return MagicMock(status_code=200, json=lambda: {"Code": 0, "Msg": "", "Data": '{"bill_no":"b1"}'})
            if "ExpressPrize" in url:
                return MagicMock(status_code=200, json=lambda: {"code": 0, "message": "succ", "data": {"code": 0, "msg": ""}})
            raise AssertionError(f"unexpected POST {url}")

        with patch("qqdaily.tasks.big_vip.requests.get", side_effect=_mock_get), patch(
            "qqdaily.tasks.big_vip.requests.post", side_effect=_mock_post
        ):
            r_ok = task.run(self._ctx())

        self.assertEqual(r_ok.status, "success")
        self.assertEqual(get_calls["visitor"], 1)
        self.assertEqual(r_ok.details["actions_done"], ["大会员官网签到", "登录我的访客", "师徒打卡"])
        self.assertEqual(r_ok.details["claimed"], ["大会员官网签到", "登录我的访客", "师徒打卡"])
        self.assertTrue(any("分享官网" in s for s in r_ok.details["skipped_subtasks"]))
        # 验证未配置接收者时绝不发送分享请求，且 ExecAct 使用大写 SubActId
        exec_ids = [b["SubActId"] for u, b in post_bodies if "ExecAct" in u]
        self.assertEqual(exec_ids, ["102920_9822d87a", "102921_9d92dbdd"])

        # 第二次运行按日幂等跳过
        r_dup = task.run(self._ctx())
        self.assertEqual(r_dup.status, "skipped")
        self.assertIn("已完成", r_dup.message)

    def test_big_vip_failure_does_not_poison_idempotency(self):
        task = BigVipTask()
        with patch("qqdaily.tasks.big_vip.requests.get", side_effect=RuntimeError("network down")):
            r_fail = task.run(self._ctx(force=True))
        self.assertEqual(r_fail.status, "failed")
        self.assertEqual(self.store.get_task_state_today("10001", "big_vip"), {})
        self.assertFalse(self.store.has_task_done_today("10001", "big_vip"))


class TestQzoneBrowseTask(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = AppStore(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _ctx(self, **kwargs):
        return TaskContext(
            uin="10001",
            cookies=[{"name": "p_skey", "value": "psk_qb", "domain": ".qzone.qq.com"}],
            store=self.store,
            config=self.store.load_config(),
            log_fn=lambda _m: None,
            **kwargs,
        )

    def test_qzone_browse_dry_run_success_honest_note_and_anti_poisoning(self):
        task = QzoneBrowseTask()
        r_dry = task.run(self._ctx(dry_run=True))
        self.assertEqual(r_dry.status, "skipped")
        self.assertEqual(r_dry.details["blind_box"], "requires_mobile_qq_jsbridge")

        # 浏览器未加载到动态时不写入完成标记
        fake_empty = MagicMock()
        fake_empty.eval_js.side_effect = [None, None, None, None, None, 0, None, None, None, None, None, None, 0]
        ctx_empty = self._ctx()
        ctx_empty._browser = fake_empty
        r_zero = task.run(ctx_empty)
        self.assertEqual(r_zero.status, "failed")
        self.assertEqual(self.store.get_task_state_today("10001", "qzone_browse"), {})
        self.assertFalse(self.store.has_task_done_today("10001", "qzone_browse"))

        # 移动端直接加载 >= 10 条动态成功并记录幂等
        fake_ok = MagicMock()
        fake_ok.eval_js.side_effect = [None, None, None, None, None, 12]
        ctx_ok = self._ctx()
        ctx_ok._browser = fake_ok
        r_ok = task.run(ctx_ok)
        self.assertEqual(r_ok.status, "success")
        self.assertEqual(r_ok.details["browsed_count"], 12)
        self.assertEqual(r_ok.details["blind_box"], "requires_mobile_qq_jsbridge")
        self.assertTrue(self.store.get_task_state_today("10001", "qzone_browse")["success"])

        r_dup = task.run(self._ctx())
        self.assertEqual(r_dup.status, "skipped")


class TestDesktopQQHelpers(unittest.TestCase):
    def test_onebot_validation_redaction_and_uia_precheck(self):
        with self.assertRaises(ValueError):
            send_onebot_group_msg("not_a_url", "123456", "hi")
        with self.assertRaises(ValueError):
            send_onebot_group_msg("http://127.0.0.1:3000", "abc", "hi")
        with self.assertRaises(ValueError):
            send_onebot_group_msg("http://127.0.0.1:3000", "123456", "   ")

        sanitized = sanitize_onebot_error("http://127.0.0.1:3000?access_token=SEC_AAA token=SEC_CCC Authorization: Bearer SEC_BBB")
        self.assertNotIn("SEC_AAA", sanitized)
        self.assertNotIn("SEC_BBB", sanitized)
        self.assertNotIn("SEC_CCC", sanitized)

        auto_fail = WindowsQQAutomator(ps_runner=lambda _s, _a, _t: {"ok": False, "interactive_count": 0, "reason": "no_interactive_controls"})
        with self.assertRaises(DesktopQQUnavailableError):
            auto_fail.inspect_qq_uia()

        auto_ok = WindowsQQAutomator(
            ps_runner=lambda _s, _a, _t: {"ok": True, "interactive_count": 6, "hwnd": 100, "title": "QQ", "clicked": "添加"}
        )
        info = auto_ok.inspect_qq_uia()
        self.assertEqual(info["interactive_count"], 6)
        with (
            patch("qqdaily.desktop_qq.clipboard_preserve"),
            patch("qqdaily.desktop_qq.set_clipboard_text"),
            patch("qqdaily.desktop_qq.send_hotkey"),
            patch("qqdaily.desktop_qq.time.sleep"),
        ):
            r_msg = auto_ok.send_group_message("123456", "每日打卡")
            r_add = auto_ok.add_bot_friend("2854196310")
        self.assertTrue(r_msg["sent"])
        self.assertEqual(r_add["status"], "sent")


if __name__ == "__main__":
    unittest.main()
