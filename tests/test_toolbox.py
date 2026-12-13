"""群与社交工具箱（批量改群昵称、改好友备注、数据导出、严格防误退、在线状态）离线单元测试。"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock

# 在精简标准库 Python 环境下提供轻量化 requests 桩，确保离线测试可运行；
# 若系统已安装真实 requests，则直接使用真实模块。
if "requests" not in sys.modules:
    try:
        import requests  # type: ignore  # noqa: F401
    except ImportError:
        _req_stub = types.ModuleType("requests")

        class _StubRequestException(Exception):
            pass

        _req_stub.RequestException = _StubRequestException  # type: ignore[attr-defined]
        _req_stub.get = lambda *a, **kw: None  # type: ignore[attr-defined]
        _req_stub.post = lambda *a, **kw: None  # type: ignore[attr-defined]
        sys.modules["requests"] = _req_stub

try:
    import tkinter as tk  # type: ignore
except ImportError:
    tk = None  # type: ignore[assignment]

from qqdaily.desktop_qq import (
    DesktopQQError,
    fetch_onebot_group_member_info,
    fetch_onebot_group_member_list,
    set_napcat_friend_remark,
    set_napcat_online_status,
    set_onebot_group_card,
    set_onebot_group_leave,
)
from qqdaily.store import AppStore
from qqdaily.toolbox import (
    FRIEND_EXPORT_COLUMNS,
    GROUP_EXPORT_COLUMNS,
    build_friend_remark_plan,
    build_group_card_plan,
    build_rollback_plan,
    compute_target_text,
    execute_batch_friend_remarks,
    execute_batch_group_cards,
    execute_batch_group_leave,
    export_rows_to_csv,
    export_rows_to_json,
    format_unix_ts,
    load_groups_with_self_cards,
    render_template,
    resolve_onebot_self_uin,
    utf8_byte_len,
)


def _fake_http_ok(data=None, *, status_code=200, retcode=0, wording=""):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = {
        "status": "ok" if retcode == 0 else "failed",
        "retcode": retcode,
        "data": data,
        "wording": wording,
    }
    return resp


class TestToolboxOneBotAPI(unittest.TestCase):
    def test_fetch_group_member_info_and_list_sorting(self):
        captured: list[tuple[str, dict]] = []

        def fake_post(url, **kwargs):
            captured.append((url, kwargs.get("json") or {}))
            if url.endswith("/get_group_member_info"):
                return _fake_http_ok(
                    {
                        "group_id": 123456,
                        "user_id": 10001,
                        "nickname": "测试号",
                        "card": "群名片A",
                        "role": "admin",
                        "title": "头衔",
                        "level": "12",
                        "join_time": 1700000000,
                        "last_sent_time": 1700001000,
                    }
                )
            return _fake_http_ok(
                [
                    {"user_id": 20002, "nickname": "成员2", "role": "member", "card": ""},
                    {"user_id": 10002, "nickname": "管理1", "role": "admin", "card": "管"},
                    {"user_id": 10001, "nickname": "群主", "role": "owner", "card": "主"},
                    {"user_id": 10001, "nickname": "重复群主", "role": "owner", "card": "dup"},
                ]
            )

        info = fetch_onebot_group_member_info(
            "http://127.0.0.1:3000", "123456", "10001", no_cache=True, access_token="TOK", http_post=fake_post
        )
        self.assertEqual(info["card"], "群名片A")
        self.assertEqual(info["role"], "admin")
        self.assertEqual(captured[0][1]["no_cache"], True)

        members = fetch_onebot_group_member_list("http://127.0.0.1:3000", "123456", http_post=fake_post)
        self.assertEqual([m["user_id"] for m in members], ["10001", "10002", "20002"])
        self.assertEqual([m["role"] for m in members], ["owner", "admin", "member"])

    def test_set_group_card_and_friend_remark_allow_empty_clear(self):
        payloads: list[tuple[str, dict]] = []

        def fake_post(url, **kwargs):
            payloads.append((url, kwargs.get("json") or {}))
            return _fake_http_ok({})

        r1 = set_onebot_group_card("http://127.0.0.1:3000", "88888", "10001", "", http_post=fake_post)
        r2 = set_napcat_friend_remark("http://127.0.0.1:3000", "10002", None, http_post=fake_post)

        self.assertEqual(r1["card"], "")
        self.assertEqual(r2["remark"], "")
        self.assertEqual(payloads[0][1], {"group_id": 88888, "user_id": 10001, "card": ""})
        self.assertEqual(payloads[1][1], {"user_id": 10002, "remark": ""})

    def test_set_group_leave_forbids_dismiss_and_sanitizes_token(self):
        with self.assertRaises(ValueError):
            set_onebot_group_leave("http://127.0.0.1:3000", "88888", is_dismiss=True)

        captured: list[dict] = []

        def fake_post(_url, **kwargs):
            captured.append(kwargs.get("json") or {})
            return _fake_http_ok({})

        res = set_onebot_group_leave("http://127.0.0.1:3000", "88888", http_post=fake_post)
        self.assertTrue(res["left"])
        self.assertEqual(captured[0], {"group_id": 88888, "is_dismiss": False})

        def err_post(_url, **_kw):
            raise RuntimeError("Bearer SECRET_ABC_999 failed")

        with self.assertRaises(DesktopQQError) as ctx:
            set_napcat_online_status("http://127.0.0.1:3000", 10, 1018, 50, access_token="SECRET_ABC_999", http_post=err_post)
        self.assertNotIn("SECRET_ABC_999", str(ctx.exception))

        with self.assertRaises(ValueError):
            set_napcat_online_status("http://127.0.0.1:3000", 10, 1000, 120)


class TestToolboxRuleEngine(unittest.TestCase):
    def test_template_replace_clear_override_and_byte_limit(self):
        self.assertEqual(
            render_template("[{group_name}] {old_card} {unknown}", {"group_name": "测试群", "old_card": "张三"}),
            "[测试群] 张三 {unknown}",
        )
        self.assertEqual(
            compute_target_text(
                "replace",
                old_value="【2025】老王",
                variables={"date": "2026"},
                find_text=r"【\d+】",
                replace_text="[{date}]",
                use_regex=True,
            ),
            "[2026]老王",
        )
        with self.assertRaises(ValueError):
            compute_target_text("replace", old_value="abc", variables={}, find_text="[unclosed", replace_text="x", use_regex=True)

        rows = [
            {"group_id": "10001", "group_name": "群一", "card": "老王", "nickname": "小王", "role": "member"},
            {"group_id": "10002", "group_name": "群二", "card": "相同", "nickname": "小王", "role": "admin"},
            {"group_id": "10003", "group_name": "群三", "card": "", "nickname": "小王", "role": "member"},
        ]
        plan = build_group_card_plan(
            rows,
            mode="set",
            template="相同",
            overrides={"10003": "超长测试名片" * 8},
            skip_unchanged=True,
            date_str="2026-12-14",
        )
        self.assertEqual(plan[0]["action"], "update")
        self.assertEqual(plan[0]["new_value"], "相同")
        self.assertEqual(plan[1]["action"], "skip_unchanged")
        self.assertTrue(plan[2]["has_override"])
        self.assertTrue(plan[2]["over_limit"])
        self.assertGreater(utf8_byte_len(plan[2]["new_value"]), 60)

        f_plan = build_friend_remark_plan(
            [{"user_id": "20001", "nickname": "Alice", "remark": "旧备注"}],
            mode="clear",
            skip_unchanged=True,
        )
        self.assertEqual(f_plan[0]["action"], "clear")
        self.assertEqual(f_plan[0]["new_value"], "")


class TestToolboxStoreBackups(unittest.TestCase):
    def test_backup_crud_isolation_and_trim(self):
        with tempfile.TemporaryDirectory() as td:
            store = AppStore(td)
            for i in range(4):
                store.save_toolbox_backup(
                    "10001",
                    "group_card",
                    [{"target_id": f"8000{i}", "name": f"G{i}", "old_value": "A", "new_value": "B"}],
                    note=f"snap-{i}",
                    max_keep=2,
                )
            store.save_toolbox_backup(
                "10001",
                "friend_remark",
                [{"target_id": "90001", "name": "F1", "old_value": "R1", "new_value": "R2"}],
            )
            store.save_toolbox_backup(
                "20002",
                "group_card",
                [{"target_id": "70001", "name": "G9", "old_value": "X", "new_value": "Y"}],
            )

            snaps = store.list_toolbox_backups("10001", "group_card")
            self.assertEqual(len(snaps), 2)
            self.assertEqual(snaps[0]["note"], "snap-3")

            got = store.get_toolbox_backup("10001", "group_card", snaps[1]["id"])
            self.assertIsNotNone(got)
            assert got is not None
            self.assertEqual(got["items"][0]["old_value"], "A")

            self.assertTrue(store.delete_toolbox_backup("10001", "group_card", snaps[0]["id"]))
            self.assertEqual(len(store.list_toolbox_backups("10001", "group_card")), 1)
            self.assertEqual(len(store.list_toolbox_backups("10001", "friend_remark")), 1)
            self.assertEqual(len(store.list_toolbox_backups("20002", "group_card")), 1)


class TestToolboxBatchExecutors(unittest.TestCase):
    def test_dry_run_auto_backup_failure_retry_cancel_and_rollback(self):
        with tempfile.TemporaryDirectory() as td:
            store = AppStore(td)
            plan = build_group_card_plan(
                [
                    {"group_id": "10001", "group_name": "群1", "card": "原1", "nickname": "我", "role": "member"},
                    {"group_id": "10002", "group_name": "群2", "card": "原2", "nickname": "我", "role": "member"},
                    {"group_id": "10003", "group_name": "群3", "card": "新名", "nickname": "我", "role": "member"},
                ],
                mode="set",
                template="新名",
                skip_unchanged=True,
            )

            calls: list[tuple[str, str]] = []
            dry_res = execute_batch_group_cards(
                "http://127.0.0.1:3000",
                "99999",
                plan,
                store=store,
                dry_run=True,
                card_setter=lambda _u, gid, _uid, card, **_kw: calls.append((gid, card)) or {},
                sleep_fn=lambda _s: None,
            )
            self.assertTrue(dry_res["dry_run"])
            self.assertEqual(dry_res["planned"], 2)
            self.assertEqual(calls, [])
            self.assertEqual(store.list_toolbox_backups("99999", "group_card"), [])

            # 第二条模拟失败，验证失败收集、不跳过、且修改前已自动创建快照
            def flaky_setter(_u, gid, _uid, card, **_kw):
                calls.append((gid, card))
                if gid == "10002":
                    raise DesktopQQError("权限不足")
                return {"group_id": gid, "card": card}

            real_res = execute_batch_group_cards(
                "http://127.0.0.1:3000",
                "99999",
                plan,
                store=store,
                auto_backup=True,
                batch_size=1,
                card_setter=flaky_setter,
                sleep_fn=lambda _s: None,
            )
            self.assertEqual(len(real_res["succeeded"]), 1)
            self.assertEqual(len(real_res["failed"]), 1)
            self.assertEqual(real_res["failed"][0]["target_id"], "10002")
            self.assertTrue(bool(real_res["backup_id"]))

            # 用快照生成回滚计划并执行恢复
            snap = store.get_toolbox_backup("99999", "group_card", real_res["backup_id"])
            assert snap is not None
            rb_plan = build_rollback_plan(snap, current_map={"10001": "新名", "10002": "原2"}, skip_unchanged=True)
            self.assertEqual([x["action"] for x in rb_plan], ["update", "skip_unchanged"])

            rb_calls: list[tuple[str, str]] = []
            rb_res = execute_batch_group_cards(
                "http://127.0.0.1:3000",
                "99999",
                rb_plan,
                auto_backup=False,
                card_setter=lambda _u, gid, _uid, card, **_kw: rb_calls.append((gid, card)) or {},
                sleep_fn=lambda _s: None,
            )
            self.assertEqual(len(rb_res["succeeded"]), 1)
            self.assertEqual(rb_calls, [("10001", "原1")])

            # 取消中断验证
            ev = threading.Event()
            ev.set()
            cancel_res = execute_batch_friend_remarks(
                "http://127.0.0.1:3000",
                "99999",
                [{"target_id": "50001", "name": "友1", "old_value": "A", "new_value": "B", "action": "update"}],
                cancel_event=ev,
                remark_setter=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("should not run")),
                sleep_fn=lambda _s: None,
            )
            self.assertTrue(cancel_res["cancelled"])

    def test_load_groups_and_resolve_uin_mismatch(self):
        with self.assertRaises(DesktopQQError):
            resolve_onebot_self_uin(
                "http://127.0.0.1:3000",
                preferred_uin="11111",
                probe_fn=lambda *_a, **_kw: {"ok": True, "online": True, "user_id": "22222"},
            )

        rows = load_groups_with_self_cards(
            "http://127.0.0.1:3000",
            "22222",
            group_list_fn=lambda *_a, **_kw: [
                {"group_id": "10001", "group_name": "群A", "member_count": 10, "max_member_count": 200},
                {"group_id": "10002", "group_name": "群B", "member_count": 20, "max_member_count": 200},
            ],
            member_info_fn=lambda _u, gid, _uid, **_kw: (
                {"card": "我的名片", "nickname": "昵称", "role": "owner"}
                if gid == "10001"
                else (_ for _ in ()).throw(DesktopQQError("timeout"))
            ),
        )
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["card"], "我的名片")
        self.assertEqual(rows[0]["role_label"], "群主")
        self.assertIn("timeout", rows[1]["fetch_error"])


class TestToolboxGroupLeaveGuardrails(unittest.TestCase):
    def test_owner_skipped_and_confirm_token_required(self):
        groups = [
            {"group_id": "10001", "group_name": "我的群", "role": "owner"},
            {"group_id": "10002", "group_name": "水群A", "role": "member"},
            {"group_id": "10003", "group_name": "水群B", "role": "admin"},
        ]

        # 缺少或错误确认口令拒绝执行
        with self.assertRaises(ValueError):
            execute_batch_group_leave(
                "http://127.0.0.1:3000",
                "99999",
                groups,
                confirm_token="WRONG",
                leave_fn=lambda *_a, **_kw: {},
                sleep_fn=lambda _s: None,
            )

        # Dry-Run 不需要口令且零调用
        dry = execute_batch_group_leave(
            "http://127.0.0.1:3000",
            "99999",
            groups,
            dry_run=True,
            leave_fn=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("dry_run must not call leave_fn")),
            sleep_fn=lambda _s: None,
        )
        self.assertEqual(dry["planned"], 2)
        self.assertEqual(len(dry["skipped_owner"]), 1)

        # 正确口令仅退出非群主群，且强制 is_dismiss=False
        left_calls: list[tuple[str, bool]] = []
        res = execute_batch_group_leave(
            "http://127.0.0.1:3000",
            "99999",
            groups,
            confirm_token="2",
            leave_fn=lambda _u, gid, *, is_dismiss=False, **_kw: left_calls.append((gid, is_dismiss)) or {},
            sleep_fn=lambda _s: None,
        )
        self.assertEqual(len(res["skipped_owner"]), 1)
        self.assertEqual(left_calls, [("10002", False), ("10003", False)])


class TestToolboxExport(unittest.TestCase):
    def test_csv_utf8_bom_and_json_export(self):
        self.assertEqual(format_unix_ts(0), "")
        self.assertRegex(format_unix_ts(1700000000), r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

        with tempfile.TemporaryDirectory() as td:
            csv_path = Path(td) / "groups.csv"
            json_path = Path(td) / "friends.json"
            rows = [
                {
                    "group_id": "10001",
                    "group_name": '测试,群"一"',
                    "member_count": 50,
                    "max_member_count": 200,
                    "self_card": "名片甲",
                    "self_role_label": "成员",
                }
            ]
            export_rows_to_csv(csv_path, rows, GROUP_EXPORT_COLUMNS)
            raw_bytes = csv_path.read_bytes()
            self.assertTrue(raw_bytes.startswith(b"\xef\xbb\xbf"))
            txt = raw_bytes.decode("utf-8-sig")
            self.assertIn("群号,群名称,成员数", txt)
            self.assertIn('"测试,群""一"""', txt)

            frows = [{"user_id": "20001", "nickname": "好友A", "remark": "同学"}]
            export_rows_to_csv(Path(td) / "friends.csv", frows, FRIEND_EXPORT_COLUMNS)
            export_rows_to_json(json_path, frows, meta={"uin": "99999"})
            loaded = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertEqual(loaded["count"], 1)
            self.assertEqual(loaded["meta"]["uin"], "99999")
            self.assertEqual(loaded["items"][0]["remark"], "同学")


class TestToolboxGUISmoke(unittest.TestCase):
    @unittest.skipIf(tk is None, "当前 Python 环境未安装 tkinter，跳过 GUI 冒烟测试")
    def test_gui_toolbox_view_mounts_and_switches(self):
        from qqdaily.gui import QQDailyApp
        from qqdaily.runner import TaskRunner

        with tempfile.TemporaryDirectory() as td:
            root = tk.Tk()
            root.withdraw()
            try:
                app = QQDailyApp(root=root, runner=TaskRunner(store=AppStore(td)))
                self.assertIn("toolbox", app._view_frames)
                self.assertIsNotNone(app._toolbox_view)
                app.switch_view("toolbox")
                self.assertEqual(app._active_view, "toolbox")
                assert app._toolbox_view is not None
                self.assertEqual(len(app._toolbox_view.notebook.tabs()), 5)
                app.switch_view("tasks")
                app.on_close()
            except tk.TclError as exc:
                self.skipTest(f"无显示环境: {exc}")


if __name__ == "__main__":
    unittest.main()
