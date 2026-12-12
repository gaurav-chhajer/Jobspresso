"""Offline Chromium checks using isolated Flask requests; no external navigation."""

import os
import unittest
from pathlib import Path
from urllib.parse import urlsplit
from unittest.mock import patch

from tests import test_job_relevance


class RelevanceBrowserChecks(unittest.TestCase):
    setUp = test_job_relevance.RelevanceTests.setUp
    user = test_job_relevance.RelevanceTests.user
    index = test_job_relevance.RelevanceTests.index
    call = test_job_relevance.RelevanceTests.call
    claim = test_job_relevance.RelevanceTests.claim
    result = test_job_relevance.RelevanceTests.result

    def test_progress_complete_empty_and_error_at_three_widths(self):
        from playwright.sync_api import sync_playwright, expect
        root = Path(__file__).resolve().parents[1]
        output = root / 'data/relevance-browser'
        output.mkdir(exist_ok=True)
        with patch.dict(os.environ, PLAYWRIGHT_BROWSERS_PATH=str(root / 'data/browser-binaries')), sync_playwright() as runtime:
            browser = runtime.chromium.launch(headless=True)
            try:
                context = browser.new_context(service_workers='block', reduced_motion='reduce')
                failures, errors = [], []

                def serve(route):
                    url = urlsplit(route.request.url)
                    if url.hostname != 'localhost':
                        route.abort()
                        return
                    if failures and url.path == '/jobs/relevance/status':
                        failures.pop()
                        route.fulfill(status=503, body='Unavailable')
                        return
                    response = self.client.get(url.path + ('?' + url.query if url.query else ''))
                    try:
                        route.fulfill(status=response.status_code, body=response.data,
                            headers={key: value for key, value in response.headers
                                     if key.lower() not in ('content-length', 'set-cookie')})
                    finally:
                        response.close()

                context.route('**/*', serve)
                page = context.new_page()
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.goto('http://localhost/jobs/relevance')
                expect(page.locator('#relevance-results')).to_contain_text('0 of 2 eligible roles indexed')
                self.index()
                page.get_by_role('button', name='Refresh results').click()
                expect(page.locator('.relevance-row')).to_have_count(2)
                work = self.claim().json['work']
                self.assertEqual(self.call('result', self.result(work)).status_code, 200)
                page.get_by_role('button', name='Refresh results').click()
                expect(page.locator('#relevance-results')).to_contain_text('Deeper review complete: 2 roles reviewed')
                for width in (1440, 768, 390):
                    page.set_viewport_size(dict(width=width, height=900))
                    page.locator('#boot').wait_for(state='hidden')
                    page.screenshot(path=str(output / f'complete-{width}.png'), full_page=True)
                    self.assertLessEqual(page.evaluate('document.documentElement.scrollWidth'), width)
                # Static review artifact; all sample data stays in the ignored data directory.
                rendered = page.content().replace('"/static/', '"/frontend/static/')
                (output / 'preview.html').write_text(rendered, encoding='utf-8')
                failures.append(True)
                page.get_by_role('button', name='Refresh results').click()
                expect(page.locator('#relevance-error')).to_contain_text('Could not refresh')
                expect(page.locator('.relevance-row')).to_have_count(2)
                page.get_by_role('button', name='Refresh results').click()
                expect(page.locator('#relevance-error')).to_have_text('')
                self.conn.execute('UPDATE jobs SET is_active=0')
                self.conn.commit()
                page.get_by_role('button', name='Refresh results').click()
                expect(page.locator('#relevance-results')).to_contain_text('No eligible openings')
                expect(page.locator('.relevance-row')).to_have_count(0)
                self.assertEqual(errors, [])
                context.close()
            finally:
                browser.close()
