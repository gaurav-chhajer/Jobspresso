"""Failure emails: one per problem, a daily reminder and a recovery note. Nothing is sent."""

import os
import smtplib
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests

from backend import failure_alerts as alerts
from scripts import check_production, hosted_release, run_cloud_worker as worker, worker_services

NOW = datetime(2027, 1, 1, 12, tzinfo=timezone.utc).timestamp()


def stamp(hours=0):
    return datetime.fromtimestamp(NOW - hours * 3600, timezone.utc).isoformat()


def status(percent=10, paused=False, **workers):
    rows = dict(fetch=dict(state='failed', updated_at=stamp(), last_success_at=stamp()),
                score=dict(state='idle', updated_at=stamp()), catalog=dict(state='idle', updated_at=stamp()))
    rows.update(workers)
    return dict(storage=dict(used_bytes=1, limit_bytes=1, percent=percent), workers=rows, email_paused=paused)


class RuleTests(unittest.TestCase):
    def keys(self, value):
        return set(alerts.hosted_problems(value, NOW)[0])

    def test_healthy_and_each_failure(self):
        self.assertEqual(self.keys(status()), set())  # Some boards are always waiting to retry.
        self.assertEqual(self.keys(status(85)), {'storage_warning'})
        self.assertEqual(self.keys(status(100, True)), {'storage_full', 'email_paused'})
        self.assertEqual(self.keys(status(score=dict(state='idle', updated_at=stamp(4)))), {'score_stopped'})
        self.assertEqual(self.keys(status(score=dict(state='failed', updated_at=stamp()))), {'score_failing'})
        self.assertEqual(self.keys(status(fetch=dict(state='idle', updated_at=stamp(), last_success_at=stamp(5)))),
                         {'fetch_failing'})
        old = dict(state='idle', updated_at=stamp(9), last_success_at=stamp(9))
        self.assertEqual(self.keys(status(fetch=old, score=old, catalog=old)), {'worker_silent'})
        self.assertEqual(self.keys(dict(status(), workers={})), {'worker_silent'})

    def test_one_email_then_reminder_then_recovery(self):
        sent = []
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'state.json'
            def run(problems, at, undecided=()):
                return alerts.process(path, problems, at, lambda *mail: sent.append(mail), undecided)
            problem = {'storage_full': 'Storage is full.'}
            self.assertTrue(run(problem, NOW))
            self.assertFalse(run(problem, NOW + 300))
            self.assertFalse(run({}, NOW + 600, {'storage_full'}))
            self.assertTrue(run(problem, NOW + alerts.REMINDER_SECONDS))
            self.assertTrue(run({}, NOW + alerts.REMINDER_SECONDS + 300))
            self.assertFalse(run({}, NOW + alerts.REMINDER_SECONDS + 600))
        self.assertEqual(len(sent), 3)
        self.assertIn('Storage is full.', sent[0][1])
        self.assertIn('working again', sent[2][0])

    def test_brief_outage_is_silent_and_flapping_failure_is_still_reported(self):
        send = MagicMock()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'state.json'
            alerts.process(path, alerts.site_problem(502), NOW, send)
            alerts.process(path, {}, NOW + 300, send)
            send.assert_not_called()
            failing = {'score_failing': 'Scoring keeps failing.'}
            alerts.process(path, failing, NOW, send)
            alerts.process(path, {}, NOW + 900, send, {'score_failing'})
            alerts.process(path, failing, NOW + 1800, send)
            send.assert_called_once()

    def test_failed_email_is_tried_again(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'state.json'
            with self.assertRaises(smtplib.SMTPException):
                alerts.process(path, {'x': 'Problem.'}, NOW, MagicMock(side_effect=smtplib.SMTPException))
            send = MagicMock()
            self.assertTrue(alerts.process(path, {'x': 'Problem.'}, NOW + 300, send))
            send.assert_called_once()


class WorkerServiceTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.data = Path(folder.name)
        sender = patch.object(alerts, 'send_email')
        self.send = sender.start()
        self.addCleanup(sender.stop)
        disk = patch.object(worker_services.shutil, 'disk_usage', return_value=MagicMock(free=10**12))
        self.disk = disk.start()
        self.addCleanup(disk.stop)

    def test_stopped_loop_and_low_disk_are_reported_at_once(self):
        client, seen, stop = MagicMock(), set(), threading.Event()
        client.call.return_value = status()
        loop = threading.Thread(target=stop.wait, name='hosted-fetch')
        loop.start()
        worker_services.check(client, self.data, seen, NOW)
        self.send.assert_not_called()
        stop.set()
        loop.join()
        self.disk.return_value.free = 5
        worker_services.check(client, self.data, seen, NOW)
        text = self.send.call_args.args[1]
        self.assertIn('fetching agent stopped', text)
        self.assertIn('free disk space', text)

    def test_site_failure_is_reported_without_private_details(self):
        client = MagicMock()
        for at in (NOW, NOW + 600):
            client.call.side_effect = requests.ConnectionError('private host')
            worker_services.check(client, self.data, set(), at)
        self.send.assert_called_once()
        self.assertNotIn('private', self.send.call_args.args[1])

    def test_unexpected_stop_sends_but_deliberate_stop_does_not(self):
        with patch.dict(os.environ, ALERT_EMAIL='owner@example.test'):
            for code, sent in ((130, 0), (1, 1)):
                services = worker_services.Services(self.data)
                services.threads = []
                services.finish(code)
                self.assertEqual(self.send.call_count, sent)
        with patch.dict(os.environ, ALERT_EMAIL=''), self.assertLogs(worker_services.logger, level='ERROR'):
            services = worker_services.Services(self.data)
            self.assertEqual([thread.name for thread in services.threads], ['worker-support'])

    def test_support_failures_are_logged_and_retried(self):
        stop = MagicMock()
        stop.is_set.return_value = False
        stop.wait.side_effect = [False, True]
        client = MagicMock()
        client.call.side_effect = worker.HostedOperationError(503)
        with patch.object(worker, 'HostedClient', return_value=client), \
                self.assertLogs(worker_services.logger, level='WARNING') as logs:
            worker_services.run_support(stop)
        self.assertEqual(len(logs.output), 2)
        client.close.assert_called_once()


class OutsideWatcherTests(unittest.TestCase):
    def run_check(self, reply, path, **options):
        client = MagicMock()
        client.call.side_effect = reply if isinstance(reply, list) else None
        client.call.return_value = reply
        with patch.object(alerts, 'send_email') as send:
            check_production.check(client, path, NOW, sleep=lambda seconds: None, **options)
        return send

    def test_site_down_and_silent_pc(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'state.json'
            with self.assertLogs(check_production.logger):
                send = self.run_check([worker.HostedOperationError(500)] * 3, path)
            self.assertIn('HTTP 500', send.call_args.args[1])
            self.assertIn('working again', self.run_check(status(), path).call_args.args[0])
            old = dict(state='idle', updated_at=stamp(9), last_success_at=stamp(9))
            send = self.run_check(status(fetch=old, score=old, catalog=old), path)
            self.assertIn('Your PC may be off', send.call_args.args[1])

    def test_one_failed_attempt_is_not_an_outage(self):
        with tempfile.TemporaryDirectory() as folder, self.assertLogs(check_production.logger):
            self.run_check([requests.Timeout(), status()], Path(folder) / 's.json').assert_not_called()

    def test_expiring_hosting_is_reported(self):
        for days, warned in ((30, False), (5, True)):
            expiry = datetime.fromtimestamp(NOW + days * 86400, timezone.utc).date().isoformat()
            response = MagicMock()
            response.json.return_value = [dict(enabled=True, expiry=expiry)]
            with patch.object(check_production.requests, 'get', return_value=response):
                self.assertEqual(bool(check_production.expiry_problem('synthetic', NOW)), warned)


class StartupTests(unittest.TestCase):
    def test_full_disk_status_write_keeps_site_running_and_leaves_no_file(self):
        with tempfile.TemporaryDirectory() as folder:
            data = Path(folder)
            request = dict(sha='a' * 40)
            app = object()
            with patch.multiple(hosted_release, ACTIVE=data, REQUEST=data, STATUS=data / 'status.json',
                                _json_file=MagicMock(), _metadata=MagicMock(return_value=dict(request, run_id='1')),
                                _import_application=MagicMock(return_value=app)), \
                    patch.object(hosted_release.json, 'dump', side_effect=OSError(122, 'Disk quota exceeded')), \
                    self.assertLogs(hosted_release.logger, level='ERROR'):
                self.assertIs(hosted_release.application(), app)
            self.assertEqual(list(data.iterdir()), [])
