import base64
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from engine import assistant, personal
from personalization import hindsight as hs
from personalization import style
from personalization.context import context
from personalization.store import Store


class Personalization(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(
            patch.dict(
                os.environ, AR_PERSONAL_HOME=tmp.name, AR_PROJECT="wine", AR_USER="A"
            )
        )
        self.enterContext(
            patch.object(assistant, "SESSION_ROOT", Path(tmp.name) / "sessions")
        )
        self.s = personal.store(True)
        self.s.configure(True, True, 0.25, "off", "")

    def test_sessions(self):
        def send(text):
            with patch.object(assistant, "_chat", return_value=({}, "offline")) as call:
                assistant.send(assistant.create()["id"], text)
                return call.call_args.args[1]

        send("记住：评价指标：葡萄酒分类优先准确率")
        self.assertIn("优先准确率", send("比较葡萄酒分类模型"))
        send("纠正：评价指标：葡萄酒分类更关注泛化能力")
        after = send("葡萄酒分类用什么指标")
        self.assertIn("更关注泛化能力", after)
        self.assertNotIn("优先准确率", after)
        with self.s.db() as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM events WHERE active=0").fetchone()[0],
                1,
            )
            eid = db.execute(
                "SELECT id FROM events WHERE slot!='' AND active=1"
            ).fetchone()[0]
        self.s.delete(eid)
        self.assertNotIn("泛化能力", send("葡萄酒分类评估"))

    def test_rank(self):
        s = self.s
        for ts, text in enumerate(["模型分类甲", "模型分类乙", "无关内容"]):
            for _ in range(2):
                s.record("s", "user", text, ts=ts)
        hits = s.local("模型分类", 0.25)["Raw-RAG"]
        self.assertEqual([r["body"] for r in hits], ["模型分类乙", "模型分类甲"])
        self.assertAlmostEqual(hits[0]["score"] - hits[1]["score"], 0.125)
        for u, p in [("B", "wine"), ("A", "other")]:
            self.assertFalse(
                Store(personal.home(), u, p).local("模型", 0.25)["Raw-RAG"]
            )

    def test_profile(self):
        from paper import generate_paper as paper

        sample = "先看模型的预测误差，再看误差集中的样本。"
        style.add(self.s, "甲", "论文", "本人", sample)
        style.add(self.s, "乙", "论文", "他人", "不属于本人写作的段落，不应该出现。")
        with self.s.db() as db:
            ident = next(iter(style.articles(db)))
        style.distill(
            self.s,
            lambda prompt: {
                "traits": [{"trait": "从误差切入", "id": ident, "quote": sample}]
            },
        )
        with patch.object(
            paper.LLM, "chat_json", return_value={"abstract": "ok"}
        ) as call:
            paper._llm_json_until("模型", ("abstract",), paper.WRITER_SYSTEM)
            system = call.call_args.kwargs["system"]
            self.assertIn("从误差切入", system)
            self.assertIn(sample, system)
            self.assertNotIn("不属于本人", system)
            self.assertNotIn("985", system)
        self.assertNotIn(sample, personal.prompt("模型"))
        style.delete(self.s, ident)
        self.assertNotIn("从误差切入", paper._writer("模型"))

    def test_queue_consent_outage_and_erasure(self):
        s = self.s
        eid = s.record("s", "user", "葡萄酒泛化能力")
        s.configure(True, False, 0.25, "slim", hs.LOCAL, True)
        with patch.object(hs, "api", return_value={"success": True}) as send:
            hs.flush(s)
            send.assert_not_called()
            with self.assertRaises(ValueError):
                hs.backfill(s, False)
            hs.backfill(s, True)
            hs.flush(personal.store())
            hs.backfill(s, True)
            hs.flush(s)
            send.assert_called_once()
            self.assertEqual(send.call_args.args[3]["items"][0]["document_id"], eid)
        bank = s.config()["bank"]
        with patch.object(hs, "api", side_effect=TimeoutError):
            self.assertIn("Raw-RAG", context(s, "葡萄酒"))
            s.delete(eid)
            self.assertNotEqual(bank, s.config()["bank"])
            with self.assertRaises(RuntimeError):
                hs.flush(s)
            self.assertFalse(context(s, "葡萄酒"))
        with patch.object(hs, "api", return_value={}) as send:
            hs.flush(personal.store())
            self.assertEqual(
                send.call_args.args[1:], ("/v1/default/banks/" + bank, "DELETE")
            )

    def test_import_and_chris(self):
        from matplotlib.figure import Figure

        pdf = io.BytesIO()
        fig = Figure()
        fig.text(0.2, 0.4, "Research sample")
        fig.savefig(pdf, format="pdf")
        self.assertIn(
            "Research sample",
            style.extract("sample.pdf", base64.b64encode(pdf.getvalue())),
        )
        for ext in ("txt", "md"):
            self.assertEqual(
                style.extract("a." + ext, base64.b64encode("论文".encode())), "论文"
            )

        from docx import Document

        from web import lit_chat as chris

        doc = Document()
        sample = "这里先列出反例，再解释方法为什么有效。"
        doc.add_paragraph(sample)
        stream = io.BytesIO()
        doc.save(stream)
        self.assertEqual(
            style.extract("稿件.docx", base64.b64encode(stream.getvalue())), sample
        )
        style.add(self.s, "文本", "论文", "本人", sample)
        style.save(self.s, [{"trait": "采用反例"}], manual=True)
        out = personal.home() / "out_test"
        chris.write(out / "06_paper/paper_full.md", "## 引言\n\n准确率为 0.87[1]。")
        job = {"id": "b" * 24, "events": []}
        data = {"stage": "paper", "request": "改写", "section": "引言"}
        with patch.object(
            chris, "llm_json", return_value={"replacement": "模型准确率为 0.87[1]。"}
        ) as call:
            result = chris.edit_job(job, out, data)
            self.assertIn("采用反例", call.call_args.args[0])
            self.assertIn(sample, call.call_args.args[0])
            self.assertIn("0.87[1]", result["fragment"]["after"])
        chris.apply_proposal(out, job["id"])
        chris.undo(out)
        with self.s.db() as db:
            self.assertEqual(
                [r[0] for r in db.execute("SELECT source FROM events ORDER BY rowid")],
                ["request", "applied", "undo"],
            )

    def test_child_refresh(self):
        style.save(self.s, [{"trait": "先定义概念再论证"}], manual=True)
        from agents.writing_agent import _env

        code = (
            "from paper.generate_paper import _writer; "
            "assert '先定义概念再论证' in _writer('绪论')"
        )
        subprocess.run([sys.executable, "-c", code], env=_env(), check=True)
        style.save(self.s, [], manual=True)
        self.assertNotIn("先定义概念再论证", personal.prompt("绪论", True))

    def test_writing_subprocess_requests(self):
        """Capture requests after SDK serialization, including review and chapter summaries."""
        from agents import writing_agent
        from memory.store import MemoryStore
        from paper import generate_paper as paper

        calls = []

        class Gateway(BaseHTTPRequestHandler):
            def do_POST(self):
                req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                messages = req["messages"]
                if messages[-1]["content"] != "ping":
                    calls.append(messages)
                content = json.dumps(
                    {"abstract": "从前提开始。", "intro": "先给出定义。"}
                )
                choice = {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": content},
                }
                payload = json.dumps(
                    {
                        "id": "local",
                        "object": "chat.completion",
                        "model": "fixture",
                        "created": 1,
                        "choices": [choice],
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        out = personal.home() / "work"
        out.mkdir()
        spec = out / "task_spec.json"
        spec.write_bytes(
            (Path(__file__).parent / "fixtures/theory_spec.json").read_bytes()
        )
        (out / "04_review.json").write_text(
            json.dumps({"suggestions": ["补充理论适用条件"]})
        )
        sample = "边界如何确定？先给一个反例，再逐一增加前提。"
        style.add(self.s, "样文", "论文", "本人", sample)
        style.save(self.s, [{"trait": "从边界问题切入"}], manual=True)
        self.s.record("A", "user", "记住：理论命题：注意适用边界")
        with patch.dict(
            os.environ,
            OPENAI_API_KEY="fixture-only",
            OPENAI_API_KEY_2="",
            OPENAI_API_KEY_3="",
            OPENAI_BASE_URL=f"http://127.0.0.1:{server.server_port}/v1",
            OPENAI_MODEL="fixture",
            LLM_MIN_INTERVAL="0",
            LLM_EXTRA_BODY="{}",
            PYTHONUTF8="1",
            NO_PROXY="127.0.0.1",
        ):
            result = writing_agent.run(
                out, spec, store=MemoryStore(out / "state"), timeout=60
            )
        self.assertEqual(result["returncode"], 0, result["stderr"])
        self.assertGreaterEqual(len(calls), len(paper.batches_for("theory")) + 1)
        self.assertIn("补充理论适用条件", json.dumps(calls, ensure_ascii=False))
        self.assertIn("注意适用边界", json.dumps(calls, ensure_ascii=False))
        for messages in calls:
            system = messages[0]["content"]
            self.assertIn(sample, system)
            self.assertIn("从边界问题切入", system)
            self.assertIn("不得引入任何素材以外", system)
            self.assertNotIn("严禁单句成段", system)
        paragraph = "综上所述，这是短段落。\n\n这里解释原因。"
        self.assertEqual(paper._finish_prose(paragraph), paragraph)

    def test_web(self):
        from web.app import Handler

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_port}"

        def post(origin, **data):
            with urlopen(
                Request(
                    base + "/api/personal",
                    json.dumps(data).encode(),
                    {"Origin": origin, "X-Personal": "1"},
                )
            ) as resp:
                return json.load(resp)

        with urlopen(base + "/personal") as page:
            self.assertIn("文风画像", page.read().decode())
        with self.assertRaises(HTTPError) as denied:
            post("https://invalid.example", op="state")
        denied.exception.close()
        with self.assertRaises(HTTPError) as denied:
            urlopen(base + "/api/file?path=.env.example")
        denied.exception.close()
        post(
            base,
            op="article",
            title="报告",
            kind="报告",
            author="本人",
            body="从假设出发，逐一排查可能的混杂因素。",
        )
        post(base, op="profile", traits=[{"trait": "逐项排查"}])
        self.assertIn("表达样例", post(base, op="preview", body="报告"))
        post(base, op="settings", mode="off", memory=False, style=False, alpha=0.25)
        self.assertFalse(post(base, op="preview", body="报告"))
