"""Durable outbox and Hindsight REST transport. Only the host runs the sender."""

import json
import logging
import os
import sqlite3
import threading
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .store import iso

LOCAL = "http://127.0.0.1:8898"
NETWORK_ERRORS = (OSError, HTTPException, ValueError, RuntimeError, TypeError, KeyError)


class NoRedirect(HTTPRedirectHandler):
    """Never forward the configured service token to a redirection target."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def endpoint(mode):
    if mode == "off":
        return ""
    if mode in ("slim", "full"):
        return LOCAL
    url = os.getenv("HINDSIGHT_URL", "").rstrip("/")
    parsed = urlsplit(url)
    if (
        mode != "api"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or not (
            parsed.scheme == "https"
            or parsed.scheme == "http"
            and parsed.hostname in ("localhost", "127.0.0.1", "::1")
        )
    ):
        raise ValueError("请配置 HINDSIGHT_URL，远程服务需 HTTPS，本机可用 HTTP")
    return url


def api(url, path, method="GET", body=None, timeout=2):
    headers = {"Content-Type": "application/json"}
    if url != LOCAL:
        if url != endpoint("api"):
            raise ValueError("历史服务地址已变化，请恢复原地址以清理旧记忆")
        if key := os.getenv("HINDSIGHT_API_KEY"):
            headers["Authorization"] = "Bearer " + key
    data = None if body is None else json.dumps(body).encode()
    request = Request(url + path, data=data, headers=headers, method=method)
    with build_opener(NoRedirect).open(request, timeout=timeout) as response:
        return json.loads(response.read() or b"{}")


def recall(cfg, task):
    path = "/v1/default/banks/" + cfg["bank"] + "/memories/recall"
    result = api(
        cfg["url"],
        path,
        "POST",
        {"query": task[:500], "budget": "low", "max_tokens": 512},
    )
    return [
        {
            "text": item["text"][:400],
            "id": item.get("id"),
            "document": item.get("document_id"),
            "time": item.get("occurred_start"),
        }
        for item in result["results"][:4]
    ]


def backfill(store, confirmed):
    with store.db(True) as db:
        cfg = store.config(db)
        if not confirmed or cfg.get("mode", "off") == "off" or cfg.get("memory") != "1":
            raise ValueError("请启用服务并确认导入有效历史")
        db.execute(
            """UPDATE events SET remote=? WHERE active=1 AND remote=''
            AND source NOT IN ('assistant','draft')""",
            (cfg["url"],),
        )


def flush(store):
    with store.db() as db:
        retired = db.execute("SELECT url,bank FROM retired").fetchall()
    failures = []
    for url, bank in retired:
        try:
            api(url, "/v1/default/banks/" + bank, "DELETE", timeout=15)
        except NETWORK_ERRORS as exc:
            if not isinstance(exc, HTTPError) or exc.code != 404:
                failures.append(type(exc).__name__)
                continue
        with store.db(True) as db:
            db.execute("DELETE FROM retired WHERE url=? AND bank=?", (url, bank))
    with store.db() as db:
        cfg = store.config(db)
        rows = db.execute(
            """SELECT * FROM events WHERE active=1 AND synced=0
            AND remote=? ORDER BY ts LIMIT 12""",
            (cfg.get("url"),),
        ).fetchall()
    if rows and cfg.get("memory") == "1" and cfg.get("mode", "off") != "off":
        items = []
        for r in rows:
            # Keep speaker and decision status attached to every source document.
            fields = {
                "source": r["source"],
                "session": r["sid"],
                "event": r["id"],
                "scope": store.scope,
            }
            items.append(
                {
                    "document_id": r["id"],
                    "timestamp": iso(r["ts"]),
                    "metadata": fields,
                    "content": json.dumps(fields) + "\n" + r["body"],
                }
            )
        path = "/v1/default/banks/" + cfg["bank"] + "/memories"
        result = api(
            cfg["url"], path, "POST", {"items": items, "async": False}, timeout=120
        )
        if not result.get("success"):
            raise RuntimeError("Hindsight 未确认写入")
        with store.db(True) as db:
            if store.config(db)["bank"] == cfg["bank"]:
                db.executemany(
                    "UPDATE events SET synced=1 WHERE id=?", [(r["id"],) for r in rows]
                )
    if failures:
        raise RuntimeError("旧记忆清理待重试 " + ",".join(failures))


def worker(factory):
    def run():
        while True:
            try:
                store = factory()
                if store:
                    error = ""
                    try:
                        flush(store)
                    except NETWORK_ERRORS as exc:
                        error = (
                            f"{type(exc).__name__} {getattr(exc, 'code', '')}，稍后重试"
                        )
                        logging.getLogger(__name__).warning(
                            "Hindsight 同步失败 %s", error
                        )
                    with store.db(True) as db:
                        store.save(db, sync_error=error)
            except (sqlite3.Error, OSError, ValueError) as exc:
                logging.getLogger(__name__).warning(
                    "记忆队列不可用 %s", type(exc).__name__
                )
            threading.Event().wait(10)

    threading.Thread(target=run, daemon=True, name="personal-outbox").start()
