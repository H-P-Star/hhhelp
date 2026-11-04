import json
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
from unittest.mock import Mock, patch

from hh_assistant.clients import ApiError, HHClient, LMStudioClient
from hh_assistant.config import Settings
from hh_assistant.store import Store
from hh_assistant.worker import HHChallengeRequired, Worker


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.store = Store(self.directory.name + '/db.sqlite')
        self.settings = Settings(resume_id='resume-1', pages=1, dry_run=False, auto_apply=True, daily_apply_limit=2)
        self.store.save_settings(self.settings)
        self.store.save_token({'access_token': 'test-token'})
        self.hh = Mock()
        self.hh.get.return_value = {'title': 'SRE'}
        self.hh.me.return_value = {'first_name': 'Test'}
        self.hh.search.return_value = {'pages': 1, 'found': 0, 'items': []}
        self.hh.vacancy.return_value = {'id': '42', 'name': 'SRE', 'employer': {}, 'response_letter_required': True}
        self.worker = Worker(self.store, self.hh)

    def row(self, vid='42', **changes):
        self.store.upsert_vacancy({'id': vid, 'name': 'SRE', 'score': 84, 'status': 'ready', 'analysis_resume_id': 'resume-1', 'letter': 'Моё письмо', 'search_query': 'SRE', **changes})
        return self.store.vacancy(vid)

    def test_legacy_rejected_vacancy_is_not_reanalyzed_or_bumped(self):
        original = self.row(score=0, status='below_threshold', analysis_resume_id='')
        with patch('hh_assistant.worker.LMStudioClient') as lm:
            self.worker.run_once()
            lm.return_value.analyze.assert_not_called()
        self.assertEqual(self.store.vacancy('42'), original)
        self.hh.vacancy.assert_not_called()

    def test_search_runs_before_saved_queue(self):
        self.row()
        self.worker.run_once()
        calls = [c[0] for c in self.hh.mock_calls]
        self.assertLess(calls.index('search'), calls.index('vacancy'))

    def test_search_change_resets_page_cursor(self):
        self.store.set_json('search_signature', self.worker.search_signature(self.settings))
        self.store.set_json('search_page_cursor', 8)
        self.settings.search_text = 'Linux'
        self.store.save_settings(self.settings)
        self.worker.run_once()
        self.assertEqual(self.hh.search.call_args.args[2], 0)

    def test_combined_search_deduplicates_and_records_source(self):
        self.settings.search_mode = 'combined'
        self.settings.dry_run = True
        self.store.save_settings(self.settings)
        self.hh.search.return_value = {'found': 1, 'pages': 1, 'items': [{'id': '42', 'name': 'SRE'}]}
        self.hh.search_for_resume.return_value = {'found': 2, 'pages': 1, 'items': [{'id': '42', 'name': 'SRE'}, {'id': '43', 'name': 'Linux engineer'}]}
        with patch('hh_assistant.worker.LMStudioClient') as lm, patch.object(self.worker.stop_event, 'wait'):
            lm.return_value.analyze.return_value = {'score': 84, 'cover_letter': 'Письмо'}
            self.worker.run_once()
            self.assertEqual(lm.return_value.analyze.call_count, 2)
        self.assertEqual(self.store.vacancy('42')['search_source'], 'keywords')
        self.assertEqual(self.store.vacancy('43')['search_source'], 'resume')
        self.assertEqual(self.worker.state['cycle_new'], 2)

    def test_unavailable_resume_source_is_visible_and_keyword_search_survives(self):
        self.settings.search_mode = 'combined'
        self.store.save_settings(self.settings)
        self.hh.search_for_resume.side_effect = ApiError(403, 'access denied')
        self.worker.run_once()
        self.hh.search.assert_called_once()
        self.assertIn('HTTP 403', self.worker.state['source_errors'][0])

    def test_ready_applies_without_reanalysis_or_search_result(self):
        self.row()
        with patch('hh_assistant.worker.LMStudioClient') as lm:
            self.worker.run_once()
            lm.return_value.analyze.assert_not_called()
        self.hh.apply_verified.assert_called_once()
        self.assertEqual(self.hh.apply_verified.call_args.args[3], 'Моё письмо')
        self.assertEqual(self.store.vacancy('42')['status'], 'applied')
        self.worker.run_once()
        self.hh.apply_verified.assert_called_once()

    def test_archived_vacancy_is_not_sent_or_retried(self):
        self.row()
        self.hh.vacancy.return_value['archived'] = True
        self.worker.run_once()
        self.assertEqual(self.store.vacancy('42')['status'], 'archived')
        self.assertEqual(self.store.metrics()['daily_used'], 0)
        self.worker.run_once()
        self.hh.apply_verified.assert_not_called()
        with self.assertRaises(ValueError): self.worker.action('42', 'apply', {})

    def test_archived_new_vacancy_skips_model(self):
        self.row(analysis_resume_id='')
        self.hh.vacancy.return_value['archived'] = True
        with patch('hh_assistant.worker.LMStudioClient') as lm:
            self.worker.run_once()
            lm.return_value.analyze.assert_not_called()
        self.assertEqual(self.store.vacancy('42')['status'], 'archived')

    def test_lower_threshold_promotes_saved_vacancy(self):
        self.row(status='below_threshold', score=65)
        self.settings.match_threshold = 60
        self.settings.dry_run = True
        self.store.save_settings(self.settings)
        self.worker.run_once()
        self.assertEqual(self.store.vacancy('42')['status'], 'ready')
        self.hh.apply_verified.assert_not_called()

    def test_changed_resume_reanalyzes_but_preserves_user_metadata(self):
        self.row(favorite=1, notes='Позвонить')
        self.settings.resume_id = 'resume-2'
        self.settings.dry_run = True
        self.store.save_settings(self.settings)
        with patch('hh_assistant.worker.LMStudioClient') as lm:
            lm.return_value.analyze.return_value = {'score': 77, 'cover_letter': 'Новое письмо', 'requirements': []}
            self.worker.run_once()
            lm.return_value.analyze.assert_called_once()
        row = self.store.vacancy('42')
        self.assertEqual(row['analysis_resume_id'], 'resume-2')
        self.assertEqual(row['favorite'], 1)
        self.assertEqual(row['notes'], 'Позвонить')

    def test_manual_dry_run_blocked_and_edited_letter_sent(self):
        self.row()
        self.settings.dry_run = True
        self.store.save_settings(self.settings)
        with self.assertRaisesRegex(ValueError, 'тестовый'):
            self.worker.action('42', 'apply', {})
        self.worker.action('42', 'letter', {'letter': 'Отредактировано'})
        self.settings.dry_run = False
        self.settings.auto_apply = False
        self.store.save_settings(self.settings)
        self.worker.action('42', 'apply', {})
        self.assertEqual(self.hh.apply_verified.call_args.args[3], 'Отредактировано')
        with self.assertRaises(ValueError): self.worker.action('42', 'apply', {})

    def test_skip_restore_and_reanalysis(self):
        self.row()
        self.worker.action('42', 'skip', {})
        self.worker.run_once()
        self.hh.apply_verified.assert_not_called()
        self.worker.action('42', 'restore', {})
        self.assertEqual(self.store.vacancy('42')['status'], 'new')
        self.worker.action('42', 'reanalyze', {})
        self.assertEqual(self.store.vacancy('42')['analysis_resume_id'], '')

    def test_persistent_daily_limit_shared_by_manual_and_auto(self):
        self.settings.daily_apply_limit = 1
        self.store.save_settings(self.settings)
        self.row()
        self.row('43')
        self.worker.action('42', 'apply', {})
        restarted = Worker(Store(self.store.path), self.hh)
        restarted.run_once()
        self.assertEqual(self.store.vacancy('43')['status'], 'ready')
        self.assertEqual(self.store.metrics()['daily_used'], 1)
        with self.assertRaisesRegex(ValueError, 'лимит'): restarted.action('43', 'apply', {})
        self.hh.apply_verified.assert_called_once()

    def test_stop_after_analysis_prevents_send(self):
        self.row(analysis_resume_id='')
        with patch('hh_assistant.worker.LMStudioClient') as lm:
            def analyze(*args):
                self.worker.stop()
                return {'score': 90, 'cover_letter': 'Письмо'}
            lm.return_value.analyze.side_effect = analyze
            self.worker.run_once()
        self.hh.apply_verified.assert_not_called()
        self.assertEqual(self.store.vacancy('42')['status'], 'ready')

    def test_stop_after_reservation_releases_daily_limit(self):
        row = self.row()
        original = self.store.reserve_application
        def reserve(*args):
            attempt = original(*args)
            self.worker.stop()
            return attempt
        with patch.object(self.store, 'reserve_application', side_effect=reserve):
            self.worker.send(row, self.hh.vacancy.return_value, 'token', self.settings)
        self.hh.apply_verified.assert_not_called()
        self.assertEqual(self.store.vacancy('42')['status'], 'ready')
        self.assertEqual(self.store.metrics()['daily_used'], 0)

    def test_ambiguous_failure_is_not_retried(self):
        self.row()
        self.hh.apply_verified.side_effect = urllib.error.URLError('connection lost')
        self.worker.action('42', 'apply', {})
        self.assertEqual(self.store.vacancy('42')['status'], 'needs_review')
        self.worker.run_once()
        self.hh.apply_verified.assert_called_once()
        self.hh.vacancy.return_value['relations'] = ['got_response']
        self.worker.action('42', 'verify', {})
        self.assertEqual(self.store.vacancy('42')['status'], 'applied')

    def test_crash_recovery_preserves_unconfirmed_attempt(self):
        self.row()
        self.store.reserve_application('42', 2)
        restarted = Store(self.store.path)
        restarted.recover_applications()
        self.assertEqual(restarted.vacancy('42')['status'], 'needs_review')
        self.assertEqual(restarted.metrics()['daily_used'], 1)

    def test_failed_test_does_not_consume_limit(self):
        self.row()
        self.hh.apply_verified.side_effect = ApiError(400, 'test required', {'errors': [{'value': 'test_required'}]})
        self.worker.action('42', 'apply', {})
        self.assertEqual(self.store.vacancy('42')['status'], 'manual_test')
        self.assertEqual(self.store.metrics()['daily_used'], 0)

    def test_outcome_tracking_keeps_attribution_and_prevents_auto_send(self):
        self.row()
        self.worker.action('42', 'outcome', {'outcome': 'interview', 'notes': 'В пятницу'})
        self.worker.run_once()
        self.hh.apply_verified.assert_not_called()
        group = self.store.metrics()['groups'][0]
        self.assertEqual((group['resume_id'], group['search_query'], group['interview']), ('resume-1', 'SRE', 1))
        self.worker.action('42', 'outcome', {'outcome': 'offer', 'notes': 'Получен'})
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM outcome_history').fetchone()[0], 2)
        self.assertEqual(self.store.metrics()['groups'][0]['offer'], 1)

    def test_confirmed_outcome_clears_stale_captcha_and_preserves_notes(self):
        url = 'https://hh.ru/account/captcha?state=test'
        self.row(status='error', captcha_url=url, notes='Existing note')
        self.worker.set_captcha_url(url)
        self.store.set_json('pending_manual_captcha:42', {'intent': 'apply', 'captcha_url': url})
        result = self.worker.action('42', 'outcome', {'outcome': 'rejected'})
        self.assertEqual(result['captcha_url'], '')
        self.assertEqual(result['notes'], 'Existing note')
        self.assertEqual(self.worker.status()['captcha_url'], '')
        self.assertEqual(self.store.get_json('pending_manual_captcha:42'), {})
        self.worker.run_once()
        self.hh.apply_verified.assert_not_called()

    def test_outcome_does_not_clear_another_vacancy_challenge(self):
        self.row(status='error', captcha_url='https://hh.ru/account/captcha?state=old')
        active = 'https://hh.ru/account/captcha?state=current'
        self.worker.set_captcha_url(active)
        self.worker.action('42', 'outcome', {'outcome': 'rejected'})
        self.assertEqual(self.worker.status()['captcha_url'], active)

    @staticmethod
    def captcha(state='test'):
        return ApiError(403, 'captcha', {'errors': [{
            'type': 'captcha_required',
            'captcha_url': f'https://hh.ru/account/captcha?state={state}',
        }]})

    def pause_on_captcha(self, before_send=False):
        self.row()
        target = self.hh.vacancy if before_send else self.hh.apply_verified
        target.side_effect = self.captcha()
        with self.assertRaises(HHChallengeRequired):
            self.worker.process({'id': '42'}, self.settings, 'token', {}, Mock(), 'Test')
        target.side_effect = None
        self.hh.reset_mock()
        return Worker(self.store, self.hh)

    def test_automatic_post_resumes_before_any_reads_after_restart(self):
        restarted = self.pause_on_captcha()
        with patch('hh_assistant.worker.LMStudioClient') as lm:
            restarted.run_once()
            lm.return_value.analyze.assert_not_called()
        self.assertEqual(self.hh.mock_calls[0][0], 'apply_verified')
        self.hh.vacancy.assert_not_called()
        self.hh.apply_verified.assert_called_once()
        self.assertEqual(self.store.vacancy('42')['status'], 'applied')
        self.assertEqual(self.store.get_json('pending_worker_captcha'), {})

    def test_read_captcha_resumes_vacancy_before_search(self):
        restarted = self.pause_on_captcha(before_send=True)
        restarted.run_once()
        self.assertEqual([c[0] for c in self.hh.mock_calls[:2]], ['vacancy', 'apply_verified'])
        self.assertEqual(self.store.vacancy('42')['status'], 'applied')

    def test_repeated_post_captcha_keeps_pending_action_and_stops_reads(self):
        restarted = self.pause_on_captcha()
        self.hh.apply_verified.side_effect = self.captcha('new')
        with self.assertRaises(HHChallengeRequired):
            restarted.run_once()
        self.assertEqual([c[0] for c in self.hh.mock_calls], ['apply_verified'])
        pending = self.store.get_json('pending_worker_captcha')
        self.assertEqual(pending['captcha_url'], HHClient.captcha_url(self.captcha('new')))
        self.assertEqual(pending['vacancy']['id'], '42')
        self.assertEqual(self.store.metrics()['daily_used'], 0)

    def test_disabled_auto_apply_does_not_resume_post(self):
        restarted = self.pause_on_captcha()
        self.settings.auto_apply = False
        self.store.save_settings(self.settings)
        restarted.run_once()
        self.hh.apply_verified.assert_not_called()
        self.assertEqual(self.store.vacancy('42')['status'], 'ready')

    def test_changed_resume_discards_saved_vacancy_before_reanalysis(self):
        restarted = self.pause_on_captcha()
        self.settings.resume_id = 'resume-2'
        self.settings.dry_run = True
        self.store.save_settings(self.settings)
        with patch('hh_assistant.worker.LMStudioClient') as lm:
            lm.return_value.analyze.return_value = {'score': 70, 'cover_letter': 'New letter'}
            restarted.run_once()
        self.hh.vacancy.assert_called_once()
        self.hh.apply_verified.assert_not_called()
        self.assertEqual(self.store.vacancy('42')['analysis_resume_id'], 'resume-2')

    def test_verify_does_not_clear_another_vacancy_challenge(self):
        self.row(status='needs_review')
        self.hh.vacancy.return_value['relations'] = ['got_response']
        active = 'https://hh.ru/account/captcha?state=another'
        self.worker.set_captcha_url(active)
        self.worker.action('42', 'verify', {})
        self.assertEqual(self.store.vacancy('42')['status'], 'applied')
        self.assertEqual(self.worker.status()['captcha_url'], active)

    def test_captcha_during_ambiguous_send_check_cannot_enable_resend(self):
        transport = Mock()
        transport.request.side_effect = [urllib.error.URLError('connection lost'), self.captcha()]
        hh = HHClient(transport)
        self.row()
        with self.assertRaises(urllib.error.URLError) as error:
            hh.apply_verified('token', 'resume-1', '42')
        self.hh.apply_verified.side_effect = error.exception
        self.worker.action('42', 'apply', {})
        self.assertEqual(self.store.vacancy('42')['status'], 'needs_review')
        self.worker.run_once()
        self.hh.apply_verified.assert_called_once()

    def test_atomic_reservation_allows_only_one_sender(self):
        self.row()
        stores = [Store(self.store.path), Store(self.store.path)]
        barrier = threading.Barrier(2)
        results = []
        def claim(store):
            barrier.wait()
            try: results.append(store.reserve_application('42', 2))
            except ValueError: results.append(None)
        threads = [threading.Thread(target=claim, args=(store,)) for store in stores]
        for thread in threads: thread.start()
        for thread in threads: thread.join()
        self.assertEqual(sum(result is not None for result in results), 1)

    def test_transient_cycle_failure_recovers(self):
        calls = []
        def cycle():
            calls.append(True)
            if len(calls) == 1: raise ApiError(503, 'temporary')
            self.worker.stop()
        self.worker.run_once = cycle
        with patch.object(self.worker.stop_event, 'wait') as wait:
            self.worker._loop()
        self.assertEqual(len(calls), 2)
        self.assertEqual(wait.call_args_list[0].args, (15,))
        self.assertEqual(self.worker.state['last_error'], '')


class ClientSafetyTests(unittest.TestCase):
    def test_uncertain_post_is_sent_once(self):
        hh = HHClient(Mock())
        hh.apply = Mock(side_effect=urllib.error.URLError('timeout'))
        hh.vacancy = Mock(return_value={'relations': []})
        with self.assertRaises(urllib.error.URLError): hh.apply_verified('token', 'resume', '42')
        hh.apply.assert_called_once()

    def test_search_scopes_and_resume_filters(self):
        transport = Mock()
        hh = HHClient(transport)
        settings = Settings(resume_id='my-resume', salary=140000, remote_only=True)
        hh.search('token', settings, 0)
        self.assertEqual(transport.request.call_args.kwargs['params']['search_field'], 'name')
        hh.search_for_resume('token', settings, 0)
        args = transport.request.call_args
        self.assertTrue(args.args[1].endswith('/resumes/my-resume/similar_vacancies'))
        params = args.kwargs['params']
        self.assertNotIn('text', params)
        self.assertEqual(params['salary'], 140000)
        self.assertEqual(params['work_format'], 'REMOTE')
        self.assertEqual(params['order_by'], 'relevance')

    def test_blank_keyword_query_does_not_search_every_profession(self):
        transport = Mock()
        with self.assertRaises(ValueError): HHClient(transport).search('token', Settings(search_text='  '), 0)
        transport.request.assert_not_called()

    def test_stop_callback_prevents_post(self):
        hh = HHClient(Mock())
        def stopped(): raise InterruptedError('stopped')
        with self.assertRaises(InterruptedError):
            hh.apply_verified('token', 'resume', '42', before_send=stopped)
        hh.http.request.assert_not_called()

    def test_invented_evidence_is_flagged(self):
        transport = Mock()
        result = {'score': 80, 'requirements': [{'requirement': 'K8s', 'importance': 'required', 'evidence': 'Пять лет Kubernetes', 'gap': '', 'match': 'met'}]}
        transport.request.return_value = {'choices': [{'message': {'content': json.dumps(result)}}]}
        analysis = LMStudioClient('http://unused', 'test', transport).analyze({'skills': 'Linux'}, {'name': 'SRE'})
        self.assertEqual(analysis['requirements'][0]['match'], 'unknown')
        self.assertEqual(analysis['requirements'][0]['evidence'], '')

    def test_legacy_database_migration_preserves_letter(self):
        with tempfile.TemporaryDirectory() as directory:
            path = directory + '/old.sqlite'
            with sqlite3.connect(path) as db:
                db.execute('CREATE TABLE vacancies (id TEXT PRIMARY KEY, name TEXT NOT NULL, employer TEXT, url TEXT, score INTEGER, verdict TEXT, strengths TEXT, gaps TEXT, letter TEXT, status TEXT NOT NULL, error TEXT, published_at TEXT, updated_at TEXT NOT NULL)')
                db.execute("INSERT INTO vacancies(id,name,letter,status,updated_at) VALUES('1','SRE','Старое письмо','ready','2026-01-01')")
            store = Store(path)
            self.assertEqual(store.vacancy('1')['letter'], 'Старое письмо')
            self.assertEqual(store.vacancy('1')['requirements'], [])
            self.assertEqual(store.vacancy('1')['favorite'], 0)


if __name__ == '__main__': unittest.main()
