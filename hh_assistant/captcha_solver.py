from __future__ import annotations

import base64
import json
import re
import time
import urllib.parse
from pathlib import Path

from .clients import CaptchaReadError, LMStudioClient


class CaptchaSolver:
    """Bounded image recognition with explicit HH feedback and manual fallback."""

    IMAGE = 'img[data-qa="account-captcha-picture"], img[alt="captcha"]'
    RENEW = '[data-qa="captcha-renew-text"]'

    def __init__(self, control):
        self.control = control
        self.store = control.store

    def check_open(self):
        if self.control.closed.is_set():
            raise InterruptedError("Проверка CAPTCHA закрыта")

    def save_attempt(self, image, answer, accepted, source, model, feedback):
        """Keep a bounded local OCR sample set without cookies or challenge URLs."""
        if not image.startswith('data:image/png;base64,'):
            return
        try:
            directory = Path(self.store.path).parent / 'captcha_samples'
            directory.mkdir(exist_ok=True)
            name = str(time.time_ns())
            (directory / (name + '.png')).write_bytes(base64.b64decode(image.split(',', 1)[1]))
            (directory / (name + '.json')).write_text(json.dumps({
                'answer': answer, 'source': source, 'model': model,
                'result': 'accepted' if accepted is True else 'rejected' if accepted is False else 'unknown',
                'http_status': feedback.get('status'),
                'response': feedback.get('response'),
            }, ensure_ascii=False))
            for old in sorted(directory.glob('*.json'))[:-50]:
                old.with_suffix('.png').unlink(missing_ok=True)
                old.unlink(missing_ok=True)
        except (OSError, ValueError):
            pass  # Diagnostics must not interrupt an application.

    def picture_data(self, page):
        picture = page.locator(self.IMAGE).first
        picture.wait_for(state="visible", timeout=10000)
        page.wait_for_function("img => img.complete && img.naturalWidth > 0",
                               arg=picture.element_handle(), timeout=10000)
        try:
            # Use the loaded image's pixels without CSS/device-scale resizing
            # or another HTTP request that could generate a different challenge.
            return picture.evaluate("""img => {
                if (img.naturalWidth * img.naturalHeight > 4000000) throw Error('large image');
                const canvas = document.createElement('canvas');
                canvas.width = img.naturalWidth; canvas.height = img.naturalHeight;
                canvas.getContext('2d').drawImage(img, 0, 0);
                return canvas.toDataURL('image/png');
            }""")
        except Exception:
            pass  # Cross-origin images can prohibit canvas access.
        return "data:image/png;base64," + base64.b64encode(picture.screenshot()).decode()

    def cooldown(self, page, image, seconds, reason=""):
        self.control._set(running=True, stage="cooldown", captcha=image,
                          message=reason or f"Пауза {seconds} с после ошибок CAPTCHA. Затем LLM попробует новую картинку.")
        for _ in range(seconds * 2):
            self.check_open()
            if self.control.manual_only.is_set() or not self.store.settings().auto_solve_captcha:
                return False
            page.wait_for_timeout(500)
        return True

    def renew(self, page, previous):
        self.check_open()
        # HH sometimes replaces the image itself after an incorrect answer.
        if self.picture_data(page) != previous:
            return
        button = page.locator(self.RENEW).first
        if not button.is_visible():
            raise ValueError("Не найдена кнопка обновления CAPTCHA")
        self.control._set(stage="refreshing", message="Обновляю картинку CAPTCHA…")
        button.click()
        for _ in range(30):
            self.check_open()
            page.wait_for_timeout(250)
            if self.picture_data(page) != previous:
                return
        raise ValueError("HH не обновил картинку CAPTCHA")

    def wait_result(self, page, field, image, feedback, standalone=False):
        hidden_polls = 0
        for _ in range(60):
            self.check_open()
            if feedback.get("status") in {400, 403}:
                return False
            if feedback.get("status", 0) >= 429:
                return None
            if standalone and feedback.get("redirected"):
                return True
            if standalone and urllib.parse.urlsplit(page.url).path.rstrip("/") != "/account/captcha":
                # The redirect commits before the destination DOM is ready.
                # Querying its field can block on scripts unrelated to CAPTCHA.
                return True
            if standalone:
                # A redirect can arrive during a DOM query. Do not inspect an
                # image that may already have disappeared on the destination.
                page.wait_for_timeout(250)
                continue
            visible = field.is_visible()
            # React can briefly remove the field while processing a rejection.
            # A standalone API challenge must also leave its challenge URL.
            if not visible and urllib.parse.urlsplit(page.url).path.rstrip("/") != "/account/captcha":
                hidden_polls += 1
                if hidden_polls >= 4:
                    return True
            else:
                hidden_polls = 0
            if visible and feedback.get("status") and self.picture_data(page) != image:
                return False
            page.wait_for_timeout(250)
        return None

    def human_answer(self, image, reason):
        state = self.control.status()
        with self.control.lock:
            pending = bool(self.control.answer)
        if not pending and not (state.get("stage") == "captcha" and state.get("captcha") == image):
            self.control._set(running=True, stage="captcha", captcha=image,
                              message=reason or "Введите символы с картинки CAPTCHA.")
        return self.control._wait_answer(timeout=600)

    def solve(self, page, before_submit):
        field = page.locator(self.control.CAPTCHA_INPUT).first
        feedback = {}

        def record(response):
            url = urllib.parse.urlsplit(response.url)
            if (response.request.method == "POST" and url.hostname in {"hh.ru", "www.hh.ru"}
                    and "captcha" in url.path.lower()):
                feedback["status"] = response.status
                if response.status >= 400:
                    summary = {'content_type': response.headers.get('content-type', '').split(';')[0]}
                    try:
                        data = response.json()
                        if isinstance(data, dict):
                            summary['keys'] = list(data)[:20]
                            for key in ('error', 'type', 'code', 'captchaError', 'captcha', 'message'):
                                value = data.get(key)
                                if isinstance(value, bool) or isinstance(value, str) and re.fullmatch(r'[A-Za-zА-Яа-яЁё0-9_.:-]{1,100}', value):
                                    summary[key] = value
                    except Exception:
                        pass
                    feedback['response'] = summary
                location = response.headers.get("location", "")
                target = urllib.parse.urlsplit(urllib.parse.urljoin(response.url, location))
                feedback["redirected"] = bool(
                    location and response.status in {301, 302, 303, 307, 308}
                    and target.hostname in {"hh.ru", "www.hh.ru"}
                    and target.path.rstrip("/") != "/account/captcha"
                )

        page.on("response", record)
        automatic_attempts = human_attempts = 0
        exhausted_batches = 0
        model_failures = 0
        manual_reason = ""
        try:
            while field.is_visible():
                self.check_open()
                try:
                    image = self.picture_data(page)
                except Exception:
                    renew = page.locator(self.RENEW).first
                    if not renew.is_visible():
                        raise RuntimeError("HH не загрузил картинку CAPTCHA")
                    renew.click()
                    image = self.picture_data(page)
                settings = self.store.settings()
                if (settings.auto_solve_captcha and not self.control.manual_only.is_set()
                        and not manual_reason and automatic_attempts >= settings.captcha_max_attempts):
                    exhausted_batches += 1
                    seconds = min(900, 60 * 2 ** min(exhausted_batches - 1, 4))
                    self.store.event(f"Попытки CAPTCHA исчерпаны; автоматический повтор через {seconds} с.", "warning")
                    if self.cooldown(page, image, seconds):
                        try:
                            self.renew(page, image)
                        except Exception:
                            manual_reason = "Не удалось обновить CAPTCHA. Введите ответ вручную."
                        automatic_attempts = 0
                        continue
                automatic = (settings.auto_solve_captcha and not self.control.manual_only.is_set()
                             and not manual_reason and automatic_attempts < settings.captcha_max_attempts)
                answer = ""
                source = "manual"
                if automatic:
                    automatic_attempts += 1
                    self.control._set(running=True, stage="recognizing", captcha=image, solver="llm",
                                      llm_attempts=automatic_attempts,
                                      message=f"LLM распознаёт CAPTCHA: попытка {automatic_attempts} из {settings.captcha_max_attempts}.")
                    try:
                        answer = LMStudioClient(settings.lm_url, settings.lm_model).read_captcha(image)
                        model_failures = 0
                    except CaptchaReadError:
                        # Malformed OCR is an unreadable image, not a broken model
                        # connection. The normal bounded renewal path handles it.
                        answer = ""
                    except Exception as exc:
                        model_failures += 1
                        seconds = min(900, 30 * 2 ** min(model_failures - 1, 5))
                        self.store.event(f"Распознавание CAPTCHA недоступно ({type(exc).__name__}); повтор через {seconds} с.", "warning")
                        if self.cooldown(page, image, seconds,
                                         reason=f"LLM временно недоступна. Повторю распознавание через {seconds} с."):
                            # Keep the live browser session; do not require a
                            # human after a temporary LM Studio outage.
                            automatic_attempts = 0
                            continue
                    self.check_open()
                    if self.control.manual_only.is_set() or not self.store.settings().auto_solve_captcha:
                        automatic = False
                    elif not manual_reason:
                        source = "llm"
                        if not answer:
                            self.store.event("LLM не прочитала CAPTCHA; запрошена новая картинка.", "warning")
                            try:
                                self.renew(page, image)
                            except Exception:
                                manual_reason = "Не удалось обновить CAPTCHA. Введите ответ вручную."
                            continue
                if source != "llm":
                    if human_attempts >= 5:
                        raise RuntimeError("HH не принял CAPTCHA после нескольких ручных попыток.")
                    answer = self.human_answer(image, manual_reason)
                    human_attempts += 1
                self.check_open()
                if not field.is_visible():
                    return
                # Never submit an answer for an image that expired or changed
                # while the model (or the user) was reading it.
                if self.picture_data(page) != image:
                    self.store.event("Картинка CAPTCHA изменилась; устаревший ответ не отправлен.", "warning")
                    continue
                before_submit()
                standalone = urllib.parse.urlsplit(page.url).path.rstrip("/") == "/account/captcha"
                feedback.clear()
                self.control._set(stage="checking", solver=source, message="Проверяю ответ CAPTCHA в HH…")
                field.fill(answer)
                # HH's destination may never finish loading background assets.
                # wait_result confirms the challenge independently of load.
                try:
                    field.press("Enter", no_wait_after=True, timeout=5000)
                except Exception as exc:
                    # Some Playwright/HH transitions still wait on navigation
                    # despite no_wait_after. Once a CAPTCHA response arrived,
                    # use that feedback instead of discarding a solved session.
                    if type(exc).__name__ != "TimeoutError" or not feedback.get("status"):
                        raise
                accepted = self.wait_result(page, field, image, feedback, standalone=standalone)
                self.save_attempt(image, answer, accepted, source, settings.lm_model, feedback)
                if accepted:
                    self.store.event("HH принял CAPTCHA, распознанную LLM." if source == "llm" else "HH принял ручной ответ CAPTCHA.")
                    return
                if accepted is None:
                    manual_reason = "HH не подтвердил проверку. Дождитесь результата или введите ответ вручную."
                    continue
                self.store.event(f"HH отклонил ответ CAPTCHA ({'LLM' if source == 'llm' else 'ручной ввод'}); обновляю картинку.", "warning")
                try:
                    self.renew(page, image)
                except Exception:
                    manual_reason = "Не удалось обновить CAPTCHA. Введите ответ вручную."
        finally:
            page.remove_listener("response", record)
