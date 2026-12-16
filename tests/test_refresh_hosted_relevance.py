"""Verify hosted Relevance dispatch from an authenticated API session."""

import json
import unittest
from unittest.mock import MagicMock, Mock, patch

from scripts.refresh_hosted_relevance import run


class HostedRelevanceRefreshTests(unittest.TestCase):
    def test_waits_for_report_from_this_dispatch(self):
        session = MagicMock()
        active = 'a' * 40
        run_id = 'b' * 32
        responses = []
        for value in ({'daily_cpu_limit_seconds': 100, 'daily_cpu_total_usage_seconds': 25},
                      {'sha': active}, {'run_id': 'c' * 32},
                      {'run_id': run_id, 'published': 2, 'complete': True}):
            response = MagicMock(status_code=200)
            response.__enter__.return_value.iter_content.return_value = [json.dumps(value).encode()]
            responses.append(response)
        session.get.side_effect = responses
        clock = Mock()
        clock.monotonic.return_value = 0
        with patch('scripts.refresh_hosted_relevance.uuid4', return_value=Mock(hex=run_id)):
            run(session, '123', clock=clock)
        session.post.assert_called_once()
        self.assertIn('/consoles/123/send_input/', session.post.call_args.args[0])
        self.assertIn('/.releases/' + active, session.post.call_args.kwargs['data']['input'])
        self.assertIn('--report-id ' + run_id, session.post.call_args.kwargs['data']['input'])
        self.assertIn('--cpu-seconds 65', session.post.call_args.kwargs['data']['input'])
        clock.sleep.assert_called_once_with(5)

    def test_rejected_console_request_is_reported_without_resending(self):
        session = MagicMock()
        active = session.get.return_value.__enter__.return_value
        active.status_code = 200
        active.iter_content.side_effect = [
            [b'{"daily_cpu_limit_seconds":100,"daily_cpu_total_usage_seconds":0}'],
            [json.dumps({'sha': 'a' * 40}).encode()],
        ]
        session.post.return_value.__enter__.return_value.raise_for_status.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            run(session, '123')
        session.post.assert_called_once()

    def test_low_cpu_allowance_defers_refresh(self):
        session = MagicMock()
        quota = session.get.return_value.__enter__.return_value
        quota.iter_content.return_value = [b'{"daily_cpu_limit_seconds":100,"daily_cpu_total_usage_seconds":87}']
        run(session, '123')
        session.post.assert_not_called()
