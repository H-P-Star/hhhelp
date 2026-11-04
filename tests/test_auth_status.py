import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

from hh_assistant.server import Application


class AuthStatusTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Application(directory.name + '/db.sqlite')
        self.app.store.save_token({'access_token': 'first-token'})
        self.app.hh = Mock()
        self.app.hh.me.return_value = {'first_name': 'Test'}
        self.app.hh.resumes.return_value = {'items': [{'id': 'resume-1', 'title': 'SRE'}]}

    def test_polling_reuses_profile_and_resumes_until_expiry(self):
        with patch('hh_assistant.server.time.monotonic', return_value=100) as clock:
            first = self.app.auth_status()
            clock.return_value = 159
            self.assertEqual(self.app.auth_status(), first)
            self.app.hh.me.assert_called_once()
            self.app.hh.resumes.assert_called_once()
            clock.return_value = 160
            self.app.auth_status()
        self.assertTrue(first['authorized'])
        self.assertEqual(first['resumes'][0]['id'], 'resume-1')
        self.assertEqual(self.app.hh.me.call_count, 2)
        self.assertEqual(self.app.hh.resumes.call_count, 2)

    def test_new_token_refreshes_immediately(self):
        self.app.auth_status()
        self.app.store.save_token({'access_token': 'second-token'})
        self.app.auth_status()
        self.assertEqual(self.app.hh.me.call_count, 2)
        self.app.hh.me.assert_called_with('second-token')
        self.app.hh.resumes.assert_called_with('second-token')

    def test_removing_token_clears_cached_profile(self):
        self.app.auth_status()
        self.app.store.save_token({})
        self.assertEqual(self.app.auth_status(), {'authorized': False})
        self.app.store.save_token({'access_token': 'first-token'})
        self.app.auth_status()
        self.assertEqual(self.app.hh.me.call_count, 2)

    def test_hh_error_does_not_cause_requests_on_every_poll(self):
        self.app.hh.me.side_effect = RuntimeError('temporarily unavailable')
        result = self.app.auth_status()
        self.assertFalse(result['authorized'])
        self.assertEqual(result['error'], 'temporarily unavailable')
        self.assertEqual(self.app.auth_status(), result)
        self.app.hh.me.assert_called_once()

    def test_concurrent_tabs_share_one_refresh(self):
        started = threading.Event()
        release = threading.Event()

        def me(token):
            started.set()
            if not release.wait(3):
                raise RuntimeError('test timed out')
            return {'first_name': 'Test'}

        self.app.hh.me.side_effect = me
        with ThreadPoolExecutor(max_workers=4) as pool:
            first = pool.submit(self.app.auth_status)
            try:
                self.assertTrue(started.wait(3))
                others = [pool.submit(self.app.auth_status) for _ in range(3)]
            finally:
                release.set()
            results = [future.result(timeout=3) for future in [first, *others]]
        self.assertTrue(all(result['authorized'] for result in results))
        self.app.hh.me.assert_called_once()
        self.app.hh.resumes.assert_called_once()

    def test_restart_preserves_pending_captcha_without_new_hh_requests(self):
        self.app.store.set_json('worker_enabled', True)
        self.app.store.set_json('captcha_url', 'https://hh.ru/account/captcha?state=test')
        with patch('hh_assistant.server.Worker.start') as start:
            restarted = Application(self.app.store.path)
        start.assert_not_called()
        self.assertEqual(restarted.worker.status()['captcha_url'], 'https://hh.ru/account/captcha?state=test')
        self.assertTrue(restarted.store.get_json('worker_enabled'))

    def test_restart_still_starts_enabled_worker_without_captcha(self):
        self.app.store.set_json('worker_enabled', True)
        with patch('hh_assistant.server.Worker.start') as start:
            Application(self.app.store.path)
        start.assert_called_once()


if __name__ == '__main__':
    unittest.main()
