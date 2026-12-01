"""DeepDict —— 跨平台（Windows / macOS）全局划词 + DeepSeek 桌面翻译与追问助手。"""

import sys as _sys

if _sys.platform == "win32" and "PyQt5" not in _sys.modules:
    # Windows 下 PyQt5 自带较旧的 MSVC 运行库，必须在导入 PyQt5 之前预加载 onnxruntime，
    # 否则后续加载 RapidOCR 时会发生原生 DLL 冲突。
    try:
        import onnxruntime  # noqa: F401
    except Exception:
        pass

__version__ = "0.3.0"
APP_NAME = "DeepDict"
APP_TITLE = "DeepDict 划词助手"
