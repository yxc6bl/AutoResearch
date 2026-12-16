"""Loopback-only settings endpoints for a single local operator."""

import json
import threading
import uuid

from engine import llm_client, personal
from personalization import hindsight, service, style
from personalization.context import context
from personalization.store import iso


def dispatch(data):
    s = personal.store(True)
    op = data["op"]
    cfg = s.config()
    if op == "settings":
        mode = data["mode"]
        s.configure(
            data["memory"],
            data["style"],
            data["alpha"],
            mode,
            hindsight.endpoint(mode),
            data.get("confirm") is True,
        )
    elif op == "backfill":
        hindsight.backfill(s, data.get("confirm") is True)
    elif op == "service":
        if cfg.get("mode") not in ("slim", "full") and data["action"] != "stop":
            raise ValueError("请先保存本地部署模式")
        mode = "slim" if data["action"] == "stop" else cfg["mode"]
        threading.Thread(
            target=service.manage,
            args=(mode, data["action"], data.get("chunks") is True),
            daemon=True,
        ).start()
    elif op == "health":
        url = cfg.get("url")
        if not url or cfg.get("mode") == "off":
            return {"status": service.status() or "未启用"}
        if cfg["mode"] == "api":
            hindsight.api(url, "/health")
            return {"status": "API 可访问"}
        return {"status": service.status() or "本地服务未启动"}
    elif op == "delete":
        s.delete(data["id"])
    elif op == "correct":
        s.record(
            "manual", "correction", data["body"], uuid.uuid4().hex, replace=data["id"]
        )
    elif op == "preview":
        return context(s, data["body"], True)
    elif op == "article":
        body = (
            style.extract(data["title"], data["file"])
            if data.get("file")
            else data["body"]
        )
        style.add(s, data["title"], data["kind"], data["author"], body)
    elif op == "remove":
        style.delete(s, data["id"])
    elif op == "distill":
        if not llm_client.available():
            raise ValueError("服务端未配置可用模型，请检查 .env")
        style.distill(
            s, lambda prompt: llm_client.chat_json(prompt, strict=True, max_tokens=5000)
        )
    elif op == "profile":
        style.save(s, data["traits"], manual=True)
    elif op != "state":
        raise ValueError("未知操作")
    with s.db() as db:
        cfg = s.config(db)
        rows = [
            dict(r)
            for r in db.execute(
                """SELECT id,ts,source,sid,body,active FROM events
            WHERE active>=0 ORDER BY ts DESC LIMIT 50 OFFSET ?""",
                (max(0, int(data.get("offset", 0))),),
            )
        ]
        for row in rows:
            row["ts"] = iso(row["ts"])
        return {
            "user": s.user,
            "project": s.project,
            "events": rows,
            "settings": {
                k: cfg.get(k)
                for k in ("mode", "memory", "style", "alpha", "profile", "sync_error")
            },
            "pending": db.execute(
                "SELECT count(*) FROM events WHERE active=1 AND remote!='' AND synced=0"
            ).fetchone()[0],
            "retired": db.execute("SELECT count(*) FROM retired").fetchone()[0],
            "articles": [
                dict(r)
                for r in db.execute(
                    "SELECT id,title,kind,author,length(body) AS size FROM articles"
                )
            ],
        }


def handle(handler):
    host = handler.headers.get("Host", "")
    if (
        handler.client_address[0] != "127.0.0.1"
        or host
        not in {f"{h}:{handler.server.server_port}" for h in ("localhost", "127.0.0.1")}
        or handler.headers.get("Origin") != "http://" + host
        or handler.headers.get("X-Personal") != "1"
    ):
        return handler._json({"error": "请从本机 127.0.0.1 打开设置"}, 403)
    try:
        length = int(handler.headers.get("Content-Length", 0))
        if not 0 < length <= 16_000_000:
            raise ValueError("请分批导入，单个文件须小于 11 MB")
        result = dispatch(json.loads(handler.rfile.read(length)))
    except Exception as exc:  # noqa: BLE001 - isolate parser/SDK errors at HTTP boundary
        reason = (
            str(exc)[:180]
            if type(exc) is ValueError
            else type(exc).__name__ + "，请检查输入、依赖及服务配置"
        )
        return handler._json({"error": reason}, 400)
    handler._json(result)
