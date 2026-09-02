from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

from .config import Settings


class Store:
    def __init__(self, path: str = "data/hh-assistant.db"):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.lock = threading.RLock()
        self._init()

    def connect(self):
        db = sqlite3.connect(self.path, timeout=20)
        db.row_factory = sqlite3.Row
        return db

    def _init(self):
        with self.connect() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS vacancies (
              id TEXT PRIMARY KEY, name TEXT NOT NULL, employer TEXT, url TEXT,
              score INTEGER, verdict TEXT, strengths TEXT, gaps TEXT, letter TEXT,
              status TEXT NOT NULL, error TEXT, published_at TEXT, updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS events (
              id INTEGER PRIMARY KEY AUTOINCREMENT, level TEXT, message TEXT, created_at TEXT
            );
            """)
            columns = {row[1] for row in db.execute("PRAGMA table_info(vacancies)")}
            if "accredited_it" not in columns: db.execute("ALTER TABLE vacancies ADD COLUMN accredited_it INTEGER NOT NULL DEFAULT 0")
            if "remote" not in columns: db.execute("ALTER TABLE vacancies ADD COLUMN remote INTEGER NOT NULL DEFAULT 0")

    def get_json(self, key: str, default=None):
        with self.connect() as db:
            row = db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_json(self, key: str, value):
        raw = json.dumps(value, ensure_ascii=False)
        with self.lock, self.connect() as db:
            db.execute("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, raw))

    def settings(self) -> Settings:
        return Settings.from_dict(self.get_json("settings", {}))

    def save_settings(self, settings: Settings):
        self.set_json("settings", settings.public())

    def token(self) -> dict:
        return self.get_json("oauth_token", {})

    def save_token(self, token: dict):
        self.set_json("oauth_token", token)

    def upsert_vacancy(self, row: dict):
        now = datetime.now(timezone.utc).isoformat()
        data = {**{"employer": "", "url": "", "score": None, "verdict": "", "strengths": "[]", "gaps": "[]", "letter": "", "status": "new", "error": "", "published_at": "", "accredited_it": 0, "remote": 0}, **row, "updated_at": now}
        for key in ("strengths", "gaps"):
            if not isinstance(data[key], str):
                data[key] = json.dumps(data[key], ensure_ascii=False)
        cols = "id,name,employer,url,score,verdict,strengths,gaps,letter,status,error,published_at,updated_at,accredited_it,remote"
        vals = tuple(data[k] for k in cols.split(","))
        with self.lock, self.connect() as db:
            db.execute(f"INSERT INTO vacancies({cols}) VALUES({','.join('?' for _ in vals)}) ON CONFLICT(id) DO UPDATE SET name=excluded.name,employer=excluded.employer,url=excluded.url,score=excluded.score,verdict=excluded.verdict,strengths=excluded.strengths,gaps=excluded.gaps,letter=excluded.letter,status=excluded.status,error=excluded.error,published_at=excluded.published_at,updated_at=excluded.updated_at,accredited_it=excluded.accredited_it,remote=excluded.remote", vals)

    def vacancies(self, limit=200):
        with self.connect() as db:
            rows = db.execute("SELECT * FROM vacancies ORDER BY updated_at DESC LIMIT ?", (limit,)).fetchall()
        result = [dict(r) for r in rows]
        for row in result:
            for key in ("strengths", "gaps"):
                try: row[key] = json.loads(row[key] or "[]")
                except json.JSONDecodeError: row[key] = []
        return result

    def vacancy(self, vacancy_id: str):
        with self.connect() as db:
            row = db.execute("SELECT * FROM vacancies WHERE id=?", (str(vacancy_id),)).fetchone()
        return dict(row) if row else None

    def event(self, message: str, level="info"):
        with self.lock, self.connect() as db:
            db.execute("INSERT INTO events(level,message,created_at) VALUES(?,?,?)", (level, message, datetime.now(timezone.utc).isoformat()))

    def events(self, limit=100):
        with self.connect() as db:
            return [dict(r) for r in db.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()]
