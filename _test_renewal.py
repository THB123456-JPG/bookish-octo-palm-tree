"""Subscription arithmetic and scheduled notices with no real Telegram calls."""
import copy
from datetime import datetime
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import core
from manager import BotManager, DURATION_MAP, RENEWAL_TZ


class RenewalTests(unittest.TestCase):
    def setUp(self):
        self.base = core.BASE_DIR
        self.tmp = tempfile.TemporaryDirectory()
        core.set_base_dir(self.tmp.name)
        Path(core.DATA_DIR).mkdir()
        self.noon = datetime(2026, 10, 23, 12, tzinfo=RENEWAL_TZ)
        self.now = int(self.noon.timestamp())
        self.mgr = BotManager({})
        self.bot = dict(id='renewal_test', type='ledger', token='123:FAKE_RENEWAL',
                        username='fake_customer_bot', owner_id=111, admin_ids=[111, 222],
                        duration='30d', expire_at=self.now + 5 * 86400,
                        expired_at=0, enabled=True, archive={'enabled': False})
        self.mgr.bots = [self.bot]
        self.mgr.start_bot = Mock()
        self.mgr.save()
        self.api = patch('manager.TgAPI.call', return_value={'message_id': 1})
        self.send = self.api.start()

    def tearDown(self):
        self.api.stop()
        core.set_base_dir(self.base)
        self.tmp.cleanup()

    def tick(self, when=None, manager=None):
        with patch('manager.time.time', return_value=when if when is not None else self.now):
            return (manager or self.mgr).check_renewal_reminders()

    def extend(self, duration):
        with patch('manager.time.time', return_value=self.now):
            self.assertEqual(self.mgr.extend(self.bot['id'], duration), (True, None))

    def test_paid_renewal_adds_remaining_time_and_repeated_renewals(self):
        initial = self.bot['expire_at']
        for duration, days in [('30d', 30), ('90d', 90), ('1d', 1)]:
            self.extend(duration)
            initial += days * 86400
            self.assertEqual(self.bot['expire_at'], initial)
        saved = BotManager({}).find(self.bot['id'])
        self.assertEqual(saved['expire_at'], initial)

    def test_custom_days_replace_remaining_time_and_survive_reload(self):
        from manager import duration_label
        for duration, expiry in [('30d', self.now + 90 * 86400),
                                 ('trial7d', self.now + 3 * 86400),
                                 ('forever', 0), ('30d', self.now - 86400)]:
            self.bot.update(duration=duration, expire_at=expiry, enabled=False)
            with patch('manager.time.time', return_value=self.now):
                self.assertEqual(self.mgr.extend(self.bot['id'], 'custom', 15), (True, None))
            self.assertEqual(self.bot['expire_at'], self.now + 15 * 86400)
            self.assertTrue(self.bot['enabled'])
        saved = BotManager({}).find(self.bot['id'])
        self.assertEqual(saved['expire_at'], self.now + 15 * 86400)
        self.assertEqual(duration_label(saved['duration']), '自定义天数')
        self.extend('1d')
        self.assertEqual(self.bot['expire_at'], self.now + 16 * 86400)

    def test_invalid_custom_days_leave_subscription_unchanged(self):
        before = copy.deepcopy(self.bot)
        for days in (None, 0, -1, 1.5, True, '15', 36501):
            ok, error = self.mgr.extend(self.bot['id'], 'custom', days)
            self.assertFalse(ok)
            self.assertIn('整数', error)
            self.assertEqual(self.bot, before)

    def test_pause_and_resume_preserve_expiry(self):
        expiry = self.bot['expire_at']
        with patch('manager.time.time', return_value=self.now):
            self.assertEqual(self.mgr.set_enabled(self.bot['id'], False), (True, None))
            self.assertFalse(self.bot['enabled'])
            self.assertEqual(self.bot['expire_at'], expiry)
            self.assertEqual(self.mgr.set_enabled(self.bot['id'], True), (True, None))
        self.assertTrue(self.bot['enabled'])
        self.assertEqual(self.bot['expire_at'], expiry)

    def test_expired_renewal_starts_now_and_forever_remains_unlimited(self):
        self.bot.update(expire_at=self.now - 4 * 86400, expired_at=self.now - 86400, enabled=False)
        self.extend('30d')
        self.assertEqual(self.bot['expire_at'], self.now + 30 * 86400)
        self.assertEqual(self.bot['expired_at'], 0)
        self.assertTrue(self.bot['enabled'])
        self.extend('forever')
        self.assertEqual(self.bot['expire_at'], 0)
        self.assertEqual(self.tick(), 0)

    def test_trial_creation_and_first_paid_renewal_do_not_add_trial_remainder(self):
        self.assertEqual(DURATION_MAP['trial7d'], ('试用7天', 7))
        with patch('manager.time.time', return_value=self.now), \
                patch.dict('os.environ', {'PANEL_INSTANCE_CHILD': '1'}):
            self.send.return_value = dict(id=456, username='fake_trial_bot', first_name='试用')
            trial, error = self.mgr.add('试用', '456:FAKE_TRIAL', 'ledger', 'trial7d')
        self.assertIsNone(error)
        self.assertEqual(trial['expire_at'], self.now + 7 * 86400)
        self.bot.update(duration='trial7d', expire_at=self.now + 3 * 86400)
        self.extend('30d')
        self.assertEqual(self.bot['expire_at'], self.now + 30 * 86400)
        self.extend('30d')
        self.assertEqual(self.bot['expire_at'], self.now + 60 * 86400)

    def test_selecting_trial_sets_seven_days_from_now(self):
        self.extend('trial7d')
        self.assertEqual(self.bot['expire_at'], self.now + 7 * 86400)

    def test_noon_notice_only_goes_to_bound_customer_and_survives_restart(self):
        for offset in (-1, -3600, 60, 3600):
            self.assertEqual(self.tick(self.now + offset), 0)
        self.assertEqual(self.tick(), 1)
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual(self.send.call_args.args, ('sendMessage',))
        message = self.send.call_args.kwargs
        self.assertEqual(message['chat_id'], 111)
        self.assertIn('2026-10-28 12:00（北京时间）', message['text'])
        self.assertEqual((message['_attempts'], message['_timeout']), (1, 15))
        self.assertEqual(self.tick(self.now + 30), 0)
        restarted = BotManager({})
        self.assertEqual(self.tick(manager=restarted), 0)
        self.assertEqual(self.tick(self.now + 86400, manager=restarted), 1)
        self.assertEqual(self.send.call_count, 2)

    def test_seven_calendar_days_boundary_and_expiry_day(self):
        for days, hours, sent in [(8, 0, 0), (7, 8, 1), (0, 1, 1), (0, 0, 0), (-1, 0, 0)]:
            with self.subTest(days=days, hours=hours):
                self.bot.pop('renewal_notice_date', None)
                self.bot['expire_at'] = self.now + days * 86400 + hours * 3600
                self.assertEqual(self.tick(), sent)

    def test_skip_unbound_permanent_expired_and_other_execution_nodes(self):
        original = copy.deepcopy(self.bot)
        for patch_values in [dict(owner_id=0, admin_ids=[]), dict(owner_id=-10011),
                             dict(expire_at=0), dict(expired_at=self.now - 1),
                             dict(node_id='other-node')]:
            with self.subTest(patch_values=patch_values):
                self.bot.clear()
                self.bot.update(original, **patch_values)
                self.assertEqual(self.tick(), 0)
        self.send.assert_not_called()
        self.bot.clear()
        self.bot.update(original, owner_id=0, admin_ids=[333, 444])
        self.assertEqual(self.tick(), 1)
        self.assertEqual(self.send.call_args.kwargs['chat_id'], 333)

    def test_extension_cancels_old_cycle_then_new_deadline_starts_next_cycle(self):
        self.assertEqual(self.tick(), 1)
        self.extend('30d')
        new_expiry = self.bot['expire_at']
        self.assertEqual(self.tick(self.now + 86400), 0)
        self.assertEqual(self.tick(new_expiry - 8 * 86400), 0)
        self.assertEqual(self.tick(new_expiry - 7 * 86400), 1)
        self.assertEqual(self.send.call_count, 2)

    def test_uncertain_delivery_is_not_retried_and_does_not_block_other_customers(self):
        other = dict(self.bot, id='renewal_other', token='789:FAKE_OTHER', owner_id=333)
        self.mgr.bots.append(other)
        self.send.side_effect = [core.TgError('simulated timeout'), {'message_id': 2}]
        self.assertEqual(self.tick(), 1)
        self.assertEqual(self.tick(manager=BotManager({})), 0)
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual([c.kwargs['chat_id'] for c in self.send.call_args_list], [111, 333])

    def test_claim_persistence_failure_prevents_send(self):
        with patch.object(self.mgr, 'save', side_effect=OSError('simulated disk failure')):
            with self.assertRaises(OSError):
                self.tick()
        self.send.assert_not_called()

    def setup_clone_reminder(self):
        from ledger_service import LedgerService
        hub = dict(id='hub', username='HubBot', token='456:FAKE_HUB')
        self.bot.update(managed_telegram_id=123, self_service_hub='HubBot')
        self.mgr.ledger_setup = LedgerService(self.mgr, hub, 999, address='mock-address')
        self.mgr.save()

    def test_clone_trial_reminder_is_delayed_and_deduped_per_expiry(self):
        self.setup_clone_reminder()
        self.bot.update(duration='1d', expire_at=self.now + 86400)
        due = self.now + 3 * 3600
        self.assertEqual(self.tick(due - 1), 0)
        self.assertEqual(self.tick(due), 1)
        payload = self.send.call_args.kwargs
        self.assertEqual(payload['chat_id'], 111)
        self.assertEqual(payload['parse_mode'], 'HTML')
        self.assertIn('🛎 <b>到期提醒</b>\n┗ 您的机器人 @fake_customer_bot 将于 <b>2026-10-24 12:00</b> 到期',
                      payload['text'])
        self.assertIn('┗ 剩余 <b>1</b> 天\n\n👇 续费请点击下方按钮：[自助续费]', payload['text'])
        self.assertEqual(payload['reply_markup']['inline_keyboard'][0][0],
                         {'text': '自助续费', 'callback_data': 'lr:plans:renewal_test'})
        self.assertEqual(self.tick(due + 3600), 0)
        saved = BotManager({}).find(self.bot['id'])
        self.assertEqual(saved['renewal_notice_expiry'], self.bot['expire_at'])
        self.bot.update(duration='30d', expire_at=self.now + 30 * 86400)
        self.assertEqual(self.tick(self.bot['expire_at'] - 86401), 0)
        self.assertEqual(self.tick(self.bot['expire_at'] - 86400), 1)

    def test_blocked_child_reminder_falls_back_with_link_to_that_child(self):
        self.setup_clone_reminder()
        self.bot['expire_at'] = self.now + 3600
        self.send.side_effect = [core.TgError('403 bot was blocked by the user'), {'message_id': 2}]
        self.assertEqual(self.tick(), 1)
        button = self.send.call_args.kwargs['reply_markup']['inline_keyboard'][0][0]
        self.assertEqual(button, {'text': '自助续费', 'url': 'https://t.me/fake_customer_bot?start=renew'})

    def test_paused_clone_reminder_links_to_running_hub_if_needed(self):
        self.setup_clone_reminder()
        self.bot.update(enabled=False, expire_at=self.now + 3600)
        self.send.side_effect = [core.TgError('403 bot was blocked by the user'), {'message_id': 2}]
        self.assertEqual(self.tick(), 1)
        button = self.send.call_args.kwargs['reply_markup']['inline_keyboard'][0][0]
        self.assertEqual(button, {'text': '自助续费', 'url': 'https://t.me/HubBot?start=pay_renewal_test'})

    def test_noon_scheduler_wakes_at_noon_instead_of_five_minutes_later(self):
        self.mgr.watchdog_stop = Mock()
        self.mgr.watchdog_stop.is_set.side_effect = [False, True]
        with patch.object(self.mgr, 'check_expiry'), patch('manager.time.time', return_value=self.now - 20):
            self.mgr._watchdog()
        self.mgr.watchdog_stop.wait.assert_called_once_with(20)
        self.send.assert_not_called()


class ReminderTransportTests(unittest.TestCase):
    def test_single_attempt_does_not_retry_unknown_outcome_or_send_internal_options(self):
        api = core.TgAPI('123:FAKE_TRANSPORT')
        with patch.object(api.session, 'post', side_effect=core.requests.Timeout('simulated')) as post:
            with self.assertRaises(core.TgError):
                api.call('sendMessage', chat_id=111, text='test', _attempts=1, _timeout=15)
        self.assertEqual(post.call_count, 1)
        self.assertEqual(post.call_args.kwargs['json'], {'chat_id': 111, 'text': 'test'})
        self.assertEqual(post.call_args.kwargs['timeout'], 15)
        response = Mock()
        response.json.return_value = {'ok': False, 'error_code': 429, 'description': 'fake limit'}
        with patch.object(api.session, 'post', return_value=response) as post, patch('core.time.sleep') as sleep:
            with self.assertRaises(core.TgError):
                api.call('sendMessage', _attempts=1, _timeout=15)
        post.assert_called_once()
        sleep.assert_not_called()


if __name__ == '__main__':
    unittest.main()
