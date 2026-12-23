# -*- coding: utf-8 -*-
"""独立 QA：实时便笺 1034 人工人机验证的 HTTP/状态机补充测试。

与 ``tests/test_note_verification.py``（实现者自测）互补，重点覆盖：

* 真实 HTTP 路由层：未登录 401（start/complete 两者）、登录后 200、400 映射；
* HTTP 响应/错误不泄露 Cookie、device_fp、challenge 本体、上游额外字段；
* 待提交任务 600s / challenge 300s 的 TTL、过期过滤与清理、一次性消费；
* 失败（缺字段 / 10306 / 网络）后 pending 已消费且不缓存 challenge；
* 带 challenge 仍 1034、10035 的清缓存；5003、roles 阶段 1034 不清；成功保留；
* challenge 按账号名生效（A 的 challenge 不会发给 B），过期不发送；
* start 参数校验（账号不存在、国际服、未登录、缺 fp）与 trace_id 截断；
* 只读：验证链路只调用 createVerification（GET）与 verifyVerification（POST）。

所有数据均为虚构值；不访问真实网络或真实账号。
"""

from __future__ import annotations

import json
import pathlib
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import http.cookiejar
from unittest.mock import patch

from miyouqian.core.config import save_config
from miyouqian.service import daily_note as note_service
from miyouqian.service import web as web_mod
from miyouqian.service.web import (
    NOTE_CHALLENGE_TTL_SECONDS,
    NOTE_VERIFICATION_TTL_SECONDS,
    WebApp,
)
from miyouqian.tasks.daily_note import DailyNoteError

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
DEVICE = {
    "id": "qa-device-id-0000",
    "fp": "qa-fictional-fp-AAAA",
    "fp_source": "server",
    "fp_time": 1700000000,
    "name": "QA Phone",
    "model": "QA",
    "brand": "QA",
    "os_version": "14",
}
COOKIE_A = "ltoken_v2=QA_FICTIONAL_COOKIE_A; ltuid_v2=10001"
COOKIE_B = "ltoken_v2=QA_FICTIONAL_COOKIE_B; ltuid_v2=10002"
PASSWORD = "qa-fictional-password-123"


def account(name="测试账号A", cookie=COOKIE_A, region="cn"):
    return {"name": name, "region": region, "cookie": cookie, "stoken": "QA_FICTIONAL_STOKEN", "stuid": "10001"}


def base_config(accounts=None, host="127.0.0.1"):
    return {
        "enable": True,
        "accounts": accounts if accounts is not None else [account()],
        "device": dict(DEVICE),
        "web": {"host": host, "port": 5899, "password": PASSWORD},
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


class FakeApi:
    """假 ApiClient：create 用 get_json，verify 用 post_json，并记录调用。"""

    def __init__(self, create_response=None, verify_response=None):
        self.create_response = create_response if create_response is not None else {
            "retcode": 0,
            "message": "OK",
            "data": {
                "gt": "qa-gt-0000000000000000000000000000",
                "challenge": "qa-challenge-0000000000000000000000",
                "new_captcha": 1,
                "success": 1,
                "v4": {"nested_secret": "QA_NESTED_SECRET_DO_NOT_RETURN"},
                "cookie_leak": "QA_UPSTREAM_EXTRA_FIELD",
            },
        }
        self.verify_response = verify_response if verify_response is not None else {
            "retcode": 0,
            "message": "OK",
            "data": {"challenge": "QA_VERIFIED_CHALLENGE_SECRET"},
        }
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get_json(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        if isinstance(self.create_response, Exception):
            raise self.create_response
        return self.create_response

    def post_json(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        if isinstance(self.verify_response, Exception):
            raise self.verify_response
        return self.verify_response


class FakeNoteApi:
    """供真实 service 查询使用的只读假 API（仅 GET）。"""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get_json(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def roles_ok(*roles):
    return {"retcode": 0, "message": "", "data": {"list": list(roles)}}


def note_ok(current=48):
    return {
        "retcode": 0,
        "message": "",
        "data": {
            "current_resin": current,
            "max_resin": 200,
            "resin_recovery_time": "75000",
            "current_home_coin": 150,
            "max_home_coin": 2000,
            "home_coin_recovery_time": "220000",
        },
    }


class _AppCase(unittest.TestCase):
    """构造临时 WebApp；屏蔽日志文件（Windows 临时目录清理）。"""

    host = "127.0.0.1"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = pathlib.Path(self._tmp.name)
        path = self.root / "config.yaml"
        save_config(path, base_config(host=self.host))
        self._logger = patch.object(web_mod, "configure_logger", lambda *a, **k: None)
        self._append = patch.object(web_mod, "append_log", lambda *a, **k: None)
        self._logger.start()
        self._append.start()
        self.addCleanup(self._append.stop)
        self.addCleanup(self._logger.stop)
        self.app = WebApp(path, host=self.host, port=5899)

    def start(self, payload=None, captcha=None):
        payload = payload if payload is not None else {
            "account": "测试账号A",
            "uid": "100000001",
            "server": "cn_gf01",
            "trace_id": "trace-qa:1",
        }
        fake = FakeApi(create_response=None)
        if captcha is not None:
            fake.create_response = captcha
        with patch.object(web_mod, "ApiClient", return_value=fake):
            result = self.app.start_note_verification(
                str(payload.get("account") or ""),
                str(payload.get("uid") or ""),
                str(payload.get("server") or ""),
                str(payload.get("trace_id") or ""),
            )
        return result, fake

    def complete(self, verify_id, verify_response=None):
        fake = FakeApi(verify_response=verify_response)
        with patch.object(web_mod, "ApiClient", return_value=fake):
            return self.app.complete_note_verification(
                {
                    "id": verify_id,
                    "geetest_challenge": "qa-challenge",
                    "geetest_validate": "qa-validate",
                    "geetest_seccode": "qa-seccode",
                }
            ), fake


class HttpRouteTests(_AppCase):
    """真实 ThreadingHTTPServer + Handler：鉴权、状态码、响应内容。"""

    host = "0.0.0.0"

    def setUp(self):
        super().setUp()
        self.server, _ = web_mod.create_server("127.0.0.1", 0)
        self.port = self.server.server_address[1]
        web_mod.Handler.app = self.app
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._close_server)

    def _close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)

    def url(self, path):
        return "http://127.0.0.1:%d%s" % (self.port, path)

    def post(self, path, body, opener=None):
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(self.url(path), data=data, headers={"Content-Type": "application/json"}, method="POST")
        try:
            with (opener or urllib.request.build_opener()).open(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def get(self, path, opener=None):
        try:
            with (opener or urllib.request.build_opener()).open(self.url(path), timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def login_opener(self):
        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        status, body = self.post("/api/auth/login", {"password": PASSWORD}, opener=opener)
        self.assertEqual((status, body.get("ok")), (200, True))
        return opener

    def test_unauthenticated_start_and_complete_are_401_without_side_effects(self):
        fake = FakeApi()
        with patch.object(web_mod, "ApiClient", return_value=fake):
            s1, b1 = self.post("/api/daily-note/verification/start", {"account": "测试账号A"})
            s2, b2 = self.post("/api/daily-note/verification/complete", {"id": "x", "geetest_challenge": "a", "geetest_validate": "b", "geetest_seccode": "c"})
            s3, b3 = self.get("/api/daily-note")
        self.assertEqual((s1, b1), (401, {"ok": False, "error": "未登录"}))
        self.assertEqual((s2, b2), (401, {"ok": False, "error": "未登录"}))
        self.assertEqual((s3, b3), (401, {"ok": False, "error": "未登录"}))
        self.assertEqual(fake.calls, [], "未登录请求不得触达上游 create/verify")
        self.assertEqual(self.app._note_verifications, {})
        self.app.config["web"]["host"] = "127.0.0.1"  # 避免误影响后续断言

    def test_authenticated_start_complete_get_roundtrip_and_no_secret_leak(self):
        opener = self.login_opener()
        fake = FakeApi()
        with patch.object(web_mod, "ApiClient", return_value=fake):
            s, started = self.post(
                "/api/daily-note/verification/start",
                {"account": "测试账号A", "uid": "100000001", "server": "cn_gf01", "trace_id": "trace-http:1"},
                opener=opener,
            )
            self.assertEqual(s, 200, started)
            self.assertTrue(started["ok"] and started["id"] and started["captcha"])
            self.assertEqual(started["captcha"]["version"], "v3")
            raw_start = json.dumps(started, ensure_ascii=False)
            for forbidden in ("QA_FICTIONAL_COOKIE", "qa-fictional-fp", "QA_NESTED_SECRET", "QA_UPSTREAM_EXTRA_FIELD", "nested_secret", "cookie_leak"):
                self.assertNotIn(forbidden, raw_start)

            # 只读：start 仅一次 create GET；请求带 trace 与 challenge_path，且不含任何写请求
            methods = [c[0] for c in fake.calls]
            self.assertEqual(methods, ["GET"])
            create_headers = fake.calls[0][2]["headers"]
            self.assertEqual(create_headers["x-rpc-challenge_trace"], "trace-http:1")
            self.assertEqual(create_headers["x-rpc-challenge_path"], "/game_record/app/genshin/api/dailyNote")
            self.assertIn("is_high=true", fake.calls[0][1])
            self.assertEqual(create_headers["Cookie"], COOKIE_A)

            s, done = self.post(
                "/api/daily-note/verification/complete",
                {
                    "id": started["id"],
                    "geetest_challenge": "ch-1",
                    "geetest_validate": "va-1",
                    "geetest_seccode": "se-1",
                    "extra": "ignored",
                },
                opener=opener,
            )
            self.assertEqual(s, 200, done)
            self.assertEqual(done, {"ok": True, "verified": True, "account": "测试账号A", "expires_at": done["expires_at"]})
            self.assertIsInstance(done["expires_at"], int)
            raw_done = json.dumps(done, ensure_ascii=False)
            self.assertNotIn("QA_VERIFIED_CHALLENGE_SECRET", raw_done)
            self.assertNotIn("challenge", raw_done)
            self.assertNotIn("QA_FICTIONAL_COOKIE", raw_done)
            # verify 请求：POST 一次；body 仅三个 geetest_* 键（忽略 extra）；DS 针对实际 body
            verify_call = fake.calls[-1]
            self.assertEqual(verify_call[0], "POST")
            sent = json.loads(verify_call[2]["content"])
            self.assertEqual(sent, {"geetest_challenge": "ch-1", "geetest_validate": "va-1", "geetest_seccode": "se-1"})
            self.assertEqual(verify_call[2]["headers"]["x-rpc-challenge_trace"], "trace-http:1")
            self.assertEqual(self.app._note_challenges["测试账号A"][0], "QA_VERIFIED_CHALLENGE_SECRET")

        # 下一次 GET /api/daily-note 把 challenge 交给服务层，但响应不含它
        captured = {}

        def fake_query(config, account_name=None, emit=None, challenges=None):
            captured["challenges"] = dict(challenges or {})
            captured["account_name"] = account_name
            return {"ok": True, "queried_at": 1700000000, "accounts": [{"name": "测试账号A", "region": "cn", "region_label": "国服", "roles": [], "errors": []}]}

        with patch.object(web_mod, "query_daily_notes", side_effect=fake_query):
            s, note = self.get("/api/daily-note", opener=opener)
        self.assertEqual(s, 200)
        self.assertEqual(captured["challenges"], {"测试账号A": "QA_VERIFIED_CHALLENGE_SECRET"})
        self.assertNotIn("QA_VERIFIED_CHALLENGE_SECRET", json.dumps(note, ensure_ascii=False))
        self.assertNotIn("QA_FICTIONAL_COOKIE", json.dumps(note, ensure_ascii=False))

    def test_http_bad_id_missing_fields_and_unknown_account_map_to_400(self):
        opener = self.login_opener()
        fake = FakeApi()
        with patch.object(web_mod, "ApiClient", return_value=fake):
            s, b = self.post("/api/daily-note/verification/complete", {"id": "does-not-exist", "geetest_challenge": "a", "geetest_validate": "b", "geetest_seccode": "c"}, opener=opener)
            self.assertEqual(s, 400)
            self.assertFalse(b["ok"])
            self.assertIn("过期或已使用", b["error"])
            s, b = self.post("/api/daily-note/verification/complete", {"geetest_challenge": "a", "geetest_validate": "b", "geetest_seccode": "c"}, opener=opener)
            self.assertEqual(s, 400)
            self.assertIn("缺少人机验证任务 ID", b["error"])
            s, b = self.post("/api/daily-note/verification/start", {"account": "不存在的账号"}, opener=opener)
            self.assertEqual(s, 400)
            self.assertIn("未找到账号", b["error"])
            s, b = self.post("/api/daily-note/verification/start", {}, opener=opener)
            self.assertEqual(s, 400)
            self.assertIn("缺少账号信息", b["error"])
            s, b = self.post("/api/daily-note/verification/complete", {"id": "x", "geetest_challenge": 1, "geetest_validate": "b", "geetest_seccode": "c"}, opener=opener)
            self.assertEqual(s, 400)
        self.assertEqual(fake.calls, [], "非法参数不应触达上游")

    def test_http_start_validation_region_cookie_and_fp(self):
        opener = self.login_opener()
        fake = FakeApi()
        with patch.object(web_mod, "ApiClient", return_value=fake):
            # 国际服账号
            with self.app.lock:
                self.app.config["accounts"] = [account("国际服账号", region="os"), account()]
            s, b = self.post("/api/daily-note/verification/start", {"account": "国际服账号"}, opener=opener)
            self.assertEqual((s, "仅国服" in b["error"]), (400, True), b)
            # 未登录（空 cookie）
            with self.app.lock:
                self.app.config["accounts"] = [account("未登录账号", cookie=""), account()]
            s, b = self.post("/api/daily-note/verification/start", {"account": "未登录账号"}, opener=opener)
            self.assertEqual((s, "账号未登录" in b["error"]), (400, True), b)
            # 缺 device_fp
            with self.app.lock:
                self.app.config["accounts"] = [account()]
                self.app.config["device"]["fp"] = ""
            s, b = self.post("/api/daily-note/verification/start", {"account": "测试账号A"}, opener=opener)
            self.assertEqual((s, "device_fp" in b["error"]), (400, True), b)
        self.assertEqual(fake.calls, [], "校验失败不得调用 createVerification")

    def test_http_get_not_allowed_on_post_endpoints(self):
        opener = self.login_opener()
        s1, b1 = self.get("/api/daily-note/verification/start", opener=opener)
        s2, b2 = self.get("/api/daily-note/verification/complete", opener=opener)
        self.assertEqual((s1, s2), (404, 404), (b1, b2))
        self.assertEqual(self.app._note_verifications, {})

    def test_http_failed_verify_is_400_pending_consumed_and_no_challenge_cached(self):
        opener = self.login_opener()
        create_fake = FakeApi()
        with patch.object(web_mod, "ApiClient", return_value=create_fake):
            s, started = self.post("/api/daily-note/verification/start", {"account": "测试账号A", "trace_id": "t:1"}, opener=opener)
        self.assertEqual(s, 200)
        vid = started["id"]

        # 业务失败（10306）
        verify_fake = FakeApi(verify_response={"retcode": 10306, "message": "invalid ticket", "data": {}})
        with patch.object(web_mod, "ApiClient", return_value=verify_fake):
            s, b = self.post("/api/daily-note/verification/complete", {"id": vid, "geetest_challenge": "a", "geetest_validate": "b", "geetest_seccode": "c"}, opener=opener)
            self.assertEqual(s, 400)
            self.assertIn("10306", b["error"])
            self.assertIn("重新", b["error"])
            self.assertNotIn(vid, self.app._note_verifications)
            self.assertEqual(self.app._note_challenges, {})
            # 同一个 id 不可重用
            s, b = self.post("/api/daily-note/verification/complete", {"id": vid, "geetest_challenge": "a", "geetest_validate": "b", "geetest_seccode": "c"}, opener=opener)
            self.assertEqual((s, "过期或已使用" in b["error"]), (400, True), b)

    def test_http_missing_geetest_fields_after_start_consumes_pending_without_network(self):
        opener = self.login_opener()
        with patch.object(web_mod, "ApiClient", return_value=FakeApi()):
            s, started = self.post("/api/daily-note/verification/start", {"account": "测试账号A"}, opener=opener)
        self.assertEqual(s, 200)
        vid = started["id"]
        fake = FakeApi()
        with patch.object(web_mod, "ApiClient", return_value=fake):
            s, b = self.post("/api/daily-note/verification/complete", {"id": vid, "geetest_challenge": "only-one"}, opener=opener)
        self.assertEqual(s, 400)
        self.assertIn("不完整", b["error"])
        self.assertEqual(fake.calls, [], "字段缺失时不应调用 verifyVerification")
        self.assertNotIn(vid, self.app._note_verifications)
        self.assertEqual(self.app._note_challenges, {})
        with patch.object(web_mod, "ApiClient", return_value=FakeApi()):
            s, b = self.post("/api/daily-note/verification/complete", {"id": vid, "geetest_challenge": "a", "geetest_validate": "b", "geetest_seccode": "c"}, opener=opener)
        self.assertEqual((s, "过期或已使用" in b["error"]), (400, True), b)

    def test_http_verify_network_error_is_400_without_cache_or_crash(self):
        opener = self.login_opener()
        with patch.object(web_mod, "ApiClient", return_value=FakeApi()):
            s, started = self.post("/api/daily-note/verification/start", {"account": "测试账号A"}, opener=opener)
        self.assertEqual(s, 200)
        verify_fake = FakeApi(verify_response=RuntimeError("connection reset QA"))
        with patch.object(web_mod, "ApiClient", return_value=verify_fake):
            s, b = self.post("/api/daily-note/verification/complete", {"id": started["id"], "geetest_challenge": "a", "geetest_validate": "b", "geetest_seccode": "c"}, opener=opener)
        self.assertEqual(s, 400)
        self.assertIn("人机验证失败", b["error"])
        self.assertNotIn("Traceback", b["error"])
        # 现有行为：传输层异常文本会并入 400 error（不含 cookie/fp）；这里记录现状。
        self.assertIn("connection reset QA", b["error"])
        self.assertNotIn("QA_FICTIONAL_COOKIE", json.dumps(b, ensure_ascii=False))
        self.assertNotIn("qa-fictional-fp", json.dumps(b, ensure_ascii=False))
        self.assertEqual(self.app._note_challenges, {})
        self.assertNotIn(started["id"], self.app._note_verifications)


class StateAndTtlTests(_AppCase):
    def test_ttl_constants_and_pending_expiry(self):
        self.assertEqual(NOTE_VERIFICATION_TTL_SECONDS, 600)
        self.assertEqual(NOTE_CHALLENGE_TTL_SECONDS, 300)
        started, _ = self.start()
        rec = self.app._note_verifications[started["id"]]
        self.assertEqual(rec["account"], "测试账号A")
        self.assertEqual(rec["uid"], "100000001")
        self.assertEqual(rec["server"], "cn_gf01")
        self.assertEqual(rec["trace_id"], "trace-qa:1")
        self.assertAlmostEqual(rec["expires_monotonic"] - time.monotonic(), 600, delta=5)
        self.assertAlmostEqual(started["expires_at"] - time.time(), 600, delta=5)

        # 过期 pending 在下次 start 时被清理；过期 pending 不可 complete
        rec["expires_monotonic"] = time.monotonic() - 1
        with self.assertRaisesRegex(ValueError, "过期|已使用"):
            self.complete(started["id"])
        self.assertNotIn(started["id"], self.app._note_verifications)
        again, _ = self.start()
        self.assertIn(again["id"], self.app._note_verifications)

        # start 会清理其它已过期 pending
        old_rec = self.app._note_verifications[again["id"]]
        old_rec["expires_monotonic"] = time.monotonic() - 5
        another, _ = self.start()
        self.assertNotIn(again["id"], self.app._note_verifications)
        self.assertIn(another["id"], self.app._note_verifications)

    def test_complete_caches_challenge_for_300s_and_returns_no_secret(self):
        started, _ = self.start(payload={"account": "测试账号A", "trace_id": "trace-qa:2"})
        before = time.monotonic()
        done, fake = self.complete(started["id"])
        self.assertTrue(done["ok"] and done["verified"])
        self.assertEqual(done["account"], "测试账号A")
        self.assertAlmostEqual(done["expires_at"] - time.time(), 300, delta=5)
        expires_at = self.app._note_challenges["测试账号A"][1]
        self.assertGreaterEqual(expires_at - before, 299)
        self.assertLessEqual(expires_at - before, 301)
        self.assertNotIn("QA_VERIFIED_CHALLENGE_SECRET", json.dumps(done, ensure_ascii=False))
        self.assertNotIn("challenge", done)
        # verify 调用只发送三个 geetest_* 键，trace 来自 pending 记录
        verify = fake.calls[-1]
        self.assertEqual(verify[0], "POST")
        self.assertEqual(json.loads(verify[2]["content"]).keys(), {"geetest_challenge", "geetest_validate", "geetest_seccode"})
        self.assertEqual(verify[2]["headers"]["x-rpc-challenge_trace"], "trace-qa:2")

    def test_complete_missing_fields_or_network_failure_consumes_pending_and_no_cache(self):
        for failure in ("fields", "network", "10306"):
            with self.subTest(failure=failure):
                started, _ = self.start()
                vid = started["id"]
                fake = FakeApi(
                    verify_response=RuntimeError("QA network down")
                    if failure == "network"
                    else {"retcode": 10306, "message": "invalid", "data": {}}
                    if failure == "10306"
                    else None
                )
                with patch.object(web_mod, "ApiClient", return_value=fake):
                    payload = {"id": vid, "geetest_challenge": "a", "geetest_validate": "b", "geetest_seccode": "c"}
                    if failure == "fields":
                        payload = {"id": vid, "geetest_challenge": "a"}
                    with self.assertRaises(ValueError):
                        self.app.complete_note_verification(payload)
                self.assertNotIn(vid, self.app._note_verifications)
                self.assertNotIn("测试账号A", self.app._note_challenges)
                self.assertEqual(self.app._note_challenges, {})
                if failure == "fields":
                    self.assertEqual(fake.calls, [])

    def test_start_validation_unknown_os_nocookie_missing_fp(self):
        cases = [
            ("不存在的账号", None, "未找到账号"),
            ("国际服账号", [account("国际服账号", region="os")], "仅国服"),
            ("未登录账号", [account("未登录账号", cookie="")], "账号未登录"),
        ]
        for name, accounts, needle in cases:
            with self.subTest(name=name):
                if accounts is not None:
                    self.app.config["accounts"] = accounts
                with self.assertRaisesRegex(ValueError, needle):
                    self.app.start_note_verification(name)
        self.app.config["accounts"] = [account()]
        self.app.config["device"]["fp"] = ""
        with self.assertRaisesRegex(ValueError, "device_fp"):
            self.app.start_note_verification("测试账号A")
        self.assertEqual(self.app._note_verifications, {})

    def test_start_create_business_error_maps_to_value_error_and_no_pending(self):
        fake = FakeApi(create_response={"retcode": 5003, "message": "device check", "data": None})
        with patch.object(web_mod, "ApiClient", return_value=fake):
            with self.assertRaises(ValueError) as ctx:
                self.app.start_note_verification("测试账号A", trace_id="t:1")
        self.assertIn("5003", str(ctx.exception))
        self.assertIn("device_fp", str(ctx.exception))
        self.assertEqual(self.app._note_verifications, {})
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(fake.calls[0][0], "GET")

    def test_start_create_network_error_is_value_error_without_leaking_details(self):
        fake = FakeApi(create_response=RuntimeError("QA socket timeout details"))
        with patch.object(web_mod, "ApiClient", return_value=fake):
            with self.assertRaises(ValueError) as ctx:
                self.app.start_note_verification("测试账号A")
        msg = str(ctx.exception)
        self.assertIn("发起人机验证失败", msg)
        self.assertIn("QA socket timeout details", msg)  # 现有行为：网络层异常文本会并入 400 error
        self.assertNotIn("QA_FICTIONAL_COOKIE", msg)
        self.assertNotIn("qa-fictional-fp", msg)
        self.assertEqual(self.app._note_verifications, {})

    def test_trace_id_is_trimmed_and_capped_at_256(self):
        long_trace = "  " + "t" * 300 + "  "
        started, fake = self.start(payload={"account": "测试账号A", "trace_id": long_trace})
        rec = self.app._note_verifications[started["id"]]
        self.assertEqual(len(rec["trace_id"]), 256)
        self.assertEqual(rec["trace_id"], "t" * 256)
        self.assertEqual(fake.calls[0][2]["headers"]["x-rpc-challenge_trace"], "t" * 256)

    def test_captcha_allowlist_and_optional_trace_header(self):
        started, fake = self.start(payload={"account": "测试账号A"})
        captcha = started["captcha"]
        self.assertEqual(captcha["version"], "v3")
        for key in ("nested_secret", "cookie_leak", "v4", "cookie", "stoken", "fp"):
            self.assertNotIn(key, captcha)
        self.assertNotIn("QA_NESTED_SECRET", json.dumps(started, ensure_ascii=False))
        self.assertNotIn("QA_UPSTREAM_EXTRA_FIELD", json.dumps(started, ensure_ascii=False))
        self.assertNotIn("x-rpc-challenge_trace", fake.calls[0][2]["headers"])


class ChallengeCacheTests(_AppCase):
    def _fake_daily(self, result):
        captured = {}

        def fake_query(config, account_name=None, emit=None, challenges=None):
            captured["challenges"] = dict(challenges or {})
            captured["account_name"] = account_name
            return result

        return fake_query, captured

    def test_expired_challenge_not_passed_and_valid_is_passed(self):
        self.app._note_challenges["测试账号A"] = ("valid-chal", time.monotonic() + 300)
        self.app._note_challenges["测试账号B"] = ("expired-chal", time.monotonic() - 1)
        fake_query, captured = self._fake_daily({"ok": True, "queried_at": 1, "accounts": []})
        with patch.object(web_mod, "query_daily_notes", side_effect=fake_query):
            self.app.daily_notes()
        self.assertEqual(captured["challenges"], {"测试账号A": "valid-chal"})
        # 过期的 B 不会被使用；A 保留
        self.assertIn("测试账号A", self.app._note_challenges)
        self.assertNotIn("expired-chal", json.dumps(captured))

    def test_challenge_only_passed_for_requested_account_but_service_scopes_by_name(self):
        self.app._note_challenges["测试账号A"] = ("chal-A", time.monotonic() + 300)
        self.app._note_challenges["测试账号B"] = ("chal-B", time.monotonic() + 300)
        fake_query, captured = self._fake_daily({"ok": True, "queried_at": 1, "accounts": []})
        with patch.object(web_mod, "query_daily_notes", side_effect=fake_query):
            self.app.daily_notes("测试账号A")
        self.assertEqual(captured["account_name"], "测试账号A")
        # 服务层按账号名取用，A 只会拿到 chal-A（见 ServiceChallengeTests）
        self.assertEqual(captured["challenges"].get("测试账号A"), "chal-A")

    def test_success_keeps_challenge_and_non_risk_error_keeps_it(self):
        self.app._note_challenges["测试账号A"] = ("chal-A", time.monotonic() + 300)
        ok = {"ok": True, "queried_at": 1, "accounts": [{"name": "测试账号A", "roles": [{"uid": "100000001"}], "errors": []}]}
        fake_query, _ = self._fake_daily(ok)
        with patch.object(web_mod, "query_daily_notes", side_effect=fake_query):
            self.app.daily_notes()
        self.assertIn("测试账号A", self.app._note_challenges)
        # 5003 不是风险码 -> 不清缓存
        err5003 = {"ok": True, "queried_at": 1, "accounts": [{"name": "测试账号A", "roles": [], "errors": [{"stage": "daily_note", "retcode": 5003, "message": "device"}]}]}
        fake_query, _ = self._fake_daily(err5003)
        with patch.object(web_mod, "query_daily_notes", side_effect=fake_query):
            self.app.daily_notes()
        self.assertIn("测试账号A", self.app._note_challenges)
        # roles 阶段 1034 也不该清（人工验证只属于 daily_note）
        roles_err = {"ok": True, "queried_at": 1, "accounts": [{"name": "测试账号A", "roles": [], "errors": [{"stage": "roles", "retcode": 1034, "message": "risk"}]}]}
        fake_query, _ = self._fake_daily(roles_err)
        with patch.object(web_mod, "query_daily_notes", side_effect=fake_query):
            self.app.daily_notes()
        self.assertIn("测试账号A", self.app._note_challenges)

    def test_risk_codes_clear_only_that_accounts_challenge(self):
        for code in (1034, 10035, 10041):
            with self.subTest(code=code):
                self.app._note_challenges["测试账号A"] = ("chal-A", time.monotonic() + 300)
                self.app._note_challenges["测试账号B"] = ("chal-B", time.monotonic() + 300)
                failed = {
                    "ok": True,
                    "queried_at": 1,
                    "accounts": [
                        {"name": "测试账号A", "roles": [], "errors": [{"stage": "daily_note", "retcode": code, "message": "risk"}]},
                        {"name": "测试账号B", "roles": [{"uid": "100000002"}], "errors": []},
                    ],
                }
                fake_query, _ = self._fake_daily(failed)
                with patch.object(web_mod, "query_daily_notes", side_effect=fake_query):
                    self.app.daily_notes()
                self.assertNotIn("测试账号A", self.app._note_challenges)
                self.assertIn("测试账号B", self.app._note_challenges)

    def test_challenge_from_other_account_is_not_cleared_by_risk_on_a(self):
        self.app._note_challenges["测试账号A"] = ("chal-A", time.monotonic() + 300)
        self.app._note_challenges["测试账号B"] = ("chal-B", time.monotonic() + 300)
        failed = {"ok": True, "queried_at": 1, "accounts": [{"name": "测试账号A", "roles": [], "errors": [{"stage": "daily_note", "retcode": 1034, "message": "risk"}]}]}
        fake_query, _ = self._fake_daily(failed)
        with patch.object(web_mod, "query_daily_notes", side_effect=fake_query):
            self.app.daily_notes("测试账号A")
        self.assertNotIn("测试账号A", self.app._note_challenges)
        self.assertIn("测试账号B", self.app._note_challenges)


class ServiceChallengeTests(unittest.TestCase):
    """真实 service.query_daily_notes + 假 HTTP：challenge 按账号附加到 dailyNote 头。"""

    def test_challenge_is_attached_only_to_matching_account_requests(self):
        config = {
            "accounts": [account("测试账号A"), account("测试账号B", cookie=COOKIE_B)],
            "device": dict(DEVICE),
        }
        fake = FakeNoteApi([roles_ok(ROLE_A), note_ok(47), roles_ok(ROLE_B), note_ok(160)])
        with patch.object(note_service, "ApiClient", return_value=fake), patch.object(
            note_service.devicelib, "ensure_device_fp", return_value=(True, "")
        ):
            result = note_service.query_daily_notes(
                config,
                challenges={"测试账号A": "  chal-A  ", "测试账号B": "chal-B", "不存在账号": "chal-X"},
            )
        self.assertEqual([len(a["roles"]) for a in result["accounts"]], [1, 1])
        notes = [c for c in fake.calls if "dailyNote?" in c["url"]]
        self.assertEqual(len(notes), 2)
        self.assertEqual(notes[0]["headers"].get("x-rpc-challenge"), "chal-A")
        self.assertEqual(notes[1]["headers"].get("x-rpc-challenge"), "chal-B")
        self.assertEqual(notes[0]["headers"]["Cookie"], COOKIE_A)
        self.assertEqual(notes[1]["headers"]["Cookie"], COOKIE_B)
        self.assertEqual(notes[0]["headers"]["x-rpc-device_fp"], DEVICE["fp"])
        self.assertNotIn("chal-X", json.dumps(result, ensure_ascii=False))
        self.assertNotIn("chal-A", json.dumps(result, ensure_ascii=False))
        self.assertNotIn("chal-B", json.dumps(result, ensure_ascii=False))

    def test_account_without_valid_challenge_has_no_challenge_header(self):
        config = {"accounts": [account("测试账号A"), account("测试账号B", cookie=COOKIE_B)], "device": dict(DEVICE)}
        fake = FakeNoteApi([roles_ok(ROLE_A), note_ok(47), roles_ok(ROLE_B), note_ok(160)])
        with patch.object(note_service, "ApiClient", return_value=fake), patch.object(
            note_service.devicelib, "ensure_device_fp", return_value=(True, "")
        ):
            note_service.query_daily_notes(config, challenges={"测试账号A": "chal-A"})
        notes = [c for c in fake.calls if "dailyNote?" in c["url"]]
        self.assertEqual(notes[0]["headers"].get("x-rpc-challenge"), "chal-A")
        self.assertNotIn("x-rpc-challenge", notes[1]["headers"])


class VerificationProtocolEdgeTests(unittest.TestCase):
    """协议边界：验证响应不含 challenge、超长/非字符串字段、v4 判定。"""

    def test_verify_success_without_challenge_raises_and_does_not_retry(self):
        from miyouqian.tasks import daily_note as task_mod

        fake = FakeApi(verify_response={"retcode": 0, "message": "OK", "data": {"foo": "bar"}})
        with self.assertRaises(DailyNoteError) as ctx:
            task_mod.verify_note_verification(fake, account(), DEVICE, {"geetest_challenge": "a", "geetest_validate": "b", "geetest_seccode": "c"})
        self.assertIn("没有返回可用的验证凭证", ctx.exception.message)
        self.assertEqual(ctx.exception.stage, "verification")
        self.assertEqual(len(fake.calls), 1)

    def test_verify_field_types_and_empty_whitespace(self):
        from miyouqian.tasks import daily_note as task_mod

        fake = FakeApi()
        for bad in (
            {"geetest_challenge": "   ", "geetest_validate": "b", "geetest_seccode": "c"},
            {"geetest_challenge": None, "geetest_validate": "b", "geetest_seccode": "c"},
            {"geetest_challenge": ["a"], "geetest_validate": "", "geetest_seccode": "c"},
        ):
            with self.assertRaises(ValueError):
                task_mod.verify_note_verification(fake, account(), DEVICE, bad)
        self.assertEqual(fake.calls, [])

    def test_verify_oversize_boundary_2048_ok_2049_rejected(self):
        from miyouqian.tasks import daily_note as task_mod

        ok = {"geetest_challenge": "c" * 2048, "geetest_validate": "v", "geetest_seccode": "s"}
        fake = FakeApi()
        self.assertEqual(task_mod.verify_note_verification(fake, account(), DEVICE, ok), "QA_VERIFIED_CHALLENGE_SECRET")
        too_long = {"geetest_challenge": "c" * 2049, "geetest_validate": "v", "geetest_seccode": "s"}
        with self.assertRaises(ValueError):
            task_mod.verify_note_verification(FakeApi(), account(), DEVICE, too_long)

    def test_create_v4_detection_uses_use_v4_flag_even_with_challenge(self):
        from miyouqian.tasks import daily_note as task_mod

        fake = FakeApi(create_response={"retcode": 0, "data": {"gt": "g", "challenge": "c", "use_v4": True, "captcha_id": "cid", "risk_type": "slide"}})
        captcha = task_mod.create_note_verification(fake, account(), DEVICE)
        self.assertEqual(captcha["version"], "v4")
        self.assertEqual(captcha["captcha_id"], "cid")
        self.assertNotIn("v4", captcha)


if __name__ == "__main__":
    unittest.main(verbosity=2)
