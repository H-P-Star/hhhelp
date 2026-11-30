from __future__ import annotations

import os
import json
import hashlib
import threading
import time
import urllib.error
from datetime import datetime, timezone

from .clients import ApiError, HHClient, LMStudioClient
from .test_solver import HHTestSolver, TestSolverError


class HHChallengeRequired(RuntimeError):
    """Stop the current search cycle when HH requires an interactive CAPTCHA."""


class Worker:
    def __init__(self, store, hh: HHClient):
        self.store, self.hh = store, hh
        self.stop_event = threading.Event()
        self.thread = None
        self.web_control = None
        self.on_captcha = None
        self.application_transport = os.environ.get("HH_APPLICATION_TRANSPORT", "api")
        self.action_lock = threading.RLock()
        self.lifecycle_lock = threading.Lock()
        self.state = {"running": False, "phase": "idle", "processed": 0, "applied": 0, "last_error": "", "next_page": 0, "found": 0, "pages_available": 0,
                      "cycle_new": 0, "cycle_existing": 0, "cycle_responded": 0, "cycle_filtered": 0,
                      "empty_cycles": 0, "search_warning": "", "retry_in": 0, "sources": {}, "source_errors": [],
                      "captcha_url": store.get_json("captcha_url", "")}

    def start(self):
        with self.lifecycle_lock:
            if self.thread and self.thread.is_alive(): return False
            if not self.store.token().get("access_token"):
                raise ValueError("Сначала авторизуйтесь в HH")
            if not self.store.settings().resume_id:
                raise ValueError("Выберите резюме и сохраните настройки")
            if self.state.get("captcha_url") and not self.store.get_json("pending_worker_captcha", {}):
                # Older installations saved the challenge but not its action.
                row = next((row for row in self.store.vacancies()
                            if row["status"] == "error" and row.get("captcha_url") == self.state["captcha_url"]), None)
                if row:
                    self.store.set_json("pending_worker_captcha", {
                        "vacancy_id": row["id"], "resume_id": self.store.settings().resume_id,
                        "captcha_url": row["captcha_url"], "vacancy": None,
                    })
            self.stop_event.clear()
            self.clear_captcha_state()
            self.thread = threading.Thread(target=self._loop, daemon=True, name="hh-worker")
            self.thread.start()
            return True

    def stop(self):
        self.stop_event.set()
        self.state["phase"] = "stopping"
        if self.web_control is not None and self.web_control.thread is self.thread:
            self.web_control.stop()

    def status(self):
        return {**self.state, "running": bool(self.thread and self.thread.is_alive())}

    @staticmethod
    def retryable(exc):
        return isinstance(exc, (urllib.error.URLError, TimeoutError, ConnectionError)) or isinstance(exc, ApiError) and (exc.status == 429 or exc.status >= 500)

    def _loop(self):
        self.state.update(running=True, phase="starting", last_error="")
        failures = 0
        try:
            while not self.stop_event.is_set():
                try:
                    self.run_once()
                    failures = 0
                    self.state.update(phase="waiting", last_error="", retry_in=0)
                    self.stop_event.wait(self.store.settings().interval_seconds)
                except Exception as exc:
                    if not self.retryable(exc): raise
                    failures += 1
                    delay = min(900, 15 * 2 ** min(failures - 1, 6))
                    self.state.update(phase="recovering", last_error=str(exc), retry_in=delay)
                    self.store.event(f"Временный сбой: {exc}. Повтор через {delay} с", "warning")
                    self.stop_event.wait(delay)
        except HHChallengeRequired as exc:
            self.state["last_error"] = str(exc)
            self.store.event(str(exc), "warning")
        except Exception as exc:
            self.state["last_error"] = str(exc)
            captcha_url = HHClient.captcha_url(exc)
            if captcha_url:
                self.set_captcha_url(captcha_url)
                self.state["last_error"] = HHClient.error_message(exc)
                self.store.event(self.state["last_error"], "warning")
            else:
                self.store.event(f"Цикл остановлен: {exc}", "error")
        finally:
            self.state.update(running=False, phase="idle", retry_in=0)
            if (self.on_captcha and self.state.get("captcha_url") and not self.stop_event.is_set()
                    and self.store.settings().auto_solve_captcha):
                try:
                    self.on_captcha()
                except Exception as exc:
                    self.store.event(f"Автоматическое открытие CAPTCHA не выполнено: {type(exc).__name__}", "warning")

    def token(self):
        data = self.store.token()
        if data.get("expires_in") and data.get("obtained_at") and time.time() >= data["obtained_at"] + data["expires_in"] - 120:
            if data.get("auth_kind") == "android":
                from .browser_auth import ANDROID_CLIENT_ID, ANDROID_CLIENT_SECRET
                client_id, secret = ANDROID_CLIENT_ID, ANDROID_CLIENT_SECRET
            else:
                client_id, secret = os.environ.get("HH_CLIENT_ID", ""), os.environ.get("HH_CLIENT_SECRET", "")
            refreshed = self.hh.refresh(client_id, secret, data.get("refresh_token", ""))
            data = {**data, **refreshed, "obtained_at": time.time()}
            self.store.save_token(data)
        if not data.get("access_token"): raise ValueError("Сначала авторизуйтесь в HH")
        return data["access_token"]

    def clear_captcha_state(self):
        self.state.update(captcha_url="", last_error="")
        self.store.set_json("captcha_url", "")

    def set_captcha_url(self, url):
        self.state["captcha_url"] = url
        self.store.set_json("captcha_url", url)

    def clear_vacancy_captcha(self, row):
        if row.get("captcha_url") and row["captcha_url"] == self.state.get("captcha_url"):
            self.clear_captcha_state()

    def action(self, vacancy_id, action, body):
        # A user must not edit a letter or send while this worker processes it.
        if not self.action_lock.acquire(blocking=False):
            raise ValueError("Сейчас обрабатывается вакансия. Повторите действие через несколько секунд.")
        row = None
        try:
            row = self.store.vacancy(vacancy_id)
            if not row: raise ValueError("Вакансия не найдена")
            if action == "favorite":
                self.store.upsert_vacancy({**row, "favorite": int(bool(body.get("favorite")))})
            elif action == "outcome":
                outcome = str(body.get("outcome", ""))
                self.store.set_outcome(vacancy_id, outcome, str(body.get("notes", row.get("notes", "")))[:10000])
                if outcome:
                    self.store.set_json(f"pending_manual_captcha:{vacancy_id}", {})
                    if row.get("captcha_url") and row["captcha_url"] == self.state.get("captcha_url"):
                        self.clear_captcha_state()
            elif action == "verify":
                if row["status"] != "needs_review": raise ValueError("Проверка не требуется")
                vacancy = self.hh.vacancy(self.token(), vacancy_id)
                if "got_response" in vacancy.get("relations", []):
                    self.mark_applied(row)
                else:
                    raise ValueError("HH пока не подтверждает отклик. Проверьте его на сайте; автоматическая повторная отправка заблокирована.")
            else:
                if row["status"] in {"applied", "applying", "needs_review", "archived"}:
                    raise ValueError("Изменение отправленного или непроверенного отклика недоступно")
                if action == "letter":
                    letter = body.get("letter")
                    if not isinstance(letter, str) or len(letter) > 20000: raise ValueError("Письмо должно быть текстом до 20000 символов")
                    self.store.upsert_vacancy({**row, "letter": letter})
                elif action == "skip":
                    self.store.set_json(f"pending_manual_captcha:{vacancy_id}", {})
                    self.store.upsert_vacancy({**row, "status": "skipped"})
                elif action == "restore":
                    self.store.set_json(f"pending_manual_captcha:{vacancy_id}", {})
                    self.store.upsert_vacancy({**row, "status": "new", "error": "", "captcha_url": ""})
                elif action == "reanalyze":
                    self.store.set_json(f"pending_manual_captcha:{vacancy_id}", {})
                    self.store.upsert_vacancy({**row, "status": "new", "analysis_resume_id": "", "error": "", "captcha_url": ""})
                elif action == "apply":
                    settings = self.store.settings()
                    if settings.dry_run: raise ValueError("Выключите тестовый режим перед отправкой")
                    if not settings.resume_id: raise ValueError("Выберите резюме")
                    if row["analysis_resume_id"] != settings.resume_id: raise ValueError("Сначала переоцените вакансию с выбранным резюме: запустите поиск")
                    if row["status"] == "skipped": raise ValueError("Сначала верните вакансию в очередь")
                    token = self.token()
                    pending_key = f"pending_manual_captcha:{vacancy_id}"
                    self.store.set_json(pending_key, {"intent": "apply", "resume_id": settings.resume_id})
                    try:
                        vacancy = self.hh.vacancy(token, vacancy_id)
                        self.clear_vacancy_captcha(row)
                        self.send(row, vacancy, token, settings, automatic=False)
                    except Exception as exc:
                        if not (isinstance(exc, ApiError) and HHClient.captcha_url(exc)):
                            self.store.set_json(pending_key, {})
                        raise
                else:
                    raise ValueError("Неизвестное действие")
            return self.store.vacancy(vacancy_id)
        except ApiError as exc:
            if row:
                # Keep ambiguous sends locked until HH confirms their outcome.
                status = row["status"] if row["status"] in {"applying", "needs_review", "applied"} else "error"
                captcha_url = HHClient.captcha_url(exc)
                self.store.upsert_vacancy({**row, "status": status, "error": HHClient.error_message(exc), "captcha_url": captcha_url})
                pending_key = f"pending_manual_captcha:{row['id']}"
                pending = self.store.get_json(pending_key, {})
                if not isinstance(pending, dict):
                    pending = {}
                if action == "apply" and captcha_url:
                    self.set_captcha_url(captcha_url)
                if action == "apply" and captcha_url and pending.get("intent") == "apply":
                    pending["captcha_url"] = captcha_url
                    self.store.set_json(pending_key, pending)
                elif action == "apply" and not captcha_url and pending.get("intent") == "apply":
                    self.store.set_json(pending_key, {})
            raise
        finally:
            self.action_lock.release()

    def retry_captcha_apply(self, vacancy_id):
        if not self.action_lock.acquire(blocking=False):
            raise ValueError("Сейчас обрабатывается вакансия. Повторите действие через несколько секунд.")
        try:
            key = f"pending_manual_captcha:{vacancy_id}"
            pending = self.store.get_json(key, {})
            if not pending.get("vacancy"):
                return self.action(str(vacancy_id), "apply", {})
            row = self.store.vacancy(str(vacancy_id))
            if not row:
                raise ValueError("Вакансия не найдена")
            if row["status"] != "error" or not row.get("captcha_url"):
                self.store.set_json(key, {})
                raise ValueError("У вакансии больше нет ожидающей CAPTCHA")
            if pending.get("captcha_url") and pending["captcha_url"] != row["captcha_url"]:
                self.store.set_json(key, {})
                raise ValueError("Ссылка CAPTCHA изменилась. Запустите проверку из карточки вакансии ещё раз.")
            settings = self.store.settings()
            if pending.get("resume_id") != settings.resume_id or row.get("analysis_resume_id") != settings.resume_id:
                self.store.set_json(key, {})
                raise ValueError("Резюме изменилось после запроса. Переоцените вакансию перед повторной отправкой.")
            self.send(
                row,
                pending["vacancy"],
                self.token(),
                settings,
                automatic=False,
            )
            return self.store.vacancy(str(vacancy_id))
        finally:
            self.action_lock.release()

    def mark_applied(self, row):
        self.clear_vacancy_captcha(row)
        pending = self.store.get_json("pending_worker_captcha", {})
        if pending.get("vacancy_id") == row["id"]:
            if pending.get("captcha_url") == self.state.get("captcha_url"):
                self.clear_captcha_state()
            self.store.set_json("pending_worker_captcha", {})
        self.store.set_json(f"pending_manual_captcha:{row['id']}", {})
        self.store.upsert_vacancy({**row, "status": "applied", "error": "", "captcha_url": "", "outcome": row.get("outcome") or "applied", "applied_at": row.get("applied_at") or datetime.now(timezone.utc).isoformat()})
        self.state["applied"] += 1
        self.store.event(f"Отклик подтверждён: {row['name']}")

    def apply_web(self, vacancy_id, control, automatic=False):
        from .web_apply import WebApplication

        if not self.action_lock.acquire(blocking=False):
            raise ValueError("Сейчас обрабатывается другая вакансия. Повторите позже.")
        attempt = None
        row = None
        try:
            row = self.store.vacancy(str(vacancy_id))
            settings = self.store.settings()
            if not row or row["status"] not in {"ready", "error", "below_threshold"}:
                raise ValueError("Отклик недоступен: вакансия уже отправлена или требует проверки.")
            if settings.dry_run or not settings.resume_id or row.get("analysis_resume_id") != settings.resume_id:
                raise ValueError("Выберите оценённое резюме и выключите тестовый режим.")
            # The site's one-click action can choose a resume itself. Restrict
            # this path to the unambiguous single-resume case.
            resumes = self.hh.resumes(self.token()).get("items", [])
            if len(resumes) != 1 or resumes[0]["id"] != settings.resume_id:
                raise ValueError("Для отправки через сайт нужно одно доступное резюме, совпадающее с выбранным.")

            def before_send():
                nonlocal attempt
                current = self.store.settings()
                if control.closed.is_set() or current.dry_run or current.resume_id != settings.resume_id:
                    raise InterruptedError("Отправка остановлена: окно закрыто или настройки изменились.")
                if automatic and (self.stop_event.is_set() or not current.auto_apply or row["score"] < current.match_threshold):
                    raise InterruptedError("Автоматическая отправка остановлена или настройки изменились.")
                if attempt is None:
                    attempt = self.store.reserve_application(row["id"], current.daily_apply_limit)
                    self.store.upsert_vacancy({**row, "status": "applying", "application_resume_id": settings.resume_id})

            cookies = WebApplication(self.store.get_json("browser_cookies", []), control).apply(
                row["id"], row.get("letter", ""), settings.require_cover_letter, before_send
            )
            self.store.set_json("browser_cookies", cookies)
            self.mark_applied({**row, "application_resume_id": settings.resume_id})
            if attempt is not None:
                self.store.finish_attempt(attempt, "sent")
            return "HH подтвердил отправку отклика."
        except Exception as exc:
            if automatic and control.closed.is_set():
                self.store.set_json("worker_enabled", False)
                self.stop()
            if attempt is not None:
                self.store.finish_attempt(attempt, "unknown")
                self.store.upsert_vacancy({**row, "status": "needs_review", "error": str(exc), "captcha_url": ""})
                self.store.event(f"Отклик через сайт {row['id']} требует проверки: {exc}", "warning")
            raise
        finally:
            self.action_lock.release()

    def send(self, row, vacancy, token, settings, automatic=True, resume=None, lm=None):
        if vacancy.get("archived"):
            self.store.upsert_vacancy({**row, "status": "archived", "error": "Вакансия в архиве HH — отклик недоступен", "captcha_url": ""})
            return
        if self.application_transport == "browser" and self.web_control is not None and not vacancy.get("has_test"):
            from .web_apply import WebSessionRequired
            try:
                self.web_control.run_inline(lambda control: self.apply_web(row["id"], control, automatic=automatic))
                return
            except WebSessionRequired:
                current = self.store.vacancy(row['id'])
                if not current or current['status'] in {'applied', 'applying', 'needs_review'}:
                    raise
                self.store.event('Браузер HH не авторизован. Продолжаю отклик через авторизованный API.', 'warning')
                if set(vacancy).issubset({'id'}):
                    vacancy = self.hh.vacancy(token, row['id'])
        def check():
            if automatic and self.stop_event.is_set(): raise InterruptedError("Отправка отменена")
            current = self.store.settings()
            if current.dry_run or (automatic and (not current.auto_apply or row["score"] < current.match_threshold)) or current.resume_id != settings.resume_id:
                raise InterruptedError("Настройки отправки изменились")
        try:
            check()
            attempt = self.store.reserve_application(row["id"], self.store.settings().daily_apply_limit)
        except (ValueError, InterruptedError) as exc:
            if not automatic: raise ValueError(str(exc)) from exc
            self.state["last_error"] = str(exc)
            return
        row = {**row, "application_resume_id": settings.resume_id}
        self.store.upsert_vacancy({**row, "status": "applying", "error": "", "captcha_url": ""})
        try:
            message = row["letter"] if (not settings.require_cover_letter or vacancy.get("response_letter_required")) else ""
            if vacancy.get("has_test") and settings.auto_solve_tests:
                lm = lm or LMStudioClient(settings.lm_url, settings.lm_model)
                resume = resume or self.hh.get(f"/resumes/{settings.resume_id}", token)
                HHTestSolver(self.store.get_json("browser_cookies", []), lm).solve_and_apply(vacancy, resume, settings.resume_id, message, before_send=check)
            else:
                check()
                self.hh.apply_verified(token, settings.resume_id, row["id"], message, before_send=check)
            self.mark_applied(row)
            self.store.finish_attempt(attempt, "sent")
        except InterruptedError:
            self.store.finish_attempt(attempt, "cancelled")
            self.store.set_json(f"pending_manual_captcha:{row['id']}", {})
            self.store.upsert_vacancy({**row, "status": "ready", "error": "Отправка отменена"})
        except Exception as exc:
            test_required = isinstance(exc, TestSolverError) or isinstance(exc, ApiError) and any(e.get("value") == "test_required" for e in (exc.payload or {}).get("errors", []))
            definite = test_required or isinstance(exc, ApiError) and 400 <= exc.status < 500
            status = "manual_test" if test_required else "error" if definite else "needs_review"
            self.store.finish_attempt(attempt, "failed" if definite else "unknown")
            message = HHClient.error_message(exc)
            captcha_url = HHClient.captcha_url(exc)
            self.store.upsert_vacancy({**row, "status": status, "error": message, "captcha_url": captcha_url})
            self.store.event(f"Отправка {row['id']}: {message}", "warning" if captcha_url else "error")
            if captcha_url and not automatic:
                self.store.set_json(f"pending_manual_captcha:{row['id']}", {
                    "vacancy": vacancy,
                    "resume_id": settings.resume_id,
                    "intent": "apply",
                    "captcha_url": captcha_url,
                })
            elif not captcha_url:
                self.store.set_json(f"pending_manual_captcha:{row['id']}", {})
            if automatic and captcha_url:
                raise

    @staticmethod
    def needs_processing(row, settings):
        if not row or row["status"] in {"new", "error"}: return True
        if row["status"] not in {"ready", "below_threshold"}: return False
        analysis_resume = row.get("analysis_resume_id")
        if analysis_resume and analysis_resume != settings.resume_id: return True
        score = row.get("score")
        if score is None: return True
        # Legacy rejected results have no resume attribution. Do not reanalyze
        # that entire historical backlog unless explicitly requested/promoted.
        target = "ready" if score >= settings.match_threshold else "below_threshold"
        if row["status"] != target: return True
        if target == "below_threshold": return False
        if not analysis_resume: return True
        return settings.auto_apply and not settings.dry_run

    @staticmethod
    def search_signature(settings):
        keys = ("search_text", "search_field", "search_mode", "resume_id", "area", "salary", "currency", "experience",
                "schedule", "remote_only", "employment", "per_page", "accredited_it_mode")
        raw = {key: getattr(settings, key) for key in keys}
        return hashlib.sha256(json.dumps(raw, sort_keys=True).encode()).hexdigest()

    def process(self, item, settings, token, resume, lm, candidate_name, source="keywords", vacancy=None):
        vid = str(item["id"])
        with self.action_lock:
            row = self.store.vacancy(vid)
            if not self.needs_processing(row, settings): return
            row = row or {"id": vid, "name": item.get("name", ""), "url": item.get("alternate_url", ""), "search_query": settings.search_text if source == "keywords" else "Подбор HH по резюме", "search_source": source}
            try:
                if row.get("analysis_resume_id") != settings.resume_id or row.get("score") is None:
                    self.state["phase"] = f"analysis:{vid}"
                    vacancy = vacancy or self.hh.vacancy(token, vid)
                    if vacancy.get("archived"):
                        self.store.upsert_vacancy({**row, "status": "archived", "error": "Вакансия в архиве HH — отклик недоступен", "captcha_url": ""})
                        return
                    if resume is None:
                        resume = self.hh.get(f"/resumes/{settings.resume_id}", token)
                    if candidate_name is None:
                        candidate_name = self.hh.me(token).get("first_name", "")
                    analysis = lm.analyze(resume, vacancy, settings.cover_letter_template, settings.letter_creativity, candidate_name)
                    letter = analysis.get("cover_letter", "").strip() or settings.cover_letter_template.format(vacancy_name=vacancy.get("name", ""), generated_body=analysis.get("cover_letter_body", ""), candidate_name=candidate_name)
                    formats = {x.get("id", "").upper() for x in (vacancy.get("work_format") or [])}
                    row.update(name=vacancy.get("name", ""), employer=vacancy.get("employer", {}).get("name", ""), url=vacancy.get("alternate_url", f"https://hh.ru/vacancy/{vid}"), score=analysis["score"], verdict=analysis.get("verdict", ""), strengths=analysis.get("strengths", []), gaps=analysis.get("gaps", []), requirements=analysis.get("requirements", []), letter=letter, analysis_resume_id=settings.resume_id, published_at=vacancy.get("published_at", ""), accredited_it=int(vacancy.get("employer", {}).get("accredited_it_employer", False)), remote=int("REMOTE" in formats or (vacancy.get("schedule") or {}).get("id") == "remote"))
                previous = self.store.vacancy(vid)
                row.update(status="below_threshold" if row["score"] < settings.match_threshold else "ready", error="", captcha_url="")
                if previous != row:
                    self.store.upsert_vacancy(row)
                if row["status"] == "ready" and not settings.dry_run and settings.auto_apply and not self.stop_event.is_set():
                    self.state["phase"] = f"applying:{vid}"
                    if vacancy is None and self.application_transport == "browser":
                        # The visible HH form checks availability itself. Do
                        # not require another API challenge for an analyzed row.
                        vacancy = {"id": vid}
                    vacancy = vacancy or self.hh.vacancy(token, vid)
                    self.send(row, vacancy, token, settings, resume=resume, lm=lm)
            except Exception as exc:
                message = HHClient.error_message(exc)
                captcha_url = HHClient.captcha_url(exc)
                current = self.store.vacancy(vid)
                if current and current["status"] in {"needs_review", "applied", "applying"}:
                    # A failed confirmation must never unlock a web send.
                    self.state["last_error"] = message
                    return
                self.store.upsert_vacancy({**row, "status": "error", "error": message, "captcha_url": captcha_url})
                if captcha_url:
                    self.set_captcha_url(captcha_url)
                    # Resume this vacancy before searching again. A CAPTCHA on
                    # POST must not be followed by another protected GET first.
                    self.store.set_json("pending_worker_captcha", {
                        "vacancy_id": vid, "resume_id": settings.resume_id,
                        "captcha_url": captcha_url, "vacancy": vacancy,
                    })
                    raise HHChallengeRequired("HH запросил CAPTCHA. Пройдите проверку по ссылке в карточке вакансии, затем повторите действие или перезапустите поиск.") from exc
                if self.retryable(exc): raise
            self.state["processed"] += 1

    def run_once(self):
        settings = self.store.settings()
        if not settings.resume_id: raise ValueError("Выберите резюме в настройках")
        with self.action_lock: token = self.token()
        lm = LMStudioClient(settings.lm_url, settings.lm_model)
        pending = self.store.get_json("pending_worker_captcha", {})
        if isinstance(pending, dict) and pending.get("vacancy_id"):
            row = self.store.vacancy(str(pending["vacancy_id"]))
            if (row and row["status"] == "error" and row.get("captcha_url")
                    and row["captcha_url"] == pending.get("captcha_url")
                    and settings.resume_id == pending.get("resume_id")):
                if self.stop_event.is_set(): return
                self.state["phase"] = f"resuming:{row['id']}"
                self.process(row, settings, token, None, lm, None,
                             source=row.get("search_source", "keywords"),
                             vacancy=pending.get("vacancy"))
            self.store.set_json("pending_worker_captcha", {})
        if self.stop_event.is_set(): return
        resume = self.hh.get(f"/resumes/{settings.resume_id}", token)
        me = self.hh.me(token)
        seen = set()
        self.state["phase"] = "searching"
        cycle = {"new": 0, "existing": 0, "responded": 0, "filtered": 0}
        signature = self.search_signature(settings)
        same_search = self.store.get_json("search_signature") == signature
        sources = ["keywords", "resume"] if settings.search_mode == "combined" else [settings.search_mode]
        self.state.update(sources={}, source_errors=[], found=0, pages_available=0)
        for source in sources:
            if self.stop_event.is_set(): break
            cursor_key = "search_page_cursor" if source == "keywords" else "resume_page_cursor"
            start_page = int(self.store.get_json(cursor_key, 0)) if same_search else 0
            total_pages = max(1, start_page + settings.pages)
            next_page = start_page
            search = self.hh.search if source == "keywords" else self.hh.search_for_resume
            for offset in range(settings.pages):
                if self.stop_event.is_set(): break
                page = (start_page + offset) % total_pages
                try:
                    found = search(token, settings, page)
                except ApiError as exc:
                    captcha_url = HHClient.captcha_url(exc)
                    if captcha_url:
                        self.set_captcha_url(captcha_url)
                        raise HHChallengeRequired("HH запросил CAPTCHA. Пройдите проверку по ссылке в предупреждении, затем перезапустите поиск.") from exc
                    if settings.search_mode != "combined" or source != "resume": raise
                    warning = f"Подбор по резюме недоступен: {exc} (HTTP {exc.status}). Поиск по профессиям продолжает работать."
                    self.state["source_errors"].append(warning)
                    self.store.event(warning, "warning")
                    break
                total_pages = max(1, min(int(found.get("pages", 1)), max(1, 2000 // settings.per_page)))
                self.state["sources"][source] = {"found": int(found.get("found", 0)), "pages": total_pages}
                self.state.update(found=sum(s["found"] for s in self.state["sources"].values()),
                                  pages_available=sum(s["pages"] for s in self.state["sources"].values()))
                items = found.get("items", [])
                if settings.accredited_it_mode == "prefer":
                    items.sort(key=lambda item: not item.get("employer", {}).get("accredited_it_employer", False))
                for item in items:
                    if self.stop_event.is_set(): break
                    vid = str(item["id"])
                    if vid in seen: continue
                    seen.add(vid)
                    if "got_response" in item.get("relations", []):
                        cycle["responded"] += 1
                        continue
                    if settings.accredited_it_mode == "only" and not item.get("employer", {}).get("accredited_it_employer", False):
                        cycle["filtered"] += 1
                        continue
                    previous = self.store.vacancy(vid)
                    cycle["existing" if previous else "new"] += 1
                    self.process(item, settings, token, resume, lm, me.get("first_name", ""), source=source)
                    self.stop_event.wait(1.2)
                next_page = (page + 1) % total_pages
            self.store.set_json(cursor_key, next_page)
            if source == "keywords": self.state["next_page"] = next_page
        self.store.set_json("search_signature", signature)
        # Search first. A bounded queue cannot delay fresh results for hours.
        queued = 0
        for row in self.store.pending():
            if self.stop_event.is_set(): break
            if row["id"] in seen or not self.needs_processing(row, settings): continue
            self.process(row, settings, token, resume, lm, me.get("first_name", ""))
            queued += 1
            if queued >= settings.per_page * settings.pages: break
        self._record_cycle(cycle)
    def _record_cycle(self, cycle):
        self.state.update(cycle_new=cycle["new"], cycle_existing=cycle["existing"],
                          cycle_responded=cycle["responded"], cycle_filtered=cycle["filtered"])
        if cycle["new"]:
            if self.state["empty_cycles"] >= 3:
                self.store.event(f"Поиск снова нашёл новые вакансии: {cycle['new']}")
            self.state.update(empty_cycles=0, search_warning="")
        else:
            self.state["empty_cycles"] += 1
            if self.state["found"] == 0:
                warning = "HH не находит вакансий по текущим фильтрам"
            else:
                warning = (f"Новых вакансий нет: HH нашёл {self.state['found']}, "
                           f"ранее обработано {cycle['existing']}, с откликом {cycle['responded']}, "
                           f"отфильтровано {cycle['filtered']}")
            self.state["search_warning"] = warning
            if self.state["empty_cycles"] == 3:
                self.store.event(f"Пустая поисковая воронка: {warning}", "warning")
        self.store.event(
            f"Цикл завершён: найдено HH {self.state['found']}, новых {cycle['new']}, "
            f"ранее обработано {cycle['existing']}, с откликом {cycle['responded']}, "
            f"отфильтровано {cycle['filtered']}"
        )
