from __future__ import annotations

import json
import mimetypes
import os
import secrets
import sys
import urllib.parse
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .clients import ApiError, HHClient, LMStudioClient
from .config import Settings, env
from .store import Store
from .worker import Worker
from .browser_auth import BrowserAuth

ROOT = Path(__file__).resolve().parent.parent


class Application:
    def __init__(self, db_path="data/hh-assistant.db"):
        self.store = Store(db_path)
        self.store.recover_applications()
        self.hh = HHClient(user_agent=env("HH_USER_AGENT", "HHOperationsAssistant/1.0 admin@example.invalid"))
        self.worker = Worker(self.store, self.hh)
        self.browser_auth = BrowserAuth(self.store, self.hh)
        if self.store.get_json("worker_enabled", False):
            self.worker.start()

    def auth_status(self):
        token = self.store.token().get("access_token")
        if not token: return {"authorized": False}
        try:
            me = self.hh.me(token)
            resumes = self.hh.resumes(token).get("items", [])
            return {"authorized": True, "user": me, "resumes": [{"id": r["id"], "title": r.get("title", "Без названия"), "status": r.get("status", {}).get("name", "")} for r in resumes]}
        except Exception as exc:
            return {"authorized": False, "error": str(exc)}


class Handler(BaseHTTPRequestHandler):
    server_version = "HHAssistant/1.0"

    @property
    def app(self): return self.server.app

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

    def json_response(self, value, status=200):
        raw = json.dumps(value, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers(); self.wfile.write(raw)

    def redirect(self, url):
        self.send_response(302); self.send_header("Location", url); self.end_headers()

    def body(self):
        size = int(self.headers.get("Content-Length", "0"))
        if size > 2_000_000: raise ValueError("Слишком большой запрос")
        return json.loads(self.rfile.read(size) or b"{}")

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        try:
            if parsed.path == "/api/state":
                return self.json_response({"settings": self.app.store.settings().public(), "auth": self.app.auth_status(), "browser_auth": self.app.browser_auth.status(), "worker": self.app.worker.status(), "vacancies": self.app.store.vacancies(), "events": self.app.store.events(), "metrics": self.app.store.metrics()})
            if parsed.path == "/api/auth/start":
                client_id = env("HH_CLIENT_ID")
                if not client_id: return self.json_response({"error": "Задайте HH_CLIENT_ID и HH_CLIENT_SECRET"}, 400)
                state = secrets.token_urlsafe(24); self.app.store.set_json("oauth_state", state)
                redirect_uri = env("HH_REDIRECT_URI", self.origin() + "/api/auth/callback")
                return self.redirect(self.app.hh.auth_url(client_id, redirect_uri, state))
            if parsed.path == "/api/auth/callback":
                query = urllib.parse.parse_qs(parsed.query)
                if query.get("state", [""])[0] != self.app.store.get_json("oauth_state", ""):
                    return self.json_response({"error": "Некорректный OAuth state"}, 400)
                code = query.get("code", [""])[0]
                redirect_uri = env("HH_REDIRECT_URI", self.origin() + "/api/auth/callback")
                token = self.app.hh.exchange_code(env("HH_CLIENT_ID"), env("HH_CLIENT_SECRET"), redirect_uri, code)
                token["obtained_at"] = time.time()
                self.app.store.save_token(token); return self.redirect("/?authorized=1")
            return self.static(parsed.path)
        except (ApiError, ValueError) as exc:
            return self.json_response({"error": str(exc)}, getattr(exc, "status", 400))
        except Exception as exc:
            self.app.store.event(str(exc), "error")
            return self.json_response({"error": str(exc)}, 500)

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        try:
            if path.startswith("/api/vacancies/"):
                parts = path.strip("/").split("/")
                if len(parts) != 4: raise ValueError("Неверный адрес действия")
                return self.json_response(self.app.worker.action(parts[2], parts[3], self.body()))
            if path == "/api/settings":
                settings = Settings.from_dict(self.body()); self.app.store.save_settings(settings)
                return self.json_response(settings.public())
            if path == "/api/auth/browser/start":
                self.app.browser_auth.start(str(self.body().get("username", "")))
                return self.json_response({"started": True})
            if path == "/api/auth/browser/submit":
                body = self.body(); self.app.browser_auth.submit(str(body.get("kind", "")), str(body.get("value", "")))
                return self.json_response({"submitted": True})
            if path == "/api/auth/browser/reset":
                self.app.browser_auth.reset()
                return self.json_response({"reset": True})
            if path == "/api/worker/start":
                started = self.app.worker.start(); self.app.store.set_json("worker_enabled", True)
                return self.json_response({"started": started, "worker": self.app.worker.status()})
            if path == "/api/worker/stop":
                self.app.store.set_json("worker_enabled", False); self.app.worker.stop(); return self.json_response({"stopped": True})
            if path == "/api/lm/test":
                s = self.app.store.settings()
                result = LMStudioClient(s.lm_url, s.lm_model).http.request("GET", s.lm_url.rstrip("/") + "/models", timeout=10)
                return self.json_response({"ok": True, "models": result.get("data", [])})
            return self.json_response({"error": "Not found"}, 404)
        except Exception as exc:
            return self.json_response({"error": str(exc)}, getattr(exc, "status", 400))

    def origin(self):
        proto = self.headers.get("X-Forwarded-Proto", "http")
        host = self.headers.get("X-Forwarded-Host", self.headers.get("Host", "localhost:8080"))
        return f"{proto}://{host}"

    def static(self, path):
        name = "index.html" if path == "/" else path.lstrip("/")
        if name not in {"index.html", "app.js", "style.css"}: return self.json_response({"error": "Not found"}, 404)
        file = ROOT / "web" / name
        raw = file.read_bytes(); self.send_response(200)
        self.send_header("Content-Type", mimetypes.guess_type(file.name)[0] or "application/octet-stream")
        self.send_header("Content-Length", str(len(raw))); self.send_header("Cache-Control", "no-store"); self.end_headers(); self.wfile.write(raw)


def run(host="0.0.0.0", port=8080, db_path="data/hh-assistant.db"):
    server = ThreadingHTTPServer((host, port), Handler); server.app = Application(db_path)
    print(f"HH Assistant: http://{host}:{port}")
    try: server.serve_forever()
    except KeyboardInterrupt: pass
    finally: server.app.worker.stop(); server.server_close()
