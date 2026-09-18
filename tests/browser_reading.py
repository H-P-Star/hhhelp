"""Browser regression: python3 tests/browser_reading.py (requires Playwright Chromium)."""
import json
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]


def main():
    errors = []
    polls = 0
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, args=['--no-sandbox'])
        try:
            page = browser.new_page()
            page.on('pageerror', lambda error: errors.append(str(error)))

            def route(request):
                nonlocal polls
                path = urlparse(request.request.url).path
                if path == '/api/state':
                    polls += 1
                    vacancy = {'id': '42', 'name': 'Reading regression', 'score': 84,
                               'status': 'ready' if polls < 3 else 'applied',
                               'letter': 'Письмо должно оставаться открытым сколько угодно.',
                               'requirements': [{'requirement': 'Linux', 'importance': 'required',
                                                 'evidence': 'Работал с Linux', 'match': 'met'}]}
                    state = {'settings': {'match_threshold': 40, 'daily_apply_limit': 20},
                             'worker': {'running': True, 'phase': 'waiting'},
                             'auth': {'authorized': False}, 'browser_auth': {}, 'events': [],
                             'vacancies': [vacancy] if polls < 5 else [], 'metrics': {}}
                    request.fulfill(content_type='application/json', body=json.dumps(state))
                    return
                files = {'/': ('index.html', 'text/html'), '/app.js': ('app.js', 'text/javascript'),
                         '/style.css': ('style.css', 'text/css')}
                if path not in files:
                    request.fulfill(status=404, body='Not found')
                    return
                name, mime = files[path]
                request.fulfill(content_type=mime, body=(ROOT / 'web' / name).read_text())

            page.route('http://hh-reading.test/**', route)
            page.goto('http://hh-reading.test/')
            page.get_by_role('button', name='Подходящие').click()
            page.locator('#shortCards [data-section="letter"] summary').click()
            page.locator('#shortCards [data-section="requirements"] summary').click()
            page.evaluate('''() => {
                window.readingNode = document.querySelector('#shortCards [data-section="letter"]');
                window.whyNode = document.querySelector('#shortCards [data-section="requirements"]');
                const range = document.createRange();
                range.selectNodeContents(readingNode.querySelector('.letter'));
                getSelection().removeAllRanges();getSelection().addRange(range);
                window.selectedText = getSelection().toString();
            }''')
            # Six actual polling intervals, including a status change and removal
            # from the server's response, must not replace the visible content.
            page.wait_for_timeout(31000)
            assert polls >= 7, polls
            assert page.evaluate('''() => readingNode.isConnected && readingNode.open &&
                whyNode.isConnected && whyNode.open &&
                document.querySelector('#shortCards [data-section="letter"]') === readingNode &&
                getSelection().toString() === selectedText''')
            page.locator('#shortCards [data-section="letter"] summary').click()
            assert page.evaluate('() => whyNode.isConnected && whyNode.open && !readingNode.open')
            page.locator('#shortCards [data-section="requirements"] summary').click()
            page.wait_for_function('document.querySelector("#shortCards .card") === null')
            assert not errors, errors
            print(f'PASS: {polls} polls, same open DOM and text selection for 31 seconds; '
                  'status changes/removal deferred until user closes both sections.')
        finally:
            browser.close()


if __name__ == '__main__':
    main()
