"""Offline check: python -B -m tests.jobs_card_browser_check."""

from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright

from tests.test_web_flows import WebFlowTests


def main():
    fixture = WebFlowTests()
    fixture.setUp()
    try:
        fixture.seed_user()
        pending_details = []

        def serve(route):
            url = urlsplit(route.request.url)
            if url.hostname != 'jobs.test':
                route.abort()
                return
            if route.request.resource_type == 'fetch' and parse_qs(url.query).get('job') == ['2']:
                pending_details.append(route)
                return
            respond(route, url)

        def respond(route, url):
            path = url.path + ('?' + url.query if url.query else '')
            with fixture.client.get(path) as response:
                route.fulfill(
                    status=response.status_code,
                    body=response.data,
                    headers={key: value for key, value in response.headers
                             if key.lower() not in ('content-length', 'set-cookie')},
                )

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel='msedge')
            try:
                page = browser.new_page(reduced_motion='reduce')
                page.route('**/*', serve)
                for width in (1440, 768, 390):
                    page.set_viewport_size({'width': width, 'height': 800})
                    page.goto('http://jobs.test/jobs?min_score=0&job=1')
                    page.locator('#boot').wait_for(state='hidden')
                    card = page.locator('[data-job-row]').filter(
                        has=page.locator('[data-job-link][href*="job=2"]'),
                    )
                    if width == 1440:
                        card.evaluate("(card) => card.scrollIntoView({block: 'start'})")
                    card.click(position={'x': 20, 'y': 85})
                    loader = page.locator('#job-selection-status[data-loading-match]')
                    expect(loader).to_have_text('Loading selected match...')
                    expect(loader).to_be_in_viewport()
                    delayed = pending_details.pop()
                    respond(delayed, urlsplit(delayed.request.url))
                    expect(loader).to_have_count(0)
                    panel = page.locator('#job-detail[data-job-id="2"]')
                    expect(panel.locator('.jd-head')).to_be_in_viewport(ratio=1)
                    assert panel.bounding_box()['y'] >= 0
                    page.locator('[data-job-link][href*="job=1"]').click()
                    expect(page.locator('#job-detail[data-job-id="1"] .jd-head')).to_be_in_viewport()
                    filters = page.get_by_role('search', name='Filter job matches')
                    expect(page.get_by_role('searchbox')).to_have_count(2)
                    expect(page.get_by_role('combobox', name='Sort jobs')).to_have_count(1)
                    filters.get_by_role('searchbox', name='Search roles, companies or skills').fill('Beta')
                    filters.get_by_role('combobox', name='Sort jobs').select_option('recent')
                    filters.get_by_role('button', name='Apply filters').click()
                    expect(page.locator('[data-job-row]')).to_have_count(1)
                    expect(page.locator('[data-job-link]')).to_have_text('Software Engineer 2')
                    page.get_by_role('link', name='By company').click()
                    expect(page.locator('[data-company-panel]')).to_have_count(1)
                    expect(page.get_by_role('combobox', name='Sort jobs')).to_have_value('recent')
                    print(f'PASS: job card and title at {width}px')
            finally:
                browser.close()
    finally:
        fixture.doCleanups()


if __name__ == '__main__':
    main()
