"""Password guessing stays isolated to its source, including behind Nginx."""
import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import panel
from panel import PanelHandler


class PanelLoginSecurityTests(unittest.TestCase):
    def setUp(self):
        self.patches = [
            patch.object(PanelHandler, 'password', 'FAKE-ADMIN-PASSWORD'),
            patch.object(PanelHandler, 'mgr', SimpleNamespace(bots=[], cfg={})),
            patch.object(PanelHandler, 'merch', Mock()),
            patch.object(PanelHandler, 'token_secret', 'FAKE-SIGNING-SECRET'),
            patch.object(PanelHandler, '_fails', {}),
            patch.object(PanelHandler, '_lock_until', {}),
            patch.object(PanelHandler, '_access_seen', {}),
            patch('panel.log'), patch('panel.login_log.add'),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        PanelHandler.merch.verify.return_value = None
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), PanelHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)

    def close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def request(self, ip='198.51.100.1', password=None, user=None, forwarded=None):
        headers = {'X-Real-IP': ip, 'Content-Type': 'application/json'}
        if forwarded is not None:
            headers['X-Forwarded-For'] = forwarded
        body = None
        path = '/api/appearance'
        if user is not None:
            path = '/api/login'
            body = json.dumps({'user': user, 'pass': password or ''}).encode()
        elif password is not None:
            headers['X-Panel-Pass'] = password
        req = Request('http://127.0.0.1:%s%s' % (self.server.server_port, path),
                      body, headers)
        try:
            response = urlopen(req, timeout=5)
        except HTTPError as e:
            response = e
        with response:
            return response.status, json.load(response)

    def test_proxy_clients_do_not_share_lock_or_global_lock(self):
        for n in range(8):
            for _ in range(panel.FAIL_LIMIT):
                self.assertEqual(self.request(ip='198.51.100.%s' % (n+1),
                                              password='wrong')[0], 401)
        self.assertEqual(self.request(ip='203.0.113.10',
                                      password=PanelHandler.password)[0], 200)
        status, body = self.request(password=PanelHandler.password)
        self.assertEqual(status, 401)
        self.assertIn('秒后再试', body['error'])

    def test_changing_account_or_entry_point_does_not_reset_source_limit(self):
        for n in range(panel.FAIL_LIMIT):
            self.assertEqual(self.request(user='unknown%s' % n, password='wrong')[0], 401)
        status, body = self.request(user='', password=PanelHandler.password)
        self.assertEqual(status, 401)
        self.assertIn('秒后再试', body['error'])
        self.assertEqual(self.request(password=PanelHandler.password)[0], 401)
        self.assertEqual(self.request(ip='203.0.113.10', user='',
                                      password=PanelHandler.password)[0], 200)

    def test_header_and_login_post_share_limit(self):
        for n in range(panel.FAIL_LIMIT):
            self.request(password='wrong', user='' if n % 2 else None)
        status, body = self.request(user='', password=PanelHandler.password)
        self.assertEqual(status, 401)
        self.assertIn('秒后再试', body['error'])

    def test_forwarded_header_cannot_choose_another_source(self):
        for n in range(panel.FAIL_LIMIT):
            self.request(user='', password='wrong', forwarded='203.0.113.%s' % (n+1))
        status, body = self.request(user='', password=PanelHandler.password,
                                    forwarded='203.0.113.100')
        self.assertEqual(status, 401)
        self.assertIn('秒后再试', body['error'])

    def test_direct_client_cannot_supply_proxy_headers(self):
        handler = object.__new__(PanelHandler)
        handler.client_address = ('198.51.100.20', 12345)
        handler.headers = {'X-Real-IP': '203.0.113.10',
                           'X-Forwarded-For': '203.0.113.11'}
        self.assertEqual(handler._client_ip(), '198.51.100.20')
        handler.client_address = ('127.0.0.1', 12345)
        self.assertEqual(handler._client_ip(), '203.0.113.10')
        handler.headers['X-Real-IP'] = 'invalid, 203.0.113.10'
        self.assertEqual(handler._client_ip(), '127.0.0.1')
        handler.client_address = ('::1', 12345)
        handler.headers['X-Real-IP'] = '2001:db8:0:0:0:0:0:1'
        self.assertEqual(handler._client_ip(), '2001:db8::1')

    def test_guessed_merchant_account_remains_available_from_other_source(self):
        for _ in range(panel.FAIL_LIMIT):
            self.request(user='merchant', password='wrong')
        PanelHandler.merch.verify.return_value = {'mid': 'fake', 'user': 'merchant'}
        status, body = self.request(ip='203.0.113.10', user='merchant', password='FAKE')
        self.assertEqual(status, 200)
        self.assertEqual(body['role'], 'merchant')
        self.assertTrue(body['token'])

    def test_first_bad_password_immediately_locks_each_entry_point(self):
        for n, user in enumerate((None, '', 'merchant')):
            with self.subTest(user=user):
                ip = '198.51.100.%s' % (20 + n)
                status, body = self.request(ip=ip, user=user, password='wrong')
                self.assertEqual(status, 401)
                self.assertIn('秒后再试', body['error'])
                self.assertEqual(self.request(ip=ip, password=PanelHandler.password)[0], 401)
                self.assertEqual(self.request(ip='203.0.113.10',
                                              password=PanelHandler.password)[0], 200)

    def test_repeated_correct_password_headers_keep_automatic_login_working(self):
        for _ in range(10):
            self.assertEqual(self.request(password=PanelHandler.password)[0], 200)

    def test_inflight_automatic_login_cannot_clear_a_newer_ip_lock(self):
        entered, finish = threading.Event(), threading.Event()
        clear = PanelHandler._clear_fail

        def delayed_clear(handler, ip):
            entered.set()
            finish.wait(5)
            clear(handler, ip)

        with patch.object(PanelHandler, '_clear_fail', delayed_clear):
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(self.request, password=PanelHandler.password)
                try:
                    self.assertTrue(entered.wait(3))
                    self.assertEqual(self.request(password='wrong')[0], 401)
                finally:
                    finish.set()
                self.assertEqual(pending.result(timeout=5)[0], 200)
        status, body = self.request(password=PanelHandler.password)
        self.assertEqual(status, 401)
        self.assertIn('秒后再试', body['error'])

    def test_missing_credentials_do_not_lock_out_later_login(self):
        for _ in range(panel.FAIL_LIMIT + 1):
            self.assertEqual(self.request()[0], 401)
        self.assertEqual(self.request(password=PanelHandler.password)[0], 200)

    def test_blocked_requests_skip_password_check_and_repeated_audit_rows(self):
        for _ in range(panel.FAIL_LIMIT):
            self.request(user='unknown', password='wrong')
        attempts = PanelHandler.merch.verify.call_count
        records = panel.login_log.add.call_count
        for _ in range(3):
            status, body = self.request(user='another', password='wrong')
            self.assertEqual(status, 401)
            self.assertIn('秒后再试', body['error'])
        self.assertEqual(PanelHandler.merch.verify.call_count, attempts)
        self.assertEqual(panel.login_log.add.call_count, records)

    def test_lock_expires_and_success_clears_previous_failures(self):
        with patch('panel.time.time', return_value=1800000000):
            for _ in range(panel.FAIL_LIMIT):
                self.request(password='wrong')
        with patch('panel.time.time', return_value=1800000000 + panel.LOCK_TIME + 1):
            self.assertEqual(self.request(password=PanelHandler.password)[0], 200)
            for _ in range(panel.FAIL_LIMIT - 1):
                self.request(password='wrong')
            self.assertEqual(self.request(password=PanelHandler.password)[0], 200)


if __name__ == '__main__':
    unittest.main()
