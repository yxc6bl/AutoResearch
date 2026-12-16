"""Exercise the real local Slim server in chunk-only mode with a disposable bank.

Run from the repository root as python -m scripts.check_personalization.
Stop any managed instance first. The assistant model response is stubbed.
"""

import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

from engine import assistant, personal
from personalization import hindsight, service


def session(message):
    with patch.object(assistant, "_chat", return_value=({}, "offline")) as model:
        assistant.send(assistant.create()["id"], message)
        return model.call_args.args[1]


def verify(expected):
    prompt = session("葡萄酒分类选择什么评价指标")
    section = prompt.split("【参考数据结束】")[0].strip().splitlines()[-1]
    data = json.loads(section)
    for key in ("Raw-RAG", "Hindsight", "MEMORY.md"):
        if expected not in json.dumps(data.get(key), ensure_ascii=False):
            raise AssertionError(f"{key} 未命中 {expected}")
    print(f"三路命中 {expected}")
    return prompt


def exercise(store):
    store.configure(True, False, 0.25, "slim", hindsight.LOCAL, True)
    try:
        session("记住：评价指标：葡萄酒分类优先准确率")
        hindsight.flush(store)
        service.manage("slim", "restart", chunks_only=True)
        if service.STATE != "运行中":
            raise RuntimeError(service.STATE)
        verify("准确率")
        session("纠正：评价指标：葡萄酒分类优先泛化能力")
        hindsight.flush(store)
        if "准确率" in verify("泛化能力"):
            raise AssertionError("旧偏好仍生效")
        with store.db() as db:
            eid = db.execute(
                "SELECT id FROM events WHERE active=1 AND slot!=''"
            ).fetchone()[0]
        store.delete(eid)
        hindsight.flush(store)
        if "泛化能力" in session("葡萄酒分类评价"):
            raise AssertionError("删除后仍命中")
        print("重启、纠正、删除验证通过。助理使用模拟响应。")
    finally:
        with store.db(True) as db:
            store.rotate(db, store.config(db))
            db.execute("UPDATE events SET remote=''")
        hindsight.flush(store)


def main():
    if (service.ROOT / "running").exists() or service.status() == "运行中":
        raise RuntimeError("本机已有实例，请先停止后再运行")
    service.manage("slim", "start", chunks_only=True)
    try:
        if service.STATE != "运行中":
            raise RuntimeError(service.STATE)
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(os.environ, AR_PERSONAL_HOME=tmp),
            patch.object(assistant, "SESSION_ROOT", Path(tmp) / "sessions"),
        ):
            exercise(personal.store(True))
    finally:
        if service.PROCESS and service.PROCESS.poll() is None:
            service.manage("slim", "stop")
            if (service.ROOT / "running").exists():
                raise RuntimeError(service.STATE)


if __name__ == "__main__":
    main()
