import unittest
from unittest.mock import Mock

from hh_assistant.watchdog import check


class WatchdogTests(unittest.TestCase):
    def test_user_stop_is_respected_without_any_requests(self):
        store, api = Mock(), Mock()
        store.get_json.return_value = False
        self.assertEqual(check(store, api)['status'], 'stopped_by_user')
        api.assert_not_called()

    def test_active_worker_or_captcha_is_not_interrupted(self):
        for worker, browser in [(True, False), (False, True)]:
            api = Mock(return_value={'worker': {'running': worker}, 'captcha_browser': {'running': browser}})
            self.assertEqual(check(Mock(), api)['status'], 'running')
            api.assert_called_once_with('/api/state')

    def test_failed_check_resumes_only_via_guarded_worker(self):
        store, api = Mock(), Mock()
        api.side_effect = [{'worker': {'running': False}, 'captcha_browser': {'running': False, 'stage': 'error'}}, {'started': True}]
        self.assertEqual(check(store, api)['status'], 'resumed')
        self.assertEqual(api.call_args.args, ('/api/worker/start', {}))
        store.event.assert_called_once()

    def test_unsupported_challenge_does_not_loop(self):
        api = Mock(return_value={'worker': {}, 'captcha_browser': {'stage': 'unsupported'}})
        self.assertEqual(check(Mock(), api)['status'], 'unsupported_captcha')
        self.assertEqual(api.call_count, 1)
