import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from hh_assistant.captcha_browser import CaptchaBrowser
from hh_assistant.config import Settings
from hh_assistant.store import Store
from hh_assistant.worker import Worker


class WebApplicationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Store(directory.name + '/db.sqlite')
        self.store.save_settings(Settings(resume_id='resume-1', dry_run=False, auto_apply=True))
        self.store.save_token({'access_token': 'test'})
        self.store.upsert_vacancy({'id': '42', 'name': 'DevOps', 'status': 'ready',
                                   'score': 80, 'analysis_resume_id': 'resume-1', 'letter': 'Letter'})
        self.hh = Mock()
        self.hh.resumes.return_value = {'items': [{'id': 'resume-1'}]}
        self.worker = Worker(self.store, self.hh)
        self.control = CaptchaBrowser(self.store)

    def test_only_user_answer_reaches_waiting_operation(self):
        ready = threading.Event()
        received = []
        def operation(control):
            control._set(stage='captcha', captcha='data:image/png;base64,test')
            ready.set()
            received.append(control._wait_answer(timeout=2))
            return 'Confirmed'
        self.control.start_operation(operation)
        self.assertTrue(ready.wait(2))
        self.assertEqual(received, [])
        revision = self.control.status()['revision']
        with self.assertRaisesRegex(ValueError, 'обновилась'):
            self.control.submit('stale', revision=revision - 1)
        self.control.submit('human supplied answer', revision=revision)
        with self.assertRaises(ValueError):
            self.control.submit('duplicate', revision=revision)
        self.control.thread.join(2)
        self.assertEqual(received, ['human supplied answer'])
        self.assertEqual(self.control.status()['stage'], 'done')

    def test_cancel_releases_waiter_without_answer(self):
        ready = threading.Event()
        def operation(control):
            control._set(stage='captcha')
            ready.set()
            control._wait_answer(timeout=2)
            self.fail('Cancelled operation resumed')
        self.control.start_operation(operation)
        self.assertTrue(ready.wait(2))
        self.control.stop()
        self.control.thread.join(2)
        self.assertEqual(self.control.status()['stage'], 'error')

    def test_confirmation_records_one_send_even_if_form_checks_twice(self):
        def apply(vid, letter, required, before_send):
            before_send()
            before_send()
            return []
        with patch('hh_assistant.web_apply.WebApplication') as web:
            web.return_value.apply.side_effect = apply
            self.worker.apply_web('42', self.control)
        self.assertEqual(self.store.vacancy('42')['status'], 'applied')
        self.assertEqual(self.store.metrics()['daily_used'], 1)
        with self.assertRaises(ValueError):
            self.worker.apply_web('42', self.control)

    def test_interrupted_web_send_is_locked_for_review(self):
        def apply(vid, letter, required, before_send):
            before_send()
            raise TimeoutError('No confirmation')
        with patch('hh_assistant.web_apply.WebApplication') as web:
            web.return_value.apply.side_effect = apply
            with self.assertRaises(TimeoutError):
                self.worker.apply_web('42', self.control)
            with self.assertRaises(ValueError):
                self.worker.apply_web('42', self.control)
            web.return_value.apply.assert_called_once()
        self.assertEqual(self.store.vacancy('42')['status'], 'needs_review')
        self.assertEqual(self.store.metrics()['daily_used'], 1)

    def test_multiple_resumes_prevent_one_click_send(self):
        self.hh.resumes.return_value = {'items': [{'id': 'resume-1'}, {'id': 'resume-2'}]}
        with patch('hh_assistant.web_apply.WebApplication') as web:
            with self.assertRaises(ValueError):
                self.worker.apply_web('42', self.control)
            web.assert_not_called()
        self.assertEqual(self.store.metrics()['daily_used'], 0)

    def test_changed_settings_during_captcha_prevent_continuation(self):
        def apply(vid, letter, required, before_send):
            settings = self.store.settings()
            settings.dry_run = True
            self.store.save_settings(settings)
            before_send()
            self.fail('Sent after settings changed')
        with patch('hh_assistant.web_apply.WebApplication') as web:
            web.return_value.apply.side_effect = apply
            with self.assertRaises(InterruptedError):
                self.worker.apply_web('42', self.control)
        self.assertEqual(self.store.metrics()['daily_used'], 0)

    def use_browser_transport(self):
        self.worker.application_transport = 'browser'
        self.worker.web_control = self.control

    def test_automatic_send_uses_browser_and_records_one_attempt(self):
        self.use_browser_transport()
        def apply(vid, letter, required, before_send):
            before_send()
            return []
        with patch('hh_assistant.web_apply.WebApplication') as web:
            web.return_value.apply.side_effect = apply
            self.worker.send(self.store.vacancy('42'), {}, 'token', self.store.settings())
            web.return_value.apply.assert_called_once()
        self.hh.apply_verified.assert_not_called()
        self.assertEqual(self.store.vacancy('42')['status'], 'applied')
        self.assertEqual(self.store.metrics()['daily_used'], 1)
        self.assertIsNone(self.control.thread)

    def test_process_keeps_uncertain_browser_send_locked(self):
        self.use_browser_transport()
        self.hh.vacancy.return_value = {'id': '42'}
        def apply(vid, letter, required, before_send):
            before_send()
            raise TimeoutError('No confirmation')
        with patch('hh_assistant.web_apply.WebApplication') as web:
            web.return_value.apply.side_effect = apply
            self.worker.process({'id': '42'}, self.store.settings(), 'token', {}, Mock(), 'Test')
            self.worker.process({'id': '42'}, self.store.settings(), 'token', {}, Mock(), 'Test')
            web.return_value.apply.assert_called_once()
        self.assertEqual(self.store.vacancy('42')['status'], 'needs_review')
        self.hh.apply_verified.assert_not_called()

    def test_unauthorized_browser_falls_back_to_api_before_reserving_send(self):
        from hh_assistant.web_apply import WebSessionRequired
        self.use_browser_transport()
        self.hh.vacancy.return_value = {'id': '42', 'has_test': False}
        with patch('hh_assistant.web_apply.WebApplication') as web:
            web.return_value.apply.side_effect = WebSessionRequired('Login required')
            self.worker.send(self.store.vacancy('42'), {'id': '42'}, 'token', self.store.settings())
        self.hh.apply_verified.assert_called_once()
        self.assertEqual(self.store.vacancy('42')['status'], 'applied')
        self.assertEqual(self.store.metrics()['daily_used'], 1)

    def test_session_error_after_send_started_does_not_fall_back_to_api(self):
        from hh_assistant.web_apply import WebSessionRequired
        self.use_browser_transport()
        def apply(vid, letter, required, before_send):
            before_send()
            raise WebSessionRequired('Session changed after click')
        with patch('hh_assistant.web_apply.WebApplication') as web:
            web.return_value.apply.side_effect = apply
            with self.assertRaises(WebSessionRequired):
                self.worker.send(self.store.vacancy('42'), {'id': '42'}, 'token', self.store.settings())
        self.hh.apply_verified.assert_not_called()
        self.assertEqual(self.store.vacancy('42')['status'], 'needs_review')

    def test_automatic_stop_before_browser_submit_prevents_send(self):
        self.use_browser_transport()
        def apply(vid, letter, required, before_send):
            self.worker.stop()
            before_send()
            self.fail('Sent after stop')
        with patch('hh_assistant.web_apply.WebApplication') as web:
            web.return_value.apply.side_effect = apply
            with self.assertRaises(InterruptedError):
                self.worker.send(self.store.vacancy('42'), {}, 'token', self.store.settings())
        self.assertEqual(self.store.metrics()['daily_used'], 0)

    def test_inline_operation_does_not_replace_active_captcha(self):
        ready = threading.Event()
        def operation(control):
            control._set(stage='captcha')
            ready.set()
            return control._wait_answer(timeout=2)
        self.control.start_operation(operation)
        self.assertTrue(ready.wait(2))
        try:
            with self.assertRaises(ValueError):
                self.control.run_inline(lambda c: self.fail('Replaced active CAPTCHA'))
        finally:
            self.control.stop()
            self.control.thread.join(2)

    def test_success_clears_earlier_challenge_for_same_vacancy(self):
        url = 'https://hh.ru/account/captcha?state=old-read'
        self.worker.set_captcha_url(url)
        self.store.set_json('pending_worker_captcha', {'vacancy_id': '42', 'captcha_url': url})
        self.store.upsert_vacancy({'id': '42', 'name': 'DevOps', 'captcha_url': 'https://hh.ru/account/captcha?state=new-post'})
        self.worker.mark_applied(self.store.vacancy('42'))
        self.assertEqual(self.worker.status()['captcha_url'], '')
        self.assertEqual(self.store.get_json('pending_worker_captcha'), {})

    def test_analyzed_browser_application_does_not_reload_via_api(self):
        self.use_browser_transport()
        def apply(vid, letter, required, before_send):
            before_send()
            return []
        with patch('hh_assistant.web_apply.WebApplication') as web:
            web.return_value.apply.side_effect = apply
            self.worker.process({'id': '42'}, self.store.settings(), 'token', {}, Mock(), 'Test')
        self.hh.vacancy.assert_not_called()
        self.hh.apply_verified.assert_not_called()
        self.assertEqual(self.store.vacancy('42')['status'], 'applied')
