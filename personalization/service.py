"""Opt-in private virtual environments. Never stop an unmanaged service."""

import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

from .hindsight import LOCAL, NETWORK_ERRORS, api

ROOT = Path.home() / ".autoresearch" / "services"
LOCK = threading.Lock()
STATE = ""
PROCESS = None


def status():
    try:
        api(LOCAL, "/health", timeout=1)
        return "运行中"
    except NETWORK_ERRORS:
        if PROCESS and PROCESS.poll() is not None and STATE == "运行中":
            return "已退出，请检查服务日志"
        return STATE if STATE != "运行中" else "服务无响应"


def manage(mode, action, chunks_only=False):
    global STATE, PROCESS
    if mode not in ("slim", "full") or action not in ("start", "restart", "stop"):
        raise ValueError("请先选择并保存本地部署模式")
    if not LOCK.acquire(False):
        raise ValueError("服务操作尚未结束")
    try:
        ROOT.mkdir(parents=True, exist_ok=True)
        stop = ROOT / "stop"
        if action in ("stop", "restart"):
            STATE = "正在停止"
            stop.touch()
            for _ in range(80):
                if not (ROOT / "running").exists():
                    break
                time.sleep(1)
            else:
                raise RuntimeError("服务未退出，请检查服务日志和 running 标记")
            STATE = "已停止，数据保留"
            if action == "stop":
                return
        if (ROOT / "running").exists():
            raise RuntimeError("实例已启动或存在残留 running 标记")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 8898))
        folder = ROOT / mode
        python = folder / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        env = os.environ.copy()
        for suffix in ("API_KEY", "BASE_URL", "MODEL"):
            if env.get("OPENAI_" + suffix):
                env.setdefault("HINDSIGHT_API_LLM_" + suffix, env["OPENAI_" + suffix])
        env.setdefault("HINDSIGHT_API_LLM_PROVIDER", "openai")
        if chunks_only:
            env["HINDSIGHT_API_LLM_PROVIDER"] = "none"
        if mode == "slim":
            env.setdefault("HINDSIGHT_API_EMBEDDINGS_PROVIDER", "onnx")
            env.setdefault("HINDSIGHT_API_RERANKER_PROVIDER", "flashrank")
        with (ROOT / "service.log").open("ab") as log:
            opts = {
                "cwd": ROOT,
                "stdout": log,
                "stderr": subprocess.STDOUT,
                "creationflags": flags,
            }
            if not (folder / "installed").exists():
                STATE = "正在安装独立环境与依赖"
                if not python.exists():
                    runtime = os.getenv("AR_HINDSIGHT_PYTHON", sys.executable)
                    subprocess.run(
                        [runtime, "-m", "venv", str(folder)], check=True, **opts
                    )
                packages = (
                    ["hindsight-api-slim[local-onnx,embedded-db]>=1.3,<2", "flashrank"]
                    if mode == "slim"
                    else ["hindsight-api>=1.3,<2"]
                )
                subprocess.run(
                    [str(python), "-m", "pip", "install", *packages], check=True, **opts
                )
                (folder / "installed").touch()
            if env["HINDSIGHT_API_LLM_PROVIDER"] == "openai" and not env.get(
                "HINDSIGHT_API_LLM_API_KEY"
            ):
                raise ValueError(
                    "已安装，请配置 HINDSIGHT_API_LLM_API_KEY 或 OPENAI_API_KEY"
                )
            stop.unlink(missing_ok=True)
            STATE = "正在初始化内嵌数据库和检索模型"
            PROCESS = subprocess.Popen(
                [str(python), str(Path(__file__).with_name("serve_local.py"))],
                env=env,
                **opts,
            )
            for _ in range(180):
                if PROCESS.poll() is not None:
                    raise RuntimeError("启动失败，请查看服务日志")
                if status() == "运行中":
                    STATE = "运行中"
                    return
                time.sleep(1)
            STATE = "初始化尚未完成，请检查服务日志"
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        STATE = (
            str(exc)
            if isinstance(exc, (ValueError, RuntimeError))
            else type(exc).__name__ + "，请查看服务日志"
        )
    finally:
        LOCK.release()
