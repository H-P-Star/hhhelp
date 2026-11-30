from __future__ import annotations

import base64
import threading
import time
import traceback
import urllib.parse

from .captcha_solver import CaptchaSolver


class CaptchaBrowser:
    """Keep automatic recognition and manual CAPTCHA input in one HH session."""

    CAPTCHA_IMAGE = 'img[data-qa="account-captcha-picture"]'
    CAPTCHA_INPUT = 'input[data-qa="account-captcha-input"]'

    def __init__(self, store, on_solved=None):
        self.store = store
        self.on_solved = on_solved
        self.lock = threading.RLock()
        self.answer_event = threading.Event()
        self.closed = threading.Event()
        self.manual_only = threading.Event()
        self.answer = ""
        self.retry_vacancy_id = ""
        self.thread = None
        self.data = {
            "running": False,
            "stage": "idle",
            "message": "",
            "captcha": "",
            "revision": 0,
        }

    def status(self):
        with self.lock:
            return dict(self.data)

    def start_operation(self, operation):
        """Keep a web application and its human CAPTCHA in one browser session."""
        with self.lock:
            if self.thread and self.thread.is_alive():
                raise ValueError("В браузере уже выполняется операция. Откройте текущую проверку.")
            self.closed.clear()
            self.answer_event.clear()
            self.answer = ""
            self.manual_only.clear()
            self._set(running=True, stage="starting", captcha="",
                      solver="", llm_attempts=0, message="Открываю форму отклика HH…")
            def run():
                try:
                    message = operation(self)
                    self._set(running=False, stage="done", captcha="", message=message)
                except Exception as exc:
                    self._set(running=False, stage="error", captcha="", message=str(exc))
            self.thread = threading.Thread(target=run, daemon=True, name="hh-web-application")
            self.thread.start()
        return self.status()

    def run_inline(self, operation):
        """Let the worker own the same human-input channel while it sends."""
        previous = self.thread
        current = threading.current_thread()
        if previous and previous is not current and previous.is_alive():
            if self.status().get("running"):
                raise ValueError("Сначала завершите текущую проверку HH.")
            # A completed API challenge can still be returning from its
            # callback that started this worker. Let that callback finish.
            previous.join(timeout=5)
            if previous.is_alive():
                raise ValueError("Предыдущая проверка HH ещё завершается.")
        with self.lock:
            if self.thread is not previous or self.data.get("running"):
                raise ValueError("В браузере уже выполняется операция.")
            self.thread = current
            self.closed.clear()
            self.answer_event.clear()
            self.answer = ""
            self.manual_only.clear()
            self._set(running=True, stage="starting", captcha="", solver="", llm_attempts=0, message="Открываю форму отклика HH…")
        try:
            message = operation(self)
            self._set(running=False, stage="done", captcha="", message=message)
            return message
        except Exception as exc:
            self._set(running=False, stage="error", captcha="", message=str(exc))
            raise
        finally:
            with self.lock:
                if self.thread is current:
                    self.thread = None

    def human_captcha(self, page, before_submit):
        CaptchaSolver(self).solve(page, before_submit)

    def start(self, url: str, retry_vacancy_id="", automatic=True, initial_delay=0):
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme != "https" or parsed.hostname not in {"hh.ru", "www.hh.ru"} or parsed.path != "/account/captcha":
            raise ValueError("Ожидается ссылка CAPTCHA hh.ru")
        query = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        if not any(key == "state" and value for key, value in query):
            raise ValueError("В ссылке HH отсутствует идентификатор проверки")
        if not any(key == "backurl" for key, _ in query):
            query.append(("backurl", "https://hh.ru/"))
            parsed = parsed._replace(query=urllib.parse.urlencode(query))
            url = urllib.parse.urlunsplit(parsed)

        with self.lock:
            if self.thread and self.thread.is_alive():
                raise ValueError("Проверка CAPTCHA уже открыта")
            self.closed.clear()
            self.answer_event.clear()
            self.answer = ""
            self.manual_only.clear()
            if not automatic:
                self.manual_only.set()
            self.retry_vacancy_id = str(retry_vacancy_id or "")
            self._set(running=True, stage="starting", message="Открываю CAPTCHA в Chromium на сервере…", captcha="", solver="", llm_attempts=0)
            if initial_delay:
                self._set(stage="cooldown", message=f"HH повторно требует CAPTCHA. Автоматический повтор через {initial_delay} с.")
            self.thread = threading.Thread(target=self._thread, args=(url, self.retry_vacancy_id, initial_delay), daemon=True, name="hh-captcha-browser")
            self.thread.start()
        return self.status()

    def submit(self, value: str, revision=None):
        value = value.strip()
        if not value:
            raise ValueError("Введите текст с картинки")
        if len(value) > 64:
            raise ValueError("Ответ CAPTCHA слишком длинный")
        with self.lock:
            if not self.thread or not self.thread.is_alive() or self.data.get("stage") != "captcha":
                raise ValueError("Сейчас Chromium не ожидает ответ CAPTCHA")
            if revision is not None and revision != self.data["revision"]:
                raise ValueError("Картинка CAPTCHA обновилась. Введите ответ для текущей картинки.")
            self.answer = value
            self.data.update(stage="checking", message="Проверяю ответ в HH…")
            self.data["revision"] += 1
        self.answer_event.set()

    def stop(self):
        self.closed.set()
        self.answer_event.set()

    def use_manual_input(self):
        with self.lock:
            if self.data.get("stage") not in {"recognizing", "cooldown"} or not self.data.get("captcha"):
                raise ValueError("Сейчас нет распознаваемой CAPTCHA")
            self.manual_only.set()
            self._set(stage="captcha", solver="manual", message="Введите символы с картинки. Ответ LLM будет отброшен.")
        return self.status()

    def _set(self, **values):
        with self.lock:
            self.data.update(values)
            self.data["revision"] += 1

    def _wait_answer(self, timeout=300):
        end = time.monotonic() + timeout
        while time.monotonic() < end and not self.closed.is_set():
            with self.lock:
                if self.answer:
                    answer, self.answer = self.answer, ""
                    return answer
            self.answer_event.clear()
            self.answer_event.wait(min(1, max(0, end - time.monotonic())))
        if self.closed.is_set():
            raise InterruptedError("Проверка CAPTCHA закрыта")
        raise TimeoutError("Истекло время ожидания ответа CAPTCHA")

    def _thread(self, url, retry_vacancy_id, initial_delay=0):
        try:
            for _ in range(initial_delay):
                if self.closed.wait(1) or not self.store.get_json("worker_enabled", False):
                    raise InterruptedError("Поиск остановлен")
            self._run(url)
            if self.status().get("stage") == "done" and self.on_solved:
                if retry_vacancy_id:
                    self._set(running=True, stage="retrying", message="CAPTCHA пройдена. Повторяю отклик выбранной вакансии…")
                try:
                    message = self.on_solved(retry_vacancy_id)
                    if message:
                        self._set(running=False, message=message)
                except Exception:
                    self._set(running=False, message="Проверка завершена, но сервис не смог повторить действие. Посмотрите ошибку в карточке вакансии.")
        except InterruptedError:
            self._set(running=False, stage="closed", message="Проверка CAPTCHA закрыта")
        except Exception as exc:
            frames = traceback.extract_tb(exc.__traceback__)
            local = [f"{frame.name}:{frame.lineno}" for frame in frames if '/hh_assistant/' in frame.filename]
            self.store.event(f"Ошибка браузера CAPTCHA ({type(exc).__name__}): {' → '.join(local)}.", "warning")
            self._set(running=False, stage="error", message=f"Не удалось открыть CAPTCHA: {exc.__class__.__name__}")

    @staticmethod
    def _cookie_for_hh(cookie):
        domain = str(cookie.get("domain", "")).lstrip(".").lower()
        return domain == "hh.ru" or domain.endswith(".hh.ru")

    @staticmethod
    def _image_data(page):
        image = page.locator(CaptchaSolver.IMAGE).first
        raw = image.screenshot() if image.is_visible() else page.screenshot(full_page=True)
        return "data:image/png;base64," + base64.b64encode(raw).decode()

    def _run(self, url):
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = None
            navigation = []
            try:
                context = browser.new_context(**pw.devices["Galaxy A55"])
                cookies = [c for c in self.store.get_json("browser_cookies", []) if self._cookie_for_hh(c)]
                if cookies:
                    context.add_cookies(cookies)
                page = context.new_page()

                def record_response(response):
                    parsed = urllib.parse.urlsplit(response.url)
                    if (response.request.is_navigation_request() and response.request.frame == page.main_frame) or (
                        parsed.hostname in {"hh.ru", "www.hh.ru"} and parsed.path == "/account/captcha"
                    ):
                        navigation.append(f"{response.request.method} {parsed.hostname}{parsed.path}: HTTP {response.status}")
                        del navigation[:-8]

                page.on("response", record_response)
                page.goto(url, timeout=60000, wait_until="commit")
                page.wait_for_timeout(1800)
                if urllib.parse.urlsplit(page.url).path.rstrip("/") == "/account/captcha":
                    picture = page.locator(CaptchaSolver.IMAGE).first
                    field = page.locator(self.CAPTCHA_INPUT).first
                    try:
                        field.wait_for(state="visible", timeout=10000)
                        picture.wait_for(state="visible", timeout=10000)
                    except Exception:
                        pass
                    if not picture.is_visible() or not field.is_visible():
                        self._set(running=False, stage="unsupported", captcha=self._image_data(page),
                                  message="Это не текстовая CAPTCHA. Пройдите интерактивную проверку на сайте HH.")
                        return
                    solver = CaptchaSolver(self)
                    solver.solve(page, solver.check_open)
                    # The destination can keep analytics/images loading long
                    # after HH accepted the answer. Only require navigation.
                    page.wait_for_url(lambda value: urllib.parse.urlsplit(value).path.rstrip("/") != "/account/captcha",
                                      wait_until="commit", timeout=10000)
                parsed = urllib.parse.urlsplit(page.url)
                self.store.event(
                    f"Chromium завершил страницу CAPTCHA: {parsed.hostname}{parsed.path}. "
                    f"Ответы браузера: {'; '.join(navigation)}. Доступ к API проверяется следующим запросом."
                )
                self.store.set_json("browser_cookies", context.cookies())
                self.store.set_json("captcha_api_cookies_enabled", True)
                self._set(running=False, stage="done", message="HH завершил проверку CAPTCHA.", captcha="")
            except Exception:
                if page is not None:
                    parsed = urllib.parse.urlsplit(page.url)
                    self.store.event(
                        f"Завершение CAPTCHA не подтверждено: {parsed.hostname}{parsed.path}. "
                        f"Ответы браузера: {'; '.join(navigation)}.", "warning"
                    )
                raise
            finally:
                browser.close()
