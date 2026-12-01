"""轻量级一键更新：从 GitHub main 拉取最新源码与新增依赖（Windows / macOS 通用）。"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ARCHIVE_URL = "https://github.com/huweisoog/deepdict/archive/refs/heads/main.zip"


def _python_for_pip() -> str:
    """Windows 下若当前为 pythonw.exe，优先切到同目录 python.exe 以便捕获 pip 输出。"""
    exe = Path(sys.executable)
    if sys.platform == "win32" and exe.name.lower() == "pythonw.exe":
        console_py = exe.with_name("python.exe")
        if console_py.exists():
            return str(console_py)
    return str(exe)


def _repo_root() -> Path | None:
    """若当前以源码/可编辑方式运行在本地 git 仓库中，返回仓库根目录。"""
    root = Path(__file__).resolve().parents[1]
    if (root / ".git").exists() and (root / "pyproject.toml").exists():
        return root
    return None


def _run(cmd: list[str], cwd: Path | None = None, timeout: float = 180.0) -> subprocess.CompletedProcess[str]:
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=creation_flags,
        check=False,
    )


def _short_error(proc: subprocess.CompletedProcess[str]) -> str:
    lines = [line.strip() for line in (proc.stderr or proc.stdout or "").splitlines() if line.strip()]
    return lines[-1][:180] if lines else f"退出码 {proc.returncode}"


def perform_update() -> tuple[bool, str]:
    """执行一次性手动更新，返回 (是否成功, 面向用户的中文结果说明)。"""
    if getattr(sys, "frozen", False):
        return False, "当前为独立打包版，请重新运行 README 中的命令行安装脚本进行更新。"

    py = _python_for_pip()
    repo = _repo_root()

    try:
        if repo is not None:
            pull = _run(["git", "pull", "--ff-only"], cwd=repo, timeout=60.0)
            if pull.returncode != 0:
                return False, f"Git 拉取失败：{_short_error(pull)}"
            already = "Already up to date" in (pull.stdout or "")
            pip_args = [py, "-m", "pip", "install"]
            if sys.prefix == sys.base_prefix:
                pip_args.append("--user")
            pip_args.extend(["-e", "."])
            install = _run(pip_args, cwd=repo, timeout=180.0)
            if install.returncode != 0:
                return False, f"依赖同步失败：{_short_error(install)}"
            if already:
                return True, "当前源码已是最新版本，依赖已同步。"
            return True, "已拉取最新代码并同步依赖，重启 DeepDict 即可生效。"

        # 标准 venv / pipx / 安装脚本环境：无需本机装 git，直接拉取 GitHub main 压缩包
        # 1) 先升级/补齐所有新增依赖（已有依赖不会重复下载）
        step1 = _run([py, "-m", "pip", "install", "--upgrade", "--no-cache-dir", ARCHIVE_URL], timeout=180.0)
        if step1.returncode != 0:
            return False, f"更新失败：{_short_error(step1)}"
        # 2) 确保同版本号下的最新提交也被覆盖写入（--no-deps 仅重装极小的 deepdict 本体，耗时约 1-2 秒）
        step2 = _run(
            [py, "-m", "pip", "install", "--no-deps", "--force-reinstall", "--no-cache-dir", ARCHIVE_URL],
            timeout=90.0,
        )
        if step2.returncode != 0:
            return False, f"更新失败：{_short_error(step2)}"
        return True, "已更新到 GitHub 最新版，重启 DeepDict 即可生效。"
    except subprocess.TimeoutExpired:
        return False, "更新超时，请检查网络连接或代理设置。"
    except Exception as exc:  # noqa: BLE001
        return False, f"更新失败：{exc}"
