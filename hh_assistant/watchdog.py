"""Hourly local health check. Does not call OpenAI or solve images itself."""
from __future__ import annotations

import json
import subprocess
import urllib.error
import urllib.request

from .store import Store


def request(path, body=None):
    raw = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request('http://127.0.0.1:8080' + path, data=raw,
                                 headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=20) as response:
        return json.load(response)


def check(store, api=request):
    if not store.get_json('worker_enabled', False):
        return {'status': 'stopped_by_user'}
    state = api('/api/state')
    worker, browser = state['worker'], state['captcha_browser']
    if worker.get('running') or browser.get('running'):
        return {'status': 'running', 'phase': worker.get('phase'), 'captcha': browser.get('stage')}
    if browser.get('stage') == 'unsupported':
        return {'status': 'unsupported_captcha'}
    # Reuse the normal guarded worker. It will never resend needs_review jobs.
    result = api('/api/worker/start', {})
    if result.get('started'):
        store.event('Почасовая проверка: фоновый поиск автоматически возобновлён.')
    return {'status': 'resumed' if result.get('started') else 'already_running'}


def main():
    store = Store()
    try:
        result = check(store)
    except (urllib.error.URLError, TimeoutError, ConnectionError):
        if store.get_json('worker_enabled', False):
            subprocess.run(['systemctl', 'start', 'hh-assistant-local.service'], check=True, timeout=30)
            store.event('Почасовая проверка: запущен локальный сервис поиска.')
            result = {'status': 'service_started'}
        else:
            result = {'status': 'stopped_by_user'}
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
