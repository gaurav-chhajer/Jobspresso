"""Offline browser verification of paginated company selection and recovery."""
import os
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import urlsplit
import unittest
from unittest.mock import patch

from playwright.sync_api import sync_playwright
from tests import test_company_search


class CatalogBrowserChecks(unittest.TestCase):
    def test_search_paging_failure_and_off_page_selection(self):
        fixture=test_company_search.CompanySearchTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        root=Path(__file__).resolve().parents[1]
        output=root/'tests/artifacts/catalog-settings-browser'
        output.mkdir(parents=True,exist_ok=True)
        failed=[False]
        with patch.dict(os.environ,{'PLAYWRIGHT_BROWSERS_PATH':str(root.parent/'data/browser-binaries')}),sync_playwright() as runtime,ExitStack() as cleanup:
            browser=runtime.chromium.launch(headless=True)
            cleanup.callback(browser.close)
            context=browser.new_context(service_workers='block',reduced_motion='reduce')
            cleanup.callback(context.close)
            def serve(route):
                url=urlsplit(route.request.url)
                if url.hostname!='localhost':
                    route.abort()
                    return
                if failed[0] and url.path=='/settings/companies':
                    route.fulfill(status=503,body='Unavailable')
                    return
                with fixture.client.get(url.path+('?' + url.query if url.query else '')) as response:
                    headers={key:value for key,value in response.headers if key.lower() not in ('content-length','set-cookie')}
                    route.fulfill(status=response.status_code,headers=headers,body=response.data)
            context.route('**/*',serve)
            page=context.new_page()
            errors=[]
            page.on('pageerror',lambda error:errors.append(str(error)))
            for width in (1440,768,390):
                page.set_viewport_size(dict(width=width,height=1000))
                page.goto('http://localhost/settings?viewport='+str(width)+'#companies')
                page.locator('#company-search-status').filter(has_text='Showing').wait_for()
                self.assertEqual(page.locator('#company-options input').count(),12)
                self.assertEqual(page.locator('input[type=hidden][name=companies]').input_value(),str(fixture.chosen))
                search=page.locator('#company-search')
                search.fill('Catalog company 1099')
                search.press('Enter')
                page.locator('#company-options').get_by_text('Catalog company 1099',exact=True).wait_for()
                page.locator('#company-options input').check()
                self.assertEqual(page.locator('input[type=hidden][name=companies]').count(),2)
                search.fill('NoMatchingCompany')
                search.press('Enter')
                page.locator('#company-options').get_by_text('No companies found. Try another name.').wait_for()
                self.assertEqual(page.locator('input[type=hidden][name=companies]').count(),2)
                failed[0]=True
                search.fill('Catalog')
                search.press('Enter')
                page.locator('#company-search-status').filter(has_text='unavailable').wait_for()
                self.assertEqual(page.locator('input[type=hidden][name=companies]').count(),2)
                failed[0]=False
                page.get_by_role('button',name='Retry',exact=True).click()
                page.locator('#company-search-status').filter(has_text='Showing').wait_for()
                first=page.locator('#company-options input').first.input_value()
                page.get_by_role('button',name='Next',exact=True).click()
                page.locator('#company-search-status').filter(has_text='Showing 13').wait_for()
                self.assertNotEqual(page.locator('#company-options input').first.input_value(),first)
                self.assertEqual(page.locator('input[type=hidden][name=companies]').count(),2)
                self.assertLessEqual(page.evaluate('document.documentElement.scrollWidth'),width)
                page.locator('#company-options').screenshot(path=str(output/('%d.png'%width)))
            self.assertEqual(errors,[])


if __name__=='__main__':unittest.main()
