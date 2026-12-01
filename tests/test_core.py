import json
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deepdict import ai, capture, config, macutil, tts  # noqa: E402
from deepdict.markdown_view import render_markdown  # noqa: E402

if sys.platform == "win32":
    from deepdict import win32util  # noqa: E402
else:
    win32util = None  # type: ignore[assignment]


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old = os.environ.get("DEEPDICT_CONFIG_DIR")
        os.environ["DEEPDICT_CONFIG_DIR"] = self._tmp.name

    def tearDown(self):
        if self._old is None:
            os.environ.pop("DEEPDICT_CONFIG_DIR", None)
        else:
            os.environ["DEEPDICT_CONFIG_DIR"] = self._old
        self._tmp.cleanup()

    def test_defaults_without_file(self):
        cfg = config.load_config()
        self.assertEqual(cfg["model"], "deepseek-chat")
        expected_hotkey = "Cmd+Alt+Q" if sys.platform == "darwin" else "Ctrl+Alt+Q"
        self.assertEqual(cfg["hotkey"], expected_hotkey)
        self.assertFalse(config.is_configured(cfg))

    def test_roundtrip(self):
        cfg = config.load_config()
        cfg["api_key"] = "sk-test"
        cfg["target_language"] = "English"
        config.save_config(cfg)
        again = config.load_config()
        self.assertEqual(again["api_key"], "sk-test")
        self.assertEqual(again["target_language"], "English")
        self.assertTrue(config.is_configured(again))
        self.assertNotIn("sk-test", config.config_path().read_text(encoding="utf-8"))
        self.assertIn("sk-test", (config.config_dir() / ".env").read_text(encoding="utf-8"))

    def test_legacy_key_moves_to_env(self):
        config.config_path().write_text(json.dumps({"api_key": "sk-legacy"}), encoding="utf-8")
        self.assertEqual(config.load_config()["api_key"], "sk-legacy")
        self.assertNotIn("sk-legacy", config.config_path().read_text(encoding="utf-8"))
        self.assertIn("sk-legacy", (config.config_dir() / ".env").read_text(encoding="utf-8"))

    def test_broken_file_falls_back(self):
        path = config.config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json", encoding="utf-8")
        self.assertEqual(config.load_config()["model"], "deepseek-chat")


class TextTests(unittest.TestCase):
    def test_clean_text(self):
        raw = "  hello\r\n\r\n\r\nworld  \n\n"
        self.assertEqual(capture.clean_text(raw), "hello\n\nworld")
        self.assertEqual(capture.clean_text(None), "")

    def test_clean_text_truncates(self):
        out = capture.clean_text("x" * 50, limit=10)
        self.assertTrue(out.endswith("…"))
        self.assertEqual(len(out), 11)

    @unittest.skipUnless(sys.platform == "win32", "Windows only")
    def test_parse_hotkey(self):
        self.assertEqual(win32util.parse_hotkey("Ctrl+Alt+D"), (0x4002 | 0x0001, 0x44))
        self.assertIsNotNone(win32util.parse_hotkey("Ctrl+Shift+Space"))
        self.assertIsNotNone(win32util.parse_hotkey("F9"))
        self.assertIsNone(win32util.parse_hotkey(""))
        self.assertIsNone(win32util.parse_hotkey("Hi"))

    def test_mac_parse_hotkey(self):
        self.assertEqual(macutil.parse_hotkey("Cmd+Alt+Q"), "<cmd>+<alt>+q")
        self.assertEqual(macutil.parse_hotkey("Ctrl+Shift+Space"), "<ctrl>+<shift>+<space>")
        self.assertEqual(macutil.parse_hotkey("F9"), "<f9>")
        self.assertIsNone(macutil.parse_hotkey(""))
        self.assertIsNone(macutil.parse_hotkey("InvalidKeyName"))

    def test_mac_parse_hotkey_quartz(self):
        self.assertEqual(macutil.parse_hotkey_quartz("Cmd+Alt+Q"), ((1 << 20) | (1 << 19), 12))
        self.assertEqual(macutil.parse_hotkey_quartz("Cmd+Alt+S"), ((1 << 20) | (1 << 19), 1))
        self.assertEqual(macutil.parse_hotkey_quartz("Ctrl+Shift+Space"), ((1 << 18) | (1 << 17), 49))
        self.assertEqual(macutil.parse_hotkey_quartz("F9"), (0, 101))
        self.assertIsNone(macutil.parse_hotkey_quartz(""))
        self.assertIsNone(macutil.parse_hotkey_quartz("InvalidKeyName"))

    def test_mac_install_app_bundle(self):
        import plistlib

        with tempfile.TemporaryDirectory() as tmp:
            app_path = macutil.install_app_bundle(
                python_executable="/path/with space/python",
                app_dir=Path(tmp),
                version="0.2.0",
                icns_bytes=b"icns\x00\x00\x00\x08",
            )
            self.assertEqual(app_path, Path(tmp) / "DeepDict.app")
            info_path = app_path / "Contents" / "Info.plist"
            launcher_path = app_path / "Contents" / "MacOS" / "DeepDict"
            icon_path = app_path / "Contents" / "Resources" / "AppIcon.icns"
            self.assertTrue(info_path.is_file())
            self.assertTrue(launcher_path.is_file())
            self.assertTrue(icon_path.is_file())
            with info_path.open("rb") as handle:
                info = plistlib.load(handle)
            self.assertEqual(info["CFBundleName"], "DeepDict")
            self.assertEqual(info["CFBundleIconFile"], "AppIcon")
            self.assertEqual(info["CFBundleShortVersionString"], "0.2.0")
            launcher_text = launcher_path.read_text(encoding="utf-8")
            self.assertIn("'/path/with space/python' -m deepdict", launcher_text)
            if sys.platform != "win32":
                self.assertTrue(os.access(launcher_path, os.X_OK))

    @unittest.skipUnless(sys.platform == "darwin", "macOS only")
    def test_mac_build_icns_bytes(self):
        data = macutil.build_icns_bytes()
        self.assertTrue(data.startswith(b"icns"))
        self.assertGreater(len(data), 1024)

    @unittest.skipUnless(sys.platform == "win32", "Windows only")
    def test_win32_64bit_signatures_and_integrity(self):
        self.assertIsNotNone(win32util.user32.CallNextHookEx.argtypes)
        self.assertIsNotNone(win32util.user32.SetWindowsHookExW.argtypes)
        self.assertIsNotNone(win32util.kernel32.CreateMutexW.restype)
        self.assertIn(win32util.process_integrity_level(), {"Untrusted", "Low", "Medium", "High", "System"})
        self.assertFalse(win32util.set_window_noactivate(0))

    def test_clipboard_settle_waits_for_multi_format_writes(self):
        seq = iter([10, 11, 12, 12, 12, 12, 12, 12, 12])
        from deepdict import platform_util

        old = platform_util.clipboard_sequence
        platform_util.clipboard_sequence = lambda: next(seq, 12)
        try:
            self.assertTrue(capture._wait_clipboard_settled(10, wait_timeout=0.5, settle_ms=0.04))
        finally:
            platform_util.clipboard_sequence = old

    def test_tts_voice_auto_detection(self):
        self.assertEqual(tts.choose_voice("안녕하세요"), tts.VOICE_KOREAN)
        self.assertEqual(tts.choose_voice("Python에서 감사합니다"), tts.VOICE_KOREAN)
        self.assertEqual(tts.choose_voice("Serendipity"), tts.VOICE_ENGLISH)
        self.assertEqual(tts.choose_voice("こんにちは"), tts.VOICE_JAPANESE)
        self.assertEqual(tts.choose_voice("你好世界"), tts.VOICE_CHINESE)
        self.assertEqual(tts.prepare_tts_text("  hello\n  world  "), "hello world")

    def test_bubble_has_translate_and_speak_zones(self):
        from PyQt5.QtCore import QPoint
        from deepdict import ui

        self.assertEqual(ui.Bubble._zone_at(ui.Bubble, QPoint(40, 20)), "translate")
        self.assertEqual(ui.Bubble._zone_at(ui.Bubble, QPoint(116, 20)), "speak")

    def test_ocr_select_words_for_double_click_and_drag(self):
        from deepdict import ocr

        words = [
            ocr.OcrWord("a", 10, 50, 15, 24, 0),
            ocr.OcrWord("lot", 30, 50, 36, 24, 0),
            ocr.OcrWord("of", 72, 50, 24, 24, 0),
            ocr.OcrWord("polyglots", 104, 50, 110, 26, 0),
            ocr.OcrWord("is", 220, 50, 20, 24, 0),
        ]
        self.assertEqual(ocr.select_words_for_region(words, (150, 62, 150, 62), is_double_click=True), "polyglots")
        self.assertEqual(ocr.select_words_for_region(words, (32, 60, 205, 64), is_double_click=False), "lot of polyglots")
        split = ocr.split_line_to_words([[0, 50], [210, 50], [210, 76], [0, 76]], "a lot of polyglots is", 0)
        self.assertEqual([w.text for w in split], ["a", "lot", "of", "polyglots", "is"])
        self.assertGreater(split[3].x, split[2].x)
        self.assertEqual(
            ocr.fix_common_ocr_artifacts("Maybe youtre learning that languaoe, donlt stop."),
            "Maybe you're learning that language, don't stop.",
        )
        # 同一视觉行即使被检测器拆成不同 line_idx，也必须按 X 坐标从左到右还原为单行
        scrambled = [
            ocr.OcrWord("it", 180, 50, 20, 26, 0),
            ocr.OcrWord("is", 206, 50, 22, 26, 0),
            ocr.OcrWord("probably", 236, 51, 90, 26, 1),
            ocr.OcrWord("okay.", 334, 51, 56, 26, 1),
            ocr.OcrWord("to", 80, 52, 24, 26, 2),
            ocr.OcrWord("view", 110, 52, 54, 26, 2),
        ]
        self.assertEqual(
            ocr.select_words_for_region(scrambled, (75, 62, 395, 64), is_double_click=False),
            "to view it is probably okay.",
        )

    def test_updater_helpers(self):
        from deepdict import updater

        self.assertTrue(updater.ARCHIVE_URL.startswith("https://github.com/"))
        py = updater._python_for_pip()
        self.assertTrue(bool(py))
        if sys.platform == "win32":
            self.assertNotEqual(Path(py).name.lower(), "pythonw.exe")


class MarkdownTests(unittest.TestCase):
    def test_bold_and_list(self):
        html = render_markdown("**译文**：你好\n- 第一条\n- 第二条")
        self.assertIn("<b>译文</b>", html)
        self.assertEqual(html.count("<li>"), 2)
        self.assertIn("<ul>", html)

    def test_code_and_escape(self):
        html = render_markdown("用 `<tag>` 测试\n<script>alert(1)</script>")
        self.assertIn("<code>&lt;tag&gt;</code>", html)
        self.assertNotIn("<script>", html)

    def test_heading_and_quote(self):
        html = render_markdown("## 标题\n> 引用")
        self.assertIn("<h4>标题</h4>", html)
        self.assertIn("<blockquote>引用</blockquote>", html)

    def test_link(self):
        html = render_markdown("见 [文档](https://example.com)")
        self.assertIn('href="https://example.com"', html)

    def test_document_html_font_family(self):
        from deepdict.markdown_view import document_html

        doc = document_html("<p>你好</p>", font_size=15, font_family='"LXGW WenKai", "PingFang SC", sans-serif')
        self.assertIn('font-family: "LXGW WenKai", "PingFang SC", sans-serif;', doc)
        default_doc = document_html("<p>你好</p>")
        self.assertIn('"LXGW WenKai"', default_doc)
        self.assertIn('"Apple SD Gothic Neo"', default_doc)

    def test_example_sentence_gets_inline_tts_button(self):
        md = "- **例句**：*봄이 오면 개나리꽃이 핍니다.*（春天一到，连翘花就会开。）"
        html = render_markdown(md)
        self.assertIn('href="tts://speak?text=', html)
        self.assertIn("dd://speaker.png", html)
        self.assertIn("朗读", html)
        from deepdict.markdown_view import extract_example_speech

        self.assertEqual(
            extract_example_speech("**例句**：*봄이 오면 개나리꽃이 핍니다.*（春天一到，连翘花就会开。）"),
            "봄이 오면 개나리꽃이 핍니다.",
        )
        self.assertEqual(
            extract_example_speech("例句：Serendipity happens when you least expect it.（机缘巧合总在不经意间发生。）"),
            "Serendipity happens when you least expect it.",
        )


class _SSEHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    pieces = ["**译", "文**：", "你好"]
    status = 200
    last_payload = None

    def log_message(self, *args):
        pass

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw_body = self.rfile.read(length)
        try:
            type(self).last_payload = json.loads(raw_body.decode("utf-8"))
        except Exception:
            type(self).last_payload = None
        if self.status != 200:
            body = json.dumps({"error": {"message": "bad key"}}).encode()
            self.send_response(self.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for piece in self.pieces:
            payload = {"choices": [{"delta": {"content": piece}}]}
            self.wfile.write(f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode())
            self.wfile.flush()
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


class AIClientTests(unittest.TestCase):
    def _serve(self, status=200):
        handler = type("Handler", (_SSEHandler,), {"status": status})
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}/v1"

    def _run(self, base_url):
        cfg = {"api_key": "sk-test", "base_url": base_url, "model": "deepseek-chat", "max_tokens": 50}
        chunks, errors, done = [], [], []
        client = ai.DeepSeekClient(cfg)
        client.stream(
            "hello",
            "test",
            on_delta=chunks.append,
            on_done=lambda: done.append(True),
            on_error=errors.append,
        )
        deadline = time.time() + 8
        while time.time() < deadline and not done and not errors:
            time.sleep(0.02)
        return chunks, errors, done

    def test_stream_success(self):
        chunks, errors, done = self._run(self._serve())
        self.assertEqual(errors, [])
        self.assertEqual("".join(chunks), "**译文**：你好")
        self.assertTrue(done)

    def test_stream_bad_key_message(self):
        chunks, errors, done = self._run(self._serve(status=401))
        self.assertTrue(errors)
        self.assertIn("API Key", errors[0])
        self.assertFalse(done)

    def test_build_messages_contains_target_language(self):
        msgs = ai.build_messages("hello", {"target_language": "日本語"})
        self.assertEqual(msgs[0]["role"], "system")
        self.assertIn("日本語", msgs[0]["content"])
        self.assertIn("hello", msgs[1]["content"])

    def test_followup_stream_messages_preserves_history(self):
        handler = type("FollowupHandler", (_SSEHandler,), {"status": 200, "last_payload": None})
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        base_url = f"http://127.0.0.1:{server.server_address[1]}/v1"

        cfg = {"api_key": "sk-test", "base_url": base_url, "model": "deepseek-chat", "max_tokens": 50}
        messages = ai.build_messages("Serendipity", cfg)
        messages.append({"role": "assistant", "content": "**译文**：机缘巧合"})
        messages.append({"role": "user", "content": "请再造两个学术例句"})

        chunks, errors, done = [], [], []
        client = ai.DeepSeekClient(cfg)
        client.stream_messages(
            messages,
            on_delta=chunks.append,
            on_done=lambda: done.append(True),
            on_error=errors.append,
        )
        deadline = time.time() + 8
        while time.time() < deadline and not done and not errors:
            time.sleep(0.02)
        self.assertEqual(errors, [])
        self.assertTrue(done)
        self.assertEqual("".join(chunks), "**译文**：你好")
        self.assertIsNotNone(handler.last_payload)
        self.assertEqual(len(handler.last_payload["messages"]), 4)
        self.assertEqual(handler.last_payload["messages"][-1]["content"], "请再造两个学术例句")


if __name__ == "__main__":
    unittest.main()
