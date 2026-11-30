from __future__ import annotations

import os
from dataclasses import asdict, dataclass, fields


@dataclass
class Settings:
    search_text: str = "DevOps OR SRE OR системный администратор OR техническая поддержка"
    search_mode: str = "keywords"
    search_field: str = "name"
    area: str = "113"
    salary: int = 0
    currency: str = "RUR"
    experience: str = ""
    schedule: str = ""
    remote_only: bool = False
    accredited_it_mode: str = "prefer"
    auto_solve_tests: bool = False
    auto_solve_captcha: bool = False
    captcha_max_attempts: int = 3
    employment: str = ""
    match_threshold: int = 72
    resume_id: str = ""
    per_page: int = 20
    pages: int = 2
    interval_seconds: int = 900
    daily_apply_limit: int = 20
    auto_apply: bool = False
    dry_run: bool = True
    require_cover_letter: bool = True
    letter_creativity: int = 1
    cover_letter_template: str = (
        "Здравствуйте! Меня заинтересовала вакансия {vacancy_name}. "
        "{generated_body}\n\nС уважением, {candidate_name}"
    )
    lm_url: str = "http://192.168.56.1:1234/v1"
    lm_model: str = "google/gemma-4-26b-a4b"

    def public(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict) -> "Settings":
        allowed = {f.name for f in fields(cls)}
        clean = {k: v for k, v in value.items() if k in allowed}
        for key in ("salary", "match_threshold", "per_page", "pages", "interval_seconds", "letter_creativity", "daily_apply_limit", "captcha_max_attempts"):
            if key in clean:
                clean[key] = int(clean[key])
        for key in ("auto_apply", "dry_run", "require_cover_letter", "remote_only", "auto_solve_tests", "auto_solve_captcha"):
            if key in clean:
                clean[key] = bool(clean[key])
        clean["daily_apply_limit"] = max(0, clean.get("daily_apply_limit", 20))
        clean["captcha_max_attempts"] = max(1, min(5, clean.get("captcha_max_attempts", 3)))
        clean["match_threshold"] = max(0, min(100, clean.get("match_threshold", 72)))
        clean["per_page"] = max(1, min(100, clean.get("per_page", 20)))
        clean["pages"] = max(1, min(20, clean.get("pages", 2)))
        clean["interval_seconds"] = max(60, clean.get("interval_seconds", 900))
        clean["letter_creativity"] = max(0, min(2, clean.get("letter_creativity", 1)))
        if clean.get("search_mode", "keywords") not in {"keywords", "combined", "resume"}:
            clean["search_mode"] = "keywords"
        if clean.get("search_field", "name") not in {"name", "all"}:
            clean["search_field"] = "name"
        if clean.get("accredited_it_mode", "prefer") not in {"any", "prefer", "only"}:
            clean["accredited_it_mode"] = "prefer"
        return cls(**clean)


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)
