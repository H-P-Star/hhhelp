import json
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from hh_assistant.captcha_browser import CaptchaBrowser
from hh_assistant.captcha_solver import CaptchaSolver
from hh_assistant.clients import CaptchaReadError, LMStudioClient
from hh_assistant.config import Settings
from hh_assistant.server import Application
from hh_assistant.store import Store


class CaptchaClientTests(unittest.TestCase):
    def test_image_request_preserves_cyrillic_and_disables_reasoning(self):
        transport = Mock()
        transport.request.return_value = {'choices': [{'message': {'content': json.dumps({'text': 'ЁЖ 83Я'})}}]}
        image = 'data:image/png;base64,fixture'
        self.assertEqual(LMStudioClient('http://local/v1', 'model', transport).read_captcha(image), 'ЁЖ 83Я')
        params = transport.request.call_args.kwargs
        payload = params['json_body']
        self.assertEqual(payload['messages'][0]['content'][1]['image_url']['url'], image)
        self.assertNotIn('response_format', payload)
        self.assertEqual(payload['reasoning_effort'], 'none')
        self.assertFalse(params['retry_network'])
        self.assertLessEqual(payload['max_tokens'], 128)

    def test_invalid_answer_is_not_submitted_as_instruction_or_explanation(self):
        transport = Mock()
        client = LMStudioClient('http://local/v1', 'model', transport)
        for text in ('Ответ: АБВ', 'Я' * 65, 123, None):
            with self.subTest(text=text):
                transport.request.return_value = {'choices': [{'message': {'content': json.dumps({'text': text})}}]}
                with self.assertRaises(CaptchaReadError):
                    client.read_captcha('data:image/png;base64,fixture')

    def test_malformed_json_is_an_unreadable_answer(self):
        transport = Mock()
        client = LMStudioClient('http://local/v1', 'model', transport)
        for content in ('{"text":', '[]', 'null'):
            with self.subTest(content=content):
                transport.request.return_value = {'choices': [{'message': {'content': content}}]}
                with self.assertRaises(CaptchaReadError):
                    client.read_captcha('data:image/png;base64,fixture')

    def test_attempt_setting_is_bounded(self):
        self.assertEqual(Settings.from_dict({'captcha_max_attempts': 99}).captcha_max_attempts, 5)
        self.assertEqual(Settings.from_dict({'captcha_max_attempts': 0}).captcha_max_attempts, 1)


class CaptchaSolverTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Store(directory.name + '/test.sqlite')
        self.store.save_settings(Settings(auto_solve_captcha=True, captcha_max_attempts=2))
        self.control = CaptchaBrowser(self.store)
        self.control.thread = threading.current_thread()
        self.solver = CaptchaSolver(self.control)
        self.page = Mock()
        self.page.url = 'https://hh.ru/vacancy/fixture'
        self.field = self.page.locator.return_value.first
        self.field.is_visible.return_value = True
        self.image = 'image-1'
        self.solver.picture_data = Mock(side_effect=lambda page: self.image)
        def renew(page, image):
            self.image += '-new'
        self.solver.renew = Mock(side_effect=renew)
        self.before_submit = Mock()

    def test_rejection_refreshes_image_before_next_model_call(self):
        self.solver.wait_result = Mock(side_effect=[False, True])
        with patch('hh_assistant.captcha_solver.LMStudioClient') as lm:
            lm.return_value.read_captcha.side_effect = ['wrong', 'right']
            self.solver.solve(self.page, self.before_submit)
            images = [call.args[0] for call in lm.return_value.read_captcha.call_args_list]
        self.assertEqual(images, ['image-1', 'image-1-new'])
        self.assertEqual([call.args[0] for call in self.field.fill.call_args_list], ['wrong', 'right'])
        self.solver.renew.assert_called_once()

    def test_budget_exhaustion_allows_manual_takeover_during_cooldown(self):
        self.solver.wait_result = Mock(side_effect=[False, False, True])
        self.control._wait_answer = Mock(return_value='human')
        def take_over(page, image, seconds):
            self.control.manual_only.set()
            return False
        self.solver.cooldown = Mock(side_effect=take_over)
        with patch('hh_assistant.captcha_solver.LMStudioClient') as lm:
            lm.return_value.read_captcha.return_value = 'wrong'
            self.solver.solve(self.page, self.before_submit)
            self.assertEqual(lm.return_value.read_captcha.call_count, 2)
        self.assertEqual(self.solver.renew.call_count, 2)
        self.control._wait_answer.assert_called_once()
        self.assertEqual(self.field.fill.call_args.args[0], 'human')
        self.assertEqual(self.control.status()['solver'], 'manual')
        self.solver.cooldown.assert_called_once_with(self.page, 'image-1-new-new', 60)

    def test_exhausted_budget_retries_new_image_after_cooldown(self):
        self.solver.wait_result = Mock(side_effect=[False, False, True])
        self.solver.cooldown = Mock(return_value=True)
        with patch('hh_assistant.captcha_solver.LMStudioClient') as lm:
            lm.return_value.read_captcha.side_effect = ['wrong', 'wrong', 'right']
            self.solver.solve(self.page, self.before_submit)
        self.solver.cooldown.assert_called_once()
        self.assertEqual(self.field.fill.call_args.args[0], 'right')
        self.assertEqual(self.solver.renew.call_count, 3)

    def test_stop_interrupts_cooldown_before_next_attempt(self):
        self.page.wait_for_timeout.side_effect = lambda delay: self.control.stop()
        with self.assertRaises(InterruptedError):
            self.solver.cooldown(self.page, self.image, 60)
        self.field.fill.assert_not_called()

    def test_manual_takeover_interrupts_cooldown(self):
        self.page.wait_for_timeout.side_effect = lambda delay: self.control.use_manual_input()
        self.assertFalse(self.solver.cooldown(self.page, self.image, 60))
        self.assertEqual(self.control.status()['stage'], 'captcha')

    def test_plain_text_response_preserves_random_cyrillic(self):
        transport = Mock()
        transport.request.return_value = {'choices': [{'message': {'content': 'ЁЖЫФ эяпщ'}}]}
        self.assertEqual(LMStudioClient('http://local/v1', 'model', transport).read_captcha('data:image/png;base64,fixture'), 'ЁЖЫФ эяпщ')

    def test_model_recovers_after_outage_without_human_input(self):
        self.solver.wait_result = Mock(return_value=True)
        self.control._wait_answer = Mock(side_effect=AssertionError('Must not request human input'))
        self.solver.cooldown = Mock(return_value=True)
        with patch('hh_assistant.captcha_solver.LMStudioClient') as lm:
            lm.return_value.read_captcha.side_effect = [TimeoutError(), 'model']
            self.solver.solve(self.page, self.before_submit)
            self.assertEqual(lm.return_value.read_captcha.call_count, 2)
        self.solver.cooldown.assert_called_once()
        self.field.fill.assert_called_once_with('model')
        self.solver.renew.assert_not_called()

    def test_repeated_model_outages_increase_delay_and_never_submit(self):
        delays = []
        def wait(page, image, seconds, reason=''):
            delays.append(seconds)
            if len(delays) == 7:
                self.control.stop()
                raise InterruptedError()
            return True
        self.solver.cooldown = Mock(side_effect=wait)
        with patch('hh_assistant.captcha_solver.LMStudioClient') as lm:
            lm.return_value.read_captcha.side_effect = ConnectionError()
            with self.assertRaises(InterruptedError):
                self.solver.solve(self.page, self.before_submit)
        self.assertEqual(delays, [30, 60, 120, 240, 480, 900, 900])
        self.field.fill.assert_not_called()

    def test_unreadable_answer_renews_before_retry_without_submission(self):
        self.solver.wait_result = Mock(return_value=True)
        with patch('hh_assistant.captcha_solver.LMStudioClient') as lm:
            lm.return_value.read_captcha.side_effect = [CaptchaReadError('invalid OCR'), 'right']
            self.solver.solve(self.page, self.before_submit)
            images = [call.args[0] for call in lm.return_value.read_captcha.call_args_list]
        self.assertEqual(images, ['image-1', 'image-1-new'])
        self.field.fill.assert_called_once_with('right')
        self.solver.renew.assert_called_once()

    def test_manual_takeover_discards_pending_model_answer(self):
        self.solver.wait_result = Mock(return_value=True)
        def predict(image):
            state = self.control.use_manual_input()
            self.control.submit('human', state['revision'])
            return 'model'
        with patch('hh_assistant.captcha_solver.LMStudioClient') as lm:
            lm.return_value.read_captcha.side_effect = predict
            self.solver.solve(self.page, self.before_submit)
        self.field.fill.assert_called_once_with('human')

    def test_close_during_recognition_prevents_submission(self):
        def predict(image):
            self.control.stop()
            return 'model'
        with patch('hh_assistant.captcha_solver.LMStudioClient') as lm:
            lm.return_value.read_captcha.side_effect = predict
            with self.assertRaises(InterruptedError):
                self.solver.solve(self.page, self.before_submit)
        self.field.fill.assert_not_called()

    def test_changed_image_discards_stale_recognition(self):
        self.solver.wait_result = Mock(return_value=True)
        def predict(image):
            if image == 'image-1':
                self.image = 'image-2'
                return 'stale'
            return 'fresh'
        with patch('hh_assistant.captcha_solver.LMStudioClient') as lm:
            lm.return_value.read_captcha.side_effect = predict
            self.solver.solve(self.page, self.before_submit)
        self.field.fill.assert_called_once_with('fresh')

    def test_unconfirmed_result_does_not_refresh_or_retry_automatically(self):
        self.solver.wait_result = Mock(side_effect=[None, True])
        self.control._wait_answer = Mock(return_value='human')
        with patch('hh_assistant.captcha_solver.LMStudioClient') as lm:
            lm.return_value.read_captcha.return_value = 'model'
            self.solver.solve(self.page, self.before_submit)
            lm.return_value.read_captcha.assert_called_once()
        self.solver.renew.assert_not_called()
        self.assertEqual(self.field.fill.call_args.args[0], 'human')

    def test_temporarily_hidden_field_is_not_success_before_rejection(self):
        self.page.url = 'https://hh.ru/account/captcha?state=fixture'
        self.field.is_visible.return_value = False
        feedback = {}
        self.page.wait_for_timeout.side_effect = lambda delay: feedback.update(status=403)
        self.assertFalse(self.solver.wait_result(self.page, self.field, self.image, feedback))

    def test_missing_field_on_challenge_url_is_not_success(self):
        self.page.url = 'https://hh.ru/account/captcha?state=fixture'
        self.field.is_visible.return_value = False
        self.assertIsNone(self.solver.wait_result(self.page, self.field, self.image, {'status': 200}))

    def test_stable_absence_after_navigation_confirms_challenge(self):
        self.page.url = 'https://hh.ru/'
        self.field.is_visible.return_value = False
        self.assertTrue(self.solver.wait_result(self.page, self.field, self.image, {'status': 200}))

    def test_api_redirect_confirms_without_waiting_for_destination_dom(self):
        self.page.url = 'https://hh.ru/'
        self.field.is_visible.side_effect = TimeoutError('Destination scripts still loading')
        self.assertTrue(self.solver.wait_result(self.page, self.field, self.image, {'status': 302}, standalone=True))
        self.field.is_visible.assert_not_called()

    def test_standalone_redirect_race_does_not_query_old_image(self):
        self.page.url = 'https://hh.ru/account/captcha?state=fixture'
        feedback = {'status': 200}
        self.page.wait_for_timeout.side_effect = lambda delay: feedback.update(redirected=True)
        self.assertTrue(self.solver.wait_result(self.page, self.field, self.image, feedback, standalone=True))
        self.field.is_visible.assert_not_called()
        self.solver.picture_data.assert_not_called()

    def test_accepted_captcha_survives_press_navigation_timeout(self):
        self.page.url = 'https://hh.ru/account/captcha?state=fixture'
        handlers = {}
        self.page.on.side_effect = lambda event, handler: handlers.update({event: handler})
        def send(*args, **kwargs):
            response = Mock(url='https://hh.ru/account/captcha', status=302,
                            headers={'location': 'https://hh.ru/'})
            response.request.method = 'POST'
            handlers['response'](response)
            raise TimeoutError('Destination load delayed')
        self.field.press.side_effect = send
        with patch('hh_assistant.captcha_solver.LMStudioClient') as lm:
            lm.return_value.read_captcha.return_value = 'model'
            self.solver.solve(self.page, self.before_submit)
            lm.return_value.read_captcha.assert_called_once()
        self.field.fill.assert_called_once_with('model')
        self.solver.renew.assert_not_called()

    def test_press_timeout_without_hh_response_does_not_retry_submission(self):
        self.field.press.side_effect = TimeoutError('No response')
        with patch('hh_assistant.captcha_solver.LMStudioClient') as lm:
            lm.return_value.read_captcha.return_value = 'model'
            with self.assertRaises(TimeoutError):
                self.solver.solve(self.page, self.before_submit)
        self.field.fill.assert_called_once_with('model')
        self.solver.renew.assert_not_called()


class CaptchaAutostartTests(unittest.TestCase):
    def test_repeated_api_challenge_backs_off_without_disabling_recognition(self):
        with tempfile.TemporaryDirectory() as directory:
            app = Application(directory + '/test.sqlite')
            settings = app.store.settings()
            settings.auto_solve_captcha = True
            app.store.save_settings(settings)
            app.store.set_json('worker_enabled', True)
            app.worker.set_captcha_url('https://hh.ru/account/captcha?state=fixture')
            app.captcha_browser = Mock()
            app.captcha_browser.thread = None
            app.captcha_browser.status.return_value = {'running': False}
            for _ in range(4):
                app.open_worker_captcha()
            self.assertEqual([c.kwargs['automatic'] for c in app.captcha_browser.start.call_args_list], [True] * 4)
            self.assertEqual([c.kwargs['initial_delay'] for c in app.captcha_browser.start.call_args_list], [0, 0, 0, 60])

    def test_stopping_search_cancels_delayed_captcha_before_browser_launch(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(directory + '/test.sqlite')
            control = CaptchaBrowser(store)
            control._run = Mock()
            control.closed.wait = Mock(return_value=False)
            control._thread('https://hh.ru/account/captcha?state=fixture', '', 60)
            control._run.assert_not_called()
            self.assertEqual(control.status()['stage'], 'closed')

    def test_manual_completion_resets_automatic_chain_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            app = Application(directory + '/test.sqlite')
            app.store.set_json('captcha_auto_chain', {'count': 3})
            app.captcha_browser._set(solver='manual')
            app.resume_after_captcha()
            self.assertEqual(app.store.get_json('captcha_auto_chain'), {})
