"""Global footer settings use admin auth and preserve bot configuration/data."""
import hashlib
from http.server import ThreadingHTTPServer
import json
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import core
import miniapp
from panel import PanelHandler
from _test_miniapp import setup_fixture


class AppearanceTests(unittest.TestCase):
    def test_admin_edit_is_global_readable_and_cannot_change_other_settings(self):
        original = core.BASE_DIR
        with tempfile.TemporaryDirectory() as folder:
            mgr = setup_fixture(folder)
            baseline = dict(mgr.cfg)
            before = hashlib.sha256(miniapp.ledger_path(mgr.find('ledger1')).read_bytes()).hexdigest()
            class Handler(PanelHandler):
                password = 'FAKE_PANEL'
                merch = None
            Handler.mgr = mgr
            server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            def request(value=None, auth=True):
                body = None if value is None else json.dumps({'footer_text': value}).encode()
                headers = {'Content-Type': 'application/json'}
                if auth:
                    headers['X-Panel-Pass'] = Handler.password
                req = Request('http://127.0.0.1:%s/api/appearance' % server.server_port, body, headers)
                try:
                    response = urlopen(req, timeout=5)
                except HTTPError as error:
                    response = error
                with response:
                    return response.status, json.load(response)
            try:
                self.assertEqual(request(auth=False)[0], 401)
                with patch.object(Handler, '_gate', return_value={'role': 'merchant'}):
                    self.assertEqual(request()[0], 403)
                    self.assertEqual(request('bad')[0], 403)
                self.assertEqual(request()[1]['footer_text'], miniapp.DEFAULT_FOOTER)
                self.assertEqual(request('  联系开发者@ExampleDev  ')[0], 200)
                for bid, uid in (('ledger1', 111), ('ledger1', 999), ('ledger2', 333)):
                    self.assertEqual(miniapp.overview(mgr, mgr.find(bid), uid)['footer_text'], '联系开发者@ExampleDev')
                self.assertEqual(core.load_json(core.CONFIG_FILE, {})['miniapp_footer_text'], '联系开发者@ExampleDev')
                for invalid in ('x'*65, '😀'*33, 'two\nlines', 123):
                    self.assertEqual(request(invalid)[0], 400)
                self.assertEqual({k: v for k, v in mgr.cfg.items() if k != 'miniapp_footer_text'}, baseline)
                self.assertEqual(hashlib.sha256(miniapp.ledger_path(mgr.find('ledger1')).read_bytes()).hexdigest(), before)
                self.assertEqual(request('')[0], 200)
                self.assertEqual(request()[1]['footer_text'], '')
            finally:
                server.shutdown()
                server.server_close()
                worker.join()
                core.set_base_dir(original)


if __name__ == '__main__':
    unittest.main()
