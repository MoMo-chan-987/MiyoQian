# -*- coding: utf-8 -*-
"""实时便笺功能的独立 QA 测试（不依赖真实账号、不访问网络）。

由独立测试者补充，重点覆盖现有 ``tests/test_daily_note.py`` 没有覆盖的契约边界：

* 归一化：上限不写死、回满时间语义、缺失/脏字段、旧字段回退、extra 默认值；
* 错误归类：1034/5003/登录失效/未知码、单角色失败隔离、错误上下文；
* 服务层：无账号短路、国际服与未登录账号、只读 GET、响应与 CLI 输出不泄露凭据；
* CLI：退出码（空状态 0 / 有成功角色 0 / 全失败 1）、`--json` 只输出 JSON、
  `--account` 传递、`daily-note` 别名、账号不存在时的干净报错；
* 前端静态契约：三标签与滑块、键盘可操作的按钮、进度条/告警 ARIA、移动端规则、
  动态字段全部经转义后再进入模板。

所有测试数据均为虚构值（如 UID 100000001、昵称 旅行者）。
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from miyouqian import cli as cli_mod
from miyouqian.service import daily_note as service
from miyouqian.tasks.daily_note import (
    DailyNoteError,
    format_duration,
    make_api_error,
    normalize_note,
)

ROOT = Path(__file__).resolve().parents[1]
WEBUI = ROOT / "miyouqian" / "webui"
WEB_PY = ROOT / "miyouqian" / "service" / "web.py"

# 虚构角色与便笺响应；不含任何真实账号、UID、Cookie 或设备指纹。
ROLE_A = {
    "game_biz": "hk4e_cn",
    "region": "cn_gf01",
    "region_name": "天空岛",
    "game_uid": "100000001",
    "nickname": "旅行者",
    "level": 60,
}
ROLE_B = {
    "game_biz": "hk4e_cn",
    "region": "cn_gf01",
    "region_name": "世界树",
    "game_uid": "100000002",
    "nickname": "小号",
    "level": 55,
}
RAW_NOTE_A = {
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

# 用于泄露检查的虚构秘密串。
SECRET_COOKIE = "QA_FICTIONAL_COOKIE_VALUE_DO_NOT_LOG"
SECRET_STOKEN = "QA_FICTIONAL_STOKEN_VALUE_DO_NOT_LOG"
SECRET_FP = "QA_FICTIONAL_DEVICE_FP_DO_NOT_LOG"


class RecordingClient:
    """假 ApiClient：按顺序返回预设响应，并记录 GET 调用。"""

    def __init__(self, responses: list):
        self._responses = list(responses)
        self.calls: list[dict] = []
        self.timeout = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get_json(self, url: str, **kwargs):
        self.calls.append({"url": url, **kwargs})
        if not self._responses:
            raise AssertionError("测试预设的响应已用尽，出现多余的网络请求")
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def ok_roles(*roles):
    return {"retcode": 0, "message": "", "data": {"list": list(roles)}}


def ok_note(raw=None):
    return {"retcode": 0, "message": "", "data": RAW_NOTE_A if raw is None else raw}


def qa_config(*accounts, device=None):
    return {
        "accounts": list(accounts)
        or [
            {
                "name": "测试账号",
                "region": "cn",
                "cookie": SECRET_COOKIE,
                "stoken": SECRET_STOKEN,
            }
        ],
        "device": device
        if device is not None
        else {
            "id": "qa-device-id",
            "fp": SECRET_FP,
            "fp_source": "server",
            "fp_time": 1700000000,
        },
    }


def run_service(responses, config=None, account_name=None):
    """以假 HTTP 客户端运行真实的 ``query_daily_notes`` 服务层。"""

    client = RecordingClient(responses)
    config = config if config is not None else qa_config()
    with patch.object(service, "ApiClient", return_value=client), patch.object(
        service.devicelib, "ensure_device_fp", return_value=(True, "")
    ) as ensure:
        result = service.query_daily_notes(config, account_name)
    return result, client, ensure


def snapshot(uid="100000001", nickname="旅行者", current=43, home_current=120):
    fetched = 1700000000
    return {
        "uid": uid,
        "nickname": nickname,
        "server": "cn_gf01",
        "server_name": "天空岛",
        "fetched_at": fetched,
        "resin": {
            "current": current,
            "max": 200,
            "recovery_seconds": 75077,
            "full_at": fetched + 75077,
        },
        "home_coin": {
            "current": home_current,
            "max": 2000,
            "recovery_seconds": 223337,
            "full_at": fetched + 223337,
        },
        "extra": {
            "commission": {"finished": 4, "total": 4, "extra_reward": True},
            "expedition": {"current": 5, "max": 5},
            "weekly_boss_discount": {"remaining": 1, "limit": 3},
        },
    }


def collect_keys(value):
    keys: set[str] = set()
    if isinstance(value, dict):
        for key, item in value.items():
            keys.add(str(key))
            keys.update(collect_keys(item))
    elif isinstance(value, list):
        for item in value:
            keys.update(collect_keys(item))
    return keys


class NormalizeContractTests(unittest.TestCase):
    def test_limits_come_from_api_not_hardcoded(self):
        fetched = 1700000000
        raw = {
            "current_resin": "160",
            "max_resin": "300",
            "resin_recovery_time": "3600",
            "current_home_coin": "2400",
            "max_home_coin": "2400",
            "home_coin_recovery_time": "0",
        }
        role = normalize_note(raw, ROLE_A, fetched_at=fetched)
        self.assertEqual((role["resin"]["current"], role["resin"]["max"]), (160, 300))
        self.assertEqual(role["resin"]["recovery_seconds"], 3600)
        self.assertEqual(role["resin"]["full_at"], fetched + 3600)
        # 2400 > 2000 也必须原样保留，不能按旧上限截断。
        self.assertEqual((role["home_coin"]["current"], role["home_coin"]["max"]), (2400, 2400))
        self.assertEqual(role["home_coin"]["recovery_seconds"], 0)
        self.assertEqual(role["home_coin"]["full_at"], fetched)
        self.assertEqual(role["fetched_at"], fetched)

    def test_missing_teapot_fields_give_null_home_coin_but_resin_kept(self):
        role = normalize_note(
            {"current_resin": 0, "max_resin": 200, "resin_recovery_time": "160000"},
            ROLE_A,
            fetched_at=1700000000,
        )
        self.assertEqual(role["resin"]["current"], 0)
        self.assertEqual(role["resin"]["full_at"], 1700160000)
        self.assertIsNone(role["home_coin"])

    def test_legacy_home_currency_fields_as_fallback(self):
        role = normalize_note(
            {
                "current_resin": 1,
                "max_resin": 200,
                "resin_recovery_time": "1",
                "current_home_currency": 321,
                "max_home_currency": 2400,
                "home_currency_recovery_time": "99",
            },
            ROLE_A,
            fetched_at=100,
        )
        self.assertEqual(role["home_coin"]["current"], 321)
        self.assertEqual(role["home_coin"]["max"], 2400)
        self.assertEqual(role["home_coin"]["recovery_seconds"], 99)
        self.assertEqual(role["home_coin"]["full_at"], 199)

    def test_new_home_coin_fields_take_priority_over_legacy(self):
        role = normalize_note(
            {
                "current_resin": 1,
                "max_resin": 200,
                "resin_recovery_time": "1",
                "current_home_coin": 5,
                "max_home_coin": 2000,
                "home_coin_recovery_time": "10",
                "current_home_currency": 999,
                "max_home_currency": 9999,
                "home_currency_recovery_time": "9999",
            },
            ROLE_A,
            fetched_at=100,
        )
        self.assertEqual(role["home_coin"], {
            "current": 5,
            "max": 2000,
            "recovery_seconds": 10,
            "full_at": 110,
        })

    def test_negative_and_unparseable_values_are_safe(self):
        role = normalize_note(
            {
                "current_resin": -5,
                "max_resin": "not-a-number",
                "resin_recovery_time": "also-bad",
                "current_home_coin": None,
                "max_home_coin": "0",
                "home_coin_recovery_time": "-10",
            },
            ROLE_A,
            fetched_at=100,
        )
        self.assertEqual(role["resin"]["current"], 0)
        self.assertEqual(role["resin"]["max"], 0)
        self.assertIsNone(role["resin"]["recovery_seconds"])
        self.assertIsNone(role["resin"]["full_at"])
        self.assertEqual(role["home_coin"]["current"], 0)
        self.assertEqual(role["home_coin"]["max"], 0)
        self.assertEqual(role["home_coin"]["recovery_seconds"], 0)
        self.assertEqual(role["home_coin"]["full_at"], 100)

    def test_extra_always_full_shape_with_zero_defaults(self):
        role = normalize_note(
            {"current_resin": 1, "max_resin": 200, "resin_recovery_time": "1"},
            ROLE_A,
            fetched_at=1,
        )
        self.assertEqual(
            role["extra"],
            {
                "commission": {"finished": 0, "total": 0, "extra_reward": False},
                "expedition": {"current": 0, "max": 0},
                "weekly_boss_discount": {"remaining": 0, "limit": 0},
            },
        )
        self.assertIs(role["extra"]["commission"]["extra_reward"], False)

    def test_extra_accepts_legacy_nested_daily_task_and_coerces_bool(self):
        role = normalize_note(
            {
                "current_resin": 1,
                "max_resin": 200,
                "resin_recovery_time": "1",
                "daily_task": {"finished_num": "2", "total_num": "4", "is_extra_task_reward_received": 1},
                "finished_task_num": 4,
                "total_task_num": 4,
                "current_expedition_num": "3",
                "max_expedition_num": 5,
                "remain_resin_discount_num": 2,
                "resin_discount_num_limit": 3,
            },
            ROLE_A,
            fetched_at=1,
        )
        self.assertEqual(role["extra"]["commission"]["finished"], 2)
        self.assertEqual(role["extra"]["commission"]["total"], 4)
        self.assertIs(role["extra"]["commission"]["extra_reward"], True)
        self.assertEqual(role["extra"]["expedition"], {"current": 3, "max": 5})
        self.assertEqual(role["extra"]["weekly_boss_discount"], {"remaining": 2, "limit": 3})

    def test_role_identity_fields_are_normalized(self):
        role = normalize_note(
            {"current_resin": 1, "max_resin": 200, "resin_recovery_time": "1"},
            {"game_uid": 100000001, "nickname": "  旅行者  ", "region": "cn_gf01", "region_name": "天空岛"},
            fetched_at=1,
        )
        self.assertEqual(role["uid"], "100000001")
        self.assertEqual(role["nickname"], "旅行者")
        self.assertEqual(role["server"], "cn_gf01")
        self.assertEqual(role["server_name"], "天空岛")

    def test_non_mapping_payload_rejected(self):
        with self.assertRaises(ValueError):
            normalize_note(["not", "a", "mapping"], ROLE_A)  # type: ignore[arg-type]


class ErrorClassificationTests(unittest.TestCase):
    def test_risk_codes_are_not_treated_as_login_failure(self):
        for code in (1034, 10035, 10041):
            err = make_api_error("daily_note", code)
            self.assertIn("人机验证", err.message)
            self.assertIn(f"（{code}）", err.message)
            self.assertIn("米游社 App", err.hint)
            self.assertEqual(err.stage, "daily_note")
            self.assertEqual(err.retcode, code)

    def test_5003_actionable_and_specific(self):
        err = make_api_error("daily_note", 5003, "ignored detail")
        self.assertIn("5003", err.message)
        self.assertIn("device_fp", err.hint)
        self.assertIn("设备信息", err.hint)
        self.assertNotIn("登录", err.message)

    def test_login_codes_get_login_hint_and_stage_specific_prefix(self):
        for code in (-100, -111, -10001, 10001):
            note_err = make_api_error("daily_note", code)
            roles_err = make_api_error("roles", code)
            self.assertIn("登录状态可能已失效", note_err.message)
            self.assertIn("实时便笺查询失败", note_err.message)
            self.assertIn("获取原神角色失败", roles_err.message)
            self.assertIn("重新扫码登录", note_err.hint)

    def test_unknown_code_keeps_raw_message_and_stage(self):
        err = make_api_error("daily_note", 987654, "上游说了一句什么")
        self.assertIn("987654", err.message)
        self.assertIn("上游说了一句什么", err.message)
        self.assertIn("实时便笺接口返回异常", err.message)
        self.assertEqual(err.stage, "daily_note")
        self.assertTrue(err.hint)
        roles_err = make_api_error("roles", 987654, "")
        self.assertIn("获取原神角色失败", roles_err.message)
        self.assertNotIn("：", roles_err.message)

    def test_error_dict_omits_falsy_context_but_keeps_retcode(self):
        err = DailyNoteError("失败", stage="roles", retcode=0, hint="提示")
        payload = err.as_dict(uid="", nickname=None)
        self.assertEqual(
            payload,
            {"stage": "roles", "retcode": 0, "message": "失败", "hint": "提示"},
        )
        role_err = DailyNoteError("坏了", stage="daily_note", retcode=1034)
        payload = role_err.as_dict(uid="100000001", nickname="旅行者")
        self.assertEqual(payload["uid"], "100000001")
        self.assertEqual(payload["nickname"], "旅行者")
        self.assertEqual(payload["retcode"], 1034)

    def test_format_duration_edges(self):
        cases = {
            None: "未知",
            0: "0 秒",
            -5: "0 秒",
            1: "1 秒",
            59: "59 秒",
            60: "1 分钟",
            61: "1 分钟 1 秒",
            3600: "1 小时",
            3660: "1 小时 1 分钟",
            75077: "20 小时 51 分钟",
            86400: "1 天",
            90000: "1 天 1 小时",
            223337: "2 天 14 小时",
        }
        for value, expected in cases.items():
            self.assertEqual(format_duration(value), expected, f"seconds={value!r}")
        self.assertEqual(format_duration("bad"), "未知")  # type: ignore[arg-type]


class ServiceFlowTests(unittest.TestCase):
    def test_empty_accounts_short_circuit_without_network(self):
        config = {"accounts": [], "device": {}}
        with patch.object(service, "ApiClient", side_effect=AssertionError("无账号时不应创建 HTTP 客户端")), patch.object(
            service.devicelib, "ensure_device_fp", side_effect=AssertionError("无账号时不应申请指纹")
        ):
            result = service.query_daily_notes(config, emit=lambda _m: None)
        self.assertEqual(set(result), {"ok", "queried_at", "accounts"})
        self.assertIs(result["ok"], True)
        self.assertEqual(result["accounts"], [])
        self.assertIsInstance(result["queried_at"], int)

    def test_success_flow_only_reads_and_never_leaks_credentials(self):
        result, client, ensure = run_service([ok_roles(ROLE_A), ok_note()])
        self.assertTrue(result["ok"])
        self.assertEqual(len(result["accounts"]), 1)
        account = result["accounts"][0]
        self.assertEqual(account["name"], "测试账号")
        self.assertEqual(account["region"], "cn")
        self.assertEqual(account["region_label"], "国服")
        self.assertEqual(account["errors"], [])
        self.assertEqual(len(account["roles"]), 1)
        role = account["roles"][0]
        self.assertEqual(
            set(role), {"uid", "nickname", "server", "server_name", "fetched_at", "resin", "home_coin", "extra"}
        )
        self.assertEqual(role["resin"]["current"], 43)
        self.assertEqual(role["resin"]["max"], 200)
        self.assertEqual(role["home_coin"]["max"], 2000)
        self.assertEqual(role["extra"]["commission"], {"finished": 4, "total": 4, "extra_reward": True})

        # 只读：只发生两次 GET（角色列表 + 便笺），没有任何写请求。
        self.assertEqual(len(client.calls), 2)
        self.assertIn("getUserGameRolesByCookie", client.calls[0]["url"])
        self.assertIn("dailyNote?", client.calls[1]["url"])
        self.assertTrue(client.calls[1]["url"].endswith("role_id=100000001&server=cn_gf01"))
        self.assertEqual(client.calls[1]["headers"]["x-rpc-device_fp"], SECRET_FP)
        self.assertEqual(client.calls[0]["headers"]["Cookie"], SECRET_COOKIE)
        self.assertEqual(client.calls[1]["headers"]["Cookie"], SECRET_COOKIE)
        self.assertIn("DS", client.calls[1]["headers"])
        ensure.assert_called_once()

        # 返回结构、文本输出、JSON 输出均不得出现 cookie/stoken/device_fp。
        text = service.format_daily_notes_text(result)
        as_json = json.dumps(result, ensure_ascii=False)
        for secret in (SECRET_COOKIE, SECRET_STOKEN, SECRET_FP):
            self.assertNotIn(secret, as_json)
            self.assertNotIn(secret, text)
        keys = collect_keys(result)
        for forbidden in ("cookie", "stoken", "device_fp", "fp", "mid"):
            self.assertNotIn(forbidden, keys)

        # 文本输出覆盖原粹树脂、洞天财瓮（洞天宝钱）与补充信息。
        for needle in ("原粹树脂", "43 / 200", "洞天财瓮", "洞天宝钱", "120 / 2000", "今日委托 4/4", "探索派遣 5/5", "周本折扣 1/3"):
            self.assertIn(needle, text)

    def test_role_failure_is_isolated_and_other_roles_succeed(self):
        result, client, _ = run_service([
            ok_roles(ROLE_A, ROLE_B),
            {"retcode": 1034, "message": "risk", "data": None},
            ok_note(),
        ])
        account = result["accounts"][0]
        self.assertEqual(len(account["roles"]), 1)
        self.assertEqual(account["roles"][0]["uid"], "100000002")
        self.assertEqual(len(account["errors"]), 1)
        error = account["errors"][0]
        self.assertEqual(error["stage"], "daily_note")
        self.assertEqual(error["retcode"], 1034)
        self.assertEqual(error["uid"], "100000001")
        self.assertEqual(error["nickname"], "旅行者")
        self.assertIn("人机验证", error["message"])
        self.assertIn("米游社 App", error["hint"])
        self.assertEqual(len(client.calls), 3)

    def test_all_roles_fail_returns_errors_and_no_roles(self):
        result, client, _ = run_service([
            ok_roles(ROLE_A, ROLE_B),
            {"retcode": 5003, "message": "", "data": None},
            {"retcode": 1034, "message": "risk", "data": None},
        ])
        self.assertEqual(len(result["accounts"]), 1)
        account = result["accounts"][0]
        self.assertEqual(account["roles"], [])
        self.assertEqual([e["retcode"] for e in account["errors"]], [5003, 1034])
        self.assertEqual([e["uid"] for e in account["errors"]], ["100000001", "100000002"])
        # 5003/1034 都不应触发 stoken 刷新：1 次角色查询 + 2 次便笺查询。
        self.assertEqual(len(client.calls), 3)

    def test_missing_server_reports_role_error_without_note_request(self):
        broken = {
            "game_biz": "hk4e_cn",
            "region_name": "天空岛",
            "game_uid": "100000009",
            "nickname": "缺区服",
        }
        result, client, _ = run_service([ok_roles(broken)])
        account = result["accounts"][0]
        self.assertEqual(account["roles"], [])
        self.assertEqual(len(account["errors"]), 1)
        err = account["errors"][0]
        self.assertEqual(err["stage"], "daily_note")
        self.assertNotIn("retcode", err)
        self.assertIn("缺少 UID 或区服", err["message"])
        self.assertEqual(err["uid"], "100000009")
        self.assertEqual(len(client.calls), 1)  # 只有角色列表请求，未发 dailyNote

    def test_international_account_is_reported_without_querying(self):
        config = qa_config(
            {"name": "国服账号", "region": "cn", "cookie": SECRET_COOKIE, "stoken": SECRET_STOKEN},
            {"name": "国际服账号", "region": "os", "cookie": "QA_FICTIONAL_OS_COOKIE", "stoken": "QA_FICTIONAL_OS_STOKEN"},
        )
        result, client, ensure = run_service([ok_roles(ROLE_A), ok_note()], config=config)
        accounts = result["accounts"]
        self.assertEqual([a["name"] for a in accounts], ["国服账号", "国际服账号"])
        self.assertEqual(accounts[1]["region"], "os")
        self.assertEqual(accounts[1]["region_label"], "国际服")
        self.assertEqual(accounts[1]["roles"], [])
        self.assertEqual(accounts[1]["errors"][0]["stage"], "account")
        self.assertIn("暂不支持", accounts[1]["errors"][0]["message"])
        # 国际服账号不产生 HTTP 请求；只为国服账号确保一次指纹。
        self.assertEqual(len(client.calls), 2)
        ensure.assert_called_once()

    def test_only_international_account_does_not_issue_requests(self):
        config = qa_config({"name": "国际服账号", "region": "os", "cookie": "QA_FICTIONAL_OS_COOKIE"})
        client = RecordingClient([])
        with patch.object(service, "ApiClient", return_value=client), patch.object(
            service.devicelib, "ensure_device_fp", return_value=(True, "")
        ) as ensure:
            result = service.query_daily_notes(config, emit=lambda _m: None)
        self.assertEqual(result["accounts"][0]["roles"], [])
        self.assertEqual(result["accounts"][0]["errors"][0]["stage"], "account")
        self.assertEqual(client.calls, [])
        ensure.assert_not_called()

    def test_cn_account_without_cookie_reports_account_error(self):
        config = qa_config({"name": "未登录账号", "region": "cn", "cookie": ""})
        client = RecordingClient([])
        with patch.object(service, "ApiClient", return_value=client), patch.object(
            service.devicelib, "ensure_device_fp", return_value=(True, "")
        ):
            result = service.query_daily_notes(config, emit=lambda _m: None)
        self.assertEqual(result["accounts"][0]["roles"], [])
        self.assertEqual(result["accounts"][0]["errors"][0]["stage"], "account")
        self.assertIn("未登录", result["accounts"][0]["errors"][0]["message"])
        self.assertEqual(client.calls, [])

    def test_unknown_account_name_raises_before_any_network(self):
        with patch.object(service, "ApiClient", side_effect=AssertionError("不应发起网络请求")):
            with self.assertRaises(ValueError):
                service.query_daily_notes(qa_config(), "不存在的账号")

    def test_text_output_for_empty_and_error_accounts(self):
        empty_text = service.format_daily_notes_text({"ok": True, "queried_at": 1700000000, "accounts": []})
        self.assertIn("原神实时便笺", empty_text)
        self.assertIn("提示：只读查询", empty_text)
        self.assertNotIn("账号 ", empty_text)

        err = DailyNoteError("米游社要求完成人机验证（1034）", stage="daily_note", retcode=1034,
                             hint="请先在米游社 App 打开一次「实时便笺」，再回来重试。")
        result = {
            "ok": True,
            "queried_at": 1700000000,
            "accounts": [{
                "name": "测试账号",
                "region": "cn",
                "region_label": "国服",
                "roles": [],
                "errors": [err.as_dict(uid="100000001", nickname="旅行者")],
            }],
        }
        text = service.format_daily_notes_text(result)
        self.assertIn("! 旅行者（UID 100000001）：米游社要求完成人机验证（1034）", text)
        self.assertIn("提示：请先在米游社 App 打开一次「实时便笺」，再回来重试。", text)

    def test_full_coin_marks_full_in_text(self):
        snap = snapshot(home_current=2000)
        snap["resin"]["recovery_seconds"] = 0
        snap["resin"]["full_at"] = snap["fetched_at"]
        text = service.format_daily_notes_text({
            "ok": True, "queried_at": 1700000000,
            "accounts": [{"name": "测试账号", "region": "cn", "region_label": "国服", "roles": [snap], "errors": []}],
        })
        self.assertIn("43 / 200    已回满", text)
        self.assertIn("2000 / 2000（洞天宝钱）    已回满", text)


class CliContractTests(unittest.TestCase):
    def _run_cli(self, argv, result=None, side_effect=None, config=None):
        out, err = io.StringIO(), io.StringIO()
        config = config if config is not None else {"accounts": [{"name": "测试账号"}]}
        with patch.object(cli_mod, "load_config", return_value=config), patch.object(
            cli_mod, "save_config"
        ) as save, patch.object(cli_mod, "query_daily_notes", return_value=result, side_effect=side_effect) as query, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli_mod.main(["-c", "qa-fictional-config.yaml", *argv])
        return code, out.getvalue(), err.getvalue(), query, save

    def _error_result(self):
        return {
            "ok": True,
            "queried_at": 1700000000,
            "accounts": [{
                "name": "测试账号",
                "region": "cn",
                "region_label": "国服",
                "roles": [],
                "errors": [{
                    "stage": "daily_note",
                    "retcode": 1034,
                    "uid": "100000001",
                    "nickname": "旅行者",
                    "message": "米游社要求完成人机验证（1034）",
                    "hint": "请先在米游社 App 打开一次「实时便笺」，再回来重试。",
                }],
            }],
        }

    def test_empty_run_is_exit_0_and_saves_config(self):
        result = {"ok": True, "queried_at": 1700000000, "accounts": []}
        code, out, err, query, save = self._run_cli(["note"], result=result)
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertIn("原神实时便笺", out)
        self.assertEqual(query.call_count, 1)
        save.assert_called_once()

    def test_role_success_is_exit_0(self):
        result = {
            "ok": True,
            "queried_at": 1700000000,
            "accounts": [{
                "name": "测试账号", "region": "cn", "region_label": "国服",
                "roles": [snapshot()], "errors": [],
            }],
        }
        code, out, err, _query, _save = self._run_cli(["note"], result=result)
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        for needle in ("原粹树脂", "43 / 200", "洞天财瓮", "洞天宝钱", "今日委托 4/4"):
            self.assertIn(needle, out)

    def test_all_roles_failed_is_exit_1_but_still_saves_and_prints_hint(self):
        code, out, err, _query, save = self._run_cli(["note"], result=self._error_result())
        self.assertEqual(code, 1)
        self.assertEqual(err, "")
        self.assertIn("人机验证（1034）", out)
        self.assertIn("提示：请先在米游社 App", out)
        save.assert_called_once()

    def test_mixed_accounts_with_any_success_is_exit_0(self):
        result = self._error_result()
        result["accounts"].append({
            "name": "测试账号2", "region": "cn", "region_label": "国服",
            "roles": [snapshot()], "errors": [],
        })
        code, _out, _err, _query, _save = self._run_cli(["note"], result=result)
        self.assertEqual(code, 0)

    def test_json_output_is_only_json_and_equals_result(self):
        result = {"ok": True, "queried_at": 1700000000, "accounts": []}
        code, out, err, _query, _save = self._run_cli(["note", "--json"], result=result)
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertEqual(json.loads(out), result)
        stripped = out.strip()
        self.assertTrue(stripped.startswith("{") and stripped.endswith("}"))
        self.assertNotIn("原神实时便笺", stripped)

    def test_account_flag_is_passed_through(self):
        result = {"ok": True, "queried_at": 1700000000, "accounts": []}
        code, _out, _err, query, _save = self._run_cli(
            ["note", "--account", "指定账号", "--json"], result=result
        )
        self.assertEqual(code, 0)
        self.assertEqual(query.call_args.args[1], "指定账号")

    def test_daily_note_alias_dispatches_same_command(self):
        result = {"ok": True, "queried_at": 1700000000, "accounts": []}
        code, _out, _err, query, _save = self._run_cli(
            ["daily-note", "--json", "--account", "指定账号"], result=result
        )
        self.assertEqual(code, 0)
        self.assertEqual(query.call_count, 1)
        self.assertEqual(query.call_args.args[1], "指定账号")

    def test_unknown_account_is_clean_exit_1_without_traceback(self):
        code, out, err, _query, save = self._run_cli(
            ["note", "--account", "不存在"], side_effect=ValueError("未找到账号: 不存在")
        )
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("[错误] 未找到账号: 不存在", err)
        self.assertNotIn("Traceback", err)
        save.assert_not_called()

    def test_cli_exit_1_when_real_service_gets_only_errors(self):
        """走真实 service 函数 + 假 HTTP：全部角色 1034 时 CLI 退出码为 1，且 JSON 可解析。"""
        config = qa_config()
        client = RecordingClient([
            ok_roles(ROLE_A),
            {"retcode": 1034, "message": "risk", "data": None},
        ])
        out, err = io.StringIO(), io.StringIO()
        with patch.object(cli_mod, "load_config", return_value=config), patch.object(
            cli_mod, "save_config"
        ), patch.object(service, "ApiClient", return_value=client), patch.object(
            service.devicelib, "ensure_device_fp", return_value=(True, "")
        ), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli_mod.main(["-c", "qa-fictional-config.yaml", "note", "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(err.getvalue(), "")
        data = json.loads(out.getvalue())
        self.assertEqual(data["accounts"][0]["roles"], [])
        self.assertEqual(data["accounts"][0]["errors"][0]["retcode"], 1034)
        self.assertNotIn(SECRET_COOKIE, out.getvalue())
        self.assertNotIn(SECRET_STOKEN, out.getvalue())
        self.assertNotIn(SECRET_FP, out.getvalue())

    def test_cli_success_end_to_end_does_not_leak_secrets(self):
        config = qa_config()
        client = RecordingClient([ok_roles(ROLE_A), ok_note()])
        out, err = io.StringIO(), io.StringIO()
        with patch.object(cli_mod, "load_config", return_value=config), patch.object(
            cli_mod, "save_config"
        ), patch.object(service, "ApiClient", return_value=client), patch.object(
            service.devicelib, "ensure_device_fp", return_value=(True, "")
        ), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli_mod.main(["-c", "qa-fictional-config.yaml", "note", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(err.getvalue(), "")
        data = json.loads(out.getvalue())
        self.assertTrue(data["ok"])
        self.assertEqual(len(data["accounts"][0]["roles"]), 1)
        for secret in (SECRET_COOKIE, SECRET_STOKEN, SECRET_FP):
            self.assertNotIn(secret, out.getvalue())
            self.assertNotIn(secret, err.getvalue())

    def test_parser_exposes_note_and_alias_and_flags(self):
        parser = cli_mod.build_parser()
        for command in ("note", "daily-note"):
            args = parser.parse_args([command, "--json", "--account", "甲"])
            self.assertEqual(args.command, command)
            self.assertTrue(args.json)
            self.assertEqual(args.account, "甲")
        args = parser.parse_args(["note"])
        self.assertFalse(args.json)
        self.assertIsNone(args.account)

    @unittest.skipUnless(sys.platform == "win32", "Windows 重定向 stdout 的编码问题仅在 Windows 复现")
    def test_json_redirected_stdout_is_utf8_on_windows(self):
        """Windows 下 `note --json > out.json` 也必须写出 UTF-8 字节。

        复现：`python main.py note --json > out.json`，再以 UTF-8 读取 out.json。
        回归：早期版本直接把 Unicode 文本交给 GBK stdout，导致 UTF-8 消费者解析失败；
        `--json` 分支现在直接写 UTF-8 字节流。
        """
        script = (
            "from unittest.mock import patch\n"
            "from miyouqian import cli\n"
            "result = {'ok': True, 'queried_at': 1, 'accounts': [{\n"
            "    'name': '测试账号', 'region': 'cn', 'region_label': '国服',\n"
            "    'roles': [{'uid': '100000001', 'nickname': '旅行者'}], 'errors': []}]}\n"
            "with patch.object(cli, 'load_config', return_value={'accounts': [{'name': '测试账号'}]}), \\\n"
            "     patch.object(cli, 'save_config'), \\\n"
            "     patch.object(cli, 'query_daily_notes', return_value=result):\n"
            "    raise SystemExit(cli.main(['-c', 'x.yaml', 'note', '--json']))\n"
        )
        env = dict(os.environ)
        env["PYTHONUTF8"] = "0"
        env.pop("PYTHONIOENCODING", None)
        proc = subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(ROOT),
            capture_output=True,
            env=env,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        # 对脚本/CI 而言，JSON 必须是 UTF-8；当前 Windows 重定向 stdout 时是 GBK，这里会失败。
        decoded = proc.stdout.decode("utf-8")
        payload = json.loads(decoded)
        self.assertEqual(payload["accounts"][0]["roles"][0]["nickname"], "旅行者")


class WebRouteContractTests(unittest.TestCase):
    """对路由做源码级回归检查；真实 HTTP 行为另由浏览器/curl 手工验证覆盖。"""

    def test_daily_note_route_is_behind_generic_auth_and_maps_value_error_to_400(self):
        source = WEB_PY.read_text(encoding="utf-8")
        auth_check = source.index("if not self._is_authenticated() and path.startswith(\"/api/\"):")
        route = source.index("if path == \"/api/daily-note\":")
        self.assertLess(auth_check, route, "便笺路由必须位于通用 /api/ 鉴权之后")
        block = source[route:route + 500]
        self.assertIn("self.app.daily_notes", block)
        self.assertIn("HTTPStatus.BAD_REQUEST", block)
        self.assertIn("HTTPStatus.UNAUTHORIZED", source[auth_check:auth_check + 160])

    def test_web_daily_notes_copies_config_and_merges_only_note_side_effects(self):
        source = WEB_PY.read_text(encoding="utf-8")
        start = source.index("def daily_notes(self, account_name")
        block = source[start:source.index("def shop_account_meta", start)]
        self.assertIn("copy.deepcopy(self.config)", block)
        self.assertIn("_keep_refreshed_cookie", block)
        self.assertIn("save_config(self.config_path, self.config)", block)
        # 不应把查询用的配置副本整份写回，避免覆盖用户同时保存的其它配置。
        self.assertNotIn("self.config = config", block)


class FrontendStaticContractTests(unittest.TestCase):
    """便笺前端的静态契约；真实浏览器行为由 Playwright 独立脚本验证。"""

    @classmethod
    def setUpClass(cls):
        cls.html = (WEBUI / "index.html").read_text(encoding="utf-8")
        cls.css = (WEBUI / "app.css").read_text(encoding="utf-8")
        cls.js = (WEBUI / "app.js").read_text(encoding="utf-8")
        cls.note_js = cls.js[cls.js.index("const NOTE_VIEW"):cls.js.index("function bindNoteEvents")]
        cls.note_html = cls.html[cls.html.index('data-view-panel="note"'):]

    def test_three_tabs_in_order_with_aria_wiring(self):
        self.assertEqual(self.html.count('data-view="'), 3)
        self.assertEqual(self.html.count('role="tab"'), 3)
        positions = [self.html.index(f'data-view="{name}"') for name in ("dashboard", "shop", "note")]
        self.assertEqual(positions, sorted(positions), "标签顺序应为 签到 → 兑换 → 便笺")
        self.assertIn('id="viewTabNote"', self.html)
        self.assertIn('aria-controls="viewPanelNote"', self.html)
        self.assertIn('id="viewPanelNote"', self.html)
        self.assertIn('aria-labelledby="viewTabNote"', self.html)
        self.assertIn('id="noteRefreshBtn"', self.html)
        self.assertIn('data-view-actions="note"', self.html)
        self.assertIn('aria-controls="noteContent"', self.html)

    def test_slider_covers_three_tabs_and_mobile_note_action(self):
        switch = re.search(r"\.view-switch\s*\{([^}]*)\}", self.css)
        self.assertIsNotNone(switch)
        self.assertRegex(switch.group(1), r"grid-template-columns:\s*repeat\(3,")
        self.assertRegex(
            self.css,
            r'\.view-switch\[data-active-view="note"\]::before\s*\{[^}]*translate3d\(200%,\s*0,\s*0\)',
        )
        mobile = self.css[self.css.index("@media (max-width: 480px)"):]
        self.assertRegex(
            mobile,
            r'\.actions\[data-view-actions="note"\]\s*\{[^}]*grid-template-columns:\s*1fr',
        )

    def test_note_view_has_no_external_resources(self):
        self.assertNotIn("http://", self.note_html)
        self.assertNotIn("https://", self.note_html)
        self.assertNotIn("url(http", self.css)
        self.assertNotIn("@import", self.css)
        self.assertNotIn('<script src="http', self.html)

    def test_progressbar_and_alert_accessibility_markup(self):
        self.assertIn('role="progressbar"', self.note_js)
        self.assertIn('aria-valuenow="${ariaNow}"', self.note_js)
        self.assertIn('aria-valuemin="0"', self.note_js)
        self.assertIn('aria-valuemax="${state.max}"', self.note_js)
        self.assertIn("aria-valuetext=", self.note_js)
        self.assertIn('role="alert"', self.note_js)
        self.assertIn("#noteRefreshBtn:focus-visible", self.css)
        self.assertIn("noteAnnouncer", self.js)
        self.assertIn('role="status"', self.note_html)

    def test_dynamic_fields_are_escaped_before_template_interpolation(self):
        for escaped in (
            "escapeHtml(nickname)",
            "escapeHtml(serverName)",
            "escapeHtml(accountName)",
            "escapeHtml(name)",
            "escapeHtml(regionLabel)",
            "escapeHtml(uid || \"未知\")",
            "escapeHtml(message)",
            "escapeHtml(hint)",
            "escapeHtml(title)",
            "escapeHtml(who)",
            "escapeHtml(noteError ||",
            "escapeAttr(ariaLabel)",
            "escapeAttr(countdownTitle)",
        ):
            self.assertIn(escaped, self.note_js, f"缺少预期转义: {escaped}")
        for raw in (
            "${account.name}",
            "${role.nickname}",
            "${role.uid}",
            "${role.server_name}",
            "${account.region_label}",
            "${error.message}",
            "${error.hint}",
            "${noteError}",
        ):
            self.assertNotIn(raw, self.note_js, f"发现未转义插值: {raw}")

    def test_note_lifecycle_guards_and_empty_states(self):
        self.assertIn("if (noteRequested || noteLoading) return;", self.note_js)
        self.assertIn("noteRequested = true", self.note_js)
        self.assertIn("还没有可查询的账号", self.note_js)
        self.assertIn("暂无可查询的原神角色", self.note_js)
        self.assertIn("暂未开启洞天", self.note_js)
        self.assertIn('data-note-action="retry"', self.note_js)
        self.assertIn("data-note-action", self.note_js)
        self.assertIn("noteRefreshBtn", self.note_js)
        self.assertIn("noteSkeletonHtml", self.note_js)
        self.assertIn("aria-busy", self.note_js)


if __name__ == "__main__":
    unittest.main(verbosity=2)
