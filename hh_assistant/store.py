from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

from .config import Settings


OUTCOMES = {"", "applied", "reply", "interview", "rejected", "offer"}
JSON_FIELDS = ("strengths", "gaps", "requirements")
EXTRA_COLUMNS = {
    "requirements": "TEXT NOT NULL DEFAULT '[]'",
    "analysis_resume_id": "TEXT NOT NULL DEFAULT ''",
    "favorite": "INTEGER NOT NULL DEFAULT 0",
    "outcome": "TEXT NOT NULL DEFAULT ''",
    "notes": "TEXT NOT NULL DEFAULT ''",
    "applied_at": "TEXT NOT NULL DEFAULT ''",
    "application_resume_id": "TEXT NOT NULL DEFAULT ''",
    "search_query": "TEXT NOT NULL DEFAULT ''",
    "search_source": "TEXT NOT NULL DEFAULT 'legacy'",
    "captcha_url": "TEXT NOT NULL DEFAULT ''",
}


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

            for name, definition in EXTRA_COLUMNS.items():
                if name not in columns:
                    db.execute(f"ALTER TABLE vacancies ADD COLUMN {name} {definition}")
            if "outcome" not in columns:
                db.execute("UPDATE vacancies SET outcome='applied',applied_at=updated_at WHERE status='applied'")
            db.executescript("""
            CREATE TABLE IF NOT EXISTS application_attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT, vacancy_id TEXT NOT NULL,
                created_at TEXT NOT NULL, status TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS outcome_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT, vacancy_id TEXT NOT NULL,
                outcome TEXT NOT NULL, created_at TEXT NOT NULL
            );
            """)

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

    @staticmethod
    def decode(row):
        if row is None: return None
        result = dict(row)
        for key in JSON_FIELDS:
            try: result[key] = json.loads(result.get(key) or "[]")
            except (json.JSONDecodeError, TypeError): result[key] = []
        return result

    def upsert_vacancy(self, row: dict):
        now = datetime.now(timezone.utc).isoformat()
        defaults = {"employer": "", "url": "", "score": None, "verdict": "", "strengths": [], "gaps": [], "requirements": [], "letter": "", "status": "new", "error": "", "published_at": "", "accredited_it": 0, "remote": 0, "analysis_resume_id": "", "favorite": 0, "outcome": "", "notes": "", "applied_at": "", "application_resume_id": "", "search_query": "", "search_source": "legacy", "captcha_url": ""}
        with self.lock, self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = self.decode(db.execute("SELECT * FROM vacancies WHERE id=?", (str(row["id"]),)).fetchone()) or {}
            data = {**defaults, **previous, **row, "updated_at": now}
            for key in JSON_FIELDS:
                if not isinstance(data[key], str): data[key] = json.dumps(data[key], ensure_ascii=False)
            cols = ["id", "name", *defaults, "updated_at"]
            db.execute(f"INSERT INTO vacancies({','.join(cols)}) VALUES({','.join('?' for _ in cols)}) ON CONFLICT(id) DO UPDATE SET " + ','.join(f"{k}=excluded.{k}" for k in cols if k != "id"), tuple(data[k] for k in cols))

    def vacancies(self, limit=200):
        with self.connect() as db:
            return [self.decode(r) for r in db.execute("SELECT * FROM vacancies ORDER BY updated_at DESC LIMIT ?", (limit,))]

    def pending(self):
        with self.connect() as db:
            return [self.decode(r) for r in db.execute("SELECT * FROM vacancies WHERE status IN ('new','ready','below_threshold','error') ORDER BY updated_at")]

    def vacancy(self, vacancy_id: str):
        with self.connect() as db:
            return self.decode(db.execute("SELECT * FROM vacancies WHERE id=?", (str(vacancy_id),)).fetchone())

    def clear_search_history(self):
        with self.lock, self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute("""SELECT id FROM vacancies v
                WHERE status IN ('new','ready','below_threshold','error','manual_test','archived')
                  AND favorite=0 AND outcome='' AND notes='' AND applied_at=''
                  AND NOT EXISTS (SELECT 1 FROM application_attempts a WHERE a.vacancy_id=v.id
                                  AND a.status IN ('reserved','sent','unknown'))
                  AND NOT EXISTS (SELECT 1 FROM outcome_history h WHERE h.vacancy_id=v.id)""").fetchall()
            removed = {row['id'] for row in rows}
            db.executemany("DELETE FROM kv WHERE key=?", [(f"pending_manual_captcha:{vid}",) for vid in removed])
            pending = db.execute("SELECT value FROM kv WHERE key='pending_worker_captcha'").fetchone()
            if pending and str(json.loads(pending['value']).get('vacancy_id', '')) in removed:
                db.execute("DELETE FROM kv WHERE key IN ('pending_worker_captcha','captcha_url','captcha_auto_chain')")
            db.executemany("DELETE FROM vacancies WHERE id=?", [(vid,) for vid in removed])
            db.execute("DELETE FROM kv WHERE key IN ('search_signature','search_page_cursor','resume_page_cursor')")
            preserved = db.execute("SELECT COUNT(*) FROM vacancies").fetchone()[0]
            return {"deleted": len(removed), "preserved": preserved}

    def reserve_application(self, vacancy_id, daily_limit):
        now = datetime.now(timezone.utc).isoformat()
        with self.lock, self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT status FROM vacancies WHERE id=?", (vacancy_id,)).fetchone()
            if not row or row[0] in {"applied", "applying", "needs_review", "skipped", "archived"}:
                raise ValueError("Вакансия уже отправлена, пропущена или ожидает проверки")
            count = db.execute("SELECT COUNT(*) FROM application_attempts WHERE created_at>=? AND status IN ('reserved','sent','unknown')", (now[:10],)).fetchone()[0]
            if daily_limit and count >= daily_limit:
                raise ValueError("Достигнут дневной лимит откликов (UTC)")
            attempt = db.execute("INSERT INTO application_attempts(vacancy_id,created_at,status) VALUES(?,?,'reserved')", (vacancy_id, now)).lastrowid
            db.execute("UPDATE vacancies SET status='applying',updated_at=? WHERE id=?", (now, vacancy_id))
            return attempt

    def finish_attempt(self, attempt, status):
        with self.lock, self.connect() as db:
            db.execute("UPDATE application_attempts SET status=? WHERE id=?", (status, attempt))

    def recover_applications(self):
        with self.lock, self.connect() as db:
            db.execute("UPDATE vacancies SET status='needs_review',error='Процесс прерван во время отправки. Проверьте отклик на HH.' WHERE status='applying'")
            db.execute("UPDATE application_attempts SET status='unknown' WHERE status='reserved'")

    def set_outcome(self, vacancy_id, outcome, notes):
        if outcome not in OUTCOMES: raise ValueError("Неизвестный этап")
        with self.lock, self.connect() as db:
            now = datetime.now(timezone.utc).isoformat()
            row = db.execute("SELECT * FROM vacancies WHERE id=?", (vacancy_id,)).fetchone()
            if not row: raise ValueError("Вакансия не найдена")
            db.execute("UPDATE vacancies SET outcome=?,notes=?,updated_at=? WHERE id=?", (outcome, notes, now, vacancy_id))
            if outcome:
                db.execute("""UPDATE vacancies SET status='applied', error='', captcha_url='',
                    application_resume_id=CASE WHEN application_resume_id='' THEN analysis_resume_id ELSE application_resume_id END,
                    applied_at=CASE WHEN applied_at='' THEN ? ELSE applied_at END WHERE id=?""", (now, vacancy_id))
            db.execute("INSERT INTO outcome_history(vacancy_id,outcome,created_at) VALUES(?,?,?)", (vacancy_id, outcome, now))

    def metrics(self):
        with self.connect() as db:
            groups = [dict(r) for r in db.execute("""SELECT application_resume_id AS resume_id, search_query,
                COUNT(*) AS total,
                SUM(outcome='applied') AS applied, SUM(outcome='reply') AS reply,
                SUM(outcome='interview') AS interview, SUM(outcome='rejected') AS rejected,
                SUM(outcome='offer') AS offer
                FROM vacancies WHERE outcome<>'' GROUP BY application_resume_id,search_query""")]
            used = db.execute("SELECT COUNT(*) FROM application_attempts WHERE created_at>=? AND status IN ('reserved','sent','unknown')", (datetime.now(timezone.utc).date().isoformat(),)).fetchone()[0]
            return {"groups": groups, "daily_used": used}

    def event(self, message: str, level="info"):
        with self.lock, self.connect() as db:
            db.execute("INSERT INTO events(level,message,created_at) VALUES(?,?,?)", (level, message, datetime.now(timezone.utc).isoformat()))

    def events(self, limit=100):
        with self.connect() as db:
            return [dict(r) for r in db.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()]
