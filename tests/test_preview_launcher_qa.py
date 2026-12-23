# -*- coding: utf-8 -*-
"""独立 QA：首页便笺预览静态契约 + `serve --open-browser` 启动器补充测试。

与 `tests/test_launcher.py`（实现者 14 例）互补，重点补：

* 启动器非阻塞性 / daemon / delay / emit=None / 浏览器失败不阻塞 `serve_forever`；
* 端口漂移真实 bind：普通占用者、Windows SO_REUSEADDR 占用者都应触发切换；
  POSIX EADDRINUSE（无 winerror）也应重试后续端口（QA-PL-1/2 回归）；
* `main()` 层 `--open`/`--open-browser` 参数转发、`-c` 位置、默认不打开；
* `run.bat` 严格 CRLF/无 BOM/结尾/内容、未被 gitignore；
* 首页预览的 DOM 顺序、默认展开、旧 localStorage 行为、共享 loader / 无重复请求、
  预览动作与转义/倒计时/可访问性静态契约。

所有数据均为虚构；不打开真实浏览器、不占用户 5890/5897。
"""

from __future__ import annotations

import http.server
import contextlib
import errno
import io
import pathlib
import re
import socket
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch

from miyouqian import cli
from miyouqian.service import web

ROOT = pathlib.Path(__file__).resolve().parents[1]
WEBUI = ROOT / "miyouqian" / "webui"


class _QuietHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.end_headers()

    def log_message(self, fmt, *args):
        return


class PreviewStaticContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = (WEBUI / "index.html").read_text(encoding="utf-8")
        cls.js = (WEBUI / "app.js").read_text(encoding="utf-8")
        cls.css = (WEBUI / "app.css").read_text(encoding="utf-8")
        cls.preview_js = cls.js[cls.js.index("// ---- 首页便笺预览"):cls.js.index("function bindEvents")]
        cls.panels = re.findall(r'<details[^>]*data-panel="([^"]+)"', cls.html)

    def test_preview_panel_is_between_accounts_and_tasks_and_open_by_default(self):
        self.assertIn("note-preview", self.panels)
        self.assertLess(self.panels.index("accounts"), self.panels.index("note-preview"))
        self.assertLess(self.panels.index("note-preview"), self.panels.index("tasks"))
        block = self.html[self.html.index('data-panel="note-preview"') - 160:self.html.index('data-panel="note-preview"') + 260]
        self.assertRegex(block, r'<details[^>]*data-panel="note-preview"[^>]*\bopen\b')
        self.assertIn('id="notePreview"', self.html)
        self.assertIn('role="region"', self.html)
        self.assertIn('aria-label="便笺预览"', self.html)
        self.assertIn('aria-busy="false"', self.html)

    def test_preview_reuses_single_loader_and_never_fetches_by_itself(self):
        # Only loadDailyNote performs the fetch; the preview block must not add another fetch/api call.
        self.assertNotIn('api("/api/daily-note"', self.preview_js)
        self.assertNotIn("fetch(", self.preview_js)
        # startApp: after loadConfig resolves, ensureNoteLoaded() is called once before refreshStatus.
        idx = self.js.index("function startApp()")
        start = self.js[idx:idx + 1600]
        self.assertIn("ensureNoteLoaded();", start)
        self.assertIn("loadConfig()", start)
        # Preview verify action clears signature then switches to note (no GET);
        # open-note only switches; refresh/retry go through the shared loader.
        act = self.preview_js[self.preview_js.index('action === "refresh"'):]
        self.assertIn('action === "refresh" || action === "retry"', act)
        self.assertIn("loadDailyNote();", act)
        verify_block = act[act.index('action === "verify"'):act.index('action === "open-note"')]
        self.assertIn("noteLastVerifySignature = \"\"", verify_block)
        self.assertIn('switchView("note")', verify_block)
        self.assertNotIn("loadDailyNote", verify_block)
        open_block = act[act.index('action === "open-note"'):act.index("if (typeof document")]
        self.assertIn('switchView("note")', open_block)
        self.assertNotIn("loadDailyNote", open_block)

    def test_preview_dynamic_fields_are_escaped_and_no_raw_interpolation(self):
        for escaped in (
            "escapeHtml(nickname)",
            "escapeAttr(nickname)",
            "escapeHtml(metaText)",
            "escapeAttr(metaText)",
            "escapeHtml(initial)",
            "escapeHtml(detail)",
            "escapeAttr(detail)",
            "escapeHtml(title)",
            "escapeAttr(roleLabel ? `${roleLabel}的${title}` : title)",
            "escapeAttr(countdown.title)",
            "escapeHtml(countdown.text)",
            "escapeHtml(noteError ||",
            "escapeHtml(updatedText)",
        ):
            self.assertIn(escaped, self.preview_js, f"缺少预期转义: {escaped}")
        self.assertIn("便笺预览已更新", self.preview_js)
        for raw in (
            'title="${nickname}"',
            'title="${metaText}"',
            'title="${detail}"',
            'title="${countdown.title}"',
            ">${nickname}<",
            ">${metaText}<",
            ">${detail}<",
            ">${accountName}<",
            "${first.message}",
            "${noteError}",
        ):
            self.assertNotIn(raw, self.preview_js, f"发现未转义插值: {raw}")

    def test_preview_countdown_shares_data_note_until_and_live_updater(self):
        self.assertIn('data-note-until="${Math.round(state.fullAt)}"', self.preview_js)
        self.assertIn('data-note-until="0"', self.preview_js)
        self.assertIn("noteFormatRemaining(state.fullAt - noteNow())", self.preview_js)
        self.assertIn("已到回满时间", self.js)
        live = self.js[self.js.index("function updateNoteLive()"):self.js.index("function maybeAutoVerifyNote")]
        self.assertIn('document.querySelectorAll("[data-note-until]")', live)
        self.assertIn("if (activeView === NOTE_VIEW) noteRenderNextFullSummary();", live)
        # Preview items use the same countdown class as the note page, so updateNoteLive handles both.
        self.assertIn("note-countdown note-preview-countdown", self.preview_js)
        self.assertIn('class="note-countdown', self.js)

    def test_preview_accessibility_markup_and_keyboard_buttons(self):
        self.assertIn('role="progressbar"', self.preview_js)
        self.assertIn('aria-valuemin="0"', self.preview_js)
        self.assertIn('aria-valuemax="${state.max}"', self.preview_js)
        self.assertIn('aria-valuenow="${ariaNow}"', self.preview_js)
        self.assertIn("aria-valuetext=", self.preview_js)
        self.assertIn('role="list"', self.preview_js)
        self.assertIn('role="listitem"', self.preview_js)
        self.assertIn('tabindex="0"', self.preview_js)
        self.assertIn('role="alert"', self.preview_js)
        self.assertIn('role="status"', self.preview_js)
        self.assertIn("data-note-preview-action=\"verify\"", self.preview_js)
        self.assertIn("data-note-preview-action=\"refresh\"", self.preview_js)
        self.assertIn("data-note-preview-action=\"open-note\"", self.preview_js)
        self.assertIn("data-note-preview-action=\"retry\"", self.preview_js)
        self.assertIn("#notePreview button:focus-visible", self.css)

    def test_old_panel_state_without_preview_key_keeps_preview_open(self):
        # initPanelState only overrides panel.open when the saved value is boolean.
        start = self.js.index("function initPanelState()")
        init = self.js[start:self.js.index("// 日志栏：", start)]
        self.assertIn("const open = saved?.[panel.dataset.panel];", init)
        self.assertIn("if (typeof open === \"boolean\") panel.open = open;", init)
        # Preview details has a different data-panel key, so old saved maps lack it -> default open.
        self.assertIn('data-panel="note-preview" open', self.html)

    def test_preview_list_scroll_is_css_capped(self):
        block = self.css[self.css.index(".note-preview-list {"):]
        block = block[:block.index("}")]
        self.assertIn("max-height:", block)
        self.assertIn("overflow-y: auto", block)
        self.assertIn("overscroll-behavior: contain", block)


class LauncherUrlAndOpenTests(unittest.TestCase):
    def test_web_console_url_edge_cases(self):
        self.assertEqual(web.web_console_url(" 127.0.0.1 ", 5890), "http://127.0.0.1:5890")
        self.assertEqual(web.web_console_url(None, 5890), "http://127.0.0.1:5890")
        self.assertEqual(web.web_console_url(" 0.0.0.0 ", 5890), "http://127.0.0.1:5890")
        self.assertEqual(web.web_console_url("::1", 5890), "http://[::1]:5890")
        self.assertEqual(web.web_console_url("[::]", 5890), "http://127.0.0.1:5890")
        self.assertEqual(web.web_console_url("172.16.0.9", 65535), "http://172.16.0.9:65535")

    def test_open_browser_runs_in_daemon_thread_and_does_not_block(self):
        started = threading.Event()
        release = threading.Event()

        def slow_open(url, **kwargs):
            started.set()
            release.wait(3)
            return True

        with patch.object(web.webbrowser, "open", side_effect=slow_open) as opener:
            t0 = time.monotonic()
            thread = web.open_browser_when_ready("http://127.0.0.1:5890", emit=lambda _m: None, delay=0)
            elapsed = time.monotonic() - t0
            try:
                self.assertLess(elapsed, 0.3, "open_browser_when_ready 不应阻塞调用方")
                self.assertTrue(thread.daemon)
                self.assertTrue(started.wait(2), "后台线程应调用 webbrowser.open")
                self.assertTrue(thread.is_alive(), "慢速浏览器打开期间调用方应已返回")
            finally:
                release.set()
                thread.join(timeout=3)
        self.assertFalse(thread.is_alive())
        opener.assert_called_once_with("http://127.0.0.1:5890", new=2, autoraise=True)

    def test_open_browser_waits_for_delay_then_opens(self):
        called = threading.Event()
        with patch.object(web.webbrowser, "open", side_effect=lambda *a, **k: (called.set(), True)[1]):
            thread = web.open_browser_when_ready("http://127.0.0.1:5890", emit=lambda _m: None, delay=0.25)
            try:
                self.assertFalse(called.wait(0.08), "delay 内不应提前打开浏览器")
                self.assertTrue(called.wait(2), "delay 后应调用 webbrowser.open")
            finally:
                thread.join(timeout=3)
        self.assertFalse(thread.is_alive())

    def test_open_browser_emit_none_does_not_raise_on_failure_or_false(self):
        for outcome in (False, RuntimeError("无浏览器")):
            with self.subTest(outcome=outcome):
                kwargs = {"side_effect": outcome} if isinstance(outcome, Exception) else {"return_value": outcome}
                with patch.object(web.webbrowser, "open", **kwargs):
                    thread = web.open_browser_when_ready("http://127.0.0.1:5890", emit=None, delay=0)
                    thread.join(timeout=3)
                self.assertFalse(thread.is_alive())

    def test_serve_keeps_serving_even_if_browser_open_raises(self):
        """真实 open_browser_when_ready 线程 + 假 server：浏览器抛错后 serve_forever 仍被调用且日志有兜底 URL。"""
        open_called = threading.Event()

        class FakeServer:
            def serve_forever(self):
                open_called.wait(3)
                raise KeyboardInterrupt

            def server_close(self):
                return None

        class FakeApp:
            password_is_set = True
            _restart_requested = False

            def __init__(self, *_a, **_k):
                self.logs = []
                self._server = None
                self.port = 0

            def log(self, message, component="web"):
                self.logs.append((message, component))

            def start(self):
                return None

            def stop(self):
                return None

        app = FakeApp()
        srv = FakeServer()

        def failing_open(url, **kwargs):
            open_called.set()
            raise RuntimeError("QA 浏览器启动失败")

        with (
            patch.object(web, "WebApp", return_value=app),
            patch.object(web, "create_server", return_value=(srv, 5941)),
            patch.object(web, "print_startup_banner"),
            patch.object(web.webbrowser, "open", side_effect=failing_open),
        ):
            web.serve(pathlib.Path("config.yaml"), "127.0.0.1", 5940, open_browser=True)
            # give the daemon logger thread a moment to append its fallback message
            for _ in range(40):
                if any("自动打开浏览器失败" in m for m, _ in app.logs):
                    break
                time.sleep(0.05)
        messages = [m for m, _ in app.logs]
        self.assertTrue(open_called.is_set())
        self.assertTrue(any("自动打开浏览器失败" in m and "QA 浏览器启动失败" in m for m in messages), messages)
        self.assertTrue(any("http://127.0.0.1:5941" in m for m in messages), messages)
        self.assertIn("Web 控制台已启动: http://127.0.0.1:5941", messages)


class PortDriftTests(unittest.TestCase):
    def setUp(self):
        self.occupied = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.occupied.bind(("127.0.0.1", 0))
        self.occupied.listen(5)
        self.port = self.occupied.getsockname()[1]
        self.addCleanup(self.occupied.close)
        self.server = None

    def tearDown(self):
        if self.server is not None:
            try:
                self.server.server_close()
            except Exception:
                pass

    def test_create_server_shifts_when_port_held_by_plain_listener(self):
        if self.port > 65505:
            self.skipTest("ephemeral port too high for +30 fallback range")
        self.server, actual = web.create_server("127.0.0.1", self.port)
        self.assertNotEqual(actual, self.port, "占用端口应触发 create_server 切换")
        self.assertGreater(actual, self.port)
        self.assertEqual(self.server.server_address[1], actual)
        self.assertEqual(web.web_console_url("127.0.0.1", actual), f"http://127.0.0.1:{actual}")

    def test_create_server_retries_posix_eaddrinuse_without_winerror(self):
        """回归 QA-PL-2：POSIX 的 EADDRINUSE（无 winerror）也应尝试后续端口。"""
        class FakeServer:
            pass

        fake_second = FakeServer()
        err = OSError(errno.EADDRINUSE, "Address already in use")
        with patch.object(web, "WebConsoleHTTPServer", side_effect=[err, fake_second]) as ctor:
            srv, actual = web.create_server("127.0.0.1", 5940)
        self.assertIs(srv, fake_second)
        self.assertEqual(actual, 5941, "EADDRINUSE 后应尝试下一个候选端口")
        self.assertEqual(ctor.call_count, 2)

    @unittest.skipUnless(sys.platform == "win32", "Windows SO_REUSEADDR 语义导致；Linux 不会双绑定")
    def test_create_server_shifts_when_port_held_by_reuseaddr_listener_on_windows(self):
        """回归 QA-PL-1：Windows 上另一个 SO_REUSEADDR 监听者占用端口时也必须切换。

        修复：`WebConsoleHTTPServer.allow_reuse_address = os.name != "nt"`，Windows 上
        不再共享监听端口，bind 抛出 10048 后由 `create_server` 顺延到后续端口。
        """
        occupant = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _QuietHandler)
        self.addCleanup(occupant.server_close)
        port = occupant.server_address[1]
        if port > 65505:
            self.skipTest("ephemeral port too high for +30 fallback range")
        srv, actual = web.create_server("127.0.0.1", port)
        self.server = srv
        self.assertNotEqual(actual, port, "端口被 SO_REUSEADDR 监听者占用时应切换到后续端口")
        self.assertNotEqual(actual, 0)


class CliOpenBrowserDispatchTests(unittest.TestCase):
    def test_main_passes_open_alias_and_overrides_to_command_serve(self):
        with patch.object(cli, "command_serve", return_value=0) as cmd:
            code = cli.main(["-c", "qa-config.yaml", "serve", "--open", "--host", "0.0.0.0", "--port", "5891"])
        self.assertEqual(code, 0)
        args = cmd.call_args.args
        self.assertEqual(str(args[0]), "qa-config.yaml")
        self.assertEqual(args[1:], ("0.0.0.0", 5891, True))

    def test_main_default_serve_does_not_open_browser(self):
        with patch.object(cli, "command_serve", return_value=0) as cmd:
            cli.main(["serve"])
        self.assertEqual(cmd.call_args.args[1:], (None, None, False))

    def test_parser_flag_alias_mutually_equivalent_and_option_order(self):
        parser = cli.build_parser()
        a = parser.parse_args(["serve", "--open-browser", "--port", "5899"])
        b = parser.parse_args(["serve", "--open", "--port", "5899"])
        self.assertEqual((a.open_browser, a.port), (True, 5899))
        self.assertEqual((b.open_browser, b.port), (True, 5899))
        self.assertFalse(parser.parse_args(["serve"]).open_browser)
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            parser.parse_args(["note", "--open"])  # only serve supports it


class RunBatchAndDocsTests(unittest.TestCase):
    def test_run_bat_bytes_are_strict_crlf_ascii_no_bom_and_expected_lines(self):
        raw = (ROOT / "run.bat").read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "run.bat 不应带 UTF-8 BOM")
        self.assertIn(b"\r\n", raw)
        self.assertNotIn(b"\n", raw.replace(b"\r\n", b""), "run.bat 不应有裸 LF")
        self.assertTrue(raw.endswith(b"\r\n"), "run.bat 应以 CRLF 结尾")
        raw.decode("ascii")  # 纯 ASCII，避免 cmd 代码页问题
        lines = raw.decode("ascii").split("\r\n")[:-1]
        self.assertEqual(lines[0], "@echo off")
        self.assertIn('cd /d "%~dp0"', lines)
        self.assertIn("title MiyoQian", lines)
        self.assertIn("uv run python main.py serve --open-browser", lines)
        self.assertEqual(lines[-1], "pause")
        # 脚本不写死机器路径，也不含凭据。
        self.assertNotIn("D:\\", raw.decode("ascii"))
        self.assertNotIn(":\\", raw.decode("ascii"), "run.bat 不应写死任何盘符路径")
        self.assertNotIn("Users\\", raw.decode("ascii"))

    def test_run_bat_not_ignored_and_is_new_untracked_file(self):
        # run.bat 现在是待提交的新文件（untracked），.gitignore 不得再忽略它。
        proc = subprocess.run(["git", "check-ignore", "-q", "run.bat"], cwd=ROOT, capture_output=True)
        self.assertNotEqual(proc.returncode, 0, "run.bat 不应被 .gitignore 忽略")
        gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
        self.assertNotIn("run.bat", [x.strip() for x in gitignore.splitlines() if x.strip() and not x.startswith("#")])
        tracked = subprocess.run(["git", "ls-files", "--error-unmatch", "run.bat"], cwd=ROOT, capture_output=True)
        untracked = subprocess.run(["git", "status", "--porcelain", "--", "run.bat"], cwd=ROOT, capture_output=True, text=True)
        self.assertTrue(tracked.returncode == 0 or "?? run.bat" in untracked.stdout, "run.bat 必须已跟踪或以待提交新文件存在")

    def test_readme_and_docs_cover_preview_and_launcher(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        docs = (ROOT / "docs" / "daily-note.md").read_text(encoding="utf-8")
        for needle in ("便笺预览", "run.bat", "--open-browser", "--open", "浏览器"):
            self.assertIn(needle, readme, f"README 缺少 {needle}")
        for needle in ("首页便笺预览", "--open-browser", "run.bat", "快捷方式"):
            self.assertIn(needle, docs, f"docs 缺少 {needle}")
        self.assertIn("docs/preview-verify.png", readme)
        self.assertTrue((ROOT / "docs" / "preview-verify.png").is_file())
        self.assertIn("[docs/daily-note.md]", readme)


if __name__ == "__main__":
    unittest.main(verbosity=2)
