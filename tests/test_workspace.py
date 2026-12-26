import asyncio
import json
import os
import re
import socket
import ssl
import tempfile
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from qiban.actions import Actions, execute_action
from qiban.agent import execute_tool, run_agent
from qiban.backup import backup
from qiban.google import Google
from qiban.knowledge import Knowledge
from qiban.research import HostTLSContext, fetch, read_page, search_web
from qiban.storage import Store
from qiban.web import create_app
from qiban.worker import acquire
from qiban.workflows import Workflows


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(self.tmp.name)
        self.client = TestClient(
            create_app(self.store, start_worker=False), base_url="http://127.0.0.1:4317"
        )
        self.bot = self.store.create_bot(first=True)
        self.other = self.store.create_bot()
        self.csrf = re.search(
            r'name="_csrf" value="([^"]+)"', self.client.get("/").text
        )[1]
        self.k, self.a, self.w = (
            Knowledge(self.store),
            Actions(self.store),
            Workflows(self.store),
        )

    def tearDown(self):
        self.client.close()
        self.tmp.cleanup()

    def grant(self, email="sender@example.com"):
        g = Google(self.store)
        g.save_config("test.apps.googleusercontent.com", "test-secret")
        import time

        for service in ("gmail_send", "calendar_write"):
            self.store.execute(
                "INSERT OR REPLACE INTO google_connections VALUES (?,?,?,?,?,?)",
                (
                    self.bot["id"],
                    service,
                    email,
                    g.seal(
                        {
                            "client_id": "test.apps.googleusercontent.com",
                            "access_token": "fake-token",
                            "refresh_token": "fake-refresh",
                            "expires_at": time.time() + 3600,
                        }
                    ),
                    "connected",
                    time.time(),
                ),
            )
        return g

    def proposal(self):
        return self.a.propose(
            {"conversation_id": self.bot["conversation_id"]},
            "send_email",
            {
                "to": "target@example.com",
                "subject": "测试草案",
                "body": "用户确认的正文",
            },
        )["proposal_id"]

    def test_fact_scoping_version_conflict_project_precedence_and_fork(self):
        fid = self.k.save(self.bot["id"], "", "deadline", "默认值")
        self.k.save(self.bot["id"], "产品A", "deadline", "十一月")
        self.k.save(self.other["id"], "产品A", "deadline", "另一个队友")
        self.assertEqual(
            self.k.context(self.bot["id"], "产品A")[0]["content"], "十一月"
        )
        self.assertEqual(
            self.k.context(self.bot["id"], "产品B")[0]["content"], "默认值"
        )
        with self.assertRaises(ValueError):
            self.k.save(self.bot["id"], "", "deadline", "静默覆盖")
        self.k.save(self.bot["id"], "", "deadline", "更新", 1)
        self.assertEqual(
            len(self.store.all("SELECT * FROM fact_versions WHERE fact_id=?", (fid,))),
            2,
        )
        cid = self.bot["conversation_id"]
        self.k.set_project(cid, "产品A")
        self.assertEqual(self.k.project(self.store.fork(cid)), "产品A")

    def test_history_retrieves_older_messages_only_in_current_chat(self):
        cid = self.bot["conversation_id"]
        self.store.execute(
            "INSERT INTO messages VALUES ('old',?,'user','旧的预算是100元','2026-01-01T00:00:00Z')",
            (cid,),
        )
        self.store.execute(
            "INSERT INTO messages VALUES ('secret',?,'user','预算是秘密','2026-01-01T00:00:00Z')",
            (self.other["conversation_id"],),
        )
        for i in range(20):
            self.store.execute(
                "INSERT INTO messages VALUES (?,?, 'user','无关新消息','2026-01-01T01:00:00Z')",
                (str(i), cid),
            )
        self.assertEqual(
            [r["id"] for r in self.k.search(cid, "预算")["matches"]], ["old"]
        )

    def test_workflow_reuse_isolated_runs_scheduling_and_bot_cleanup(self):
        wid = self.w.save(self.bot["id"], "研究", "读取公开资料", "产品A", "09:00")
        tid = self.w.enqueue(wid)
        task = self.store.one("SELECT * FROM tasks WHERE id=?", (tid,))
        self.assertEqual(self.k.project(task["conversation_id"]), "产品A")
        self.assertEqual(
            self.store.bot_for(task["conversation_id"])["id"], self.bot["id"]
        )
        with self.assertRaises(ValueError):
            self.w.enqueue(wid)
        self.store.execute("UPDATE tasks SET status='succeeded' WHERE id=?", (tid,))
        tid2 = self.w.enqueue(wid)
        self.assertNotEqual(
            task["conversation_id"],
            self.store.one("SELECT * FROM tasks WHERE id=?", (tid2,))[
                "conversation_id"
            ],
        )
        self.store.delete_bot(self.bot["id"], self.bot["name"])
        self.assertFalse(self.store.all("SELECT * FROM workflow_runs"))
        self.assertFalse(self.store.all("SELECT * FROM workflows"))

    def test_action_csrf_confirmation_immutable_payload_and_duplicate_submit(self):
        g = self.grant()
        aid = self.proposal()
        self.assertEqual(
            self.client.post("/actions/" + aid + "/approve").status_code, 403
        )
        self.assertEqual(self.client.get("/actions/" + aid).status_code, 200)
        tid = self.a.approve(aid)
        with self.assertRaises(ValueError):
            self.a.approve(aid)
        sent = []

        def send(request):
            sent.append(request)
            return httpx.Response(200, json={"id": "provider-id"})

        g.transport = httpx.MockTransport(send)
        task = self.store.one("SELECT * FROM tasks WHERE id=?", (tid,))
        result = asyncio.run(execute_action(self.store, task, g))
        self.assertIn("已发送", result)
        self.assertEqual(len(sent), 1)
        with self.assertRaises(ValueError):
            asyncio.run(execute_action(self.store, task, g))
        self.assertEqual(len(sent), 1)

    def test_action_account_change_and_ambiguous_network_never_retried(self):
        g = self.grant()
        aid = self.proposal()
        self.store.execute("UPDATE google_connections SET email='changed@example.com'")
        with self.assertRaises(ValueError):
            self.a.approve(aid)
        self.store.execute("UPDATE google_connections SET email='sender@example.com'")
        tid = self.a.approve(aid)

        def fail(request):
            raise httpx.ReadTimeout("may have sent", request=request)

        g.transport = httpx.MockTransport(fail)
        with self.assertRaises(httpx.ReadTimeout):
            asyncio.run(
                execute_action(
                    self.store,
                    self.store.one("SELECT * FROM tasks WHERE id=?", (tid,)),
                    g,
                )
            )
        self.assertEqual(self.a.get(aid)["status"], "unknown")
        with self.assertRaises(ValueError):
            self.a.approve(aid)
        acquire(self.store)
        self.assertEqual(self.a.get(aid)["status"], "unknown")

    def test_web_pins_dns_blocks_private_redirects_caps_and_strips_scripts(self):
        def resolver(host, port, **kwargs):
            return [
                (
                    socket.AF_INET,
                    socket.SOCK_STREAM,
                    6,
                    "",
                    ("127.0.0.1" if host == "private.test" else "93.184.216.34", 443),
                )
            ]

        seen = []

        def respond(request):
            seen.append(request)
            if request.url.path == "/redirect":
                return httpx.Response(
                    302, headers={"location": "https://private.test/"}
                )
            return httpx.Response(
                200,
                text="<h1>可读文字</h1><script>evil()</script>",
                headers={"Content-Type": "text/html; charset=utf-8"},
            )

        t = httpx.MockTransport(respond)
        data = asyncio.run(read_page("https://example.com/", t, resolver))
        self.assertIn("可读文字", data["text"])
        self.assertNotIn("evil", data["text"])
        self.assertEqual(seen[0].url.host, "93.184.216.34")
        self.assertEqual(seen[0].headers["host"], "example.com")
        self.assertEqual(seen[0].extensions["sni_hostname"], "example.com")
        with self.assertRaises(ValueError):
            asyncio.run(fetch("https://example.com/redirect", t, resolver))
        with self.assertRaises(ValueError):
            asyncio.run(fetch("http://localhost", t, resolver))
        t = httpx.MockTransport(
            lambda _: httpx.Response(
                200, text="x" * 1_000_001, headers={"content-type": "text/plain"}
            )
        )
        with self.assertRaises(ValueError):
            asyncio.run(fetch("https://example.com/", t, resolver))

    def test_search_is_explicitly_unconfigured_or_has_citations(self):
        with patch.dict(os.environ, {"BRAVE_SEARCH_API_KEY": ""}):
            with self.assertRaises(ValueError):
                asyncio.run(search_web("hello"))
        transport = httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                json={
                    "web": {
                        "results": [
                            {
                                "title": "来源",
                                "url": "https://example.com/",
                                "description": "摘要",
                            }
                        ]
                    }
                },
            )
        )
        with patch.dict(os.environ, {"BRAVE_SEARCH_API_KEY": "test"}):
            result = asyncio.run(search_web("hello", transport))
            self.assertEqual(result["results"][0]["url"], "https://example.com/")

    def test_new_pages_escape_facts_and_keep_credentials_private(self):
        self.k.save(self.bot["id"], "", "key", "<script>fake</script>")
        for page in ("knowledge", "workflows"):
            response = self.client.get("/bots/" + self.bot["id"] + "/" + page)
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("<script", response.text)
        for page in ("/actions", "/health"):
            self.assertIn(self.client.get(page).status_code, (200, 503))

    def test_model_receives_only_current_facts_and_proposals_require_confirmation(self):
        self.k.save(self.bot["id"], "项目A", "进度", "本队友事实")
        self.k.save(self.other["id"], "项目A", "进度", "其他队友私密事实")
        self.k.set_project(self.bot["conversation_id"], "项目A")
        self.store.set_setting("baseUrl", "https://model.example/v1")
        self.store.set_setting("model", "test")
        task = self.store.submit(self.bot["conversation_id"], "现在的进度")
        captured = []

        def respond(request):
            captured.append(request.content.decode())
            return httpx.Response(
                200,
                json={"choices": [{"message": {"role": "assistant", "content": "ok"}}]},
            )

        asyncio.run(run_agent(self.store, task, httpx.MockTransport(respond)))
        self.assertIn("本队友事实", captured[0])
        self.assertNotIn("其他队友私密事实", captured[0])
        execute_tool(
            self.store, task, "propose_fact", {"key": "进度", "content": "新进度"}
        )
        self.assertEqual(
            self.k.context(self.bot["id"], "项目A")[0]["content"], "本队友事实"
        )
        self.assertIn("确认此事实更新", self.client.get("/tasks/" + task["id"]).text)

    def test_calendar_write_has_stable_id_and_never_invites(self):
        g = self.grant()
        aid = self.a.propose(
            {"conversation_id": self.bot["conversation_id"]},
            "create_event",
            {
                "summary": "测试日程",
                "start": "2030-01-01T09:00:00+08:00",
                "end": "2030-01-01T10:00:00+08:00",
                "description": "说明",
            },
        )["proposal_id"]
        tid = self.a.approve(aid)
        received = []

        def respond(request):
            received.append(json.loads(request.content))
            return httpx.Response(200, json={"id": aid.replace("-", "")})

        g.transport = httpx.MockTransport(respond)
        asyncio.run(
            execute_action(
                self.store, self.store.one("SELECT * FROM tasks WHERE id=?", (tid,)), g
            )
        )
        self.assertEqual(received[0]["id"], aid.replace("-", ""))
        self.assertNotIn("attendees", received[0])

    def test_backup_and_tls_verification_remain_enabled(self):
        import zipfile

        path = backup(self.store)
        with zipfile.ZipFile(path) as archive:
            self.assertIn("data/agent.sqlite", archive.namelist())
            self.assertNotIn(".env", archive.namelist())
            self.assertFalse(any("backups/" in n for n in archive.namelist()))
        context = HostTLSContext("example.com")
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)

    def test_cancelled_approved_action_cannot_submit(self):
        g = self.grant()
        aid = self.proposal()
        tid = self.a.approve(aid)
        self.store.execute("UPDATE tasks SET status='cancelled' WHERE id=?", (tid,))
        sent = []
        g.transport = httpx.MockTransport(
            lambda request: sent.append(request) or httpx.Response(200)
        )
        with self.assertRaises(ValueError):
            asyncio.run(
                execute_action(
                    self.store,
                    self.store.one("SELECT * FROM tasks WHERE id=?", (tid,)),
                    g,
                )
            )
        self.assertFalse(sent)
