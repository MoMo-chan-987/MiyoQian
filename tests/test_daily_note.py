# -*- coding: utf-8 -*-
"""实时便笺查询的离线单元测试。"""

from __future__ import annotations

import hashlib
import re
import unittest
from unittest.mock import patch

from miyouqian import constants as c
from miyouqian.cli import build_parser
from miyouqian.core.http import ApiError
from miyouqian.service.daily_note import format_daily_notes_text, query_daily_notes
from miyouqian.tasks.daily_note import (
    DailyNoteError,
    DailyNoteQuery,
    build_note_headers,
    build_note_query,
    format_duration,
    make_api_error,
    normalize_note,
)

ROLE = {
    "game_biz": "hk4e_cn",
    "region": "cn_gf01",
    "region_name": "天空岛",
    "game_uid": "100000001",
    "nickname": "旅行者",
    "level": 60,
}

RAW_NOTE = {
    "current_resin": 43,
    "max_resin": 200,
    "resin_recovery_time": "75077",
    "current_home_coin": 120,
    "max_home_coin": 2000,
    "home_coin_recovery_time": "223337",
    "finished_task_num": 4,
    "total_task_num": 4,
    "is_extra_task_reward_received": True,
    "current_expedition_num": 5,
    "max_expedition_num": 5,
    "remain_resin_discount_num": 1,
    "resin_discount_num_limit": 3,
}

DEVICE = {
    "id": "11111111-2222-3333-4444-555555555555",
    "fp": "abcdefabcdefa",
    "fp_source": "server",
    "fp_time": 1700000000,
    "name": "OnePlus PJD110",
    "model": "PJD110",
    "brand": "OnePlus",
    "os_version": "14",
}

ACCOUNT = {
    "name": "测试账号",
    "region": "cn",
    "cookie": "ltoken_v2=test; ltuid_v2=123",
    "stuid": "123",
    "stoken": "",
    "mid": "",
}


class FakeClient:
    """按顺序返回预设响应，并记录调用，用于替代真实 HTTP。"""

    def __init__(self, responses: list[object]) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, dict]] = []

    def get_json(self, url: str, **kwargs: object) -> dict:
        self.calls.append((url, kwargs))
        if not self.responses:
            raise AssertionError(f"意外的请求: {url}")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        assert isinstance(response, dict)
        return response


def make_config() -> dict:
    return {
        "device": dict(DEVICE),
        "captcha": {"enable": False, "channels": []},
        "features": {},
    }


class NormalizeTests(unittest.TestCase):
    def test_normalize_resin_and_home_coin(self) -> None:
        snapshot = normalize_note(RAW_NOTE, ROLE, fetched_at=1700000000)
        self.assertEqual(snapshot["uid"], "100000001")
        self.assertEqual(snapshot["nickname"], "旅行者")
        self.assertEqual(snapshot["server"], "cn_gf01")
        self.assertEqual(snapshot["server_name"], "天空岛")
        self.assertEqual(
            snapshot["resin"],
            {
                "current": 43,
                "max": 200,
                "recovery_seconds": 75077,
                "full_at": 1700075077,
            },
        )
        self.assertEqual(
            snapshot["home_coin"],
            {
                "current": 120,
                "max": 2000,
                "recovery_seconds": 223337,
                "full_at": 1700223337,
            },
        )
        self.assertEqual(
            snapshot["extra"],
            {
                "commission": {"finished": 4, "total": 4, "extra_reward": True},
                "expedition": {"current": 5, "max": 5},
                "weekly_boss_discount": {"remaining": 1, "limit": 3},
            },
        )

    def test_legacy_home_currency_fields_are_supported(self) -> None:
        raw = {
            "current_resin": 80,
            "max_resin": 200,
            "resin_recovery_time": "0",
            "current_home_currency": 10,
            "max_home_currency": 2400,
            "home_currency_recovery_time": "60",
        }
        snapshot = normalize_note(raw, ROLE, fetched_at=1700000000)
        self.assertEqual(snapshot["resin"]["recovery_seconds"], 0)
        self.assertEqual(snapshot["resin"]["full_at"], 1700000000)
        self.assertEqual(snapshot["home_coin"]["current"], 10)
        self.assertEqual(snapshot["home_coin"]["max"], 2400)
        self.assertEqual(snapshot["home_coin"]["recovery_seconds"], 60)
        self.assertEqual(snapshot["home_coin"]["full_at"], 1700000060)

    def test_missing_teapot_fields_gives_null_home_coin(self) -> None:
        raw = {
            "current_resin": 160,
            "max_resin": 200,
            "resin_recovery_time": "12345",
        }
        snapshot = normalize_note(raw, ROLE, fetched_at=1700000000)
        self.assertIsNotNone(snapshot["resin"])
        self.assertIsNone(snapshot["home_coin"])
        self.assertEqual(snapshot["extra"]["commission"]["total"], 0)
        self.assertFalse(snapshot["extra"]["commission"]["extra_reward"])

    def test_non_mapping_payload_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            normalize_note([], ROLE)  # type: ignore[arg-type]


class FormatTests(unittest.TestCase):
    def test_format_duration(self) -> None:
        cases = {
            None: "未知",
            0: "0 秒",
            45: "45 秒",
            120: "2 分钟",
            125: "2 分钟 5 秒",
            3600: "1 小时",
            75077: "20 小时 51 分钟",
            90061: "1 天 1 小时",
            223337: "2 天 14 小时",
        }
        for seconds, expected in cases.items():
            with self.subTest(seconds=seconds):
                self.assertEqual(format_duration(seconds), expected)

    def test_text_output_contains_key_values_and_errors(self) -> None:
        result = {
            "ok": True,
            "queried_at": 1700000000,
            "accounts": [
                {
                    "name": "测试账号",
                    "region": "cn",
                    "region_label": "国服",
                    "roles": [
                        {
                            **normalize_note(RAW_NOTE, ROLE, fetched_at=1700000000),
                        }
                    ],
                    "errors": [
                        {
                            "stage": "daily_note",
                            "retcode": 1034,
                            "uid": "100000002",
                            "nickname": "小号",
                            "message": "米游社要求完成人机验证（1034）",
                            "hint": "请先在米游社 App 打开一次「实时便笺」，再回来重试。",
                        }
                    ],
                }
            ],
        }
        text = format_daily_notes_text(result)
        self.assertIn("原神实时便笺", text)
        self.assertIn("原粹树脂", text)
        self.assertIn("43 / 200", text)
        self.assertIn("洞天财瓮", text)
        self.assertIn("120 / 2000（洞天宝钱）", text)
        self.assertIn("今日委托 4/4（额外奖励已领取）", text)
        self.assertIn("探索派遣 5/5", text)
        self.assertIn("周本折扣 1/3", text)
        self.assertIn("小号（UID 100000002）", text)
        self.assertIn("提示：请先在米游社 App 打开一次「实时便笺」", text)


class SignatureAndHeaderTests(unittest.TestCase):
    def test_query_is_sorted_and_encoded(self) -> None:
        self.assertEqual(
            build_note_query({"server": "cn_gf01", "role_id": "100000001"}),
            "role_id=100000001&server=cn_gf01",
        )

    def test_ds2_matches_4x_salt_vector(self) -> None:
        query = "role_id=100000001&server=cn_gf01"
        with (
            patch("miyouqian.core.crypto.time.time", return_value=1700000000),
            patch("miyouqian.core.crypto.random.randint", return_value=123456),
        ):
            headers = build_note_headers(
                {"cookie": "ltoken_v2=test"},
                DEVICE,
                query,
            )
        expected = hashlib.md5(
            f"salt={c.PASSPORT_X4_SALT}&t=1700000000&r=123456&b=&q={query}".encode("utf-8")
        ).hexdigest()
        self.assertEqual(headers["DS"], f"1700000000,123456,{expected}")

    def test_headers_include_device_fp_and_protocol_fields(self) -> None:
        with patch("miyouqian.core.crypto.time.time", return_value=1700000000), patch(
            "miyouqian.core.crypto.random.randint", return_value=123456
        ):
            headers = build_note_headers(ACCOUNT, DEVICE, "role_id=1&server=cn_gf01")
        self.assertEqual(headers["Cookie"], ACCOUNT["cookie"])
        self.assertEqual(headers["x-rpc-app_version"], "2.11.1")
        self.assertEqual(headers["x-rpc-client_type"], "5")
        self.assertEqual(headers["x-rpc-platform"], "4")
        self.assertEqual(headers["x-rpc-device_id"], DEVICE["id"])
        self.assertEqual(headers["x-rpc-device_fp"], DEVICE["fp"])
        self.assertEqual(headers["Referer"], "https://webstatic.mihoyo.com/")
        self.assertRegex(headers["DS"], r"^\d+,\d+,[0-9a-f]{32}$")

    def test_missing_fp_does_not_send_empty_header(self) -> None:
        device = {**DEVICE, "fp": ""}
        with patch("miyouqian.tasks.daily_note.crypto.ds_x4", return_value="1,2,3"):
            headers = build_note_headers(ACCOUNT, device, "role_id=1&server=cn_gf01")
        self.assertNotIn("x-rpc-device_fp", headers)


class ErrorMappingTests(unittest.TestCase):
    def test_5003_mentions_device_fp(self) -> None:
        error = make_api_error("daily_note", 5003)
        self.assertIn("5003", error.message)
        self.assertIn("device_fp", error.hint)
        self.assertEqual(error.retcode, 5003)

    def test_1034_mentions_app_guidance(self) -> None:
        error = make_api_error("daily_note", 1034)
        self.assertIn("1034", error.message)
        self.assertIn("实时便笺", error.hint)
        self.assertEqual(error.stage, "daily_note")

    def test_auth_error_points_to_login(self) -> None:
        error = make_api_error("daily_note", -100)
        self.assertIn("-100", error.message)
        self.assertIn("重新扫码登录", error.hint)

    def test_unknown_error_keeps_api_message(self) -> None:
        error = make_api_error("daily_note", 9999, "boom")
        self.assertIn("9999", error.message)
        self.assertIn("boom", error.message)

    def test_error_dict_omits_empty_context(self) -> None:
        payload = make_api_error("daily_note", 5003).as_dict(uid="1", nickname="")
        self.assertEqual(payload["uid"], "1")
        self.assertNotIn("nickname", payload)


class DailyNoteQueryTests(unittest.TestCase):
    def test_success_flow_uses_roles_and_note_endpoints(self) -> None:
        client = FakeClient(
            [
                {"retcode": 0, "message": "OK", "data": {"list": [ROLE]}},
                {"retcode": 0, "message": "OK", "data": RAW_NOTE},
            ]
        )
        query = DailyNoteQuery(client, make_config(), dict(ACCOUNT))
        outcome = query.run()
        self.assertEqual(outcome["errors"], [])
        self.assertEqual(len(outcome["roles"]), 1)
        self.assertEqual(outcome["roles"][0]["resin"]["current"], 43)
        self.assertEqual(outcome["roles"][0]["home_coin"]["current"], 120)
        self.assertEqual(len(client.calls), 2)

        roles_url, roles_kwargs = client.calls[0]
        self.assertEqual(roles_url, c.ACCOUNT_ROLES_URL)
        self.assertEqual(roles_kwargs["params"], {"game_biz": "hk4e_cn"})
        self.assertEqual(roles_kwargs["headers"]["x-rpc-signgame"], "hk4e")

        note_url, note_kwargs = client.calls[1]
        self.assertEqual(
            note_url,
            f"{c.GENSHIN_DAILY_NOTE_URL}?role_id=100000001&server=cn_gf01",
        )
        headers = note_kwargs["headers"]
        self.assertEqual(headers["x-rpc-device_fp"], DEVICE["fp"])
        self.assertEqual(headers["x-rpc-app_version"], "2.11.1")
        self.assertRegex(headers["DS"], r"^\d+,\d+,[0-9a-f]{32}$")

    def test_1034_is_reported_per_role(self) -> None:
        client = FakeClient(
            [
                {"retcode": 0, "data": {"list": [ROLE]}},
                {"retcode": 1034, "message": "risk"},
            ]
        )
        outcome = DailyNoteQuery(client, make_config(), dict(ACCOUNT)).run()
        self.assertEqual(outcome["roles"], [])
        self.assertEqual(len(outcome["errors"]), 1)
        error = outcome["errors"][0]
        self.assertEqual(error["retcode"], 1034)
        self.assertEqual(error["uid"], "100000001")
        self.assertEqual(error["nickname"], "旅行者")
        self.assertIn("人机验证", error["message"])
        self.assertEqual(len(client.calls), 2)

    def test_5003_is_not_retried_as_auth_failure(self) -> None:
        client = FakeClient(
            [
                {"retcode": 0, "data": {"list": [ROLE]}},
                {"retcode": 5003, "message": ""},
            ]
        )
        outcome = DailyNoteQuery(client, make_config(), dict(ACCOUNT)).run()
        self.assertEqual(outcome["errors"][0]["retcode"], 5003)
        self.assertIn("5003", outcome["errors"][0]["message"])
        self.assertEqual(len(client.calls), 2)

    def test_auth_expiry_refreshes_cookie_and_retries_note(self) -> None:
        client = FakeClient(
            [
                {"retcode": 0, "data": {"list": [ROLE]}},
                {"retcode": -100, "message": "login expired"},
                {"retcode": 0, "data": RAW_NOTE},
            ]
        )
        account = dict(ACCOUNT)

        def refresh(_client, target, _device):
            target["cookie"] = "ltoken_v2=refreshed; ltuid_v2=123"
            return True

        with patch("miyouqian.tasks.daily_note.refresh_cookie_token", side_effect=refresh):
            query = DailyNoteQuery(client, make_config(), account)
            outcome = query.run()
        self.assertEqual(len(outcome["roles"]), 1)
        self.assertTrue(query.cookie_refreshed)
        self.assertEqual(len(client.calls), 3)
        self.assertEqual(
            client.calls[2][1]["headers"]["Cookie"],
            "ltoken_v2=refreshed; ltuid_v2=123",
        )

    def test_auth_expiry_refreshes_cookie_and_retries_roles(self) -> None:
        client = FakeClient(
            [
                {"retcode": -100, "message": "login expired"},
                {"retcode": 0, "data": {"list": [ROLE]}},
                {"retcode": 0, "data": RAW_NOTE},
            ]
        )
        account = dict(ACCOUNT)

        def refresh(_client, target, _device):
            target["cookie"] = "ltoken_v2=refreshed; ltuid_v2=123"
            return True

        with patch("miyouqian.tasks.daily_note.refresh_cookie_token", side_effect=refresh):
            outcome = DailyNoteQuery(client, make_config(), account).run()
        self.assertEqual(len(outcome["roles"]), 1)
        self.assertEqual(len(client.calls), 3)
        self.assertEqual(
            client.calls[1][1]["headers"]["Cookie"],
            "ltoken_v2=refreshed; ltuid_v2=123",
        )

    def test_auth_expiry_when_refresh_fails_reports_login_error(self) -> None:
        client = FakeClient(
            [
                {"retcode": 0, "data": {"list": [ROLE]}},
                {"retcode": -100, "message": "login expired"},
            ]
        )
        with patch("miyouqian.tasks.daily_note.refresh_cookie_token", return_value=False):
            outcome = DailyNoteQuery(client, make_config(), dict(ACCOUNT)).run()
        self.assertEqual(outcome["errors"][0]["retcode"], -100)
        self.assertIn("重新扫码登录", outcome["errors"][0]["hint"])
        self.assertEqual(len(client.calls), 2)

    def test_network_error_becomes_actionable_error(self) -> None:
        client = FakeClient(
            [
                {"retcode": 0, "data": {"list": [ROLE]}},
                ApiError("网络请求失败: timeout"),
            ]
        )
        outcome = DailyNoteQuery(client, make_config(), dict(ACCOUNT)).run()
        self.assertEqual(outcome["roles"], [])
        self.assertIn("网络请求失败", outcome["errors"][0]["message"])
        self.assertIn("timeout", outcome["errors"][0]["hint"])

    def test_empty_role_list_is_reported(self) -> None:
        client = FakeClient([{"retcode": 0, "data": {"list": []}}])
        outcome = DailyNoteQuery(client, make_config(), dict(ACCOUNT)).run()
        self.assertEqual(outcome["roles"], [])
        self.assertEqual(outcome["errors"][0]["stage"], "roles")
        self.assertIn("未找到原神绑定角色", outcome["errors"][0]["message"])

    def test_only_genshin_cn_roles_are_queried(self) -> None:
        other = {
            "game_biz": "hkrpg_cn",
            "region": "prod_gf_cn",
            "game_uid": "999999999",
            "nickname": "星穹列车",
        }
        client = FakeClient(
            [
                {"retcode": 0, "data": {"list": [other, ROLE]}},
                {"retcode": 0, "data": RAW_NOTE},
            ]
        )
        outcome = DailyNoteQuery(client, make_config(), dict(ACCOUNT)).run()
        self.assertEqual(len(outcome["roles"]), 1)
        self.assertEqual(outcome["roles"][0]["uid"], "100000001")
        self.assertIn("role_id=100000001", client.calls[1][0])

    def test_missing_cookie_does_not_send_request(self) -> None:
        client = FakeClient([])
        account = {**ACCOUNT, "cookie": ""}
        outcome = DailyNoteQuery(client, make_config(), account).run()
        self.assertEqual(outcome["roles"], [])
        self.assertIn("未登录", outcome["errors"][0]["message"])
        self.assertEqual(client.calls, [])


class ServiceTests(unittest.TestCase):
    def test_os_account_is_reported_as_unsupported(self) -> None:
        config = {
            "device": dict(DEVICE),
            "accounts": [{"name": "国际服账号", "region": "os", "cookie": "ltoken_v2=x"}],
        }
        result = query_daily_notes(config)
        self.assertTrue(result["ok"])
        account = result["accounts"][0]
        self.assertEqual(account["region_label"], "国际服")
        self.assertEqual(account["roles"], [])
        self.assertEqual(account["errors"][0]["stage"], "account")
        self.assertIn("国际服", account["errors"][0]["message"])
        self.assertNotIn("cookie", account)

    def test_unknown_account_name_raises_value_error(self) -> None:
        config = {"device": dict(DEVICE), "accounts": [dict(ACCOUNT)]}
        with self.assertRaisesRegex(ValueError, "未找到账号"):
            query_daily_notes(config, "不存在的账号")

    def test_no_accounts_returns_empty_state(self) -> None:
        result = query_daily_notes({"device": dict(DEVICE), "accounts": []})
        self.assertTrue(result["ok"])
        self.assertEqual(result["accounts"], [])
        self.assertIsInstance(result["queried_at"], int)

    def test_note_cli_parser_supports_alias_and_flags(self) -> None:
        parser = build_parser()
        args = parser.parse_args(["note", "--account", "测试账号", "--json"])
        self.assertEqual(args.command, "note")
        self.assertEqual(args.account, "测试账号")
        self.assertTrue(args.json)
        alias = parser.parse_args(["daily-note"])
        self.assertEqual(alias.command, "daily-note")
        self.assertFalse(alias.json)
        self.assertIsNone(alias.account)


if __name__ == "__main__":
    unittest.main()
