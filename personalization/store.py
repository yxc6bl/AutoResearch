"""One SQLite database per local principal and project. Markdown is a bounded projection."""

import hashlib
import json
import math
import os
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def iso(ts):
    return datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds")


def terms(value):
    tokens = set()
    if re.search(
        r"准确率|泛化能力|召回率|评估指标|评价指标|主指标|accuracy|泛化性",
        value,
        re.IGNORECASE,
    ):
        tokens.add("评价指标")
    for word in re.findall(r"[a-z0-9_]+|[\u3400-\u9fff]+", value.lower()):
        if word.isascii():
            tokens.add(word)
        else:
            tokens.update(word[i : i + 2] for i in range(len(word) - 1))
    return tokens - {
        "研究",
        "一下",
        "这个",
        "我的",
        "希望",
        "请帮",
        "我们",
        "进行",
        "如何",
        "需要",
        "现在",
        "可以",
        "之前",
        "以后",
        "优先",
        "考虑",
        "记住",
        "改为",
        "使用",
    }


def relevance(query, body):
    hits = len(query & body)
    return hits / math.sqrt(max(1, len(query) * len(body)))


def preference(text):
    # Only explicit persistent requests. A named slot is the unambiguous correction protocol.
    match = re.match(r"(?:记住|纠正|更新偏好)[：:]\s*([^：:=。\n]{1,32})[：:=]", text)
    if match:
        return match[1].strip()
    if not re.search(
        r"记住|我的偏好|我偏好|今后|以后|从现在起|我更关注|我更看重|长期|默认|不再关注",
        text,
    ):
        return ""
    if re.search(r"仅本次|这次|本次|如果|是否|[?？]", text):
        return ""
    if re.search(r"指标|准确率|泛化|召回率|精度|F1|AUC", text, re.IGNORECASE):
        # Preserve qualified preferences independently.
        scope = re.search(r"(?:针对|对于|在)([^，。；]{1,24}?)(?:中|时|，)", text)
        if not scope:
            scope = re.search(r"([\w]{1,16}(?:分类|回归|检测|预测|聚类))", text)
        return "评价指标" + ("/" + scope[1] if scope else "")
    return digest(text)[:12]


class Store:
    def __init__(self, home, user, project):
        self.user, self.project = user, project
        self.scope = digest(json.dumps([user, project]))[:32]
        self.root = Path(home) / self.scope
        self.path = self.root / "events.sqlite"
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.db() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY,v TEXT);
            CREATE TABLE IF NOT EXISTS events(
                id TEXT PRIMARY KEY,ts REAL,sid TEXT,source TEXT,body TEXT,slot TEXT,
                active INTEGER DEFAULT 1, remote TEXT DEFAULT '', synced INTEGER DEFAULT 0);
            CREATE INDEX IF NOT EXISTS recent ON events(active,ts DESC);
            CREATE TABLE IF NOT EXISTS articles(id TEXT PRIMARY KEY, title TEXT,kind TEXT,
                author TEXT,body TEXT);
            CREATE TABLE IF NOT EXISTS retired(url TEXT,bank TEXT,PRIMARY KEY(url,bank));
            """)
            db.execute(
                "INSERT OR IGNORE INTO settings VALUES('bank',?)",
                ("ar-" + uuid.uuid4().hex,),
            )

    @contextmanager
    def db(self, write=False):
        db = sqlite3.connect(self.path, timeout=8)
        db.row_factory = sqlite3.Row
        try:
            with db:
                if write:
                    db.execute("BEGIN IMMEDIATE")
                yield db
        finally:
            db.close()

    def config(self, db=None):
        if db is None:
            with self.db() as conn:
                return self.config(conn)
        return dict(db.execute("SELECT k,v FROM settings"))

    @staticmethod
    def save(db, **values):
        db.executemany("INSERT OR REPLACE INTO settings VALUES(?,?)", values.items())

    def rotate(self, db, cfg):
        # Never recall a bank that may contain deleted material, including derived observations.
        if cfg.get("url"):
            db.execute(
                "INSERT OR IGNORE INTO retired VALUES(?,?)", (cfg["url"], cfg["bank"])
            )
        self.save(db, bank="ar-" + uuid.uuid4().hex)
        db.execute("UPDATE events SET synced=0")

    def configure(self, memory, style, alpha, mode, url, consent=False):
        if not 0 <= float(alpha) <= 1:
            raise ValueError("时间权重应在 0 到 1 之间")
        with self.db(True) as db:
            cfg = self.config(db)
            if mode != "off":
                if not memory or not url or not consent:
                    raise ValueError("启用增强记忆需开启基础记忆并确认发送新事件与查询")
                if cfg.get("url") != url:
                    self.rotate(db, cfg)
                    db.execute("UPDATE events SET remote=''")
                self.save(db, url=url)
            self.save(
                db, memory=int(memory), style=int(style), alpha=float(alpha), mode=mode
            )

    def project_file(self, db):
        rows = db.execute("""SELECT * FROM events WHERE active=1 AND
            (slot!='' OR source IN ('approved','result','applied','undo'))
            ORDER BY ts DESC LIMIT 24""")
        lines = ["# 项目记忆"]
        for r in rows:
            lines.append(
                f"- {iso(r['ts'])} {r['source']} {r['id']} "
                + " ".join(r["body"].split())[:180]
            )
        tmp = self.root / "MEMORY.tmp"
        tmp.write_text("\n".join(lines), encoding="utf-8")
        os.replace(tmp, self.root / "MEMORY.md")

    def record(self, sid, source, body, key="", ts=None, replace=None):
        if not isinstance(body, str):
            body = json.dumps(body, ensure_ascii=False)
        if not body.strip():
            raise ValueError("记录不能为空")
        eid = digest(json.dumps([sid, source, key or body]))[:32]
        slot = preference(body) if source in ("user", "revision", "request") else ""
        with self.db(True) as db:
            cfg = self.config(db)
            if cfg.get("memory") != "1" and not replace:
                return
            if db.execute("SELECT 1 FROM events WHERE id=?", (eid,)).fetchone():
                return eid
            if replace:
                old = db.execute(
                    "SELECT slot FROM events WHERE id=? AND active=1", (replace,)
                ).fetchone()
                if not old:
                    raise ValueError("原记录已失效")
                slot = old[0] or slot or replace
                db.execute("UPDATE events SET active=0 WHERE id=?", (replace,))
            if slot:
                count = db.execute(
                    "UPDATE events SET active=0 WHERE slot=? AND active=1", (slot,)
                ).rowcount
                if count or replace:
                    self.rotate(db, cfg)
            remote = (
                cfg.get("url", "")
                if cfg.get("mode", "off") != "off"
                and source not in ("assistant", "draft")
                else ""
            )
            db.execute(
                "INSERT INTO events(id,ts,sid,source,body,slot,remote) VALUES(?,?,?,?,?,?,?)",
                (
                    eid,
                    time.time() if ts is None else ts,
                    sid,
                    source,
                    body,
                    slot,
                    remote,
                ),
            )
            self.project_file(db)
        return eid

    def delete(self, eid):
        with self.db(True) as db:
            if db.execute(
                "UPDATE events SET body='',slot='',active=-1,remote='' WHERE id=? AND active>=0",
                (eid,),
            ).rowcount:
                self.rotate(db, self.config(db))
                self.project_file(db)

    def local(self, query, alpha, exclude=""):
        q = terms(query)
        with self.db() as db:
            rows = db.execute(
                """SELECT id,ts,sid,source,slot,body FROM events
                WHERE active=1 AND id!=? AND source NOT IN ('assistant','draft')
                ORDER BY ts DESC,rowid DESC""",
                (exclude,),
            )
            matches = []
            for row in rows:
                r = dict(row)
                rel = relevance(q, terms(r["body"][:4000] + " " + r["slot"]))
                if rel:
                    matches.append((rel, r))
            path = self.root / "MEMORY.md"
            notes = (
                path.read_text(encoding="utf-8").splitlines() if path.exists() else []
            )
        ranked = []
        for rank, (rel, r) in enumerate(matches):
            r.update(
                score=(1 - alpha) * rel + alpha / (1 + rank),
                ts=iso(r["ts"]),
                body=r["body"][:600],
            )
            ranked.append(r)
        ranked.sort(key=lambda x: x["score"], reverse=True)
        selected = ranked[:5]
        ids = {r["id"] for r in ranked}
        current = [n for n in notes if len(n.split()) >= 4 and n.split()[3] in ids]
        return {"MEMORY.md": current[:4], "Raw-RAG": selected}
