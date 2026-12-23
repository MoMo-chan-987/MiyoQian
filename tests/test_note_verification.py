# -*- coding: utf-8 -*-
"""实时便笺 1034 人工人机验证链路的离线测试。"""

from __future__ import annotations

import hashlib
import json
import pathlib
import tempfile
import time
import unittest
from unittest.mock import patch

from miyouqian import constants as c
from miyouqian.core.config import save_config
from miyouqian.core.http import ApiError
from miyouqian.service import web as web_mod
from miyouqian.service.web import WebApp
from miyouqian.tasks.daily_note import (
    DailyNoteError,
    DailyNoteQuery,
    build_verification_headers,
    create_note_verification,
    verify_note_verification,
)

ROLE = {
    "game_biz": "hk4e_cn",
    "region": "cn_gf01",
    "region_name": "天空岛",
    "game_uid": "100000001",
    "nickname": "旅行者",
    "level": 60,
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

RAW_NOTE = {
    "current_resin": 48,
    "max_resin": 200,
    "resin_recovery_time": "74000",
    "current_home_coin": 150,
    "max_home_coin": 2000,
    "home_coin_recovery_time": "222000",
}


class FakeClient:
    """可同时模拟 GET JSON 与拿响应头的假客户端。"""

    def __init__(self, get_responses=None, header_responses=None, post_responses=None):
        self.get_responses = list(get_responses or [])
        self.header_responses = list(header_responses or [])
        self.post_responses = list(post_responses or [])
        self.calls = []

    def get_json(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        item = self.get_responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def get_json_with_headers(self, url, **kwargs):
        self.calls.append(("GET_HEADERS", url, kwargs))
        item = self.header_responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def post_json(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        item = self.post_responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class VerificationProtocolTests(unittest.TestCase):
    def test_create_verification_request_and_v3_captcha(self):
        client = FakeClient(
            get_responses=[
                {
                    "retcode": 0,
                    "message": "OK",
                    "data": {
                        "captcha_version": "",
                        "challenge": "c" * 32,
                        "gt": "g" * 32,
                        "new_captcha": 1,
                        "success": 1,
                        "v4": None,
                    },
                }
            ]
        )
        captcha = create_note_verification(
            client,
            ACCOUNT,
            DEVICE,
            trace_id="trace:abc:0:1",
        )
        self.assertEqual(captcha["gt"], "g" * 32)
        self.assertEqual(captcha["challenge"], "c" * 32)
        self.assertEqual(captcha["version"], "v3")
        self.assertNotIn("v4", captcha)
        self.assertEqual(len(client.calls), 1)
        method, url, kwargs = client.calls[0]
        self.assertEqual(method, "GET")
        self.assertEqual(
            url,
            f"{c.GAME_RECORD_CREATE_VERIFICATION_URL}?is_high=true",
        )
        headers = kwargs["headers"]
        self.assertEqual(headers["x-rpc-challenge_path"], "/game_record/app/genshin/api/dailyNote")
        self.assertEqual(headers["x-rpc-challenge_game"], "2")
        self.assertEqual(headers["x-rpc-page"], "/ys")
        self.assertEqual(headers["x-rpc-challenge_trace"], "trace:abc:0:1")
        self.assertEqual(headers["x-rpc-device_fp"], DEVICE["fp"])
        self.assertRegex(headers["DS"], r"^\d+,\d+,[0-9a-f]{32}$")

    def test_create_verification_v4_shape(self):
        client = FakeClient(
            get_responses=[
                {
                    "retcode": 0,
                    "data": {
                        "gt": "captcha-id",
                        "captcha_id": "captcha-id",
                        "risk_type": "slide",
                        "use_v4": True,
                    },
                }
            ]
        )
        captcha = create_note_verification(client, ACCOUNT, DEVICE)
        self.assertEqual(captcha["version"], "v4")
        self.assertEqual(captcha["captcha_id"], "captcha-id")

    def test_create_verification_api_error(self):
        client = FakeClient(get_responses=[{"retcode": -1, "message": "risk", "data": None}])
        with self.assertRaises(DailyNoteError) as ctx:
            create_note_verification(client, ACCOUNT, DEVICE)
        self.assertEqual(ctx.exception.stage, "verification")
        self.assertEqual(ctx.exception.retcode, -1)
        self.assertIn("risk", ctx.exception.message)

    def test_create_verification_missing_fields(self):
        client = FakeClient(get_responses=[{"retcode": 0, "data": {"foo": "bar"}}])
        with self.assertRaisesRegex(DailyNoteError, "缺少必要字段"):
            create_note_verification(client, ACCOUNT, DEVICE)

    def test_verify_verification_posts_body_with_matching_ds2(self):
        payload = {
            "geetest_challenge": "challenge-value",
            "geetest_validate": "validate-value",
            "geetest_seccode": "seccode-value",
        }
        client = FakeClient(post_responses=[{"retcode": 0, "data": {"challenge": "verified-challenge"}}])
        with (
            patch("miyouqian.core.crypto.time.time", return_value=1700000000),
            patch("miyouqian.core.crypto.random.randint", return_value=123456),
        ):
            challenge = verify_note_verification(
                client,
                ACCOUNT,
                DEVICE,
                payload,
                trace_id="trace:abc:0:1",
            )
        self.assertEqual(challenge, "verified-challenge")
        method, url, kwargs = client.calls[0]
        self.assertEqual(method, "POST")
        self.assertEqual(url, c.GAME_RECORD_VERIFY_VERIFICATION_URL)
        body = kwargs["content"]
        sent = json.loads(body)
        self.assertEqual(sent, payload)
        headers = kwargs["headers"]
        expected_ds = hashlib.md5(
            f"salt={c.PASSPORT_X4_SALT}&t=1700000000&r=123456&b={body}&q=".encode("utf-8")
        ).hexdigest()
        self.assertEqual(headers["DS"], f"1700000000,123456,{expected_ds}")
        self.assertEqual(headers["Content-Type"], "application/json; charset=UTF-8")
        self.assertEqual(headers["x-rpc-challenge_path"], "/game_record/app/genshin/api/dailyNote")
        self.assertEqual(headers["x-rpc-challenge_trace"], "trace:abc:0:1")

    def test_verify_verification_requires_all_three_fields(self):
        client = FakeClient()
        with self.assertRaisesRegex(ValueError, "不完整"):
            verify_note_verification(
                client,
                ACCOUNT,
                DEVICE,
                {"geetest_challenge": "x", "geetest_validate": ""},
            )
        self.assertEqual(client.calls, [])

    def test_verify_verification_rejects_oversized_value(self):
        client = FakeClient()
        with self.assertRaisesRegex(ValueError, "过长"):
            verify_note_verification(
                client,
                ACCOUNT,
                DEVICE,
                {
                    "geetest_challenge": "x",
                    "geetest_validate": "y" * 2049,
                    "geetest_seccode": "z",
                },
            )

    def test_invalid_ticket_error_mentions_retry_verification(self):
        client = FakeClient(post_responses=[{"retcode": 10306, "message": "invalid ticket", "data": {}}])
        with self.assertRaises(DailyNoteError) as ctx:
            verify_note_verification(
                client,
                ACCOUNT,
                DEVICE,
                {
                    "geetest_challenge": "x",
                    "geetest_validate": "y",
                    "geetest_seccode": "z",
                },
            )
        self.assertEqual(ctx.exception.retcode, 10306)
        self.assertIn("10306", ctx.exception.message)
        self.assertIn("重新", ctx.exception.hint)

    def test_verification_headers_carry_optional_trace_only_when_present(self):
        with patch("miyouqian.tasks.daily_note.crypto.ds_x4", return_value="1,2,3"):
            headers = build_verification_headers(ACCOUNT, DEVICE, body='{"a":1}')
        self.assertNotIn("x-rpc-challenge_trace", headers)
        self.assertEqual(headers["DS"], "1,2,3")


class ChallengeHeaderTests(unittest.TestCase):
    def test_daily_note_error_carries_trace_id_and_server(self):
        class Headers(dict):
            pass

        client = FakeClient(
            get_responses=[{"retcode": 0, "data": {"list": [ROLE]}}],
            header_responses=[
                (
                    {"retcode": 1034, "message": "", "data": None},
                    Headers({"x-trace-id": "trace:xyz:0:1"}),
                )
            ],
        )
        outcome = DailyNoteQuery(client, {"device": dict(DEVICE), "captcha": {"enable": False}}, dict(ACCOUNT)).run()
        self.assertEqual(outcome["roles"], [])
        error = outcome["errors"][0]
        self.assertEqual(error["retcode"], 1034)
        self.assertEqual(error["trace_id"], "trace:xyz:0:1")
        self.assertEqual(error["server"], "cn_gf01")
        self.assertEqual(error["uid"], "100000001")
        self.assertIn("去验证", error["hint"])
        self.assertIn("米游社 App", error["hint"])

    def test_verified_challenge_is_attached_to_daily_note_request(self):
        client = FakeClient(
            get_responses=[{"retcode": 0, "data": {"list": [ROLE]}}],
            header_responses=[
                (
                    {"retcode": 0, "message": "OK", "data": RAW_NOTE},
                    {"x-trace-id": "trace:ok"},
                )
            ],
        )
        query = DailyNoteQuery(
            client,
            {"device": dict(DEVICE), "captcha": {"enable": False}},
            dict(ACCOUNT),
            challenge="verified-challenge",
        )
        outcome = query.run()
        self.assertEqual(len(outcome["roles"]), 1)
        self.assertEqual(outcome["roles"][0]["resin"]["current"], 48)
        note_call = [call for call in client.calls if call[0] == "GET_HEADERS"][0]
        self.assertEqual(note_call[2]["headers"]["x-rpc-challenge"], "verified-challenge")

    def test_fake_client_without_header_method_still_works(self):
        client = FakeClient(get_responses=[{"retcode": 0, "data": {"list": [ROLE]}}])
        # 让 fake 退化为只支持 get_json 的最小客户端。
        client.get_json_with_headers = None
        client.get_responses.append({"retcode": 0, "data": RAW_NOTE})
        outcome = DailyNoteQuery(
            client,
            {"device": dict(DEVICE), "captcha": {"enable": False}},
            dict(ACCOUNT),
        ).run()
        self.assertEqual(len(outcome["roles"]), 1)
        self.assertEqual(client.calls[0][0], "GET")


class WebVerificationFlowTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = pathlib.Path(self._tmp.name)
        config = {
            "enable": True,
            "accounts": [dict(ACCOUNT)],
            "device": dict(DEVICE),
            "web": {"host": "127.0.0.1", "port": 5899, "password": ""},
            "update": {"check_on_start": False},
            "schedule": {"enable": False, "run_on_start": False},
            "shop_exchange": {"enable": False},
            "storage": {
                "data_dir": "data",
                "credentials_file": "credentials.yaml",
                "log_dir": "logs",
                "log_file": "miyouqian.log",
            },
        }
        path = root / "config.yaml"
        save_config(path, config)
        # WebApp 初始化/记录日志会打开日志文件；Windows 上打开的文件无法随临时目录删除。
        # 这些测试不验证日志落盘，把 logger 相关调用替换为空操作即可。
        logger_patch = patch.object(web_mod, "configure_logger", lambda *_args, **_kwargs: None)
        append_patch = patch.object(web_mod, "append_log", lambda *_args, **_kwargs: None)
        logger_patch.start()
        append_patch.start()
        self.addCleanup(append_patch.stop)
        self.addCleanup(logger_patch.stop)
        self.app = WebApp(path, host="127.0.0.1", port=5899)

    def _start(self, captcha=None):
        fake_client = FakeClient()
        fake_captcha = captcha or {
            "gt": "g" * 32,
            "challenge": "c" * 32,
            "new_captcha": 1,
            "success": 1,
            "version": "v3",
        }
        with (
            patch.object(web_mod, "ApiClient", return_value=fake_client),
            patch.object(web_mod, "create_note_verification", return_value=fake_captcha) as create_mock,
        ):
            result = self.app.start_note_verification(
                "测试账号",
                uid="100000001",
                server="cn_gf01",
                trace_id="trace:abc",
            )
        self.assertEqual(create_mock.call_count, 1)
        self.assertTrue(result["ok"])
        self.assertTrue(result["id"])
        self.assertEqual(result["captcha"]["version"], "v3")
        return result

    def test_start_creates_pending_record_with_ttl(self):
        started = self._start()
        record = self.app._note_verifications[started["id"]]
        self.assertEqual(record["account"], "测试账号")
        self.assertEqual(record["trace_id"], "trace:abc")
        self.assertGreater(record["expires_monotonic"], time.monotonic())

    def test_complete_verifies_then_daily_notes_uses_cached_challenge(self):
        started = self._start()
        fake_client = FakeClient()
        with (
            patch.object(web_mod, "ApiClient", return_value=fake_client),
            patch.object(
                web_mod,
                "verify_note_verification",
                return_value="verified-challenge",
            ) as verify_mock,
        ):
            result = self.app.complete_note_verification(
                {
                    "id": started["id"],
                    "geetest_challenge": "challenge",
                    "geetest_validate": "validate",
                    "geetest_seccode": "seccode",
                }
            )
        self.assertTrue(result["ok"])
        self.assertTrue(result["verified"])
        self.assertEqual(verify_mock.call_args.args[3]["geetest_challenge"], "challenge")
        self.assertNotIn(started["id"], self.app._note_verifications)
        self.assertEqual(self.app._note_challenges["测试账号"][0], "verified-challenge")

        captured = {}

        def fake_query(config, account_name=None, emit=None, challenges=None):
            captured["challenges"] = dict(challenges or {})
            return {
                "ok": True,
                "queried_at": 1700000000,
                "accounts": [
                    {
                        "name": "测试账号",
                        "region": "cn",
                        "region_label": "国服",
                        "roles": [{"uid": "100000001"}],
                        "errors": [],
                    }
                ],
            }

        with patch.object(web_mod, "query_daily_notes", side_effect=fake_query):
            result = self.app.daily_notes()
        self.assertEqual(captured["challenges"], {"测试账号": "verified-challenge"})
        self.assertEqual(len(result["accounts"][0]["roles"]), 1)

    def test_complete_rejects_unknown_or_used_id(self):
        with self.assertRaisesRegex(ValueError, "过期|已使用"):
            self.app.complete_note_verification({"id": "missing"})
        started = self._start()
        with patch.object(web_mod, "ApiClient", return_value=FakeClient()), patch.object(
            web_mod, "verify_note_verification", return_value="verified-challenge"
        ):
            self.app.complete_note_verification(
                {
                    "id": started["id"],
                    "geetest_challenge": "a",
                    "geetest_validate": "b",
                    "geetest_seccode": "c",
                }
            )
        with self.assertRaisesRegex(ValueError, "过期|已使用"):
            self.app.complete_note_verification(
                {
                    "id": started["id"],
                    "geetest_challenge": "a",
                    "geetest_validate": "b",
                    "geetest_seccode": "c",
                }
            )

    def test_expired_pending_verification_is_rejected(self):
        started = self._start()
        self.app._note_verifications[started["id"]]["expires_monotonic"] = time.monotonic() - 1
        with self.assertRaisesRegex(ValueError, "过期|已使用"):
            self.app.complete_note_verification(
                {
                    "id": started["id"],
                    "geetest_challenge": "a",
                    "geetest_validate": "b",
                    "geetest_seccode": "c",
                }
            )

    def test_risk_error_clears_cached_challenge(self):
        self.app._note_challenges["测试账号"] = (
            "old-challenge",
            time.monotonic() + 300,
        )
        failed = {
            "ok": True,
            "queried_at": 1700000000,
            "accounts": [
                {
                    "name": "测试账号",
                    "region": "cn",
                    "region_label": "国服",
                    "roles": [],
                    "errors": [
                        {
                            "stage": "daily_note",
                            "retcode": 1034,
                            "uid": "100000001",
                            "nickname": "旅行者",
                            "server": "cn_gf01",
                            "trace_id": "trace:new",
                            "message": "米游社要求完成人机验证（1034）",
                            "hint": "可点击「去验证」",
                        }
                    ],
                }
            ],
        }
        with patch.object(web_mod, "query_daily_notes", return_value=failed):
            result = self.app.daily_notes()
        self.assertEqual(result["accounts"][0]["errors"][0]["retcode"], 1034)
        self.assertNotIn("测试账号", self.app._note_challenges)

    def test_complete_failure_does_not_cache_challenge(self):
        started = self._start()
        with (
            patch.object(web_mod, "ApiClient", return_value=FakeClient()),
            patch.object(
                web_mod,
                "verify_note_verification",
                side_effect=DailyNoteError(
                    "安全验证票据无效或已过期（10306）",
                    stage="verification",
                    retcode=10306,
                    hint="请重新点击「去验证」。",
                ),
            ),
        ):
            with self.assertRaisesRegex(ValueError, "10306"):
                self.app.complete_note_verification(
                    {
                        "id": started["id"],
                        "geetest_challenge": "a",
                        "geetest_validate": "b",
                        "geetest_seccode": "c",
                    }
                )
        self.assertNotIn("测试账号", self.app._note_challenges)

    def test_start_requires_device_fp(self):
        self.app.config["device"]["fp"] = ""
        with self.assertRaisesRegex(ValueError, "device_fp"):
            self.app.start_note_verification("测试账号")
        self.app.config["device"]["fp"] = DEVICE["fp"]

    def test_start_create_error_is_surfaced(self):
        with patch.object(web_mod, "ApiClient", return_value=FakeClient()), patch.object(
            web_mod,
            "create_note_verification",
            side_effect=DailyNoteError(
                "发起人机验证失败",
                stage="verification",
                hint="稍后再试",
            ),
        ):
            with self.assertRaisesRegex(ValueError, "发起人机验证失败.*稍后再试"):
                self.app.start_note_verification("测试账号")

    def test_start_does_not_leak_cookie_in_errors_or_response(self):
        started = self._start()
        serialized = json.dumps(started, ensure_ascii=False)
        self.assertNotIn("ltoken_v2", serialized)
        self.assertNotIn(DEVICE["fp"], serialized)


if __name__ == "__main__":
    unittest.main()
