"""跨平台离线 OCR 兜底：当 PDF 禁止复制或为扫描图片时，自动识别选中区域文字。

- Windows：调用系统内置 Windows.Media.Ocr（零第三方依赖、离线免费、不消耗 DeepSeek 额度）
- macOS：调用系统内置 Apple Vision 框架（支持英/中/韩离线识别）
- 预处理：自动去除蓝色选区高亮底色与选区外框线并 2 倍放大，大幅提升 Adobe PDF 高亮文字识别率
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from PyQt5.QtCore import Qt
from PyQt5.QtGui import QImage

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


def preprocess_for_ocr(image: QImage, scale: int = 2) -> QImage:
    """去除蓝色选区高亮底色和边框线，增强黑白文字对比度并放大，便于 OCR 准确识别。"""
    src = image.convertToFormat(QImage.Format_RGB32)
    w, h = src.width(), src.height()
    if w <= 0 or h <= 0:
        return src

    bpl = src.bytesPerLine()
    raw = src.constBits().asstring(bpl * h)

    # 采样边缘像素判断是浅底黑字还是深底白字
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
                # 浅底文档：仅保留深色文字墨迹，同时滤除蓝色高亮背景与灰色外框
                ink = max(r, g, b) < 92 and not (b > r + 18 and max(r, g, b) > 70)
            else:
                # 深底文档：亮色文字反转为白底黑字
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
        # 优先命中包含点击点的单词
        hits = [
            w
            for w in words
            if (w.x - 12 <= px <= w.x2 + 12) and (w.y - 12 <= py <= w.y2 + 12)
        ]
        if hits:
            best = min(hits, key=lambda w: (w.cx - px) ** 2 + (w.cy - py) ** 2)
            return best.text.strip(".,;:!?()[]{}\"'") or best.text
        # 次选距离点击点最近的单词（限制在合理范围内避免误取远处的词）
        nearest = min(words, key=lambda w: ((w.cx - px) * 0.5) ** 2 + ((w.cy - py) * 1.6) ** 2)
        if abs(nearest.cy - py) <= max(44.0, nearest.h * 1.4) and abs(nearest.cx - px) <= max(90.0, nearest.w):
            return nearest.text.strip(".,;:!?()[]{}\"'") or nearest.text
        return ""

    # 拖选：区分单行拖选与多行拖选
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

    # 按行号与从左到右排序拼接
    picked.sort(key=lambda w: (w.line, w.x))
    lines: list[list[str]] = []
    cur_line = picked[0].line
    bucket: list[str] = []
    for w in picked:
        if w.line != cur_line:
            lines.append(bucket)
            bucket = []
            cur_line = w.line
        bucket.append(w.text)
    if bucket:
        lines.append(bucket)
    return "\n".join(" ".join(row) for row in lines).strip()


def recognize_selection(
    image: QImage,
    logical_crop_size: tuple[int, int],
    rel_selection: tuple[float, float, float, float],
    is_double_click: bool,
) -> str:
    """对选中区域截图做预处理 + 系统离线 OCR，返回被选中的精准文本。"""
    crop_w, crop_h = logical_crop_size
    if image.isNull() or crop_w <= 0 or crop_h <= 0:
        return ""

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
        return select_words_for_region(words, scaled_rect, is_double_click)
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
