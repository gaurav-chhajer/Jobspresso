"""Offline funded-page browser checks. Run: python -B -m tests.funded_browser_checks."""

from pathlib import Path
from urllib.parse import urlsplit
from unittest.mock import patch

from playwright.sync_api import sync_playwright

from tests.test_funding_discovery import FundedPageTests, NOW


def main():
    fixture = FundedPageTests('test_page_lists_verified_companies_with_matches_and_leads_safely')
    fixture.setUp()
    output = Path(__file__).parent / 'artifacts' / 'funded-browser'
    output.mkdir(parents=True, exist_ok=True)
    try:
        with patch('backend.app.utc_now', return_value=NOW):
            fixture.test_page_lists_verified_companies_with_matches_and_leads_safely()
            for identifier, name in ((3, 'Hiring Example'), (4, 'Waiting Example')):
                fixture.conn.execute("INSERT INTO companies(id,name,ats_type,board_slug) VALUES(?,?,'lever',?)",
                                     (identifier, name, 'fixture-' + str(identifier)))
                fixture.conn.execute('''INSERT INTO funded_companies(name,name_key,headline,news_url,published_at,first_seen_at,company_id)
                    VALUES(?,?,?,'https://example.test/news',?,?,?)''',
                    (name, name, name + ' raises funding', NOW.isoformat(), NOW.isoformat(), identifier))
            fixture.conn.execute('''INSERT INTO jobs(company_id,external_id,title,url,first_seen_at,last_seen_at)
                VALUES(3,'fixture','Developer','https://example.test/job',?,?)''', (NOW.isoformat(), NOW.isoformat()))
            fixture.conn.commit()

            def route_request(route):
                url = urlsplit(route.request.url)
                if url.hostname != 'funded.test':
                    route.abort()
                    return
                response = fixture.client.get(url.path + ('?' + url.query if url.query else ''))
                try:
                    route.fulfill(status=response.status_code, body=response.data,
                                  headers=dict(response.headers))
                finally:
                    response.close()

            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(channel='msedge', headless=True)
                try:
                    context = browser.new_context(reduced_motion='reduce')
                    context.add_init_script('Date.now = () => ' + str(int(NOW.timestamp() * 1000)))
                    context.route('**/*', route_request)
                    page = context.new_page()
                    errors = []
                    page.on('pageerror', lambda error: errors.append(str(error)))
                    for width in (1440, 768, 390):
                        page.set_viewport_size({'width': width, 'height': 1000})
                        page.goto('http://funded.test/funded')
                        page.locator('[data-fd-controls]').wait_for(state='visible')
                        assert page.locator('.fd-card:visible').count() == 4
                        for key, count in (('hiring', 2), ('strong', 1), ('lead', 1), ('all', 4)):
                            page.locator('[data-filter="' + key + '"]').click()
                            assert page.locator('.fd-card:visible').count() == count
                        for sort in ('priority', 'score', 'roles', 'newest'):
                            page.locator('[data-sort]').select_option(sort)
                            if sort in ('priority', 'score'):
                                assert page.locator('.fd-card').first.get_attribute('data-state') == 'top'
                        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
                        assert page.locator('.fd-card script').count() == 0
                        for theme in ('light', 'dark'):
                            page.evaluate('(theme) => document.documentElement.dataset.theme = theme', theme)
                            page.screenshot(path=str(output / f'{width}-{theme}.png'), full_page=True)
                    assert not errors, errors
                    assert page.locator('.is-top .fd-actions a').first.get_attribute('href') == '/jobs?company=1'
                    fixture.conn.execute('DELETE FROM funded_companies WHERE company_id IS NULL')
                    fixture.conn.commit()
                    page.reload()
                    page.locator('[data-filter="lead"]').focus()
                    page.keyboard.press('Enter')
                    assert page.locator('.fd-card:visible').count() == 0
                    assert page.locator('[data-empty]').is_visible()
                    page.locator('[data-reset]').click()
                    assert page.locator('.fd-card:visible').count() == 3
                    context.close()
                    plain = browser.new_context(java_script_enabled=False)
                    plain.route('**/*', route_request)
                    page = plain.new_page()
                    page.goto('http://funded.test/funded')
                    assert page.locator('.fd-card:visible').count() == 3
                    assert not page.locator('[data-fd-controls]').is_visible()
                    plain.close()
                    fixture.conn.execute('DELETE FROM funded_companies')
                    fixture.conn.commit()
                    empty = browser.new_context()
                    empty.route('**/*', route_request)
                    page = empty.new_page()
                    page.goto('http://funded.test/funded')
                    assert page.get_by_text('No funding news yet').is_visible()
                    assert page.locator('.fd-card').count() == 0
                    empty.close()
                finally:
                    browser.close()
    finally:
        fixture.doCleanups()
    print('PASS: funded filters, sorting, escaping, empty state, no-JS, and 3 responsive widths in both themes')


if __name__ == '__main__':
    main()
