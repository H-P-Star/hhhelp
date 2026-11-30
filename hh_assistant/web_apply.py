from __future__ import annotations

import urllib.parse


class WebSessionRequired(RuntimeError):
    pass


class WebApplication:
    """Use HH's visible response form with a human handling any CAPTCHA."""

    def __init__(self, cookies, control):
        self.cookies, self.control = cookies, control

    def apply(self, vacancy_id, letter, only_required_letter, before_send):
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            try:
                context = browser.new_context(**pw.devices["Galaxy A55"])
                context.add_cookies([c for c in self.cookies if self.control._cookie_for_hh(c)])
                page = context.new_page()
                confirmed = []

                def response_received(response):
                    path = urllib.parse.urlsplit(response.url).path
                    if response.request.method == "POST" and path in {
                        "/applicant/vacancy_response", "/applicant/vacancy_response/popup"
                    } and 200 <= response.status < 300:
                        try:
                            if str(response.json().get("success", "")).lower() == "true":
                                confirmed.append(True)
                        except Exception:
                            pass

                page.on("response", response_received)
                page.goto(f"https://hh.ru/vacancy/{vacancy_id}", wait_until="domcontentloaded", timeout=60000)
                page.wait_for_timeout(1500)
                captcha = page.locator(self.control.CAPTCHA_INPUT).first
                chat = page.locator('[data-qa="vacancy-response-link-view-topic"]').first
                if chat.is_visible():
                    return context.cookies()
                if captcha.is_visible():
                    # A CAPTCHA protecting the initial GET is not an
                    # application attempt. Reserve only at the response click.
                    self.control.human_captcha(page, lambda: None)
                if (page.get_by_role('link', name='Войти', exact=True).first.is_visible()
                        or page.get_by_role('button', name='Войти', exact=True).first.is_visible()):
                    raise WebSessionRequired('Браузер HH не авторизован; нужна отправка через API.')
                response_link = page.locator('[data-qa="vacancy-response-link-top"]').first
                response_link.wait_for(state="visible", timeout=15000)
                before_send()
                # With one available resume, HH may send immediately here.
                response_link.click(timeout=15000, no_wait_after=True)
                form_submitted = False
                for _ in range(120):
                    page.wait_for_timeout(500)
                    if confirmed or chat.is_visible():
                        return context.cookies()
                    if self.control.closed.is_set():
                        raise InterruptedError("Операция закрыта. Проверьте результат отклика на HH.")
                    if captcha.is_visible():
                        self.control.human_captcha(page, before_send)
                        continue
                    field = page.locator('[data-qa="vacancy-response-popup-form-letter-input"]').first
                    submit = page.locator('[data-qa="vacancy-response-submit-popup"]').first
                    if not form_submitted and submit.is_visible():
                        if field.is_visible() and (not only_required_letter or submit.is_disabled()):
                            if not letter.strip():
                                raise ValueError("HH требует сопроводительное письмо. Заполните его в карточке.")
                            field.fill(letter)
                        if submit.is_disabled():
                            raise ValueError("Форма HH требует дополнительного действия. Проверьте отклик на сайте.")
                        before_send()
                        form_submitted = True
                        submit.click(timeout=15000, no_wait_after=True)
                raise RuntimeError("HH не подтвердил отправку. Автоматический повтор заблокирован; проверьте отклик.")
            finally:
                browser.close()
