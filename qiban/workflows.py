"""Reusable, per-bot workflows with isolated conversations and daily scheduling."""

import uuid

from .routines import next_due
from .storage import now, text


class Workflows:
    def __init__(self, store):
        self.store = store
        with store.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS workflows(id TEXT PRIMARY KEY,bot_id TEXT NOT NULL,title TEXT NOT NULL,prompt TEXT NOT NULL,project TEXT NOT NULL,clock TEXT NOT NULL,enabled INTEGER NOT NULL,next_due TEXT NOT NULL,created_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS workflow_runs(task_id TEXT PRIMARY KEY,workflow_id TEXT NOT NULL,occurrence TEXT NOT NULL,UNIQUE(workflow_id,occurrence));
            """)

    def save(self, bid, title, prompt, project="", clock=""):
        if not self.store.one("SELECT id FROM bots WHERE id=?", (bid,)):
            raise ValueError("队友不存在。")
        if clock:
            import re

            if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", clock):
                raise ValueError("时间格式应为 HH:MM。")
        wid, at = str(uuid.uuid4()), now()
        self.store.execute(
            "INSERT INTO workflows VALUES (?,?,?,?,?,?,0,?,?)",
            (
                wid,
                bid,
                text(title, 100),
                text(prompt, 6000),
                project.strip()[:80],
                clock,
                next_due(at, clock) if clock else at,
                at,
            ),
        )
        return wid

    def get(self, wid):
        row = self.store.one("SELECT * FROM workflows WHERE id=?", (wid,))
        if not row:
            raise ValueError("工作流程不存在。")
        return row

    def enqueue(self, wid, scheduled=False, at=None):
        at = at or now()
        with self.store.connect(transaction=True) as db:
            row = db.execute("SELECT * FROM workflows WHERE id=?", (wid,)).fetchone()
            if (
                not row
                or scheduled
                and (not row["enabled"] or not row["clock"] or row["next_due"] > at)
            ):
                return None
            if db.execute(
                "SELECT t.id FROM tasks t JOIN workflow_runs w ON w.task_id=t.id WHERE w.workflow_id=? AND t.status IN ('queued','running')",
                (wid,),
            ).fetchone():
                if scheduled:
                    return None
                raise ValueError("该流程正在运行。")
            cid, tid = str(uuid.uuid4()), str(uuid.uuid4())
            db.execute(
                "INSERT INTO conversations VALUES (?,?,?)", (cid, row["title"], at)
            )
            db.execute(
                "INSERT INTO conversation_bots VALUES (?,?)", (cid, row["bot_id"])
            )
            db.execute(
                "INSERT INTO conversation_projects VALUES (?,?)", (cid, row["project"])
            )
            db.execute(
                "INSERT INTO messages VALUES (?,?,?,?,?)",
                (str(uuid.uuid4()), cid, "user", row["prompt"], at),
            )
            db.execute(
                "INSERT INTO tasks(id,title,prompt,kind,status,due_at,conversation_id,created_at,updated_at) VALUES (?,?,?,'workflow','queued',?,?,?,?)",
                (tid, row["title"], row["prompt"], at, cid, at, at),
            )
            db.execute(
                "INSERT INTO workflow_runs VALUES (?,?,?)",
                (tid, wid, row["next_due"] if scheduled else "manual:" + tid),
            )
            if scheduled:
                db.execute(
                    "UPDATE workflows SET next_due=? WHERE id=?",
                    (next_due(at, row["clock"]), wid),
                )
        return tid

    def toggle(self, wid):
        row = self.get(wid)
        if not row["clock"]:
            raise ValueError("此流程未设置定时时间，可手动运行或另存一个带时间的版本。")
        self.store.execute(
            "UPDATE workflows SET enabled=?,next_due=? WHERE id=?",
            (not row["enabled"], next_due(now(), row["clock"]), wid),
        )

    def tick(self):
        for row in self.store.all(
            "SELECT id FROM workflows WHERE enabled=1 AND next_due<=?", (now(),)
        ):
            self.enqueue(row["id"], scheduled=True)
