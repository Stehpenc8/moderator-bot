"""Хранилище на SQLite: настройки чатов, слова, домены, нарушения, дневная статистика."""
import sqlite3
import time
from datetime import datetime, timedelta, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS chats (
    chat_id        INTEGER PRIMARY KEY,
    title          TEXT,
    rules_text     TEXT,
    interval_msgs  INTEGER NOT NULL DEFAULT 100,
    mode           TEXT    NOT NULL DEFAULT 'delete' CHECK (mode IN ('delete','log')),
    notify         INTEGER NOT NULL DEFAULT 1,
    test_mode      INTEGER NOT NULL DEFAULT 1,  -- 1: проверять и сообщения админов
    msg_counter    INTEGER NOT NULL DEFAULT 0,
    last_rules_msg INTEGER,
    greeted        INTEGER NOT NULL DEFAULT 0,
    added_at       TEXT    NOT NULL
);
CREATE TABLE IF NOT EXISTS admin_sessions (
    user_id INTEGER PRIMARY KEY,
    chat_id INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS banned_words (
    chat_id  INTEGER NOT NULL REFERENCES chats(chat_id),
    word     TEXT    NOT NULL,
    added_by INTEGER,
    added_at TEXT    NOT NULL,
    PRIMARY KEY (chat_id, word)
);
CREATE TABLE IF NOT EXISTS allowed_domains (
    chat_id INTEGER NOT NULL REFERENCES chats(chat_id),
    domain  TEXT    NOT NULL,
    PRIMARY KEY (chat_id, domain)
);
CREATE TABLE IF NOT EXISTS violations (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id    INTEGER NOT NULL REFERENCES chats(chat_id),
    user_id    INTEGER,
    username   TEXT,
    kind       TEXT    NOT NULL,
    detail     TEXT,
    action     TEXT    NOT NULL CHECK (action IN ('deleted','logged','delete_failed')),
    created_at TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_viol_chat_time ON violations(chat_id, created_at);
CREATE TABLE IF NOT EXISTS daily_stats (
    chat_id   INTEGER NOT NULL REFERENCES chats(chat_id),
    day       TEXT    NOT NULL,
    messages  INTEGER NOT NULL DEFAULT 0,
    reminders INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (chat_id, day)
);
"""


def _now_iso(ts: float | None = None) -> str:
    return datetime.fromtimestamp(time.time() if ts is None else ts, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


class Database:
    def __init__(self, path: str, default_interval: int = 100):
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.executescript(SCHEMA)
        self._migrate()
        self.default_interval = default_interval

    def _migrate(self) -> None:
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(chats)")}
        if "greeted" not in cols:   # база, созданная более старой версией бота
            self.conn.execute("ALTER TABLE chats ADD COLUMN greeted INTEGER NOT NULL DEFAULT 0")
        if self.conn.execute("PRAGMA user_version").fetchone()[0] < 2:
            self.conn.execute("UPDATE chats SET test_mode = 1")   # теперь админов тоже проверяем
            self.conn.execute("PRAGMA user_version = 2")
        self.conn.commit()

    def all_chats(self) -> list:
        return self.conn.execute("SELECT * FROM chats ORDER BY title").fetchall()

    def migrate_chat(self, old: int, new: int) -> None:
        """Группа стала супергруппой: у чата новый id. Переносим настройки и историю на новый id."""
        r = self.get_chat(old)
        if not r or old == new:
            return
        self.ensure_chat(new, r["title"])
        self.set_chat(new, rules_text=r["rules_text"], interval_msgs=r["interval_msgs"], mode=r["mode"],
                      notify=r["notify"], test_mode=r["test_mode"], greeted=1)
        for t in ("banned_words", "allowed_domains", "violations", "daily_stats"):
            self.conn.execute(f"UPDATE OR IGNORE {t} SET chat_id=? WHERE chat_id=?", (new, old))
            if t != "violations":
                self.conn.execute(f"DELETE FROM {t} WHERE chat_id=?", (old,))
        self.conn.execute("UPDATE admin_sessions SET chat_id=? WHERE chat_id=?", (new, old))
        self.conn.execute("DELETE FROM chats WHERE chat_id=?", (old,))
        self.conn.commit()

    def set_session(self, user_id: int, chat_id: int) -> None:
        self.conn.execute("INSERT OR REPLACE INTO admin_sessions VALUES (?,?)", (user_id, chat_id))
        self.conn.commit()

    def get_session(self, user_id: int) -> int | None:
        r = self.conn.execute("SELECT chat_id FROM admin_sessions WHERE user_id=?", (user_id,)).fetchone()
        return r["chat_id"] if r else None

    # --- чаты ---
    def ensure_chat(self, chat_id: int, title: str = "") -> sqlite3.Row:
        self.conn.execute(
            "INSERT OR IGNORE INTO chats (chat_id, title, interval_msgs, added_at) VALUES (?,?,?,?)",
            (chat_id, title, self.default_interval, _now_iso()),
        )
        if title:
            self.conn.execute("UPDATE chats SET title=? WHERE chat_id=?", (title, chat_id))
        self.conn.commit()
        return self.get_chat(chat_id)

    def get_chat(self, chat_id: int) -> sqlite3.Row:
        return self.conn.execute("SELECT * FROM chats WHERE chat_id=?", (chat_id,)).fetchone()

    def set_chat(self, chat_id: int, **fields) -> None:
        cols = ", ".join(f"{k}=?" for k in fields)
        self.conn.execute(f"UPDATE chats SET {cols} WHERE chat_id=?", (*fields.values(), chat_id))
        self.conn.commit()

    def bump_counter(self, chat_id: int) -> int:
        self.conn.execute("UPDATE chats SET msg_counter = msg_counter + 1 WHERE chat_id=?", (chat_id,))
        self.conn.commit()
        return self.get_chat(chat_id)["msg_counter"]

    # --- слова и домены ---
    def add_word(self, chat_id: int, word: str, user_id: int | None = None) -> bool:
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO banned_words (chat_id, word, added_by, added_at) VALUES (?,?,?,?)",
            (chat_id, word, user_id, _now_iso()),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def del_word(self, chat_id: int, word: str) -> bool:
        cur = self.conn.execute("DELETE FROM banned_words WHERE chat_id=? AND word=?", (chat_id, word))
        self.conn.commit()
        return cur.rowcount > 0

    def words(self, chat_id: int) -> list[str]:
        return [r["word"] for r in self.conn.execute(
            "SELECT word FROM banned_words WHERE chat_id=? ORDER BY word", (chat_id,))]

    def add_domain(self, chat_id: int, domain: str) -> bool:
        cur = self.conn.execute("INSERT OR IGNORE INTO allowed_domains VALUES (?,?)", (chat_id, domain))
        self.conn.commit()
        return cur.rowcount > 0

    def del_domain(self, chat_id: int, domain: str) -> bool:
        cur = self.conn.execute("DELETE FROM allowed_domains WHERE chat_id=? AND domain=?", (chat_id, domain))
        self.conn.commit()
        return cur.rowcount > 0

    def domains(self, chat_id: int) -> list[str]:
        return [r["domain"] for r in self.conn.execute(
            "SELECT domain FROM allowed_domains WHERE chat_id=? ORDER BY domain", (chat_id,))]

    # --- нарушения и статистика ---
    def add_violation(self, chat_id: int, user_id: int | None, username: str, kind: str, detail: str,
                      action: str, ts: float | None = None) -> None:
        self.conn.execute(
            "INSERT INTO violations (chat_id, user_id, username, kind, detail, action, created_at) VALUES (?,?,?,?,?,?,?)",
            (chat_id, user_id, username, kind, detail, action, _now_iso(ts)),
        )
        self.conn.commit()

    def inc_daily(self, chat_id: int, messages: int = 0, reminders: int = 0, ts: float | None = None) -> None:
        day = _now_iso(ts)[:10]
        self.conn.execute("INSERT OR IGNORE INTO daily_stats (chat_id, day) VALUES (?,?)", (chat_id, day))
        self.conn.execute(
            "UPDATE daily_stats SET messages=messages+?, reminders=reminders+? WHERE chat_id=? AND day=?",
            (messages, reminders, chat_id, day),
        )
        self.conn.commit()

    def stats(self, chat_id: int, days: int = 7, ts: float | None = None) -> dict:
        now = datetime.fromtimestamp(time.time() if ts is None else ts, timezone.utc)
        since_day = (now - timedelta(days=days - 1)).strftime("%Y-%m-%d")
        since_ts = since_day + " 00:00:00"
        row = self.conn.execute(
            "SELECT COALESCE(SUM(messages),0) m, COALESCE(SUM(reminders),0) r FROM daily_stats WHERE chat_id=? AND day>=?",
            (chat_id, since_day)).fetchone()
        by_kind = {r["kind"]: r["n"] for r in self.conn.execute(
            "SELECT kind, COUNT(*) n FROM violations WHERE chat_id=? AND created_at>=? GROUP BY kind ORDER BY n DESC",
            (chat_id, since_ts))}
        by_action = {r["action"]: r["n"] for r in self.conn.execute(
            "SELECT action, COUNT(*) n FROM violations WHERE chat_id=? AND created_at>=? GROUP BY action",
            (chat_id, since_ts))}
        top = [(r["username"] or str(r["user_id"]), r["n"]) for r in self.conn.execute(
            "SELECT user_id, username, COUNT(*) n FROM violations WHERE chat_id=? AND created_at>=? "
            "GROUP BY user_id ORDER BY n DESC LIMIT 3", (chat_id, since_ts))]
        return {"messages": row["m"], "reminders": row["r"], "by_kind": by_kind,
                "by_action": by_action, "top": top, "total": sum(by_kind.values()), "days": days}
