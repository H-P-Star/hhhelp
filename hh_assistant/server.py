from __future__ import annotations

import json
import mimetypes
import os
import secrets
import sys
import threading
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
from .captcha_browser import CaptchaBrowser

ROOT = Path(__file__).resolve().parent.parent


class Application:
    def __init__(self, db_path="data/hh-assistant.db"):
        self.store = Store(db_path)
        self.store.recover_applications()
        self.hh = HHClient(
            user_agent=env("HH_USER_AGENT", "HHOperationsAssistant/1.0 admin@example.invalid"),
            cookie_provider=self.hh_api_cookies,
        )
        self.worker = Worker(self.store, self.hh)
        self.browser_auth = BrowserAuth(self.store, self.hh)
        self.captcha_browser = CaptchaBrowser(self.store, self.resume_after_captcha)
        self.worker.web_control = self.captcha_browser
        self.worker.on_captcha = self.open_worker_captcha
        self._auth_status_lock = threading.Lock()
        self._auth_status_cache = None
        if self.store.get_json("worker_enabled", False) and not self.worker.status().get("captcha_url"):
            self.worker.start()
        elif self.store.get_json("worker_enabled", False) and self.store.settings().auto_solve_captcha:
            self.open_worker_captcha()

    def open_worker_captcha(self):
        if not self.store.get_json("worker_enabled", False) or not self.store.settings().auto_solve_captcha:
            return
        url = self.worker.status().get("captcha_url")
        if not url or self.captcha_browser.status().get("running"):
            return
        previous = self.captcha_browser.thread
        if previous and previous is not threading.current_thread() and previous.is_alive():
            previous.join(timeout=5)
            if previous.is_alive():
                return
        pending = self.store.get_json("pending_worker_captcha", {})
        operation = str(pending.get("vacancy_id") or "search") + (":send" if pending.get("vacancy") else ":read")
        chain = self.store.get_json("captcha_auto_chain", {})
        count = chain.get("count", 0) if chain.get("operation") == operation and time.time() - chain.get("time", 0) < 1800 else 0
        delay = 0 if count < 3 else min(900, 60 * 2 ** min(count - 3, 4))
        self.store.set_json("captcha_auto_chain", {"operation": operation, "count": count + 1, "time": time.time()})
        if delay:
            self.store.event(f"HH повторно запрашивает CAPTCHA для того же действия; повтор через {delay} с.", "warning")
        self.captcha_browser.start(url, automatic=True, initial_delay=delay)

    def clear_search_history(self):
        with self.worker.lifecycle_lock, self.captcha_browser.lock:
            if self.worker.status()['running'] or self.captcha_browser.status().get('running'):
                raise ValueError("Остановите поиск и завершите текущую проверку HH перед очисткой истории.")
            if not self.worker.action_lock.acquire(blocking=False):
                raise ValueError("Дождитесь завершения текущего действия с вакансией.")
            try:
                result = self.store.clear_search_history()
                self.worker.state.update(captcha_url=self.store.get_json('captcha_url', ''), last_error='')
                self.store.event(f"История поиска очищена: удалено {result['deleted']}, сохранено {result['preserved']} вакансий.")
                return result
            finally:
                self.worker.action_lock.release()

    def hh_api_cookies(self):
        if not self.store.get_json("captcha_api_cookies_enabled", False):
            return ""
        now = time.time()
        pairs = []
        for cookie in self.store.get_json("browser_cookies", []):
            # The API host receives only HH-wide or api.hh.ru cookies, not
            # unrelated cookies from the login browser's other sites.
            domain = str(cookie.get("domain", "")).lower()
            if domain not in {".hh.ru", "api.hh.ru"} or cookie.get("path", "/") != "/":
                continue
            try:
                expires = float(cookie.get("expires") or 0)
            except (TypeError, ValueError):
                expires = 0
            if expires > 0 and expires <= now:
                continue
            name, value = str(cookie.get("name", "")), str(cookie.get("value", ""))
            if not name or any(ch.isspace() or ch in ";=," for ch in name):
                continue
            if any(ch in value for ch in "\r\n;"):
                continue
            pair = f"{name}={value}"
            try:
                pair.encode("latin-1")
            except UnicodeEncodeError:
                continue
            pairs.append(pair)
        return "; ".join(pairs)

    def resume_after_captcha(self, retry_vacancy_id=""):
        if self.captcha_browser.status().get("solver") == "manual":
            self.store.set_json("captcha_auto_chain", {})
        if retry_vacancy_id:
            row = self.store.vacancy(str(retry_vacancy_id))
            if not row or not row.get("captcha_url"):
                return "Проверка завершена, но у вакансии больше нет ожидающей CAPTCHA."
            try:
                result = self.worker.retry_captcha_apply(str(retry_vacancy_id))
            except Exception as exc:
                self.store.event(f"CAPTCHA пройдена; повтор ручного отклика {retry_vacancy_id} не выполнен: {exc}", "warning")
                return f"CAPTCHA пройдена, но отклик не отправлен: {exc}"
            if result.get("status") == "applied":
                self.store.event(f"Ручной отклик {retry_vacancy_id} отправлен после CAPTCHA.")
                return "CAPTCHA пройдена. Отклик отправлен."
            message = result.get("error") or "CAPTCHA пройдена, проверьте статус отклика в карточке вакансии."
            self.store.event(f"Повтор ручного отклика {retry_vacancy_id} после CAPTCHA не завершился: {message}", "warning")
            return message
        if not self.store.get_json("worker_enabled", False):
            self.store.event("CAPTCHA пройдена; фоновый поиск оставлен остановленным.")
            return "Проверка завершена. Поиск остановлен — запустите его вручную."
        try:
            started = self.worker.start()
        except Exception as exc:
            self.store.event(f"CAPTCHA пройдена, но поиск не удалось возобновить: {exc}", "warning")
            return f"Проверка завершена, поиск не запустился: {exc}"
        if started:
            self.store.event("CAPTCHA пройдена; фоновый поиск возобновлён.")
            return "Проверка завершена. Фоновый поиск возобновлён."
        self.store.event("CAPTCHA пройдена; фоновый поиск уже выполняется.")
        return "Проверка завершена. Фоновый поиск уже выполняется."

    def captcha_url(self, vacancy_id=""):
        if vacancy_id:
            row = self.store.vacancy(str(vacancy_id))
            url = (row or {}).get("captcha_url", "")
            if url:
                return url
            raise ValueError("У этой вакансии нет сохранённой ссылки CAPTCHA")
        url = self.worker.status().get("captcha_url", "")
        if url:
            return url
        row = next((item for item in self.store.vacancies() if item.get("captcha_url")), None)
        if row:
            return row["captcha_url"]
        raise ValueError("Нет активной ссылки CAPTCHA от HH")

    def auth_status(self):
        # UI polling must not generate two HH requests every five seconds.
        # Serialize refreshes so multiple tabs also share one cached result.
        with self._auth_status_lock:
            token = self.store.token().get("access_token")
            if not token:
                self._auth_status_cache = None
                return {"authorized": False}
            cached = self._auth_status_cache
            if cached and cached[0] == token and time.monotonic() < cached[1]:
                return cached[2]
            try:
                me = self.hh.me(token)
                resumes = self.hh.resumes(token).get("items", [])
                result = {"authorized": True, "user": me, "resumes": [{"id": r["id"], "title": r.get("title", "Без названия"), "status": r.get("status", {}).get("name", "")} for r in resumes]}
            except Exception as exc:
                result = {"authorized": False, "error": str(exc)}
            self._auth_status_cache = (token, time.monotonic() + 60, result)
            return result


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
                vacancies = self.app.store.vacancies()
                for row in vacancies:
                    pending = self.app.store.get_json(f"pending_manual_captcha:{row['id']}", {})
                    if not isinstance(pending, dict):
                        pending = {}
                    has_manual_intent = pending.get("intent") == "apply" or isinstance(pending.get("vacancy"), dict)
                    same_challenge = not pending.get("captcha_url") or pending["captcha_url"] == row.get("captcha_url")
                    row["captcha_retry_available"] = bool(
                        row.get("status") == "error"
                        and row.get("captcha_url")
                        and has_manual_intent
                        and pending.get("resume_id")
                        and same_challenge
                    )
                captcha_status = self.app.captcha_browser.status()
                captcha_status.pop("captcha", None)
                return self.json_response({"settings": self.app.store.settings().public(), "auth": self.app.auth_status(), "browser_auth": self.app.browser_auth.status(), "captcha_browser": captcha_status, "application_transport": self.app.worker.application_transport, "worker": self.app.worker.status(), "vacancies": vacancies, "events": self.app.store.events(), "metrics": self.app.store.metrics()})
            if parsed.path == "/api/captcha/browser/state":
                return self.json_response(self.app.captcha_browser.status())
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
            if path == "/api/history/clear":
                body = self.body()
                if body.get('confirm') is not True:
                    raise ValueError("Подтвердите очистку истории поиска.")
                return self.json_response(self.app.clear_search_history())
            if path.startswith("/api/vacancies/"):
                parts = path.strip("/").split("/")
                if len(parts) != 4: raise ValueError("Неверный адрес действия")
                if parts[3] == "apply-web":
                    self.body()
                    if self.app.worker.status()["running"]:
                        raise ValueError("Остановите фоновый поиск перед отправкой через сайт.")
                    return self.json_response(self.app.captcha_browser.start_operation(
                        lambda control: self.app.worker.apply_web(parts[2], control)
                    ))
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
            if path == "/api/captcha/browser/start":
                body = self.body()
                vacancy_id = str(body.get("vacancy_id", ""))
                retry_vacancy_id = vacancy_id if body.get("retry_apply") else ""
                result = self.app.captcha_browser.start(
                    self.app.captcha_url(vacancy_id), retry_vacancy_id=retry_vacancy_id
                )
                return self.json_response(result)
            if path == "/api/captcha/browser/submit":
                body = self.body()
                self.app.captcha_browser.submit(str(body.get("answer", "")), revision=body.get("revision"))
                return self.json_response({"submitted": True})
            if path == "/api/captcha/browser/manual":
                self.body()
                return self.json_response(self.app.captcha_browser.use_manual_input())
            if path == "/api/captcha/browser/stop":
                self.app.captcha_browser.stop()
                return self.json_response({"stopped": True})
            if path == "/api/worker/start":
                if self.app.captcha_browser.status().get("running"):
                    raise ValueError("Сначала завершите текущую операцию в окне проверки HH.")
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
    finally: server.app.worker.stop(); server.app.captcha_browser.stop(); server.server_close()
