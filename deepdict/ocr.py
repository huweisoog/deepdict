"""跨平台离线 OCR 兜底：优先使用 RapidOCR（PaddleOCR ONNX），缺失时回退系统内置 OCR。

- 主引擎：rapidocr-onnxruntime（Windows / macOS 通用，离线免费，中英识别精度高，不消耗 DeepSeek 额度）
- 备用引擎：Windows 内置 Windows.Media.Ocr / macOS 内置 Vision 框架
- 预处理：仅洗白蓝色/彩色选区高亮底色，完整保留字体抗锯齿灰度，兼顾精度与速度
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

from PyQt5.QtCore import Qt
from PyQt5.QtGui import QImage

_RAPID_LOCK = threading.Lock()
_RAPID_ENGINE = None
_RAPID_UNAVAILABLE = False

_WIN_OCR_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$ImgPath = $env:DEEPDICT_OCR_IMG
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]
function Await($WinRtTask, $ResultType) {
    $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    $netTask.Result
}
[Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime] | Out-Null
[Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime] | Out-Null
[Windows.Globalization.Language, Windows.Globalization, ContentType=WindowsRuntime] | Out-Null

$file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($ImgPath)) ([Windows.Storage.StorageFile])
$stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
$decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])

$available = @([Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages | ForEach-Object { $_.LanguageTag })
$preferred = @('en-US', 'ko-KR', 'zh-Hans-CN', 'ja-JP')
$order = @()
foreach ($tag in $preferred) {
    if ($available -contains $tag) { $order += $tag }
}
foreach ($tag in $available) {
    if ($order -notcontains $tag) { $order += $tag }
}

function RunOcr($tag) {
    $lang = [Windows.Globalization.Language]::new($tag)
    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($lang)
    if ($null -eq $engine) { return $null }
    return Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
}

$best = $null
foreach ($tag in $order) {
    $res = RunOcr $tag
    if ($null -ne $res -and $res.Text -and $res.Text.Trim().Length -gt 0) {
        $best = $res
        break
    }
}

$words = @()
if ($null -ne $best) {
    $lineIdx = 0
    foreach ($line in $best.Lines) {
        foreach ($w in $line.Words) {
            $r = $w.BoundingRect
            $words += [PSCustomObject]@{
                text = $w.Text
                x = [double]$r.X
                y = [double]$r.Y
                w = [double]$r.Width
                h = [double]$r.Height
                line = $lineIdx
            }
        }
        $lineIdx++
    }
}
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
ConvertTo-Json -InputObject $words -Compress
"""

_MAC_OCR_SWIFT = r"""
import Foundation
import Vision
import AppKit

let args = CommandLine.arguments
guard args.count > 1,
      let nsImage = NSImage(contentsOfFile: args[1]),
      let cgImage = nsImage.cgImage(forProposedRect: nil, context: nil, hints: nil) else {
    print("[]")
    exit(0)
}
let width = Double(cgImage.width)
let height = Double(cgImage.height)
let req = VNRecognizeTextRequest()
req.recognitionLevel = .accurate
req.recognitionLanguages = ["en-US", "ko-KR", "zh-Hans"]
let handler = VNImageRequestHandler(cgImage: cgImage, options: [:])
try? handler.perform([req])
var items: [[String: Any]] = []
for (idx, obs) in (req.results ?? []).enumerated() {
    guard let top = obs.topCandidates(1).first else { continue }
    let full = top.string
    var start = full.startIndex
    for part in full.split(separator: " ") {
        if let range = full.range(of: part, range: start..<full.endIndex) {
            start = range.upperBound
            if let box = try? top.boundingBox(for: range)?.boundingBox {
                items.append([
                    "text": String(part),
                    "x": Double(box.origin.x) * width,
                    "y": (1.0 - Double(box.origin.y + box.size.height)) * height,
                    "w": Double(box.size.width) * width,
                    "h": Double(box.size.height) * height,
                    "line": idx,
                ])
            }
        }
    }
}
if let data = try? JSONSerialization.data(withJSONObject: items),
   let out = String(data: data, encoding: .utf8) {
    print(out)
} else {
    print("[]")
}
"""


@dataclass
class OcrWord:
    text: str
    x: float
    y: float
    w: float
    h: float
    line: int = 0

    @property
    def cx(self) -> float:
        return self.x + self.w * 0.5

    @property
    def cy(self) -> float:
        return self.y + self.h * 0.5

    @property
    def x2(self) -> float:
        return self.x + self.w

    @property
    def y2(self) -> float:
        return self.y + self.h


def _char_weight(ch: str) -> float:
    code = ord(ch)
    if ch == " ":
        return 0.45
    if (0x4E00 <= code <= 0x9FFF) or (0xAC00 <= code <= 0xD7A3) or (0x3040 <= code <= 0x30FF):
        return 1.85
    if ch in "ilI1.,;:!|'\"`":
        return 0.55
    return 1.0


def split_line_to_words(
    box: list[list[float]],
    text: str,
    line_idx: int,
) -> list[OcrWord]:
    """把 RapidOCR 返回的整行文本框按字符视觉宽度比例切分为词级 OcrWord，支持精准点词与局部拖选。"""
    cleaned = (text or "").strip()
    if not cleaned or not box:
        return []
    xs = [float(pt[0]) for pt in box]
    ys = [float(pt[1]) for pt in box]
    x0, x1 = min(xs), max(xs)
    y0, y1 = min(ys), max(ys)
    width = max(1.0, x1 - x0)
    height = max(1.0, y1 - y0)

    tokens = cleaned.split()
    if len(tokens) <= 1:
        return [OcrWord(text=cleaned, x=x0, y=y0, w=width, h=height, line=line_idx)]

    total_w = sum(_char_weight(ch) for ch in cleaned) or 1.0
    words: list[OcrWord] = []
    cursor = 0
    for token in tokens:
        idx = cleaned.find(token, cursor)
        if idx < 0:
            idx = cursor
        prefix_w = sum(_char_weight(ch) for ch in cleaned[:idx])
        tok_w = sum(_char_weight(ch) for ch in token)
        wx = x0 + width * (prefix_w / total_w)
        ww = max(4.0, width * (tok_w / total_w))
        words.append(OcrWord(text=token, x=wx, y=y0, w=ww, h=height, line=line_idx))
        cursor = idx + len(token)
    return words


def _get_rapid_engine():
    global _RAPID_ENGINE, _RAPID_UNAVAILABLE
    if _RAPID_ENGINE is not None:
        return _RAPID_ENGINE
    if _RAPID_UNAVAILABLE:
        return None
    with _RAPID_LOCK:
        if _RAPID_ENGINE is not None:
            return _RAPID_ENGINE
        if _RAPID_UNAVAILABLE:
            return None
        if sys.platform == "win32" and "onnxruntime" not in sys.modules and "PyQt5" in sys.modules:
            _RAPID_UNAVAILABLE = True
            return None
        try:
            from rapidocr_onnxruntime import RapidOCR

            _RAPID_ENGINE = RapidOCR(use_cls=False, unclip_ratio=2.0)
            return _RAPID_ENGINE
        except Exception:
            _RAPID_UNAVAILABLE = True
            return None


def _qimage_to_clean_rgb_array(image: QImage):
    """去高亮底色并加白边留白，避免 DBNet 在窄条边缘把一行拆碎或乱序。"""
    import numpy as np

    src = image.convertToFormat(QImage.Format_RGB32)
    w, h = src.width(), src.height()
    if w <= 0 or h <= 0:
        return None, 1.0, 1.0, 0.0, 0.0

    bpl = src.bytesPerLine()
    raw = src.constBits().asstring(bpl * h)
    buf = np.frombuffer(raw, dtype=np.uint8).reshape((h, bpl // 4, 4))[:, :w, :]
    b = buf[:, :, 0].astype(np.int16)
    g = buf[:, :, 1].astype(np.int16)
    r = buf[:, :, 2].astype(np.int16)

    gray = (r * 3 + g * 6 + b) // 10
    border = np.concatenate([gray[0, :], gray[-1, :]])
    is_light_bg = int(np.median(border)) >= 120

    if is_light_bg:
        # 仅洗白蓝色/彩色选区高亮背景，完整保留黑色与抗锯齿灰度文字笔画
        blue_highlight = (b - r > 12) & (gray > 80)
        warm_highlight = (r - b > 24) & (gray > 145)
        out = np.where(blue_highlight | warm_highlight, 255, gray).astype(np.uint8)
    else:
        out = (255 - gray).astype(np.uint8)

    rgb = np.stack([out, out, out], axis=-1)
    # 仅在极小裁剪图（高度<60px）时轻度 1.5x 放大；正常字号保持 1.0x，避免把字放太大导致行内断裂
    if h < 60:
        try:
            import cv2

            rgb = cv2.resize(rgb, (int(round(w * 1.5)), int(round(h * 1.5))), interpolation=cv2.INTER_CUBIC)
        except Exception:
            pass

    content_h, content_w = rgb.shape[0], rgb.shape[1]
    pad_y = max(100, content_h // 2)
    pad_x = max(72, content_w // 10)
    try:
        import cv2

        padded = cv2.copyMakeBorder(rgb, pad_y, pad_y, pad_x, pad_x, cv2.BORDER_CONSTANT, value=(255, 255, 255))
    except Exception:
        padded = np.pad(rgb, ((pad_y, pad_y), (pad_x, pad_x), (0, 0)), mode="constant", constant_values=255)
    return padded, float(content_w), float(content_h), float(pad_x), float(pad_y)


_OCR_CONTRACTIONS = (
    (re.compile(r"\b([Yy])ou[tl]re\b"), r"\1ou're"),
    (re.compile(r"\b([Ww])e[tl]re\b"), r"\1e're"),
    (re.compile(r"\b([Tt])hey[tl]re\b"), r"\1hey're"),
    (re.compile(r"\b([Dd])on[tl]t\b"), r"\1on't"),
    (re.compile(r"\b([Dd])oesn[tl]t\b"), r"\1oesn't"),
    (re.compile(r"\b([Dd])idn[tl]t\b"), r"\1idn't"),
    (re.compile(r"\b([Cc])an[tl]t\b"), r"\1an't"),
    (re.compile(r"\b([Ww])on[tl]t\b"), r"\1on't"),
    (re.compile(r"\b([Ii])sn[tl]t\b"), r"\1sn't"),
    (re.compile(r"\b([Aa])ren[tl]t\b"), r"\1ren't"),
    (re.compile(r"\b([Ww])asn[tl]t\b"), r"\1asn't"),
    (re.compile(r"\b([Ww])eren[tl]t\b"), r"\1eren't"),
    (re.compile(r"\b([Ii])t[tl]s\b"), r"\1t's"),
    (re.compile(r"\b([Tt])hat[tl]s\b"), r"\1hat's"),
    (re.compile(r"\b([Ll])anguaoe(s?)\b"), r"\1anguage\2"),
)


def fix_common_ocr_artifacts(text: str) -> str:
    """修正英语 OCR 最常见且绝不会与正常词冲突的形近误识（如 youtre -> you're）。"""
    out = text or ""
    for pat, repl in _OCR_CONTRACTIONS:
        out = pat.sub(repl, out)
    return out


def _run_rapid_ocr(image: QImage) -> tuple[list[OcrWord], float, float] | None:
    engine = _get_rapid_engine()
    if engine is None:
        return None
    try:
        rgb, img_w, img_h, pad_x, pad_y = _qimage_to_clean_rgb_array(image)
        if rgb is None:
            return None
        result, _ = engine(rgb)
    except Exception:
        return None

    words: list[OcrWord] = []
    for line_idx, item in enumerate(result or []):
        if not item or len(item) < 2:
            continue
        raw_box, text = item[0], item[1]
        shifted_box = [[float(pt[0]) - pad_x, float(pt[1]) - pad_y] for pt in raw_box]
        words.extend(split_line_to_words(shifted_box, str(text), line_idx))
    return words, img_w, img_h


def preprocess_for_ocr(image: QImage, scale: int = 2) -> QImage:
    """系统内置 OCR 回退用的图像预处理：去除蓝色选区高亮底色与外框并放大。"""
    src = image.convertToFormat(QImage.Format_RGB32)
    w, h = src.width(), src.height()
    if w <= 0 or h <= 0:
        return src

    bpl = src.bytesPerLine()
    raw = src.constBits().asstring(bpl * h)

    samples: list[int] = []
    step_x = max(1, w // 12)
    for y in (0, max(0, h - 1)):
        row_off = y * bpl
        for x in range(0, w, step_x):
            off = row_off + x * 4
            b, g, r = raw[off], raw[off + 1], raw[off + 2]
            samples.append((r * 3 + g * 6 + b) // 10)
    samples.sort()
    is_light_bg = (samples[len(samples) // 2] if samples else 255) >= 120

    out_buf = bytearray(w * h * 4)
    for y in range(h):
        src_row = y * bpl
        dst_row = y * w * 4
        for x in range(w):
            s = src_row + x * 4
            b, g, r = raw[s], raw[s + 1], raw[s + 2]
            if is_light_bg:
                ink = max(r, g, b) < 92 and not (b > r + 18 and max(r, g, b) > 70)
            else:
                ink = min(r, g, b) > 150
            val = 0 if ink else 255
            d = dst_row + x * 4
            out_buf[d] = val
            out_buf[d + 1] = val
            out_buf[d + 2] = val
            out_buf[d + 3] = 255

    cleaned = QImage(bytes(out_buf), w, h, w * 4, QImage.Format_RGB32).copy()
    if scale > 1:
        cleaned = cleaned.scaled(w * scale, h * scale, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    return cleaned


def _run_windows_ocr(png_path: Path) -> list[OcrWord]:
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    env = dict(os.environ)
    env["DEEPDICT_OCR_IMG"] = str(png_path)
    proc = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-WindowStyle",
            "Hidden",
            "-Command",
            _WIN_OCR_SCRIPT,
        ],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=8.0,
        creationflags=creation_flags,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return []
    return _parse_words_json(proc.stdout)


def _run_macos_ocr(png_path: Path) -> list[OcrWord]:
    proc = subprocess.run(
        ["swift", "-", str(png_path)],
        input=_MAC_OCR_SWIFT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=8.0,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return []
    return _parse_words_json(proc.stdout)


def _parse_words_json(raw: str) -> list[OcrWord]:
    text = raw.strip()
    start = text.find("[")
    if start == -1:
        start = text.find("{")
    if start == -1:
        return []
    try:
        data = json.loads(text[start:])
    except ValueError:
        return []
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        return []
    words: list[OcrWord] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        word = str(item.get("text") or "").strip()
        if not word:
            continue
        words.append(
            OcrWord(
                text=word,
                x=float(item.get("x") or 0.0),
                y=float(item.get("y") or 0.0),
                w=float(item.get("w") or 0.0),
                h=float(item.get("h") or 0.0),
                line=int(item.get("line") or 0),
            )
        )
    return words


def select_words_for_region(
    words: list[OcrWord],
    sel_rect: tuple[float, float, float, float],
    is_double_click: bool,
) -> str:
    """根据用户双击点或拖选矩形，从 OCR 单词列表中精确挑出被选中的文字。"""
    if not words:
        return ""
    x1, y1, x2, y2 = sel_rect
    left, right = min(x1, x2), max(x1, x2)
    top, bottom = min(y1, y2), max(y1, y2)

    if is_double_click:
        px, py = (left + right) * 0.5, (top + bottom) * 0.5
        hits = [
            w
            for w in words
            if (w.x - 12 <= px <= w.x2 + 12) and (w.y - 12 <= py <= w.y2 + 12)
        ]
        if hits:
            best = min(hits, key=lambda w: (w.cx - px) ** 2 + (w.cy - py) ** 2)
            return best.text.strip(".,;:!?()[]{}\"'") or best.text
        nearest = min(words, key=lambda w: ((w.cx - px) * 0.5) ** 2 + ((w.cy - py) * 1.6) ** 2)
        if abs(nearest.cy - py) <= max(44.0, nearest.h * 1.4) and abs(nearest.cx - px) <= max(90.0, nearest.w):
            return nearest.text.strip(".,;:!?()[]{}\"'") or nearest.text
        return ""

    single_line = (bottom - top) <= 44.0
    picked: list[OcrWord] = []
    if single_line:
        mid_y = (top + bottom) * 0.5
        for w in words:
            y_ok = (w.y - 18 <= mid_y <= w.y2 + 18) or abs(w.cy - mid_y) <= max(28.0, w.h * 0.9)
            overlap = min(w.x2, right) - max(w.x, left)
            x_ok = overlap > 0 and (overlap >= w.w * 0.35 or (left <= w.cx <= right))
            if y_ok and x_ok:
                picked.append(w)
    else:
        for w in words:
            y_ok = (top - 16 <= w.cy <= bottom + 16)
            overlap = min(w.x2, right) - max(w.x, left)
            x_ok = overlap > 0 and (overlap >= w.w * 0.35 or (left <= w.cx <= right))
            if y_ok and x_ok:
                picked.append(w)

    if not picked:
        return ""

    # 按视觉 Y 坐标聚类成行（不依赖检测器原始框顺序），同行严格按 X 从左到右排列
    picked.sort(key=lambda w: w.cy)
    rows: list[list[OcrWord]] = []
    for w in picked:
        placed = False
        for row in rows:
            row_cy = sum(item.cy for item in row) / len(row)
            row_h = max(item.h for item in row)
            if abs(w.cy - row_cy) <= max(14.0, max(row_h, w.h) * 0.55):
                row.append(w)
                placed = True
                break
        if not placed:
            rows.append([w])

    rows.sort(key=lambda row: sum(item.cy for item in row) / len(row))
    out_lines: list[str] = []
    for row in rows:
        row.sort(key=lambda item: item.x)
        out_lines.append(" ".join(item.text for item in row))
    return "\n".join(out_lines).strip()


def recognize_selection(
    image: QImage,
    logical_crop_size: tuple[int, int],
    rel_selection: tuple[float, float, float, float],
    is_double_click: bool,
) -> str:
    """优先用 RapidOCR 识别选区，失败或未安装时自动回退系统内置 OCR。"""
    crop_w, crop_h = logical_crop_size
    if image.isNull() or crop_w <= 0 or crop_h <= 0:
        return ""

    # 1. 优先 RapidOCR（PaddleOCR ONNX，离线高精度、跨平台）
    rapid = _run_rapid_ocr(image)
    if rapid is not None:
        words, img_w, img_h = rapid
        scale_x = img_w / float(crop_w)
        scale_y = img_h / float(crop_h)
        scaled_rect = (
            rel_selection[0] * scale_x,
            rel_selection[1] * scale_y,
            rel_selection[2] * scale_x,
            rel_selection[3] * scale_y,
        )
        text = fix_common_ocr_artifacts(select_words_for_region(words, scaled_rect, is_double_click))
        if text:
            return text

    # 2. 兜底：系统内置 OCR（Windows.Media.Ocr / macOS Vision）
    prepared = preprocess_for_ocr(image, scale=2)
    scale_x = prepared.width() / float(crop_w)
    scale_y = prepared.height() / float(crop_h)
    scaled_rect = (
        rel_selection[0] * scale_x,
        rel_selection[1] * scale_y,
        rel_selection[2] * scale_x,
        rel_selection[3] * scale_y,
    )

    fd, tmp_name = tempfile.mkstemp(prefix="deepdict-ocr-", suffix=".png")
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        if not prepared.save(str(tmp_path), "PNG"):
            return ""
        if sys.platform == "win32":
            words = _run_windows_ocr(tmp_path)
        elif sys.platform == "darwin":
            words = _run_macos_ocr(tmp_path)
        else:
            words = []
        return fix_common_ocr_artifacts(select_words_for_region(words, scaled_rect, is_double_click))
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
