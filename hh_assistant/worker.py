from __future__ import annotations

import threading
import time
import os

from .clients import ApiError, HHClient, LMStudioClient


class Worker:
    def __init__(self, store, hh: HHClient):
        self.store, self.hh = store, hh
        self.stop_event = threading.Event()
        self.thread = None
        self.state = {"running": False, "phase": "idle", "processed": 0, "applied": 0, "last_error": ""}

    def start(self):
        if self.thread and self.thread.is_alive(): return False
        if not self.store.token().get("access_token"):
            raise RuntimeError("Сначала авторизуйтесь в HH")
        if not self.store.settings().resume_id:
            raise RuntimeError("Выберите резюме и сохраните настройки")
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._loop, daemon=True, name="hh-worker")
        self.thread.start()
        return True

    def stop(self):
        self.stop_event.set()
        self.state["phase"] = "stopping"

    def status(self):
        return {**self.state, "running": bool(self.thread and self.thread.is_alive())}

    def _loop(self):
        self.state.update(running=True, phase="starting", last_error="")
        try:
            while not self.stop_event.is_set():
                self.run_once()
                settings = self.store.settings()
                self.state["phase"] = "waiting"
                self.stop_event.wait(settings.interval_seconds)
        except Exception as exc:
            self.state["last_error"] = str(exc)
            self.store.event(f"Цикл остановлен: {exc}", "error")
        finally:
            self.state.update(running=False, phase="idle")

    def run_once(self):
        settings, token_data = self.store.settings(), self.store.token()
        if token_data.get("expires_in") and token_data.get("obtained_at") and time.time() >= token_data["obtained_at"] + token_data["expires_in"] - 120:
            if token_data.get("auth_kind") == "android":
                from .browser_auth import ANDROID_CLIENT_ID, ANDROID_CLIENT_SECRET
                client_id, client_secret = ANDROID_CLIENT_ID, ANDROID_CLIENT_SECRET
            else:
                client_id, client_secret = os.environ.get("HH_CLIENT_ID", ""), os.environ.get("HH_CLIENT_SECRET", "")
            refreshed = self.hh.refresh(client_id, client_secret, token_data.get("refresh_token", ""))
            refreshed["auth_kind"] = token_data.get("auth_kind", "oauth")
            refreshed["obtained_at"] = time.time(); self.store.save_token(refreshed); token_data = refreshed
        token = token_data.get("access_token")
        if not token: raise RuntimeError("Сначала авторизуйтесь в HH")
        if not settings.resume_id: raise RuntimeError("Выберите резюме в настройках")
        self.state["phase"] = "searching"
        resume = self.hh.get(f"/resumes/{settings.resume_id}", token)
        me = self.hh.me(token)
        lm = LMStudioClient(settings.lm_url, settings.lm_model)
        for page in range(settings.pages):
            if self.stop_event.is_set(): break
            found = self.hh.search(token, settings, page)
            for item in found.get("items", []):
                if self.stop_event.is_set(): break
                if "got_response" in item.get("relations", []): continue
                vid = str(item["id"])
                row = {"id": vid, "name": item.get("name", ""), "employer": item.get("employer", {}).get("name", ""), "url": item.get("alternate_url", "")}
                try:
                    self.state["phase"] = f"analysis:{vid}"
                    vacancy = self.hh.vacancy(token, vid)
                    analysis = lm.analyze(resume, vacancy, settings.cover_letter_template, settings.letter_creativity, me.get("first_name", ""))
                    letter = analysis.get("cover_letter", "").strip()
                    if not letter:
                        letter = settings.cover_letter_template.format(vacancy_name=vacancy.get("name", ""), generated_body=analysis.get("cover_letter_body", ""), candidate_name=me.get("first_name", ""))
                    row = {"id": vid, "name": vacancy.get("name", ""), "employer": vacancy.get("employer", {}).get("name", ""), "url": vacancy.get("alternate_url", f"https://hh.ru/vacancy/{vid}"), "score": analysis["score"], "verdict": analysis.get("verdict", ""), "strengths": analysis.get("strengths", []), "gaps": analysis.get("gaps", []), "letter": letter, "published_at": vacancy.get("published_at", "")}
                    if analysis["score"] < settings.match_threshold:
                        row["status"] = "below_threshold"
                    elif settings.dry_run or not settings.auto_apply:
                        row["status"] = "ready"
                    else:
                        self.state["phase"] = f"applying:{vid}"
                        message = letter if settings.require_cover_letter and vacancy.get("response_letter_required", False) else ""
                        self.hh.apply_verified(token, settings.resume_id, vid, message)
                        row["status"] = "applied"
                        self.state["applied"] += 1
                    self.store.upsert_vacancy(row)
                except ApiError as exc:
                    errors = exc.payload.get("errors", []) if isinstance(exc.payload, dict) else []
                    test_required = any(e.get("value") == "test_required" for e in errors)
                    self.store.upsert_vacancy({**row, "status": "manual_test" if test_required else "error", "error": "Нужно пройти тест на hh.ru" if test_required else str(exc)})
                except Exception as exc:
                    self.store.upsert_vacancy({**row, "status": "error", "error": str(exc)})
                self.state["processed"] += 1
                time.sleep(1.2)
        self.store.event("Цикл поиска завершён")
