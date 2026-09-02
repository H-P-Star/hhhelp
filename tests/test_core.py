import json
import tempfile
import unittest

from hh_assistant.clients import LMStudioClient
from hh_assistant.config import Settings
from hh_assistant.store import Store
from hh_assistant.worker import Worker


class FakeTransport:
    def request(self, method, url, **kwargs):
        self.last = (method, url, kwargs)
        return {"choices": [{"message": {"content": '```json\n{"score": 84, "verdict":"Подходит", "strengths":["Linux"], "gaps":["Нет данных о K8s"], "cover_letter_body":"Работал с Linux."}\n```'}}]}


class CoreTests(unittest.TestCase):
    def test_settings_validation(self):
        value = Settings.from_dict({"match_threshold": 200, "pages": 0, "per_page": 999, "unexpected": "no"})
        self.assertEqual(value.match_threshold, 100)
        self.assertEqual(value.pages, 1)
        self.assertEqual(value.per_page, 100)

    def test_store_roundtrip(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(directory + "/db.sqlite")
            settings = Settings(search_text="SRE", match_threshold=80)
            store.save_settings(settings)
            self.assertEqual(store.settings().search_text, "SRE")
            store.upsert_vacancy({"id": "42", "name": "SRE", "status": "ready", "strengths": ["Linux"]})
            self.assertEqual(store.vacancies()[0]["strengths"], ["Linux"])

    def test_lm_json_fence(self):
        transport = FakeTransport()
        result = LMStudioClient("http://lm/v1", "gemma", transport).analyze({"title": "SRE"}, {"name": "SRE", "description": "<b>Linux</b>"})
        self.assertEqual(result["score"], 84)
        self.assertEqual(transport.last[1], "http://lm/v1/chat/completions")

    def test_empty_search_detector_warns_and_recovers(self):
        with tempfile.TemporaryDirectory() as directory:
            worker = Worker(Store(directory + "/db.sqlite"), None)
            worker.state["found"] = 15
            empty = {"new": 0, "existing": 7, "responded": 8, "filtered": 0}
            for _ in range(3):
                worker._record_cycle(empty)
            self.assertEqual(worker.state["empty_cycles"], 3)
            self.assertIn("Новых вакансий нет", worker.state["search_warning"])
            self.assertTrue(any("Пустая поисковая воронка" in e["message"] for e in worker.store.events()))
            worker._record_cycle({"new": 1, "existing": 0, "responded": 0, "filtered": 0})
            self.assertEqual(worker.state["empty_cycles"], 0)
            self.assertEqual(worker.state["search_warning"], "")


if __name__ == "__main__": unittest.main()
