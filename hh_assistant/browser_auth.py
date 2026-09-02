from __future__ import annotations

import asyncio
import base64
import threading
import time
import urllib.parse


# Публичные ключи официального Android-клиента, используемые hh-applicant-tool.
ANDROID_CLIENT_ID = "HIOMIAS39CA9DICTA7JIO64LQKQJF5AGIK74G9ITJKLNEDAOH5FHS5G1JI7FOEGD"
ANDROID_CLIENT_SECRET = "V9M870DE342BGHFRUJ5FTCGCUA1482AN0DI8C5TFI9ULMA89H10N60NOP8I4JMVS"


class BrowserAuth:
    LOGIN = 'input[data-qa="login-input-username"]'
    CODE_BOX = 'div[data-qa="account-login-code-input"]'
    CODE = 'input[data-qa="magritte-pincode-input-field"]'
    CAPTCHA_IMAGE = 'img[data-qa="account-captcha-picture"]'
    CAPTCHA_INPUT = 'input[data-qa="account-captcha-input"]'

    def __init__(self, store, hh):
        self.store, self.hh = store, hh
        self.lock = threading.RLock()
        self.thread = None
        self.inputs: dict[str, str] = {}
        self.input_event = threading.Event()
        self.data = {"running": False, "stage": "idle", "message": "", "captcha": ""}

    def status(self):
        with self.lock: return dict(self.data)

    def start(self, username: str):
        username = username.strip()
        if not username: raise ValueError("Введите email или телефон")
        if self.thread and self.thread.is_alive(): raise ValueError("Авторизация уже выполняется")
        self.inputs.clear(); self.input_event.clear()
        self.data = {"running": True, "stage": "starting", "message": "Запускаю защищённый браузер…", "captcha": ""}
        self.thread = threading.Thread(target=self._thread, args=(username,), daemon=True, name="hh-browser-auth")
        self.thread.start()

    def reset(self):
        if self.thread and self.thread.is_alive(): raise ValueError("Авторизация ещё выполняется")
        self.inputs.clear(); self.input_event.clear()
        self.data = {"running": False, "stage": "idle", "message": "", "captcha": ""}

    def submit(self, kind: str, value: str):
        if kind not in {"code", "captcha"}: raise ValueError("Неизвестный тип ответа")
        if not value.strip(): raise ValueError("Поле не может быть пустым")
        with self.lock: self.inputs[kind] = value.strip()
        self.input_event.set()

    def _set(self, **values):
        with self.lock: self.data.update(values)

    def _wait_input(self, kind: str, timeout=300):
        end = time.time() + timeout
        while time.time() < end:
            with self.lock:
                if kind in self.inputs: return self.inputs.pop(kind)
            self.input_event.clear(); self.input_event.wait(min(1, end - time.time()))
        raise TimeoutError("Истекло время ожидания ввода")

    def _thread(self, username):
        try: asyncio.run(self._run(username))
        except Exception as exc:
            current = self.status()
            self._set(running=False, stage="error", message=str(exc) or exc.__class__.__name__, captcha=current.get("captcha", ""))

    async def _run(self, username):
        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:
            raise RuntimeError("Playwright не установлен") from exc
        code_future = None
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True)
            try:
                context = await browser.new_context(**pw.devices["Galaxy A55"])
                page = await context.new_page()
                loop = asyncio.get_running_loop(); code_future = loop.create_future()
                def intercept(request):
                    if request.url.startswith("hhandroid://") and not code_future.done():
                        code = urllib.parse.parse_qs(urllib.parse.urlsplit(request.url).query).get("code", [""])[0]
                        code_future.set_result(code)
                page.on("request", intercept)
                context.on("request", intercept)
                url = "https://hh.ru/oauth/authorize?" + urllib.parse.urlencode({"client_id": ANDROID_CLIENT_ID, "response_type": "code"})
                await page.goto(url, timeout=60000, wait_until="load")
                await page.wait_for_selector(self.LOGIN, timeout=30000)
                await page.fill(self.LOGIN, username)
                await page.press(self.LOGIN, "Enter")
                await page.wait_for_timeout(1500)
                captcha = page.locator(self.CAPTCHA_IMAGE)
                if await captcha.count() and await captcha.first.is_visible():
                    image = await captcha.first.screenshot()
                    self._set(stage="captcha", message="Введите символы с картинки", captcha="data:image/png;base64," + base64.b64encode(image).decode())
                    answer = await asyncio.to_thread(self._wait_input, "captcha")
                    await page.fill(self.CAPTCHA_INPUT, answer); await page.press(self.CAPTCHA_INPUT, "Enter")
                await page.wait_for_selector(self.CODE_BOX, timeout=60000)
                self._set(stage="code", message="Код отправлен по SMS или email", captcha="")
                otp = await asyncio.to_thread(self._wait_input, "code")
                await page.fill(self.CODE, otp); await page.press(self.CODE, "Enter")
                self._set(stage="redirect", message="Код принят. Ожидаю redirect мобильного приложения…")
                try:
                    code = await asyncio.wait_for(code_future, timeout=60)
                except asyncio.TimeoutError as exc:
                    image = await page.screenshot()
                    try: page_text = " ".join((await page.locator("body").inner_text()).split())[:350]
                    except Exception: page_text = ""
                    self._set(captcha="data:image/png;base64," + base64.b64encode(image).decode())
                    raise RuntimeError(f"HH не выполнил мобильный redirect. Страница: {page.url}. {page_text}") from exc
                if not code: raise RuntimeError("HH не вернул код авторизации")
                self._set(stage="exchange", message="Redirect получен. Обмениваю код на токен…")
                token = await asyncio.to_thread(self.hh.exchange_android_code, ANDROID_CLIENT_ID, ANDROID_CLIENT_SECRET, code)
                token["obtained_at"] = time.time(); token["auth_kind"] = "android"
                self.store.save_token(token)
                self.store.set_json("browser_cookies", await context.cookies())
                self._set(running=False, stage="done", message="Авторизация прошла успешно", captcha="")
            finally:
                await browser.close()
