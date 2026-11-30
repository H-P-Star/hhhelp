import tempfile
import threading
import unittest
from unittest.mock import patch

from hh_assistant.server import Application


class ClearHistoryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Application(directory.name + '/db.sqlite')
        self.store = self.app.store

    def row(self, vid, **changes):
        self.store.upsert_vacancy({'id': vid, 'name': 'SRE', 'status': 'ready', **changes})

    def test_removes_search_results_and_preserves_user_records(self):
        for status in ('new', 'ready', 'below_threshold', 'error', 'manual_test', 'archived'):
            self.row(status, status=status)
        for status in ('applied', 'applying', 'needs_review', 'skipped'):
            self.row(status, status=status)
        for vid, changes in [('favorite', {'favorite': 1}), ('notes', {'notes': 'Important'}),
                             ('outcome', {'outcome': 'reply'}), ('dated', {'applied_at': '2026-01-01'})]:
            self.row(vid, **changes)
        result = self.app.clear_search_history()
        self.assertEqual(result, {'deleted': 6, 'preserved': 8})
        self.assertEqual({r['id'] for r in self.store.vacancies()},
                         {'applied', 'applying', 'needs_review', 'skipped', 'favorite', 'notes', 'outcome', 'dated'})

    def test_attempt_ledger_and_daily_limit_survive_cleanup(self):
        for state in ('reserved', 'sent', 'unknown', 'failed'):
            self.row(state)
            attempt = self.store.reserve_application(state, 0)
            self.store.finish_attempt(attempt, state)
            self.row(state, status='error')  # Even inconsistent legacy rows stay protected.
        before = self.store.metrics()['daily_used']
        self.app.clear_search_history()
        self.assertIsNone(self.store.vacancy('failed'))
        for state in ('reserved', 'sent', 'unknown'):
            self.assertIsNotNone(self.store.vacancy(state))
        self.assertEqual(self.store.metrics()['daily_used'], before)
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM application_attempts').fetchone()[0], 4)

    def test_cleans_deleted_pending_captcha_and_search_cursors_only(self):
        self.row('42', status='error')
        self.store.set_json('pending_worker_captcha', {'vacancy_id': '42'})
        self.store.set_json('pending_manual_captcha:42', {'intent': 'apply'})
        self.store.set_json('captcha_url', 'https://hh.ru/account/captcha?state=fixture')
        self.app.worker.state['captcha_url'] = self.store.get_json('captcha_url')
        self.store.set_json('search_page_cursor', 8)
        self.store.set_json('resume_page_cursor', 5)
        self.store.save_token({'access_token': 'fixture'})
        settings = self.store.settings().public()
        self.app.clear_search_history()
        for key in ('pending_worker_captcha', 'pending_manual_captcha:42', 'captcha_url',
                    'search_page_cursor', 'resume_page_cursor'):
            self.assertIsNone(self.store.get_json(key))
        self.assertEqual(self.app.worker.status()['captcha_url'], '')
        self.assertEqual(self.store.token(), {'access_token': 'fixture'})
        self.assertEqual(self.store.settings().public(), settings)

    def test_retains_pending_captcha_for_preserved_vacancy(self):
        self.row('42', favorite=1)
        self.store.set_json('pending_worker_captcha', {'vacancy_id': '42'})
        self.store.set_json('captcha_url', 'fixture')
        self.app.clear_search_history()
        self.assertEqual(self.store.get_json('pending_worker_captcha'), {'vacancy_id': '42'})
        self.assertEqual(self.app.worker.status()['captcha_url'], 'fixture')

    def test_active_search_or_browser_prevents_cleanup(self):
        self.row('42')
        with patch.object(self.app.worker, 'status', return_value={'running': True}):
            with self.assertRaises(ValueError):
                self.app.clear_search_history()
        self.app.captcha_browser._set(running=True)
        with self.assertRaises(ValueError):
            self.app.clear_search_history()
        self.assertIsNotNone(self.store.vacancy('42'))

    def test_concurrent_manual_action_prevents_cleanup(self):
        self.row('42')
        acquired = threading.Event()
        release = threading.Event()
        def action():
            with self.app.worker.action_lock:
                acquired.set()
                release.wait(5)
        thread = threading.Thread(target=action)
        thread.start()
        try:
            self.assertTrue(acquired.wait(2))
            with self.assertRaises(ValueError):
                self.app.clear_search_history()
            self.assertIsNotNone(self.store.vacancy('42'))
        finally:
            release.set()
            thread.join()
