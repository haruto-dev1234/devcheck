"""Optional smoke test using Playwright Chromium."""
from playwright.sync_api import sync_playwright
import subprocess, sys, shutil, signal
p=subprocess.Popen([sys.executable,"devcheck.py","--no-browser"],stdout=subprocess.PIPE,text=True)
try:
    url=p.stdout.readline().strip()
    with sync_playwright() as pw:
        browser=pw.chromium.launch(chromium_sandbox=True)
        page=browser.new_page()
        page.set_default_timeout(8000)
        page.goto(url)
        page.get_by_text("待機中",exact=True).wait_for()
        page.click("#loop")
        for i in range(2):
            page.wait_for_function(f"document.querySelector('#count').textContent==='依頼 {i} 件' && !document.querySelector('#approval').hidden")
            print(page.inner_text("#prompt"))
            page.click("#approve")
        page.get_by_text("検証終了 • 機能の確認は手動",exact=True).wait_for()
        print(page.inner_text("#history"))
        assert page.inner_text("#rows").count("exit 0")==2
        page.set_viewport_size({"width":390,"height":844})
        assert page.evaluate("document.documentElement.scrollWidth<=390")
        browser.close()
finally:
    p.send_signal(signal.SIGINT)
    p.wait(timeout=10)
