"""Immutable, account-bound write proposals; approval queues exactly one execution."""

import asyncio
import base64
import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

import httpx

from .google import Google
from .storage import now, text, timestamp

SERVICE = {"send_email": "gmail_send", "create_event": "calendar_write"}


class Actions:
    def __init__(self, store):
        self.store = store
        with store.connect() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS actions(id TEXT PRIMARY KEY,bot_id TEXT NOT NULL,conversation_id TEXT NOT NULL,kind TEXT NOT NULL,payload TEXT NOT NULL,email TEXT NOT NULL,status TEXT NOT NULL,task_id TEXT,created_at TEXT NOT NULL,result TEXT)"
            )

    def get(self, aid):
        row = self.store.one("SELECT * FROM actions WHERE id=?", (aid,))
        if not row:
            raise ValueError("操作草案不存在。")
        return row

    def propose(self, task, kind, payload):
        bot = self.store.bot_for(task.get("conversation_id"))
        if not bot or kind not in SERVICE:
            raise ValueError("操作必须属于当前队友对话。")
        if kind == "send_email":
            to, subject, body = (
                text(payload.get("to"), 254),
                text(payload.get("subject"), 200),
                text(payload.get("body"), 12000),
            )
            if not re.fullmatch(
                r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+",
                to,
            ) or any(c in subject for c in "\r\n"):
                raise ValueError("请提供单个有效收件人和无换行的主题。")
            payload = {"to": to, "subject": subject, "body": body}
        else:
            start, end = (
                timestamp(text(payload.get("start"), 80)),
                timestamp(text(payload.get("end"), 80)),
            )
            if end <= start or end - start > timedelta(days=7):
                raise ValueError("日程结束时间须晚于开始，单次不超过7天。")
            payload = {
                "summary": text(payload.get("summary"), 200),
                "start": start.isoformat(),
                "end": end.isoformat(),
                "description": text(payload.get("description"), 4000),
            }
        grant = self.store.one(
            "SELECT email FROM google_connections WHERE bot_id=? AND service=? AND status='connected'",
            (bot["id"], SERVICE[kind]),
        )
        if not grant:
            raise ValueError("请先在连接应用中单独授权发送邮件或创建日程。")
        aid = str(uuid.uuid4())
        self.store.execute(
            "INSERT INTO actions VALUES (?,?,?,?,?,?,'pending',NULL,?,NULL)",
            (
                aid,
                bot["id"],
                task["conversation_id"],
                kind,
                json.dumps(payload, ensure_ascii=False),
                grant["email"],
                now(),
            ),
        )
        return {
            "proposal_id": aid,
            "review_url": "/actions/" + aid,
            "status": "等待用户在页面确认，尚未执行",
        }

    def approve(self, aid):
        with self.store.connect(transaction=True) as db:
            row = db.execute("SELECT * FROM actions WHERE id=?", (aid,)).fetchone()
            if not row or row["status"] != "pending":
                raise ValueError("该草案已处理，请勿重复确认。")
            if datetime.now(timezone.utc) - timestamp(row["created_at"]) > timedelta(
                days=1
            ):
                raise ValueError("草案已超过24小时，请重新生成并确认。")
            grant = db.execute(
                "SELECT email FROM google_connections WHERE bot_id=? AND service=? AND status='connected'",
                (row["bot_id"], SERVICE[row["kind"]]),
            ).fetchone()
            if not grant or grant["email"] != row["email"]:
                raise ValueError("授权已失效或账号改变，请重新生成草案。")
            tid, at = str(uuid.uuid4()), now()
            db.execute(
                "INSERT INTO tasks(id,title,prompt,kind,status,due_at,conversation_id,created_at,updated_at) VALUES (?,?,?,'action','queued',?,?,?,?)",
                (tid, "已确认操作", aid, at, row["conversation_id"], at, at),
            )
            db.execute(
                "UPDATE actions SET status='queued',task_id=? WHERE id=?", (tid, aid)
            )
        return tid


async def execute_action(store, task, google=None):
    actions, google = Actions(store), google or Google(store)
    row = actions.get(task["prompt"])
    if row["task_id"] != task["id"] or row["status"] != "queued":
        raise ValueError("操作未确认或已执行。")
    grant = store.one(
        "SELECT email FROM google_connections WHERE bot_id=? AND service=? AND status='connected'",
        (row["bot_id"], SERVICE[row["kind"]]),
    )
    if not grant or grant["email"] != row["email"]:
        store.execute(
            "UPDATE actions SET status='failed',result='账号已改变，未执行' WHERE id=?",
            (row["id"],),
        )
        raise ValueError("账号已改变，未执行。")
    token = await google.access(row["bot_id"], SERVICE[row["kind"]])
    payload = json.loads(row["payload"])
    if row["kind"] == "send_email":
        message = EmailMessage()
        message["From"], message["To"], message["Subject"] = (
            row["email"],
            payload["to"],
            payload["subject"],
        )
        message["Message-ID"] = "<" + row["id"] + "@qiban.local>"
        message.set_content(payload["body"])
        url = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
        body = {"raw": base64.urlsafe_b64encode(message.as_bytes()).decode()}
    else:
        url = "https://www.googleapis.com/calendar/v3/calendars/primary/events?sendUpdates=none"
        body = {
            "id": row["id"].replace("-", ""),
            "summary": payload["summary"],
            "description": payload["description"],
            "start": {"dateTime": payload["start"]},
            "end": {"dateTime": payload["end"]},
        }
    current = store.one(
        "SELECT email FROM google_connections WHERE bot_id=? AND service=? AND status='connected'",
        (row["bot_id"], SERVICE[row["kind"]]),
    )
    if not current or current["email"] != row["email"]:
        raise ValueError("授权在准备期间改变，未提交操作。")
    if not store.execute(
        "UPDATE actions SET status='executing' WHERE id=? AND status='queued' AND EXISTS (SELECT 1 FROM tasks WHERE id=? AND status IN ('queued','running'))",
        (row["id"], task["id"]),
    ):
        raise ValueError("操作已执行。")
    try:
        async with google.client() as client:
            response = await client.post(
                url, headers={"Authorization": "Bearer " + token}, json=body
            )
        if not response.is_success:
            # A server failure may occur after the provider accepted the write.
            status = "unknown" if response.status_code >= 500 else "failed"
            store.execute(
                "UPDATE actions SET status=?,result=? WHERE id=?",
                (status, "Google HTTP " + str(response.status_code), row["id"]),
            )
            raise ValueError("操作未得到成功确认，请先在 Google 核查；不会自动重试。")
        result = (
            "邮件已发送。"
            if row["kind"] == "send_email"
            else "日程已创建（无邀请人）。"
        )
        store.execute(
            "UPDATE actions SET status='succeeded',result=? WHERE id=?",
            (result, row["id"]),
        )
        return result
    except (httpx.HTTPError, asyncio.CancelledError):
        store.execute(
            "UPDATE actions SET status='unknown',result='连接中断或取消，结果未知；请在 Google 核查，禁止自动重试。' WHERE id=?",
            (row["id"],),
        )
        raise
