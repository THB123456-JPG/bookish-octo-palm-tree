"""Exercise registration, attribution, checkout and IPC without Telegram traffic."""
import os
from io import BytesIO
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

import core
from ledger_service import DEFAULT_PRICES, LedgerService, confirmed_memo, forward, payment_qr, relay_key, start_service
from manager import BotManager
from _test_miniapp import signed


HUB_TOKEN = '10001:FAKE_HUB'
PAY_ADDRESS = 'T9yD14Nj9j7xAB4dbGeiX9h8unkKHxuWwb'


def private(uid, **values):
    return {'message': dict(chat={'type': 'private', 'id': uid}, **values, **{'from': {'id': uid}})}


class LedgerServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = core.BASE_DIR
        self.addCleanup(core.set_base_dir, base)
        core.set_base_dir(self.temp.name)
        os.mkdir(core.DATA_DIR)
        self.manager = BotManager({'miniapp_base_url': 'https://example.test'})
        self.hub = dict(id='hub', type='ledger', token=HUB_TOKEN, username='HubBot',
                        owner_id=11, enabled=True, expire_at=0)
        self.manager.bots.append(self.hub)
        self.service = LedgerService(self.manager, self.hub, 11, PAY_ADDRESS)
        self.calls = []
        self.tokens = []
        self.webhook = ''
        self.managed_mode = True

        def api_call(api, method, **kwargs):
            self.calls.append((method, kwargs))
            self.tokens.append(api.token)
            if method == 'getMe':
                identifier = int(api.token.partition(':')[0])
                return {'id': identifier, 'is_bot': True, 'username': f'bot_{identifier}',
                        'can_manage_bots': self.managed_mode}
            if method == 'getManagedBotToken':
                return f'{kwargs["user_id"]}:FAKE_MANAGED'
            if method == 'getWebhookInfo':
                return {'url': self.webhook}
            if method == 'getMyDefaultAdministratorRights':
                return {}
            return True

        telegram = patch.object(core.TgAPI, 'call', autospec=True, side_effect=api_call)
        photo = patch.object(core.TgAPI, 'call_file', side_effect=core.TgError('mock upload'))
        runner = patch.object(self.manager, 'start_bot')
        instance = patch.dict(os.environ, {'PANEL_INSTANCE_CHILD': '1'})
        for mocked in (telegram, photo, runner, instance):
            mocked.start()
            self.addCleanup(mocked.stop)

    def create(self, uid, number, parent=''):
        self.service.handle(private(uid, text=f'/start ref_{parent}' if parent else '/start'))
        update = dict(user=dict(id=uid, first_name='Customer'), bot=dict(id=number, is_bot=True))
        self.service.handle({'managed_bot': update})
        return self.manager.bots[-1], update

    def test_contact_support_points_to_requested_account(self):
        child, _ = self.create(101, 20001)
        self.service.handle(private(101, text='联系客服'), child['id'])
        self.assertEqual(self.calls[-1][1]['reply_markup']['inline_keyboard'][0][0]['url'],
                         'https://t.me/Rebot_No1')
        self.service.handle(private(101, text='/paysupport'))
        self.assertEqual(self.calls[-1][1]['reply_markup']['inline_keyboard'][0][0]['url'],
                         'https://t.me/Rebot_No1')

    def test_trial_invites_are_nested_and_replayed_update_does_not_create_another_bot(self):
        first, event = self.create(101, 20001)
        second, _ = self.create(102, 20002, first['id'])
        third, _ = self.create(103, 20003, second['id'])
        self.service.handle({'managed_bot': event})
        self.assertEqual(len(self.manager.bots), 4)
        self.assertEqual(first['owner_id'], 101)
        self.assertIn(first['expire_at'] - int(time.time()), (86399, 86400))
        self.assertEqual(second['referral_parent'], first['id'])
        self.assertEqual(third['referral_parent'], second['id'])
        self.assertEqual(BotManager({}).find(third['id'])['owner_id'], 103)
        presets = [args for (method, args), token in zip(self.calls, self.tokens)
                   if method == 'setMyDefaultAdministratorRights' and token == first['token']]
        self.assertEqual(len(presets), 1)
        self.assertFalse(presets[0]['for_channels'])
        self.assertTrue(presets[0]['rights']['can_delete_messages'])
        self.service.handle(private(101, text=f'/start stats_{first["id"]}'))
        self.assertIn('直接邀请 1 台 · 间接邀请 1 台', self.calls[-1][1]['text'])
        self.service.handle({'managed_bot': dict(event, user={'id': 99})})
        self.assertTrue(first['managed_owner_mismatch'])
        self.assertFalse(self.manager.should_run(first))

    def test_existing_token_requires_signed_identity_and_no_webhook(self):
        self.managed_mode = False
        self.service.handle(private(71, text='创建同款'))
        self.service.clone_options(71)
        rows = self.calls[-1][1]['reply_markup']['inline_keyboard']
        self.assertEqual(rows[0][0]['web_app']['url'], 'https://example.test/miniapp/ledger-setup')
        self.assertNotIn('快速创建', str(rows))
        raw = signed(HUB_TOKEN, 71)
        token = '33333:FAKE_1234567890123456789'
        with self.assertRaises(PermissionError):
            self.service.import_bot(signed(HUB_TOKEN, 72), token)
        self.webhook = 'https://callback.example.test'
        with self.assertRaisesRegex(ValueError, 'Webhook'):
            self.service.import_bot(raw, token)
        self.webhook = ''
        bot = self.service.import_bot(raw, token)
        self.assertEqual(bot['owner_id'], 71)
        self.assertTrue(bot['imported_token'])
        self.service.handle(private(72, text='创建同款'))
        with self.assertRaises(ValueError):
            self.service.import_bot(signed(HUB_TOKEN, 72), token)

    def test_clone_buttons_owner_scope_and_delete_requires_uncancelled_confirmation(self):
        bot, _ = self.create(101, 20001)
        bid = bot['id']
        self.create(102, 20002)

        def click(uid, action):
            query = {'id': 'clone', 'data': action, 'from': {'id': uid},
                     'message': {'chat': {'type': 'private', 'id': uid}}}
            self.service.handle({'callback_query': query})

        self.service.handle(private(101, text='克隆同款'))
        rows = self.calls[-1][1]['reply_markup']['inline_keyboard']
        self.assertEqual([row[0]['callback_data'] for row in rows], [f'lr:clone:view:{bid}', 'lr:clone:new:0'])
        click(101, 'lr:clone:new:0')
        new = self.calls[-1][1]['reply_markup']['inline_keyboard'][0]
        self.assertIn('/newbot/HubBot/', new[0]['url'])
        self.assertIn('web_app', new[1])
        click(102, f'lr:clone:pause:{bid}')
        self.assertTrue(bot['enabled'])
        click(101, f'lr:clone:pause:{bid}')
        self.assertTrue(bot['enabled'])
        click(101, self.calls[-1][1]['reply_markup']['inline_keyboard'][0][0]['callback_data'])
        self.assertFalse(bot['enabled'])
        click(101, f'lr:clone:resume:{bid}')
        self.assertTrue(bot['enabled'])
        self.assertIn('/setprivacy', self.calls[-1][1]['text'])
        self.assertEqual(self.calls[-1][1]['reply_markup']['inline_keyboard'][1][0]['url'], 'https://t.me/BotFather')
        click(101, f'lr:clone:delete:{bid}')
        confirmation, cancel = self.calls[-1][1]['reply_markup']['inline_keyboard'][0]
        click(101, cancel['callback_data'])
        click(101, confirmation['callback_data'])
        self.assertIsNotNone(self.manager.find(bid))
        self.service.invoice(101, bid, '30d')
        click(101, f'lr:clone:delete:{bid}')
        confirmation = self.calls[-1][1]['reply_markup']['inline_keyboard'][0][0]['callback_data']
        click(101, confirmation)
        self.assertIn('待核对的续费订单', self.calls[-1][1]['text'])
        next(iter(self.service.state['orders'].values()))['txid'] = 'a' * 64
        click(101, f'lr:clone:delete:{bid}')
        confirmation = self.calls[-1][1]['reply_markup']['inline_keyboard'][0][0]['callback_data']
        click(102, confirmation)
        self.assertIsNotNone(self.manager.find(bid))
        click(101, confirmation)
        self.assertIsNone(self.manager.find(bid))

    def test_child_clone_flow_replies_in_current_chat_and_preserves_invitation(self):
        child, _ = self.create(101, 20001)
        bid, token = child['id'], child['token']
        self.service.handle(private(101, text='创建同款'), bid)
        menu, listing = self.calls[-2:]
        keys = menu[1]['reply_markup']['keyboard']
        self.assertEqual(keys[1][1]['text'], '消息清理')
        self.assertEqual(keys[-1][-1]['text'], '克隆同款')
        self.assertEqual(self.tokens[-2:], [token, token])
        rows = listing[1]['reply_markup']['inline_keyboard']
        self.assertEqual([row[0]['callback_data'] for row in rows],
                         [f'lr:clone:view:{bid}', 'lr:clone:new:0', f'lr:clone:stats:{bid}'])

        def click(uid, data):
            self.service.handle({'callback_query': {'id': 'q', 'data': data, 'from': {'id': uid},
                                 'message': {'chat': {'type': 'private', 'id': uid}}}}, bid)
            self.assertEqual(self.tokens[-1], token)

        click(101, f'lr:clone:stats:{bid}')
        self.assertIn(f'https://t.me/{child["username"]}?start=ref_{bid}', self.calls[-1][1]['text'])
        click(102, f'lr:clone:view:{bid}')
        self.assertIn('不可管理', self.calls[-1][1]['text'])
        self.service.handle(private(102, text='⧉ 克隆同款'), bid)
        click(102, 'lr:clone:new:0')
        self.assertEqual(self.calls[-1][1]['reply_markup']['inline_keyboard'][0][1]['web_app']['url'],
                         f'https://example.test/miniapp/ledger-setup?source={bid}')
        imported_token = '33333:FAKE_1234567890123456789'
        with self.assertRaisesRegex(ValueError, '登录验证失败'):
            self.service.import_bot(signed(HUB_TOKEN, 102), imported_token, bid)
        clone = self.service.import_bot(signed(token, 102), imported_token, bid)
        self.assertEqual(clone['referral_parent'], bid)
        self.assertEqual(self.tokens[-1], token)
        click(103, 'lr:clone:new:0')
        self.service.handle({'managed_bot': {'user': {'id': 103}, 'bot': {'id': 20003, 'is_bot': True}}})
        self.assertEqual(self.tokens[-1], token)
        self.assertIn('已开通', self.calls[-1][1]['text'])

    def test_fixed_prices_owner_only_unique_orders_and_exact_chain_settlement(self):
        bot, _ = self.create(101, 20001)
        second, _ = self.create(102, 20002)
        self.service.handle(private(102, text='/price 30d 50'))
        self.assertEqual(self.service.state['prices'], DEFAULT_PRICES)
        self.service.handle(private(101, text=f'/start pay_{bot["id"]}'))
        tiers = self.calls[-1][1]['reply_markup']['inline_keyboard']
        self.assertEqual([row[0]['text'] for row in tiers],
                         ['◇ 月付（20 U）', '◇ 季付（58 U）', '◇ 半年（108 U）',
                          '◇ 一年（218 U）', '◇ 永久（318 U）'])
        query = dict(id='test', data=tiers[0][0]['callback_data'],
                     message={'chat': {'type': 'private', 'id': 102}}, **{'from': {'id': 102}})
        self.service.handle({'callback_query': query})
        self.assertFalse(self.service.state['orders'])
        query['message']['chat']['id'] = query['from']['id'] = 101
        self.service.handle({'callback_query': query})
        self.service.invoice(101, bot['id'], '30d')
        self.assertEqual(len(self.service.state['orders']), 1)
        self.service.invoice(102, second['id'], '30d')
        first_order, second_order = self.service.state['orders'].values()
        self.assertEqual(first_order['until'] - first_order['created'], 600_000)
        self.assertEqual((first_order['amount'], second_order['amount']), (20_010_000, 20_020_000))
        first_key, second_key = self.service.state['orders']
        before = bot['expire_at']
        tx = dict(coin='USDT', to=PAY_ADDRESS, amount=first_order['amount'],
                  timestamp=first_order['created'] + 1, hash='a' * 64)
        for ignored in (dict(tx, coin='TRX'), dict(tx, to='wrong'), dict(tx, amount=200),
                        dict(tx, amount=20_000_000), dict(tx, timestamp=first_order['created'] - 1)):
            self.service.settle(PAY_ADDRESS, ignored)
        self.assertEqual(bot['expire_at'], before)
        check = dict(query, data=f'lr:check:{bot["id"]}:{first_key}')
        self.service.handle({'callback_query': check})
        self.assertTrue(self.service.scan_requested.is_set())
        self.assertIn('已发起查询', self.calls[-1][1]['text'])
        self.assertEqual(bot['expire_at'], before)
        self.service.scan_requested.clear()
        check = dict(check, message={'chat': {'id': 102, 'type': 'private'}}, **{'from': {'id': 102}})
        self.service.handle({'callback_query': check})
        self.assertFalse(self.service.scan_requested.is_set())
        second_before = second['expire_at']
        with (
            patch('ledger_service.tron_chain.transfers', return_value=([tx], 0)),
            patch('ledger_service.confirmed_memo') as fetch_memo,
        ):
            self.service.scan()
            fetch_memo.assert_not_called()
        self.assertEqual(second['expire_at'], second_before)
        reloaded = LedgerService(self.manager, self.hub, 11, PAY_ADDRESS)
        reloaded.settle(PAY_ADDRESS, tx)
        self.assertEqual(bot['expire_at'], before + 30 * 86400)
        late = dict(tx, hash='b' * 64, amount=second_order['amount'],
                    timestamp=second_order['until'] + 1, memo=second_key)
        reloaded.settle(PAY_ADDRESS, late)
        self.assertEqual(second['expire_at'], second_before)
        self.assertEqual(list(reloaded.state['orders'].values())[1]['status'], 'review')
        reloaded.invoice(102, second['id'], 'forever')
        final_key, final = list(reloaded.state['orders'].items())[-1]
        reloaded.settle(PAY_ADDRESS, dict(tx, hash='c' * 64, amount=final['amount'],
                                         timestamp=final['created'], memo=final_key))
        self.assertEqual((second['expire_at'], second['duration']), (0, 'forever'))

    def test_old_discounted_order_remains_payable_and_new_order_uses_full_price(self):
        bot, _ = self.create(101, 20001)
        self.service.invoice(101, bot['id'], '30d')
        old = next(iter(self.service.state['orders'].values()))
        old['amount'] = 19_999_997
        self.service.invoice(101, bot['id'], '30d')
        self.assertEqual(len(self.service.state['orders']), 2)
        self.assertEqual(list(self.service.state['orders'].values())[-1]['amount'], 20_010_000)
        self.service.settle(PAY_ADDRESS, dict(coin='USDT', to=PAY_ADDRESS, amount=old['amount'],
                            timestamp=old['created'], hash='e' * 64))
        self.assertEqual(old['status'], 'paid')

    def test_expired_order_reuses_tail_only_for_same_subscription(self):
        bot, _ = self.create(101, 20001)
        self.service.invoice(101, bot['id'], '30d')
        old = next(iter(self.service.state['orders'].values()))
        old.update(created=old['created'] - 700_000, until=old['until'] - 700_000)
        self.service.invoice(101, bot['id'], '30d')
        current = list(self.service.state['orders'].values())[-1]
        self.assertEqual((old['amount'], current['amount']), (20_010_000, 20_010_000))
        self.service.settle(PAY_ADDRESS, dict(coin='USDT', to=PAY_ADDRESS, amount=current['amount'],
                            timestamp=current['created'], hash='5' * 64))
        self.assertNotIn('status', old)
        self.assertEqual(current['status'], 'paid')

    def test_qr_label_has_margin_for_full_address(self):
        try:
            import qrcode
        except ImportError:
            self.skipTest('qrcode is unavailable')
        from PIL import Image, ImageChops

        address = 'T' + 'W' * 33
        with BytesIO() as output:
            payment_qr(address, output)
            output.seek(0)
            image = Image.open(output).convert('RGB')
        # The address is below the QR, including for a particularly wide label.
        label = image.crop((0, image.height - 23, image.width, image.height))
        diff = ImageChops.difference(label, Image.new('RGB', label.size, '#f2faf4'))
        left, _, right, _ = diff.getbbox()
        self.assertGreaterEqual(left, 15)
        self.assertLessEqual(right, image.width - 15)

    def test_old_integer_order_still_requires_its_original_memo(self):
        bot, _ = self.create(101, 20001)
        self.service.invoice(101, bot['id'], '30d')
        key, order = next(iter(self.service.state['orders'].items()))
        order.update(amount=20_000_000, memo_required=True)
        tx = dict(coin='USDT', to=PAY_ADDRESS, amount=order['amount'],
                  timestamp=order['created'], hash='2' * 64)
        self.service.settle(PAY_ADDRESS, tx)
        self.assertNotIn('status', order)
        self.service.settle(PAY_ADDRESS, dict(tx, memo=key))
        self.assertEqual(order['status'], 'paid')

    def test_reads_chain_memo_only_from_successful_solidified_transaction(self):
        txid = '9' * 64
        with patch('ledger_service.requests.post') as post:
            result = post.return_value
            result.json.return_value = {'txID': txid, 'ret': [{'contractRet': 'SUCCESS'}],
                                        'raw_data': {'data': '414243'}}
            self.assertEqual(confirmed_memo(txid), 'ABC')
            self.assertTrue(post.call_args.args[0].endswith('/walletsolidity/gettransactionbyid'))
        confirmed_memo.cache_clear()

    def test_hub_shares_existing_poller_and_only_forwards_its_private_service_commands(self):
        child, _ = self.create(101, 20001)
        other, _ = self.create(102, 20002)
        self.service.invoice(101, child['id'], '30d')
        original = next(iter(self.service.state['orders']))
        self.hub['instance_folder'] = 'HubBot'
        find_bot = lambda bid: next((bot for bot in self.manager.bots if bot['id'] == bid), None)
        with patch.object(self.manager, 'find', side_effect=find_bot):
            with patch.dict(os.environ, {'LEDGER_SERVICE_BOT': 'hubbot', 'LEDGER_RENEW_ADDRESS': PAY_ADDRESS}):
                server = start_service(self.manager)
            self.hub.pop('instance_folder')
            try:
                _, _, port, key = self.manager.ledger_service
                with patch.dict(os.environ, {'PANEL_LEDGER_SERVICE_PORT': str(port),
                        'PANEL_LEDGER_SERVICE_KEY': relay_key(key, 'hub'), 'PANEL_LEDGER_SERVICE_MAIN': '1'}):
                    self.assertFalse(forward(private(11, text='/help'), 'hub'))
                    self.assertTrue(forward(private(11, text='/price 30d 20'), 'hub'))
                service = self.manager.ledger_setup
                self.assertEqual(service.state['prices']['30d'], 20)
                with patch.dict(os.environ, {'PANEL_LEDGER_SERVICE_PORT': str(port),
                        'PANEL_LEDGER_SERVICE_KEY': relay_key(key, child['id']), 'PANEL_LEDGER_SERVICE_MAIN': '0'}):
                    from urllib.error import HTTPError
                    with self.assertRaises(HTTPError) as denied:
                        forward(private(101, text='自助续费'), other['id'])
                    self.assertEqual(denied.exception.code, 403)
                    denied.exception.close()
                    self.assertFalse(forward(private(11, text='/price 30d 1'), child['id']))
                    self.assertTrue(forward(private(101, text='⧉ 克隆同款'), child['id']))
                    self.assertEqual(self.tokens[-1], child['token'])
                    self.assertIn('克隆同款机器人', self.calls[-1][1]['text'])
                    self.assertTrue(forward(private(101, text='/start renew'), child['id']))
                    self.assertEqual(self.tokens[-1], child['token'])
                    self.assertIn('自助续费', self.calls[-1][1]['text'])
                    self.assertTrue(forward(private(101, text='◎ 自助续费'), child['id']))
                    self.assertEqual(self.tokens[-1], child['token'])
                    action = self.calls[-1][1]['reply_markup']['inline_keyboard'][0][0]
                    self.assertNotIn('url', action)
                    query = {'id': 'buy', 'data': action['callback_data'], 'from': {'id': 101},
                             'message': {'chat': {'type': 'private', 'id': 101}}}
                    self.assertTrue(forward({'callback_query': query}, child['id']))
                    self.assertEqual(self.tokens[-2:], [child['token'], child['token']])
                self.assertEqual(list(service.state['orders']), [original])
                order = service.state['orders'][original]
                self.assertEqual(order['reply_bid'], child['id'])
                service.settle(PAY_ADDRESS, dict(coin='USDT', to=PAY_ADDRESS, amount=order['amount'],
                               timestamp=order['created'], hash='f' * 64, memo=original))
                self.assertEqual(self.tokens[-1], child['token'])
            finally:
                server.scanner_stop.set()
                server.shutdown()
                server.server_close()


if __name__ == '__main__':
    unittest.main()
