"""Local SQLite storage: the log of tool calls, and the tools compiled from it."""
import json
import os
import re
import sqlite3
import time
from pathlib import Path

HIDDEN = "[hidden by perpetual]"
SECRET = re.compile(r"passw|secret|token|api_?key|authorization|credential|cookie", re.I)
MAX_RESULT = 20_000


def hide_secrets(value):
    if isinstance(value, dict):
        return {k: HIDDEN if SECRET.search(k) else hide_secrets(v) for k, v in value.items()}
    return [hide_secrets(v) for v in value] if isinstance(value, list) else value


def shorten(value, limit):
    """Cut long strings but keep the structure, so ids and links in a big result can still be traced."""
    if isinstance(value, dict):
        return {k: shorten(v, limit) for k, v in value.items()}
    if isinstance(value, list):
        return [shorten(v, limit) for v in value]
    return value[:limit] + " [cut by perpetual]" if isinstance(value, str) and len(value) > limit else value


class Store:
    def __init__(self, home: Path):
        self.home = home
        home.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = home / "perpetual.db"
        self.db = sqlite3.connect(path, timeout=10, isolation_level=None)
        os.chmod(path, 0o600)
        self.db.row_factory = sqlite3.Row
        self.db.execute("pragma journal_mode=wal")
        self.db.executescript("""
            create table if not exists calls (
                id integer primary key, session text, ts real, tool text, args text, result text, ok integer);
            create table if not exists tools (
                name text primary key, spec text, created real,
                calls integer default 0, failures integer default 0, last_used real);
            create table if not exists offers (steps text primary key, times integer);
        """)
        if "hidden_chars" not in {r["name"] for r in self.db.execute("pragma table_info(tools)")}:
            self.db.execute("alter table tools add column hidden_chars integer default 0")

    def log(self, session, tool, args, output, ok):
        output = hide_secrets(output)
        result = json.dumps(output, default=str)
        for limit in (2_000, 500, 200):
            if len(result) > MAX_RESULT:
                result = json.dumps(shorten(output, limit), default=str)
        if len(result) > MAX_RESULT:  # still too big to trace values through; keep the start
            result = json.dumps({"_truncated": result[:MAX_RESULT]})
        self.db.execute(
            "insert into calls (session, ts, tool, args, result, ok) values (?,?,?,?,?,?)",
            (session, time.time(), tool, json.dumps(hide_secrets(args), default=str), result, int(ok)))

    def calls(self, days=30, limit=-1):
        """The log, oldest first within each session. A limit keeps only the newest calls."""
        self.db.execute("delete from calls where ts < ?", (time.time() - days * 86400,))
        rows = self.db.execute("select * from (select * from calls order by id desc limit ?) order by session, id",
                               (limit,)).fetchall()
        return [{**dict(r), "args": json.loads(r["args"]), "result": json.loads(r["result"])} for r in rows]

    def tools(self):
        return {r["name"]: {**dict(r), "spec": json.loads(r["spec"])}
                for r in self.db.execute("select * from tools order by created")}

    def add_tool(self, name, spec):
        self.db.execute("insert into tools (name, spec, created) values (?,?,?)", (name, json.dumps(spec), time.time()))

    def delete_tool(self, name):
        return self.db.execute("delete from tools where name = ?", (name,)).rowcount > 0

    def record_use(self, name, ok, hidden_chars=0):
        self.db.execute("update tools set calls = calls + 1, failures = failures + ?, last_used = ?, "
                        "hidden_chars = hidden_chars + ? where name = ?", (int(not ok), time.time(), hidden_chars, name))

    def count_offer(self, steps):
        """How many sessions have now been told about this sequence, so nobody is asked forever."""
        return self.db.execute("insert into offers values (?, 1) on conflict do update set times = times + 1 "
                               "returning times", (json.dumps(steps),)).fetchall()[0][0]

    def forget_calls(self):
        return self.db.execute("delete from calls").rowcount
