from __future__ import annotations

import asyncio
import base64
import threading
import time
import urllib.parse


class CaptchaBrowser:
    """Open an HH API challenge in the server's headless browser for a human to solve."""

    CAPTCHA_IMAGE = 'img[data-qa="account-captcha-picture"]'
    CAPTCHA_INPUT = 'input[data-qa="account-captcha-input"]'

    def __init__(self, store, on_solved=None):
        self.store = store
        self.on_solved = on_solved
        self.lock = threading.RLock()
        self.answer_event = threading.Event()
        self.closed = threading.Event()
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
            self._set(running=True, stage="starting", captcha="",
                      message="Открываю форму отклика HH…")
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
            self._set(running=True, stage="starting", captcha="", message="Открываю форму отклика HH…")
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
        """Expose the current page's image; submit only text supplied by the user."""
        field = page.locator(self.CAPTCHA_INPUT).first
        picture = page.locator(self.CAPTCHA_IMAGE + ', img[alt="captcha"]').first
        for attempt in range(5):
            if not field.is_visible():
                return
            try:
                picture.wait_for(state="visible", timeout=10000)
                page.wait_for_function("img => img.complete && img.naturalWidth > 0", arg=picture.element_handle(), timeout=10000)
            except Exception:
                renew = page.locator('[data-qa="captcha-renew-text"]').first
                if attempt == 0 and renew.is_visible():
                    renew.click()
                    continue
                raise RuntimeError("HH не загрузил картинку CAPTCHA. Отклик требует проверки.")
            raw = picture.screenshot()
            self._set(running=True, stage="captcha",
                      message="Нужно пройти CAPTCHA для отклика. Введите символы с картинки.",
                      captcha="data:image/png;base64," + base64.b64encode(raw).decode())
            answer = self._wait_answer(timeout=600)
            before_submit()
            field.fill(answer)
            field.press("Enter")
            page.wait_for_timeout(2000)
        if field.is_visible():
            raise RuntimeError("HH не принял CAPTCHA. Отклик требует проверки.")

    def start(self, url: str, retry_vacancy_id=""):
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

        if self.thread and self.thread.is_alive():
            raise ValueError("Проверка CAPTCHA уже открыта")
        self.closed.clear()
        self.answer_event.clear()
        self.answer = ""
        self.retry_vacancy_id = str(retry_vacancy_id or "")
        self._set(running=True, stage="starting", message="Открываю CAPTCHA в Chromium на сервере…", captcha="")
        self.thread = threading.Thread(target=self._thread, args=(url, self.retry_vacancy_id), daemon=True, name="hh-captcha-browser")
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

    def _thread(self, url, retry_vacancy_id):
        try:
            asyncio.run(self._run(url))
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
            self._set(running=False, stage="error", message=f"Не удалось открыть CAPTCHA: {exc.__class__.__name__}")

    @staticmethod
    def _cookie_for_hh(cookie):
        domain = str(cookie.get("domain", "")).lstrip(".").lower()
        return domain == "hh.ru" or domain.endswith(".hh.ru")

    @staticmethod
    async def _image_data(page):
        image = page.locator(CaptchaBrowser.CAPTCHA_IMAGE).first
        try:
            if await image.is_visible():
                raw = await image.screenshot()
                return "data:image/png;base64," + base64.b64encode(raw).decode()
        except Exception:
            pass
        raw = await page.screenshot(full_page=True)
        return "data:image/png;base64," + base64.b64encode(raw).decode()

    async def _run(self, url):
        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:
            raise RuntimeError("Playwright не установлен") from exc

        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True)
            try:
                context = await browser.new_context(**pw.devices["Galaxy A55"])
                cookies = self.store.get_json("browser_cookies", [])
                cookies = [cookie for cookie in cookies if self._cookie_for_hh(cookie)]
                if cookies:
                    await context.add_cookies(cookies)

                page = await context.new_page()
                navigation = []

                def record_response(response):
                    parsed = urllib.parse.urlsplit(response.url)
                    if (response.request.is_navigation_request() and response.request.frame == page.main_frame) or (
                        parsed.hostname in {"hh.ru", "www.hh.ru"} and parsed.path == "/account/captcha"
                    ):
                        navigation.append(f"{response.request.method} {parsed.hostname}{parsed.path}: HTTP {response.status}")
                        del navigation[:-8]

                page.on("response", record_response)

                def record_completion():
                    parsed = urllib.parse.urlsplit(page.url)
                    self.store.event(
                        f"Chromium завершил страницу CAPTCHA: {parsed.hostname}{parsed.path}. "
                        f"Ответы браузера: {'; '.join(navigation)}. Доступ к API проверяется следующим запросом."
                    )

                await page.goto(url, timeout=60000, wait_until="domcontentloaded")
                await page.wait_for_timeout(1800)
                if urllib.parse.urlsplit(page.url).path.rstrip("/") != "/account/captcha":
                    record_completion()
                    self.store.set_json("browser_cookies", await context.cookies())
                    self.store.set_json("captcha_api_cookies_enabled", True)
                    self._set(running=False, stage="done", message="HH уже завершил проверку CAPTCHA.", captcha="")
                    return
                captcha_image = page.locator(self.CAPTCHA_IMAGE).first
                captcha_input = page.locator(self.CAPTCHA_INPUT).first
                try:
                    supported = await captcha_image.is_visible() and await captcha_input.is_visible()
                except Exception:
                    supported = False

                screenshot = await self._image_data(page)
                if not supported:
                    self._set(
                        running=False,
                        stage="unsupported",
                        message="Chromium на сервере открыл страницу HH, но это не текстовая CAPTCHA входа. Используйте прямую ссылку из карточки.",
                        captcha=screenshot,
                    )
                    return

                for attempt in range(5):
                    self._set(
                        running=True,
                        stage="captcha",
                        message="Введите символы с картинки. Проверка открыта в Chromium на сервере.",
                        captcha=screenshot,
                    )
                    answer = await asyncio.to_thread(self._wait_answer)
                    await captcha_input.fill(answer)
                    await captcha_input.press("Enter")
                    await page.wait_for_timeout(1800)
                    path = urllib.parse.urlsplit(page.url).path.rstrip("/")
                    if path != "/account/captcha":
                        record_completion()
                        self.store.set_json("browser_cookies", await context.cookies())
                        self.store.set_json("captcha_api_cookies_enabled", True)
                        self._set(running=False, stage="done", message="HH завершил проверку CAPTCHA.", captcha="")
                        return
                    screenshot = await self._image_data(page)

                self._set(
                    running=False,
                    stage="error",
                    message="HH не принял ответ после нескольких попыток. Можно открыть прямую ссылку и пройти проверку в браузере Windows.",
                    captcha=screenshot,
                )
            finally:
                await browser.close()
