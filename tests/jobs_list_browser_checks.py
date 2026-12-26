"""Offline checks for both jobs views; run python -B -m tests.jobs_list_browser_checks."""

from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
from tests import test_web_flows


def main():
    fixture = test_web_flows.WebFlowTests()
    fixture.setUp()
    output = Path(__file__).parent / 'artifacts' / 'jobs-list-browser'
    output.mkdir(parents=True, exist_ok=True)
    fail_detail = False
    hold_detail = False
    held_routes = []
    try:
        fixture.seed_user()
        fixture.conn.execute("UPDATE jobs SET first_seen_at='2026-10-02T00:00:00+00:00' WHERE id=2")
        fixture.conn.commit()

        def serve(route):
            url = urlsplit(route.request.url)
            if hold_detail and 'job=' in url.query:
                held_routes.append(route)
                return
            if url.hostname != 'jobs.test' or fail_detail and 'job=' in url.query:
                route.abort()
                return
            response = fixture.client.open(url.path + ('?' + url.query if url.query else ''),
                method=route.request.method, data=route.request.post_data,
                content_type=route.request.headers.get('content-type'))
            try:
                route.fulfill(status=response.status_code, body=response.data,
                    headers={key: value for key, value in response.headers if key.lower() not in ('content-length', 'set-cookie')})
            finally:
                response.close()

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel='msedge', headless=True)
            try:
                context = browser.new_context(reduced_motion='reduce')
                context.route('**/*', serve)
                page = context.new_page()
                errors = []
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.set_viewport_size({'width': 1440, 'height': 800})
                page.goto('http://jobs.test/jobs?min_score=0&job=1')
                page.locator('#boot').wait_for(state='hidden')
                card = page.locator('[data-job-row]').filter(has=page.locator('[data-job-link][href*="job=2"]'))
                card.click(position={'x': 20, 'y': 85})
                expect(page.locator('#job-detail[data-job-id="2"] .jd-head')).to_be_in_viewport()
                for width in (1440, 768, 390):
                    page.set_viewport_size({'width': width, 'height': 1000})
                    page.goto('http://jobs.test/jobs?min_score=0&sort=best')
                    page.locator('#boot').wait_for(state='hidden')
                    assert page.locator('[data-job-row]:visible').count() == 2
                    page.locator('[data-filter="stretch"]').click()
                    assert page.locator('[data-job-row]:visible').count() == 0
                    page.locator('[data-nomatch] [data-clear]').click()
                    filters = page.get_by_role('search', name='Filter job matches')
                    filters.get_by_role('combobox', name='Sort jobs').select_option('recent')
                    filters.get_by_role('button', name='Apply filters').click()
                    assert 'job=2' in page.locator('[data-job-link]').first.get_attribute('href')
                    page.locator('[data-job-link]').first.click()
                    page.locator('#job-detail[data-job-id="2"]').wait_for()
                    page.keyboard.press('j')
                    page.locator('#job-detail[data-job-id="1"]').wait_for()
                    hold_detail = True
                    page.locator('[data-job-link]').first.click()
                    page.locator('#job-detail[aria-busy="true"]').wait_for()
                    page.locator('#job-selection-status[data-loading-match]').get_by_text('Loading selected match...').wait_for()
                    assert not page.locator('#page-loader').is_visible()
                    page.screenshot(path=str(output / f'loading-{width}.png'), full_page=True)
                    hold_detail = False
                    while held_routes:
                        serve(held_routes.pop(0))
                    page.locator('#job-detail[data-job-id="2"]').wait_for()
                    assert page.locator('#job-selection-status[data-loading-match]').count() == 0
                    page.keyboard.press('j')
                    page.locator('#job-detail[data-job-id="1"]').wait_for()
                    fail_detail = True
                    page.locator('[data-job-link]').first.click()
                    page.get_by_text('Could not load the selected match.', exact=False).wait_for()
                    assert page.locator('#job-detail').get_attribute('data-job-id') == '1'
                    assert page.locator('#job-detail').get_attribute('aria-busy') is None
                    assert page.locator('#job-selection-status[data-loading-match]').count() == 0
                    fail_detail = False
                    for view in ('jobs', 'company'):
                        page.goto('http://jobs.test/jobs?min_score=0&view=' + view + ('&job=2' if view == 'company' else ''))
                        page.locator('#boot').wait_for(state='hidden')
                        for theme in ('light', 'dark'):
                            page.evaluate('(theme) => document.documentElement.dataset.theme = theme', theme)
                            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
                            page.screenshot(path=str(output / f'{view}-{width}-{theme}.png'), full_page=True)
                        if view == 'company':
                            choice = page.locator('[data-company-choice]').first
                            if choice.get_attribute('aria-expanded') != 'true':
                                choice.click()
                            link = page.locator('.company-role:visible').get_by_role('link', name='View match', exact=True).first
                            assert 'view=company' in link.get_attribute('href')
                            hold_detail = True
                            link.click()
                            page.locator('#job-detail[aria-busy="true"]').wait_for()
                            page.get_by_text('Loading selected match...', exact=True).wait_for()
                            hold_detail = False
                            while held_routes:
                                serve(held_routes.pop(0))
                            page.locator('#job-detail[data-job-id="1"]').wait_for()
                assert not errors, errors
                page.goto('http://jobs.test/jobs?min_score=0')
                loader_states = []
                page.expose_function('recordLoader', lambda state: loader_states.append(state))
                page.evaluate('''() => document.addEventListener('submit', () => queueMicrotask(() => {
                    const loader = document.getElementById('page-loader');
                    window.recordLoader({active: loader.classList.contains('is-active'), text: loader.textContent});
                }), {once: true})''')
                page.locator('.jr-save button').first.click()
                page.wait_for_url('**/applications')
                assert loader_states and loader_states[0]['active'], loader_states
                assert 'Saving application...' in loader_states[0]['text'], loader_states
                assert not page.locator('#page-loader').is_visible()
                assert not errors, errors
                assert fixture.conn.execute('SELECT count(*) FROM applications WHERE user_id=1').fetchone()[0] == 1
                context.close()
                plain = browser.new_context(java_script_enabled=False)
                plain.route('**/*', serve)
                page = plain.new_page()
                page.goto('http://jobs.test/jobs?min_score=0')
                assert page.locator('[data-job-row]:visible').count() == 2
                assert page.get_by_role('search', name='Filter job matches').is_visible()
                plain.close()
            finally:
                browser.close()
    finally:
        fixture.doCleanups()
    print('PASS: jobs filtering, sorting, keyboard order, detail failure, saving, company view, no-JS and responsive layouts')


if __name__ == '__main__':
    main()
