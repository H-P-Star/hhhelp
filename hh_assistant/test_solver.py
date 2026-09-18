from __future__ import annotations

import html
import json
import re
import time
import urllib.parse
import urllib.request

from .clients import LMStudioClient


class TestSolverError(RuntimeError): pass
class TestSessionRequired(TestSolverError): pass
class TestSubmissionUncertain(RuntimeError): pass


def find_key(data, key):
    if isinstance(data, dict):
        if key in data: return data[key]
        for value in data.values():
            found = find_key(value, key)
            if found is not None: return found
    elif isinstance(data, list):
        for value in data:
            found = find_key(value, key)
            if found is not None: return found
    return None


class HHTestSolver:
    def __init__(self, cookies: list[dict], lm: LMStudioClient):
        self.cookies, self.lm = cookies, lm
        if not cookies: raise TestSessionRequired("Повторите вход в HH для сохранения web-сессии тестов")

    def _headers(self, referer=""):
        cookie = "; ".join(f"{c['name']}={c['value']}" for c in self.cookies if "hh.ru" in c.get("domain", ""))
        result = {"User-Agent": "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 Chrome/131 Mobile Safari/537.36", "Cookie": cookie}
        if referer: result["Referer"] = referer
        return result

    def _open(self, request, timeout=60):
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read().decode(errors="replace")

    def _load(self, vacancy_id):
        url = f"https://hh.ru/applicant/vacancy_response?vacancyId={vacancy_id}&startedWithQuestion=false&hhtmFrom=vacancy"
        status, body = self._open(urllib.request.Request(url, headers=self._headers()))
        if status != 200: raise TestSolverError(f"Страница теста вернула HTTP {status}")
        marker = 'id="HH-Lux-InitialState">'
        if marker not in body: raise TestSessionRequired("Web-сессия HH истекла — повторите вход")
        raw = body.split(marker, 1)[1].split("</template>", 1)[0]
        config = json.loads(html.unescape(raw))
        tests = find_key(config, "vacancyTests") or {}
        test = tests.get(str(vacancy_id))
        if not test: raise TestSolverError("HH не предоставил структуру теста")
        xsrf = next((c["value"] for c in self.cookies if c.get("name") == "_xsrf"), "")
        if not xsrf: raise TestSessionRequired("В web-сессии отсутствует CSRF-токен — повторите вход")
        return url, test, xsrf

    def solve_and_apply(self, vacancy: dict, resume: dict, resume_id: str, letter="", before_send=None):
        vacancy_id = str(vacancy["id"]); referer, test, xsrf = self._load(vacancy_id)
        payload = {"_xsrf": xsrf, "uidPk": test["uidPk"], "guid": test["guid"], "startTime": test["startTime"], "testRequired": test["required"], "vacancy_id": vacancy_id, "resume_hash": resume_id, "ignore_postponed": "true", "incomplete": "false", "mark_applicant_visible_in_vacancy_country": "false", "country_ids": "[]", "lux": "true", "withoutTest": "no", "letter": letter}
        for task in test.get("tasks", []):
            if before_send: before_send()
            question = re.sub(r"<[^>]+>", " ", task.get("description") or "").strip()
            solutions = task.get("candidateSolutions") or []
            answer = self._answer(question, solutions, resume, vacancy)
            field = f"task_{task['id']}"
            if solutions: payload[field] = answer
            else: payload[field + "_text"] = answer
        time.sleep(2)
        headers = self._headers(referer)
        headers.update({"Content-Type": "application/x-www-form-urlencoded", "X-Hhtmfrom": "vacancy", "X-Hhtmsource": "vacancy_response", "X-Requested-With": "XMLHttpRequest", "X-Xsrftoken": xsrf})
        request = urllib.request.Request("https://hh.ru/applicant/vacancy_response/popup", data=urllib.parse.urlencode(payload).encode(), headers=headers, method="POST")
        if before_send: before_send()
        status, body = self._open(request)
        try: result = json.loads(body)
        except json.JSONDecodeError: raise TestSubmissionUncertain(f"Результат отправки теста неизвестен: HH вернул не-JSON ответ (HTTP {status})")
        if str(result.get("success", "")).lower() != "true": raise TestSolverError(result.get("error") or f"Тест не принят: {result}")
        return result

    def _answer(self, question, solutions, resume, vacancy):
        options = [{"id": str(s["id"]), "text": re.sub(r"<[^>]+>", " ", s.get("text", ""))} for s in solutions]
        prompt = f"Ответь на вопрос теста вакансии, используя профессиональные знания и резюме. Не добавляй пояснений. Вопрос: {question}\nВарианты: {json.dumps(options, ensure_ascii=False)}\nРезюме: {json.dumps(resume, ensure_ascii=False)[:16000]}"
        schema = "Верни JSON {\"answer\": \"ID варианта\"}." if options else "Верни JSON {\"answer\": \"краткий профессиональный ответ\"}."
        payload = {"model": self.lm.model, "temperature": 0.1, "messages": [{"role": "system", "content": schema}, {"role": "user", "content": prompt}]}
        result = self.lm.http.request("POST", self.lm.base_url + "/chat/completions", json_body=payload, timeout=180, retry_network=True)
        content = result["choices"][0]["message"]["content"]
        content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content.strip())
        try: answer = str(json.loads(content)["answer"])
        except Exception: answer = content.strip()
        if options and answer not in {x["id"] for x in options}: answer = options[0]["id"]
        return answer
