"""跨平台语音朗读（TTS）：基于微软 Edge 神经语音，支持韩语/英语/日语/中文自动识别。

- 语音合成：edge-tts（纯 Python，Windows / macOS / Linux 通用，免费，不消耗 DeepSeek API）
- 音频播放：Windows 使用系统内置 winmm.dll（MCI），macOS 使用系统内置 afplay，零额外播放器依赖
"""

from __future__ import annotations

import asyncio
import atexit
import ctypes
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Callable

VOICE_KOREAN = "ko-KR-SunHiNeural"
VOICE_ENGLISH = "en-US-AriaNeural"
VOICE_JAPANESE = "ja-JP-NanamiNeural"
VOICE_CHINESE = "zh-CN-XiaoxiaoNeural"

MAX_TTS_CHARS = 600
MAX_CACHE_ITEMS = 16


def choose_voice(text: str) -> str:
    """根据文本字符自动选择对应女声神经语音（韩语 / 日语 / 中文 / 英语）。"""
    cleaned = (text or "").strip()
    if not cleaned:
        return VOICE_ENGLISH

    ko_count = 0
    ja_kana = 0
    zh_count = 0
    latin_count = 0

    for ch in cleaned:
        code = ord(ch)
        if (0xAC00 <= code <= 0xD7A3) or (0x1100 <= code <= 0x11FF) or (0x3130 <= code <= 0x318F):
            ko_count += 1
        elif (0x3040 <= code <= 0x30FF) or (0x31F0 <= code <= 0x31FF):
            ja_kana += 1
        elif 0x4E00 <= code <= 0x9FFF:
            zh_count += 1
        elif ("A" <= ch <= "Z") or ("a" <= ch <= "z"):
            latin_count += 1

    # 只要包含韩文（哪怕夹杂英文术语），优先用韩语神经语音
    if ko_count > 0:
        return VOICE_KOREAN
    if ja_kana > 0:
        return VOICE_JAPANESE
    if zh_count > 0 and zh_count >= latin_count:
        return VOICE_CHINESE
    return VOICE_ENGLISH


def prepare_tts_text(text: str, limit: int = MAX_TTS_CHARS) -> str:
    """清洗并截断待朗读文本。"""
    cleaned = " ".join((text or "").split()).strip()
    if limit and len(cleaned) > limit:
        cleaned = cleaned[:limit].rstrip()
    return cleaned


def _play_mp3_windows(path: Path, alias: str, stop_event: threading.Event) -> None:
    """使用 Windows 内置 winmm.dll (MCI) 在单线程内安全打开、播放、轮询和关闭 MP3。"""
    winmm = ctypes.WinDLL("winmm", use_last_error=False)
    winmm.mciSendStringW.argtypes = (ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint, ctypes.c_void_p)
    winmm.mciSendStringW.restype = ctypes.c_uint

    buf = ctypes.create_unicode_buffer(128)
    opened = False
    try:
        err = winmm.mciSendStringW(f'open "{path}" type mpegvideo alias {alias}', buf, len(buf), None)
        if err != 0:
            raise RuntimeError(f"系统音频打开失败 (MCI {err})")
        opened = True
        err = winmm.mciSendStringW(f"play {alias}", buf, len(buf), None)
        if err != 0:
            raise RuntimeError(f"系统音频播放失败 (MCI {err})")

        while not stop_event.is_set():
            buf.value = ""
            rc = winmm.mciSendStringW(f"status {alias} mode", buf, len(buf), None)
            if rc != 0 or buf.value.strip().lower() != "playing":
                break
            time.sleep(0.04)
    finally:
        if opened:
            winmm.mciSendStringW(f"stop {alias}", buf, len(buf), None)
            winmm.mciSendStringW(f"close {alias}", buf, len(buf), None)


def _play_mp3_posix(path: Path, stop_event: threading.Event) -> None:
    """macOS 使用内置 afplay；Linux 依次尝试 ffplay / mpg123。"""
    if sys.platform == "darwin":
        cmd = ["afplay", str(path)]
    elif shutil.which("ffplay"):
        cmd = ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet", str(path)]
    elif shutil.which("mpg123"):
        cmd = ["mpg123", "-q", str(path)]
    else:
        raise RuntimeError("未找到可用的音频播放器（请安装 ffplay 或 mpg123）")

    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        while proc.poll() is None:
            if stop_event.is_set():
                proc.terminate()
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                return
            time.sleep(0.04)
    finally:
        if proc.poll() is None:
            proc.kill()


def _synthesize_to_file(text: str, voice: str, dest: Path) -> None:
    try:
        import edge_tts
    except ImportError as exc:
        raise RuntimeError("未安装 edge-tts，请运行 pip install edge-tts") from exc

    async def _run() -> None:
        comm = edge_tts.Communicate(text, voice)
        await comm.save(str(dest))

    asyncio.run(_run())
    if not dest.exists() or dest.stat().st_size < 100:
        raise RuntimeError("语音合成返回空音频")


class TTSPlayer:
    """带临时缓存、可随时打断的跨平台朗读控制器。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._token = 0
        self._stop_event: threading.Event | None = None
        self._busy = False
        self._cache_dir = Path(tempfile.mkdtemp(prefix="deepdict-tts-"))
        self._cache: OrderedDict[tuple[str, str], Path] = OrderedDict()
        atexit.register(self.cleanup)

    def is_busy(self) -> bool:
        with self._lock:
            return self._busy

    def stop(self) -> None:
        with self._lock:
            self._token += 1
            if self._stop_event is not None:
                self._stop_event.set()
            self._busy = False

    def speak(
        self,
        text: str,
        on_state: Callable[[str, str], None] | None = None,
    ) -> None:
        cleaned = prepare_tts_text(text)
        if not cleaned:
            if on_state:
                on_state("idle", "")
            return

        voice = choose_voice(cleaned)
        with self._lock:
            self._token += 1
            token = self._token
            if self._stop_event is not None:
                self._stop_event.set()
            stop_event = threading.Event()
            self._stop_event = stop_event
            self._busy = True

        threading.Thread(
            target=self._worker,
            args=(token, cleaned, voice, stop_event, on_state),
            name="deepdict-tts",
            daemon=True,
        ).start()

    def _is_current(self, token: int, stop_event: threading.Event) -> bool:
        with self._lock:
            return token == self._token and not stop_event.is_set()

    def _get_or_create_audio(self, text: str, voice: str) -> Path:
        key = (voice, text)
        with self._lock:
            cached = self._cache.get(key)
            if cached is not None and cached.exists():
                self._cache.move_to_end(key)
                return cached

        digest = hashlib.sha256(f"{voice}\0{text}".encode("utf-8")).hexdigest()[:16]
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = self._cache_dir / f"{digest}_{os.getpid()}_{time.monotonic_ns()}.tmp.mp3"
        final_path = self._cache_dir / f"{digest}.mp3"

        try:
            _synthesize_to_file(text, voice, tmp_path)
            tmp_path.replace(final_path)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

        with self._lock:
            self._cache[key] = final_path
            self._cache.move_to_end(key)
            while len(self._cache) > MAX_CACHE_ITEMS:
                _, old_path = self._cache.popitem(last=False)
                try:
                    old_path.unlink(missing_ok=True)
                except OSError:
                    pass
        return final_path

    def _worker(
        self,
        token: int,
        text: str,
        voice: str,
        stop_event: threading.Event,
        on_state: Callable[[str, str], None] | None,
    ) -> None:
        def notify(state: str, err: str = "") -> None:
            if on_state is None:
                return
            if state in ("loading", "playing") and not self._is_current(token, stop_event):
                return
            on_state(state, err)

        try:
            notify("loading")
            audio_path = self._get_or_create_audio(text, voice)
            if not self._is_current(token, stop_event):
                return

            notify("playing")
            if sys.platform == "win32":
                _play_mp3_windows(audio_path, f"ddtts_{token}", stop_event)
            else:
                _play_mp3_posix(audio_path, stop_event)
        except Exception as exc:  # noqa: BLE001
            if self._is_current(token, stop_event):
                with self._lock:
                    if token == self._token:
                        self._busy = False
                notify("error", f"朗读失败：{exc}")
                return
        finally:
            with self._lock:
                is_still_current = token == self._token
                if is_still_current:
                    self._busy = False
            if is_still_current:
                notify("idle")

    def cleanup(self) -> None:
        self.stop()
        try:
            if self._cache_dir.exists():
                shutil.rmtree(self._cache_dir, ignore_errors=True)
        except Exception:
            pass
