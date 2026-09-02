from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import ssl


class ApiError(RuntimeError):
    def __init__(self, status: int, message: str, payload=None):
        super().__init__(message)
        self.status, self.payload = status, payload


class JsonClient:
    def request(self, method: str, url: str, *, headers=None, params=None, form=None, json_body=None, timeout=60, retry_network=False):
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode({k: v for k, v in params.items() if v not in (None, "")})
        body = None
        headers = dict(headers or {})
        if form is not None:
            body = urllib.parse.urlencode(form).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        elif json_body is not None:
            body = json.dumps(json_body, ensure_ascii=False).encode()
            headers["Content-Type"] = "application/json"
        attempts = 3 if retry_network else 1
        for attempt in range(attempts):
            req = urllib.request.Request(url, data=body, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=timeout) as response:
                    raw = response.read()
                    return json.loads(raw) if raw else {}
            except urllib.error.HTTPError as exc:
                raw = exc.read().decode(errors="replace")
                try: payload = json.loads(raw)
                except json.JSONDecodeError: payload = {"description": raw[:500]}
                detail = payload.get("description") or payload.get("error") or str(exc)
                if isinstance(detail, dict): detail = detail.get("message") or json.dumps(detail, ensure_ascii=False)
                raise ApiError(exc.code, str(detail), payload) from exc
            except (urllib.error.URLError, ssl.SSLError):
                if attempt + 1 >= attempts: raise
                time.sleep(1.5 * (attempt + 1))


class HHClient:
    API = "https://api.hh.ru"
    OAUTH = "https://hh.ru/oauth"

    def __init__(self, transport=None, user_agent="HHOperationsAssistant/1.0 admin@example.invalid"):
        self.http = transport or JsonClient()
        self.user_agent = user_agent

    def _headers(self, token=None):
        headers = {"User-Agent": self.user_agent, "HH-User-Agent": self.user_agent}
        if token: headers["Authorization"] = f"Bearer {token}"
        return headers

    def auth_url(self, client_id, redirect_uri, state):
        return self.OAUTH + "/authorize?" + urllib.parse.urlencode({"response_type": "code", "client_id": client_id, "redirect_uri": redirect_uri, "state": state})

    def exchange_code(self, client_id, client_secret, redirect_uri, code):
        return self.http.request("POST", self.OAUTH + "/token", form={"grant_type": "authorization_code", "client_id": client_id, "client_secret": client_secret, "redirect_uri": redirect_uri, "code": code})

    def exchange_android_code(self, client_id, client_secret, code):
        return self.http.request("POST", self.OAUTH + "/token", form={"grant_type": "authorization_code", "client_id": client_id, "client_secret": client_secret, "code": code})

    def refresh(self, client_id, client_secret, refresh_token):
        return self.http.request("POST", self.OAUTH + "/token", form={"grant_type": "refresh_token", "client_id": client_id, "client_secret": client_secret, "refresh_token": refresh_token})

    def get(self, path, token=None, params=None):
        return self.http.request("GET", self.API + path, headers=self._headers(token), params=params, retry_network=True)

    def me(self, token): return self.get("/me", token)
    def resumes(self, token): return self.get("/resumes/mine", token)

    def search(self, token, settings, page):
        params = {"text": settings.search_text, "area": settings.area, "salary": settings.salary or None, "currency": settings.currency if settings.salary else None, "experience": settings.experience, "schedule": "remote" if settings.remote_only else settings.schedule, "work_format": "REMOTE" if settings.remote_only else None, "employment": settings.employment, "per_page": settings.per_page, "page": page, "order_by": "publication_time", "only_with_salary": "true" if settings.salary else None}
        return self.get("/vacancies", token, params)

    def vacancy(self, token, vacancy_id): return self.get(f"/vacancies/{vacancy_id}", token)

    def apply(self, token, resume_id, vacancy_id, message=""):
        form = {"resume_id": resume_id, "vacancy_id": vacancy_id}
        if message: form["message"] = message
        return self.http.request("POST", self.API + "/negotiations", headers=self._headers(token), form=form)

    @staticmethod
    def _already_applied_error(exc: ApiError) -> bool:
        errors = exc.payload.get("errors", []) if isinstance(exc.payload, dict) else []
        return any(item.get("value") == "already_applied" for item in errors)

    def apply_verified(self, token, resume_id, vacancy_id, message=""):
        """Send once, verifying ambiguous transport failures before one retry."""
        last_error = None
        for attempt in range(2):
            try:
                self.apply(token, resume_id, vacancy_id, message)
                return {"applied": True, "verified": False}
            except ApiError as exc:
                if self._already_applied_error(exc):
                    return {"applied": True, "verified": True}
                raise
            except (urllib.error.URLError, ssl.SSLError) as exc:
                last_error = exc
                vacancy = self.vacancy(token, vacancy_id)
                if "got_response" in vacancy.get("relations", []):
                    return {"applied": True, "verified": True}
                if attempt == 0: time.sleep(2)
        vacancy = self.vacancy(token, vacancy_id)
        if "got_response" in vacancy.get("relations", []):
            return {"applied": True, "verified": True}
        raise last_error


class LMStudioClient:
    def __init__(self, base_url, model, transport=None):
        self.base_url, self.model = base_url.rstrip("/"), model
        self.http = transport or JsonClient()

    @staticmethod
    def plain(html):
        text = re.sub(r"<[^>]+>", " ", html or "")
        return re.sub(r"\s+", " ", text).strip()

    def analyze(self, resume: dict, vacancy: dict, cover_template="", letter_creativity=1, candidate_name="") -> dict:
        resume_text = json.dumps(resume, ensure_ascii=False)[:30000]
        vacancy_text = json.dumps({"name": vacancy.get("name"), "description": self.plain(vacancy.get("description")), "key_skills": vacancy.get("key_skills", []), "experience": vacancy.get("experience"), "schedule": vacancy.get("schedule")}, ensure_ascii=False)[:30000]
        styles = {
            0: "Письмо строго фактическое: упоминай только прямо подтверждённые резюме навыки.",
            1: "Подчеркни переносимые навыки и готовность быстро освоить близкие технологии, чётко отделяя опыт от готовности учиться.",
            2: "Пиши уверенно и амбициозно, делай акцент на потенциале быстрого освоения технологий, но не утверждай, что кандидат уже работал с тем, чего нет в резюме.",
        }
        template = cover_template or "Здравствуйте! {generated_body}\n\nС уважением, {candidate_name}"
        prompt = f"""Ты карьерный аналитик в operations/DevOps/SRE. Сравни резюме и вакансию по фактам. Не выдумывай места работы, сроки, достижения, сертификаты или владение отсутствующими навыками. {styles[int(letter_creativity)]}
Сгенерируй индивидуальное сопроводительное письмо под эту вакансию, используя шаблон как структуру и стиль. Замени переменные {{vacancy_name}}, {{candidate_name}}, {{generated_body}}. Если переменных нет, всё равно адаптируй весь текст шаблона к вакансии. Не копируй нерелевантные названия компаний из шаблона.
Верни ТОЛЬКО JSON: {{"score": целое 0..100, "verdict": "короткий вывод", "strengths": [строки], "gaps": [строки], "cover_letter": "полный готовый текст письма"}}.
ИМЯ КАНДИДАТА: {candidate_name}
ШАБЛОН ПИСЬМА:
{template[:10000]}
РЕЗЮМЕ:
{resume_text}
ВАКАНСИЯ:
{vacancy_text}"""
        payload = {"model": self.model, "temperature": 0.15, "messages": [{"role": "system", "content": "Отвечай валидным JSON на русском языке."}, {"role": "user", "content": prompt}]}
        result = self.http.request("POST", self.base_url + "/chat/completions", json_body=payload, timeout=180, retry_network=True)
        content = result["choices"][0]["message"]["content"].strip()
        if content.startswith("```"):
            content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content)
        try:
            parsed = json.loads(content)
        except json.JSONDecodeError:
            start = content.find("{")
            if start < 0: raise
            parsed, _ = json.JSONDecoder().raw_decode(content[start:])
        parsed["score"] = max(0, min(100, int(parsed["score"])))
        return parsed
