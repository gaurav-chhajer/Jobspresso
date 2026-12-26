"""Offline browser regression for queued company searches."""

from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from tests.test_prospeo_contacts import record
from tests.test_reach_out_pc import NOW, SEARCH, ReachOutPCTests, reach_out_packs


def main():
    fixture = ReachOutPCTests()
    fixture.setUp()
    try:
        statuses = []

        def serve(route):
            url = urlsplit(route.request.url)
            if url.hostname != 'localhost':
                route.abort()
                return
            with fixture.client.open(url.path, method=route.request.method,
                                     data=route.request.post_data_buffer,
                                     content_type=route.request.headers.get('content-type')) as response:
                route.fulfill(status=response.status_code, body=response.data, headers={
                    key: value for key, value in response.headers
                    if key.lower() not in ('content-length', 'set-cookie')
                })
                if url.path == SEARCH:
                    statuses.append(response.status_code)
                    if response.status_code == 202:
                        fixture.run_worker({'response': {'remaining_credits': 80}}, {'results': [record()]})

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel='msedge')
            try:
                page = browser.new_page()
                page.route('**/*', serve)
                page.goto('https://localhost/jobs/1/reach-out')
                page.locator('#boot').wait_for(state='hidden')
                page.get_by_role('button', name='Search company').click()
                expect(page.get_by_role('button', name='Looking up…')).to_be_disabled()
                expect(page.get_by_text('Priya Sharma', exact=True)).to_be_visible(timeout=10000)
                assert statuses == [202, 200], statuses
                assert reach_out_packs.balances(fixture.conn, 1, NOW) == (5, 0)
            finally:
                browser.close()
    finally:
        fixture.doCleanups()
    print('PASS: browser waits for the PC worker and renders the completed search')


if __name__ == '__main__':
    main()
