"""AI Assistant conversation history: each person's own conversations, kept for a limited time.

A conversation is stored after each answered question (question + the answer with its sources and steps), keyed by
the person who asked (the Backstage user ref the Backstage backend passes on) and the conversation id the page made.
Only that person can list, open or delete it; the Backstage backend never lets one user name another. Conversations
not touched for CI_ASSISTANT_HISTORY_DAYS (default 30) are deleted. Reopening one does not call Claude.
"""
from __future__ import annotations

import json
import os
import re
import time

DAYS = float(os.environ.get("CI_ASSISTANT_HISTORY_DAYS", "30"))
MAX_TURNS = 40                         # per conversation (20 questions); older turns are dropped
CONV_ID = re.compile(r"^[a-z0-9-]{1,40}$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS assistant_conversations (
  user TEXT NOT NULL, id TEXT NOT NULL, title TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
  turns TEXT NOT NULL, PRIMARY KEY (user, id));
CREATE INDEX IF NOT EXISTS assistant_conversations_by_user ON assistant_conversations (user, updated_at);
"""


class History:
    def __init__(self, store, days: float = DAYS):
        self.store, self.days = store, days
        with store.conn() as c:
            c.executescript(SCHEMA)

    def _purge(self, c) -> None:
        c.execute("DELETE FROM assistant_conversations WHERE updated_at < ?", (time.time() - self.days * 86400,))

    def add(self, user: str, conv_id: str, question: str, answer: dict) -> None:
        """Append one question and its answer. Answers that failed are not kept (there is nothing to come back to)."""
        if not CONV_ID.match(conv_id) or not answer.get("answer"):
            return
        now = time.time()
        turns = [{"role": "user", "content": question, "at": now},
                 {"role": "assistant", "content": answer["answer"], "at": now, "answer": answer}]
        with self.store.conn() as c:
            self._purge(c)
            row = c.execute("SELECT turns FROM assistant_conversations WHERE user=? AND id=?", (user, conv_id)).fetchone()
            if row:
                kept = (json.loads(row["turns"]) + turns)[-MAX_TURNS:]
                c.execute("UPDATE assistant_conversations SET turns=?, updated_at=? WHERE user=? AND id=?",
                          (json.dumps(kept, default=str), now, user, conv_id))
            else:
                c.execute("INSERT INTO assistant_conversations (user, id, title, created_at, updated_at, turns) "
                          "VALUES (?,?,?,?,?,?)", (user, conv_id, " ".join(question.split())[:120], now, now,
                                                   json.dumps(turns, default=str)))

    def list(self, user: str, limit: int = 50) -> list[dict]:
        with self.store.conn() as c:
            self._purge(c)
            rows = c.execute("SELECT id, title, created_at, updated_at, turns FROM assistant_conversations "
                             "WHERE user=? ORDER BY updated_at DESC LIMIT ?", (user, limit)).fetchall()
        return [{"id": r["id"], "title": r["title"], "created_at": r["created_at"], "updated_at": r["updated_at"],
                 "questions": sum(1 for t in json.loads(r["turns"]) if t.get("role") == "user"),
                 "expires_at": r["updated_at"] + self.days * 86400} for r in rows]

    def get(self, user: str, conv_id: str) -> dict | None:
        with self.store.conn() as c:
            self._purge(c)
            r = c.execute("SELECT id, title, created_at, updated_at, turns FROM assistant_conversations "
                          "WHERE user=? AND id=?", (user, conv_id)).fetchone()
        if not r:
            return None
        return {"id": r["id"], "title": r["title"], "created_at": r["created_at"], "updated_at": r["updated_at"],
                "turns": json.loads(r["turns"])}

    def delete(self, user: str, conv_id: str) -> bool:
        with self.store.conn() as c:
            return c.execute("DELETE FROM assistant_conversations WHERE user=? AND id=?", (user, conv_id)).rowcount > 0
