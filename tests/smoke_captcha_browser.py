import contextlib,tempfile
from unittest.mock import patch
from playwright.sync_api import sync_playwright as real_playwright
from hh_assistant.captcha_browser import CaptchaBrowser
from hh_assistant.config import Settings
from hh_assistant.store import Store

HTML='''<html><body><form onsubmit="event.preventDefault();send()">
<img data-qa="account-captcha-picture" alt="captcha" width="180" height="70">
<input data-qa="account-captcha-input"><button>Submit</button>
<button type="button" data-qa="captcha-renew-text" onclick="renew()">New image</button></form>
<script>
const image=document.querySelector('img');function picture(color){image.src='data:image/svg+xml,'+encodeURIComponent('<svg xmlns="http://www.w3.org/2000/svg" width="180" height="70"><rect width="180" height="70" fill="'+color+'"/></svg>')}picture('red');
async function renew(){await fetch('/fixture/renew');picture('blue')}
async function send(){let r=await fetch('/account/captcha',{method:'POST',body:document.querySelector('input').value});if(r.ok)location.href='https://hh.ru/'}
</script></body></html>'''
state={'posts':[],'renewals':0}
pending_routes=[]
def route(r):
    request=r.request
    if request.url.endswith(('/fixture/pending.png', '/fixture/pending.js')):
        pending_routes.append(r)
        return  # Keep the destination's load event pending, like HH analytics.
    elif request.url.endswith('/fixture/renew'):
        state['renewals']+=1;r.fulfill(status=200,body='ok')
    elif request.method=='POST':
        state['posts'].append(request.post_data)
        r.fulfill(status=200 if request.post_data=='right' else 403,body='{}',content_type='application/json')
    elif '/account/captcha' in request.url and 'state=completed' in request.url:
        r.fulfill(status=302,headers={'Location':'https://hh.ru/'},body='')
    elif '/account/captcha' in request.url:
        r.fulfill(status=200,body=HTML,content_type='text/html')
    else:r.fulfill(status=200,body='<html><head><script src="/fixture/pending.js"></script></head><body>Done<img src="/fixture/pending.png"></body></html>',content_type='text/html')
@contextlib.contextmanager
def routed_playwright():
    with real_playwright() as pw:
        launch=pw.chromium.launch
        def launch_browser(**kwargs):
            browser=launch(**kwargs);new_context=browser.new_context
            close_browser=browser.close
            def close(**kwargs):
                for pending in pending_routes:
                    pending.abort()
                pending_routes.clear()
                close_browser(**kwargs)
            browser.close=close
            def context(**kwargs):
                ctx=new_context(**kwargs);ctx.route('**/*',route);return ctx
            browser.new_context=context;return browser
        pw.chromium.launch=launch_browser;yield pw
with tempfile.TemporaryDirectory() as directory, patch('playwright.sync_api.sync_playwright',routed_playwright), patch('hh_assistant.captcha_solver.LMStudioClient') as lm:
    store=Store(directory+'/test.sqlite');store.save_settings(Settings(auto_solve_captcha=True,captcha_max_attempts=3))
    lm.return_value.read_captcha.side_effect=['wrong','right']
    control=CaptchaBrowser(store);control.start('https://hh.ru/account/captcha?state=fixture')
    control.thread.join(40)
    assert not control.thread.is_alive(),'Browser fixture timed out'
    assert control.status()['stage']=='done',(control.status()['message'],store.events(2))
    assert state=={'posts':['wrong','right'],'renewals':1},state
    images=[c.args[0] for c in lm.return_value.read_captcha.call_args_list]
    assert len(images)==2 and images[0]!=images[1]
    assert control.status()['solver']=='llm'
    completed=CaptchaBrowser(store);completed.start('https://hh.ru/account/captcha?state=completed')
    completed.thread.join(20)
    assert completed.status()['stage']=='done',(completed.status()['message'],store.events(2))
    assert lm.return_value.read_captcha.call_count==2
    print('PASS: rejection -> new image -> accepted; completed challenge redirects immediately despite blocked destination DOM; no external requests')
