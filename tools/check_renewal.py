"""Verify renewal buttons against isolated HTTP state and fake Telegram only."""
import copy
from datetime import datetime
from http.server import ThreadingHTTPServer
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import core
from _test_miniapp import setup_fixture
from manager import BotManager, RENEWAL_TZ
from panel import PanelHandler
from playwright.sync_api import sync_playwright, expect


original_base = core.BASE_DIR
output = ROOT / 'output/playwright'
output.mkdir(exist_ok=True)
with tempfile.TemporaryDirectory(prefix='renewal-preview-') as folder:
    fixture = setup_fixture(folder)
    manager = BotManager(fixture.cfg)
    manager.bots = copy.deepcopy(fixture.bots)
    manager.start_bot = Mock()
    bot = manager.find('ledger1')
    bot.update(duration='30d', expire_at=int(time.time()) + 5 * 86400,
               username='fake_customer_bot', note='模拟客户（非线上数据）')
    manager.save()

    class Handler(PanelHandler):
        password = 'FAKE_RENEWAL_PANEL'
        merch = None
        token_secret = 'FAKE_RENEWAL_SECRET'

    Handler.mgr = manager
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page(viewport={'width': 390, 'height': 844})
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.add_init_script("localStorage.setItem('panel_pw','FAKE_RENEWAL_PANEL');localStorage.removeItem('panel_tab')")
            page.goto('http://127.0.0.1:%s/' % server.server_port)
            expect(page.locator('#main')).to_be_visible()
            page.wait_for_function('DURATIONS.length > 0')
            page.locator('[data-pane="bots"]').click()
            page.evaluate("openExt('ledger1','模拟客户（本地预览）')")
            modal = page.locator('#extModal')
            expect(modal.get_by_role('button', name='试用7天', exact=True)).to_be_visible()
            expect(modal).to_contain_text('正式续期累加剩余时间')
            modal.get_by_role('spinbutton', name='自定义天数').fill('15')
            for width in (320, 390, 1352):
                page.set_viewport_size({'width': width, 'height': 844})
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                modal.locator('.box').screenshot(path=str(output / ('renewal-options-%s.png' % width)))
            for days in ('0', '-1', '1.5', '36501'):
                modal.get_by_role('spinbutton', name='自定义天数').fill(days)
                modal.get_by_role('button', name='应用自定义天数').click()
                expect(modal).to_be_visible()
            modal.get_by_role('spinbutton', name='自定义天数').fill('15')
            with page.expect_response('**/api/bots/ledger1/extend') as response:
                modal.get_by_role('button', name='应用自定义天数').click()
            assert response.value.json()['ok']
            assert abs(bot['expire_at'] - time.time() - 15 * 86400) < 3
            assert abs(BotManager(fixture.cfg).find('ledger1')['expire_at'] - time.time() - 15 * 86400) < 3
            before = copy.deepcopy(bot)
            for days in (None, 0, -1, 1.5, True, '15', 36501):
                result = page.evaluate("""async days => {
                    const response = await fetch('/api/bots/ledger1/extend', {
                        method: 'POST', headers: {'Content-Type':'application/json', 'X-Panel-Pass':'FAKE_RENEWAL_PANEL'},
                        body: JSON.stringify({duration:'custom', days})});
                    return response.json();
                }""", days)
                assert not result['ok'], result
                assert bot == before
            page.evaluate("openExt('ledger1','模拟客户（本地预览）')")
            expect(modal.get_by_role('spinbutton', name='自定义天数')).to_have_value('')
            before = bot['expire_at']
            with page.expect_response('**/api/bots/ledger1/extend') as response:
                modal.get_by_role('button', name='1 个月', exact=True).click()
            assert response.value.json()['ok']
            assert bot['expire_at'] == before + 30 * 86400
            page.evaluate("openExt('ledger1','模拟客户（本地预览）')")
            with page.expect_response('**/api/bots/ledger1/extend') as response:
                modal.get_by_role('button', name='试用7天', exact=True).click()
            assert response.value.json()['ok']
            trial_started = time.time()
            assert abs(bot['expire_at'] - trial_started - 7 * 86400) < 3
            page.evaluate("openExt('ledger1','模拟客户（本地预览）')")
            with page.expect_response('**/api/bots/ledger1/extend') as response:
                modal.get_by_role('button', name='1 个月', exact=True).click()
            assert response.value.json()['ok']
            assert abs(bot['expire_at'] - time.time() - 30 * 86400) < 3
            with patch('manager.time.time', return_value=datetime(2026, 10, 23, 12, tzinfo=RENEWAL_TZ).timestamp()), \
                    patch('manager.TgAPI.call', return_value={'message_id': 1}) as send:
                bot.update(expire_at=int(datetime(2026, 10, 28, 18, tzinfo=RENEWAL_TZ).timestamp()), expired_at=0)
                manager.check_renewal_reminders()
                text = send.call_args.kwargs['text']
            import html
            page.set_content('<meta charset="utf-8"><style>body{background:#0e1621;color:#eef3f7;font:15px/1.5 Arial,"Microsoft YaHei";padding:18px}small{color:#9bb1c1}.message{white-space:pre-wrap;background:#192a38;padding:16px;border-radius:12px}</style><h3>续费提醒 · 本地模拟预览</h3><small>非真实 Telegram 客户端截图</small><p class="message">' + html.escape(text) + '</p>')
            page.set_viewport_size({'width': 390, 'height': 430})
            page.screenshot(path=str(output / 'renewal-message-preview.png'))
            assert not errors, errors
            browser.close()
        print('Renewal UI: custom-day HTTP save/reload and invalid inputs, fixed plans, 320/390/1352px and mocked reminder preview passed.')
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
        core.set_base_dir(original_base)
