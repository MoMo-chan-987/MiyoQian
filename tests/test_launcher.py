# -*- coding: utf-8 -*-
"""Web 控制台自动打开浏览器与一键启动脚本的离线测试。"""

from __future__ import annotations

import pathlib
import unittest
from unittest.mock import patch

from miyouqian import cli
from miyouqian.service import web

ROOT = pathlib.Path(__file__).resolve().parents[1]


class WebConsoleUrlTests(unittest.TestCase):
    def test_loopback_and_lan_hosts(self):
        self.assertEqual(web.web_console_url("127.0.0.1", 5890), "http://127.0.0.1:5890")
        self.assertEqual(web.web_console_url("localhost", 5891), "http://localhost:5891")
        self.assertEqual(web.web_console_url("192.168.1.20", 5890), "http://192.168.1.20:5890")

    def test_wildcard_hosts_fall_back_to_loopback(self):
        for host in ("0.0.0.0", "::", "[::]", ""):
            with self.subTest(host=host):
                self.assertEqual(web.web_console_url(host, 5892), "http://127.0.0.1:5892")

    def test_ipv6_host_is_bracketed(self):
        self.assertEqual(web.web_console_url("::1", 5890), "http://[::1]:5890")
        self.assertEqual(web.web_console_url("[::1]", 5890), "http://[::1]:5890")


class OpenBrowserTests(unittest.TestCase):
    def test_opens_default_browser_with_expected_url(self):
        events: list[str] = []
        with patch.object(web.webbrowser, "open", return_value=True) as opener:
            thread = web.open_browser_when_ready(
                "http://127.0.0.1:5890",
                emit=events.append,
                delay=0,
            )
            thread.join(timeout=2)
        self.assertFalse(thread.is_alive())
        opener.assert_called_once_with("http://127.0.0.1:5890", new=2, autoraise=True)
        self.assertEqual(events, [])

    def test_false_return_logs_manual_url(self):
        events: list[str] = []
        with patch.object(web.webbrowser, "open", return_value=False):
            thread = web.open_browser_when_ready(
                "http://127.0.0.1:5890",
                emit=events.append,
                delay=0,
            )
            thread.join(timeout=2)
        self.assertEqual(len(events), 1)
        self.assertIn("手动访问", events[0])
        self.assertIn("http://127.0.0.1:5890", events[0])

    def test_browser_exception_is_logged_not_raised(self):
        events: list[str] = []
        with patch.object(web.webbrowser, "open", side_effect=RuntimeError("无浏览器")):
            thread = web.open_browser_when_ready(
                "http://127.0.0.1:5890",
                emit=events.append,
                delay=0,
            )
            thread.join(timeout=2)
        self.assertEqual(len(events), 1)
        self.assertIn("自动打开浏览器失败", events[0])
        self.assertIn("无浏览器", events[0])


class ServeWiringTests(unittest.TestCase):
    def _run_serve(self, *, open_browser: bool, actual_port: int = 5893):
        class FakeServer:
            def serve_forever(self):
                raise KeyboardInterrupt

            def server_close(self):
                return None

        class FakeApp:
            password_is_set = True
            _restart_requested = False

            def __init__(self, *_args, **_kwargs):
                self.logs: list[tuple[str, str]] = []
                self._server = None
                self.port = 0

            def log(self, message, component="web"):
                self.logs.append((message, component))

            def start(self):
                return None

            def stop(self):
                return None

        fake_app = FakeApp()
        with (
            patch.object(web, "WebApp", return_value=fake_app),
            patch.object(web, "create_server", return_value=(FakeServer(), actual_port)),
            patch.object(web, "print_startup_banner"),
            patch.object(web, "open_browser_when_ready") as opener,
        ):
            web.serve(pathlib.Path("config.yaml"), "0.0.0.0", 5890, open_browser=open_browser)
        return fake_app, opener

    def test_serve_opens_browser_with_actual_port_and_local_url(self):
        app, opener = self._run_serve(open_browser=True, actual_port=5897)
        opener.assert_called_once()
        args, kwargs = opener.call_args
        self.assertEqual(args[0], "http://127.0.0.1:5897")
        self.assertIn("Web 控制台已启动: http://127.0.0.1:5897", [m for m, _ in app.logs])
        self.assertIn("外网访问请替换为实际 IP 地址", [m for m, _ in app.logs])

    def test_serve_does_not_open_browser_without_flag(self):
        _app, opener = self._run_serve(open_browser=False)
        opener.assert_not_called()

    def test_serve_logs_shifted_port(self):
        app, _opener = self._run_serve(open_browser=False, actual_port=5894)
        messages = [m for m, _ in app.logs]
        self.assertTrue(any("端口 5890 被占用，已切换到 5894" in m for m in messages))
        self.assertIn("Web 控制台已启动: http://127.0.0.1:5894", messages)


class CliServeTests(unittest.TestCase):
    def test_serve_parser_supports_open_browser_and_alias(self):
        parser = cli.build_parser()
        args = parser.parse_args(["serve", "--open-browser"])
        self.assertTrue(args.open_browser)
        self.assertIsNone(args.host)
        alias = parser.parse_args(["serve", "--open", "--port", "5891"])
        self.assertTrue(alias.open_browser)
        self.assertEqual(alias.port, 5891)
        default = parser.parse_args(["serve"])
        self.assertFalse(default.open_browser)

    def test_command_serve_passes_open_browser_flag(self):
        with (
            patch.object(cli, "load_config", return_value={"web": {"host": "127.0.0.1", "port": 5890}}),
            patch("miyouqian.service.web.serve") as serve_mock,
        ):
            result = cli.command_serve(pathlib.Path("config.yaml"), None, None, open_browser=True)
        self.assertEqual(result, 0)
        serve_mock.assert_called_once_with(
            pathlib.Path("config.yaml"),
            "127.0.0.1",
            5890,
            open_browser=True,
        )

    def test_command_serve_respects_cli_overrides(self):
        with (
            patch.object(cli, "load_config", return_value={"web": {"host": "127.0.0.1", "port": 5890}}),
            patch("miyouqian.service.web.serve") as serve_mock,
        ):
            cli.command_serve(pathlib.Path("config.yaml"), "0.0.0.0", 5900, open_browser=False)
        serve_mock.assert_called_once_with(
            pathlib.Path("config.yaml"),
            "0.0.0.0",
            5900,
            open_browser=False,
        )


class RunBatchTests(unittest.TestCase):
    def test_run_bat_starts_server_and_opens_browser(self):
        raw = (ROOT / "run.bat").read_bytes()
        self.assertIn(b"\r\n", raw)
        text = raw.decode("ascii")
        self.assertIn('cd /d "%~dp0"', text)
        self.assertIn("uv run python main.py serve --open-browser", text)
        self.assertIn("pause", text)

    def test_run_bat_is_tracked_not_ignored(self):
        gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
        ignored = [line.strip() for line in gitignore.splitlines() if line.strip() and not line.startswith("#")]
        self.assertNotIn("run.bat", ignored)


if __name__ == "__main__":
    unittest.main()
