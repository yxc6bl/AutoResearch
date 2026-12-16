"""AutoResearch adapter. Children inherit identity, never a prompt snapshot."""

import logging
import os
import sqlite3
from pathlib import Path

from personalization.context import context, render
from personalization.store import Store, digest


def identity():
    return os.getenv("AR_USER", "local"), os.getenv("AR_PROJECT", "default")


def home():
    return Path(
        os.getenv("AR_PERSONAL_HOME", Path.home() / ".autoresearch" / "personal")
    )


def store(create=False):
    if not create and not home().exists():
        return None
    return Store(home(), *identity())


def record(sid, source, body, key=""):
    try:
        s = store()
        if s:
            return s.record(sid, source, body, key)
    except (OSError, ValueError, sqlite3.Error) as e:
        logging.getLogger(__name__).warning("个性化记录失败 (%s)", type(e).__name__)


def has_profile():
    try:
        s = store()
        cfg = s.config() if s else {}
        return cfg.get("style") == "1" and cfg.get("profile", "[]") != "[]"
    except (OSError, sqlite3.Error, ValueError) as exc:
        logging.getLogger(__name__).warning("画像状态读取失败 (%s)", type(exc).__name__)
        return False


def prompt(task, writing=False, defaults="", exclude=""):
    try:
        s = store()
        if s:
            data = context(
                s,
                os.getenv("AR_TOPIC", "")[:500] + " " + task[:2400],
                writing,
                exclude or "",
            )
            if "Style Profile" in data:
                defaults = (
                    "\n保持学术严谨，明确文献依据、本人贡献与局限，交代基线、评价指标和稳健性。"
                    "保留图表编号、公式解释、章节结构和引用规范。表达方式依适用的个人画像调整。\n"
                )
            return defaults + render(data)
    except (OSError, ValueError, sqlite3.Error, RuntimeError, KeyError) as e:
        logging.getLogger(__name__).warning("个性化上下文不可用 (%s)", type(e).__name__)
    return defaults


def session_root(root):
    if identity() == ("local", "default"):
        return root
    import json

    return root / digest(json.dumps(identity()))[:32]


def visible(root, path):
    """Confine private sessions, generated tasks and uploads to their owner."""
    if not path.is_relative_to(root):
        return False
    if any(
        p.startswith(".") or p.endswith(".env") for p in path.relative_to(root).parts
    ):
        return False
    for base in (root / "out" / "_sessions", root / "out_web"):
        if path.is_relative_to(base):
            parts = path.relative_to(base).parts
            if not parts:
                return False
            scoped = session_root(base)
            if scoped != base:
                return path.is_relative_to(scoped)
            return len(parts[0]) != 32
    return True
