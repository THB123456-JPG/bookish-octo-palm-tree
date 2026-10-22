"""Customer APIs and real ledger dispatch, with isolated SQLite and mocked sends."""
import tempfile
import unittest
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import core
import customer_config as CC
import miniapp
from _test_miniapp import setup_fixture
from runners.ledger import LedgerRunner
from runners.ledger import commands as C
from runners.ledger.customer_runtime import CustomerRuntime, TZ


class CustomerTests(unittest.TestCase):
    def setUp(self):
        self.base = core.BASE_DIR
        self.tmp = tempfile.TemporaryDirectory()
        self.mgr = setup_fixture(self.tmp.name)
        self.bot = self.mgr.find('ledger1')
        self.r = LedgerRunner(self.mgr, self.bot)
        self.calls = []
        self.r.api = SimpleNamespace(call=self.call)
        self.mid = 100

    def call(self, method, **kw):
        self.calls.append((method, kw))
        return {'message_id': len(self.calls), 'status': 'administrator'}

    def tearDown(self):
        self.r.close_db()
        self.tmp.cleanup()
        core.set_base_dir(self.base)

    def save(self, section, value, uid=111, revision=None):
        return miniapp.action(self.mgr, self.bot, uid, 'customer',
            dict(section=section, value=value, revision=CC.settings(self.bot)['revision'] if revision is None else revision))

    def features(self, **patches):
        cfg = CC.settings(self.bot)['features']
        cfg.update(patches)
        self.save('features', cfg)

    def grant(self, uid, **kw):
        p = dict(manage=False, global_ops=False, broadcast=False, groups=[])
        p.update(kw)
        miniapp.action(self.mgr, self.bot, 111, 'staff', dict(user_id=uid,add=True,name='测试',grants=p))

    def test_unpaid_rmb_switch_defaults_off_persists_and_is_customer_scoped(self):
        cid = -10022
        self.assertFalse(CC.settings(self.bot)['features']['unpaid_rmb'])
        fields = miniapp.overview(self.mgr, self.bot, 111)['feature_fields']
        self.assertIn(('账单显示', 'unpaid_rmb', '未下发显示人民币', False), [row[:4] for row in fields])
        self.send('设置汇率6.65', cid=cid)
        self.send('下发-890', cid=cid)
        before = C.format_bill(self.r.store, cid)
        original = [tuple(row) for row in self.r.store.conn.execute('SELECT * FROM entries')]
        self.assertIn('未下发：【<a href="https://t.me/">890U</a>】', before)
        with self.assertRaises(PermissionError):
            self.save('features', dict(CC.settings(self.bot)['features'], unpaid_rmb=True), uid=222)
        self.features(unpaid_rmb=True)
        self.send('账单', cid=cid)
        self.assertIn('5918.5¥ | 890U', self.calls[-1][1]['text'])
        saved = core.load_json(core.BOTS_FILE, [])
        self.assertTrue(CC.settings(next(b for b in saved if b['id'] == self.bot['id']))['features']['unpaid_rmb'])
        self.assertFalse(CC.settings(self.mgr.find('ledger2'))['features']['unpaid_rmb'])
        self.features(unpaid_rmb=False)
        self.send('账单', cid=cid)
        self.assertEqual(C.format_bill(self.r.store, cid), before)
        self.assertEqual(original, [tuple(row) for row in self.r.store.conn.execute('SELECT * FROM entries')])

    def test_private_help_dispatch_uses_nine_category_menu(self):
        for uid in (111, 999):
            for text in ('帮助', '/help', '使用说明', '菜单'):
                with self.subTest(uid=uid, text=text):
                    self.calls.clear()
                    self.r.handle({'message': {'message_id': 1,
                        'chat': {'id': uid, 'type': 'private'},
                        'from': {'id': uid, 'first_name': '测试'}, 'text': text}})
                    messages = [kw for method, kw in self.calls if method == 'sendMessage']
                    self.assertEqual(len(messages), 1)
                    self.assertLess(len(messages[0]['text']), 200)
                    rows = messages[0]['reply_markup']['inline_keyboard']
                    self.assertEqual([len(row) for row in rows], [3, 3, 3, 1])
                    self.assertNotIn('【记账】', messages[0]['text'])

    def send(self, text, uid=111, cid=-10011, reply=None):
        self.mid += 1
        msg = dict(message_id=self.mid, chat=dict(id=cid,type='supergroup',title='测试'),
                   text=text, **{'from':dict(id=uid,first_name='测试',username='tester')})
        if reply:
            msg['reply_to_message'] = dict(message_id=reply, **{'from':dict(id=uid,first_name='测试')})
        self.r._dispatch(cid,msg['chat'],msg,msg['from'],text)
        return self.mid

    def test_roles_are_combined_and_scoped_on_api_and_dispatch(self):
        self.grant(555, groups=[-10011])
        self.grant(556, global_ops=True)
        self.grant(557, broadcast=True)
        self.grant(558, manage=True)
        self.assertEqual([g['chat_id'] for g in miniapp.overview(self.mgr,self.bot,555)['groups']], [-10011])
        self.assertEqual(len(miniapp.overview(self.mgr,self.bot,556)['groups']), 2)
        self.assertEqual(miniapp.overview(self.mgr,self.bot,557)['groups'], [])
        self.assertNotIn(557, self.r.admins())
        self.assertFalse(self.r.can_broadcast(556))
        self.assertTrue(self.r.can_broadcast(557))
        before = len(self.r.store.entries(-10022))
        self.send('+20',555,-10022)
        self.assertEqual(len(self.r.store.entries(-10022)),before)
        self.send('+20',555)
        self.assertEqual(self.r.store.entries(-10011)[-1].operator_id,555)
        self.send('+20',556,-10022)
        self.assertEqual(len(self.r.store.entries(-10022)),before+1)
        self.send('+20',558,-10022)
        self.assertEqual(len(self.r.store.entries(-10022)),before+1)
        with self.assertRaises(PermissionError):
            self.save('features', CC.settings(self.bot)['features'], uid=556)
        with self.assertRaises(PermissionError):
            miniapp.action(self.mgr,self.bot,558,'staff',dict(user_id=999,add=True))
        with self.assertRaises(ValueError):
            miniapp.action(self.mgr,self.bot,111,'staff',dict(user_id=111,add=False))
        count = miniapp.overview(self.mgr,self.bot,111)['operator_count']
        self.assertEqual(count,2)  # original group operator plus explicit single-group grant
        self.assertTrue({555,556,557,558}.issubset({u['user_id'] for u in miniapp.overview(self.mgr,self.bot,111)['permission_users']}))

    def test_owner_and_internal_staff_can_open_only_the_current_group(self):
        self.grant(555, groups=[-10011])
        self.grant(556, global_ops=True)
        self.grant(557, broadcast=True)
        self.grant(558, manage=True)
        self.r.store.add_operator(-10011, 559, '', 'Local operator', 111)
        for uid in (559, 999):
            self.send('设置全员', uid)
            self.assertFalse(self.r.store.all_members_can_record(-10011))
        for uid in (111, 555, 556, 557, 558):
            self.send('设置全员', uid)
            self.assertTrue(self.r.store.all_members_can_record(-10011), uid)
            self.assertFalse(self.r.store.all_members_can_record(-10022))
            self.send('取消全员', uid)
            self.assertFalse(self.r.store.all_members_can_record(-10011), uid)
        self.send('设置全员', 557)
        group = next(g for g in miniapp.overview(self.mgr,self.bot,111)['groups'] if g['chat_id'] == -10011)
        self.assertTrue(group['all_members_can_record'])
        for uid in (999, 558):
            for text in ('+100', '-10', '下发5', '下发-1', '+10/2'):
                mid = self.send(text, uid)
                self.assertEqual(self.r.store.entry_for_source_message(-10011, mid).operator_id, uid)
            before = len(self.r.store.entries(-10022))
            self.send('+20', uid, -10022)
            self.assertEqual(len(self.r.store.entries(-10022)), before)
            for text in ('设置汇率9', '清空', '下课', '添加操作人 @tester'):
                self.send(text, uid)
            self.assertEqual(str(self.r.store.get_settings(-10011)[0]), '1.0000')
            self.assertTrue(self.r.store.is_ledger_enabled(-10011))
        self.send('取消全员', 999)
        self.assertTrue(self.r.store.all_members_can_record(-10011))
        count = len(self.r.store.entries(-10011))
        self.assertGreaterEqual(count, 10)
        self.send('取消全员', 111)
        self.send('+10', 999)
        self.assertEqual(len(self.r.store.entries(-10011)), count)
        self.send('+10', 559)
        self.assertEqual(len(self.r.store.entries(-10011)), count+1)
        miniapp.action(self.mgr,self.bot,111,'staff',dict(user_id=557,add=False))
        self.send('设置全员', 557)
        self.assertFalse(self.r.store.all_members_can_record(-10011))

    def test_global_staff_grants_cover_existing_and_future_groups(self):
        self.grant(555, global_ops=True, groups=[-99999])
        self.assertEqual(CC.grants(self.bot, 555)['groups'], [])
        for cid in (-10011, -10022, -10077):
            mid = self.send('+20', 555, cid)
            self.assertEqual(self.r.store.entry_for_source_message(cid, mid).operator_id, 555)
        self.assertFalse(CC.has_staff(self.mgr.find('ledger2'), 555))
        self.assertFalse(self.r.can_broadcast(555))
        with self.assertRaises(PermissionError):
            self.save('features', CC.settings(self.bot)['features'], uid=555)
        with self.assertRaises(PermissionError):
            miniapp.action(self.mgr, self.bot, 555, 'staff', dict(user_id=666, add=True))

    def test_staff_grants_do_not_require_a_group_database(self):
        bot = self.mgr.find('ledger2')
        for field in ('manage', 'global_ops', 'broadcast'):
            permissions = dict(manage=False, global_ops=False, broadcast=False, groups=[])
            permissions[field] = True
            with patch('miniapp.connect', side_effect=AssertionError('No group lookup needed')):
                miniapp.action(self.mgr, bot, 333, 'staff',
                               dict(user_id=555, add=True, grants=permissions))
            self.assertEqual(CC.grants(bot, 555), permissions)
        with self.assertRaises(ValueError):
            self.grant(666)
        with self.assertRaises(ValueError):
            self.grant(666, global_ops=True, groups=['-10011'])
        self.assertFalse(CC.has_staff(self.bot, 666))

    def test_broadcast_select_all_clear_and_permission_boundaries(self):
        self.grant(557, broadcast=True)
        for uid in (111, 557):
            self.r.start_broadcast(C.Actor(uid, '', '测试'), {}, '广播 测试内容')
            rows = self._bc_rows(uid)
            self.assertEqual([b['text'] for b in rows[-2]], ['全选', '取消全选'])
            self.assertEqual([b['text'] for b in rows[-1]], ['下一步', '取消'])
            self.calls.clear()
            click = lambda action: self.r.broadcast_callback('cb', uid, 1, 'broadcast:'+action)
            click('all')
            self.assertEqual(self.r._bc[uid]['selected'], {-10011, -10022})
            self.assertTrue(all(row[0]['text'].startswith('√') for row in self._bc_rows(uid)[:-2]))
            edits = sum(method == 'editMessageReplyMarkup' for method, _ in self.calls)
            click('all')
            self.assertEqual(sum(method == 'editMessageReplyMarkup' for method, _ in self.calls), edits)
            click('toggle:-10011')
            self.assertEqual(self.r._bc[uid]['selected'], {-10022})
            click('toggle:-99999')
            self.assertEqual(self.r._bc[uid]['selected'], {-10022})
            click('clear')
            self.assertEqual(self.r._bc[uid]['selected'], set())
            self.assertTrue(all(row[0]['text'].startswith('□') for row in self._bc_rows(uid)[:-2]))
            self.assertEqual(self.r._bc[uid]['text'], '测试内容')
            click('next')
            self.assertIn('请至少选择一个群', str(self.calls[-1]))
            click('all')
            click('next')
            self.assertIn('broadcast:confirm', str(self.calls[-1]))
            self.assertFalse(any(method == 'sendMessage' for method, _ in self.calls))
            click('cancel')
            click('all')
            self.assertNotIn(uid, self.r._bc)
            self.assertIn('菜单已失效', str(self.calls[-1]))
        self.r.start_broadcast(C.Actor(557, '', '测试'), {}, '广播')
        miniapp.action(self.mgr, self.bot, 111, 'staff', dict(user_id=557, add=False))
        self.r.broadcast_callback('cb', 557, 1, 'broadcast:all')
        self.assertEqual(self.r._bc[557]['selected'], set())
        self.assertIn('无权限', str(self.calls[-1]))
        self.r.broadcast_callback('cb', 999, 1, 'broadcast:all')
        self.assertNotIn(999, self.r._bc)

    def _bc_rows(self, uid):
        return self.r._broadcast_kb(uid)['inline_keyboard']

    def _broadcast_message(self, uid=111, **content):
        self.mid += 1
        self.r.handle({'message': dict(message_id=self.mid, chat=dict(id=uid, type='private'),
            **{'from': dict(id=uid, first_name='测试')}, **content)})

    def _broadcast_begin(self, uid=111):
        self._broadcast_message(uid, text='广播')
        self.calls.clear()

    def _broadcast_select(self, uid=111):
        self.r.broadcast_callback('cb', uid, 1, 'broadcast:groups')
        self.r.broadcast_callback('cb', uid, 1, 'broadcast:toggle:-10011')
        self.r.broadcast_callback('cb', uid, 1, 'broadcast:next')

    def test_broadcast_text_photo_and_caption_require_confirmation_and_send_once(self):
        photo = [dict(file_id='FAKE_SMALL', width=100), dict(file_id='FAKE_PHOTO', width=800)]
        for content in (dict(text='文字 <原样>'), dict(photo=photo),
                        dict(photo=photo, caption='广播 活动 <原样>'),
                        dict(photo=photo, caption='+100'), dict(photo=photo, caption='取消')):
            with self.subTest(content=content):
                self._broadcast_begin()
                before = len(self.r.store.entries(111))
                self._broadcast_message(**content)
                self.assertFalse(self.r._bc[111]['waiting'])
                self.assertEqual(len(self.r.store.entries(111)), before)
                self.assertFalse(any(kw.get('chat_id', 0) < 0 for _, kw in self.calls))
                self.assertIn('broadcast:groups', str(self.calls[-1]))
                self.assertNotIn('broadcast:confirm', str(self.calls[-1]))
                caption = content.get('caption', content.get('text', ''))
                previews = [kw for method, kw in self.calls if method == 'sendPhoto']
                sent_preview = [(method, kw) for method,kw in self.calls if method in ('sendMessage','sendPhoto')]
                self.assertEqual(len(sent_preview), 1)
                if 'photo' in content:
                    self.assertEqual(previews[0]['photo'], 'FAKE_PHOTO')
                    self.assertEqual(previews[0]['caption'], self.r._broadcast_preview(111))
                    self.assertEqual(previews[0]['parse_mode'], 'HTML')
                else:
                    self.assertEqual(previews, [])
                self._broadcast_select()
                with patch('runners.ledger.runner.threading.Thread') as worker:
                    self.r.broadcast_callback('cb', 111, 2, 'broadcast:confirm')
                    self.r.broadcast_callback('cb', 111, 2, 'broadcast:confirm')
                    worker.assert_called_once()
                    worker.return_value.start.assert_called_once()
                    args = worker.call_args.kwargs['args']
                self.calls.clear()
                with patch('runners.ledger.runner.time.sleep'):
                    self.r._run_broadcast(*args)
                sent = [(method, kw) for method, kw in self.calls if kw.get('chat_id', 0) < 0]
                expected = ('sendPhoto', dict(chat_id=-10011, photo='FAKE_PHOTO', caption=caption)) if 'photo' in content else (
                    'sendMessage', dict(chat_id=-10011, text=caption))
                self.assertEqual(sent, [expected])
                self.assertIn('成功：1\n失败：0', self.calls[-1][1].get('caption', self.calls[-1][1].get('text', '')))
                self.assertEqual(self.calls[-1][0], 'editMessageCaption' if 'photo' in content else 'editMessageText')
                self.assertEqual(self.calls[-1][1]['message_id'], args[1])
                self.assertEqual(self.calls[-1][1]['reply_markup'], {'inline_keyboard': []})
                self.assertFalse(any(method=='sendMessage' and kw.get('chat_id')==111 for method,kw in self.calls))

    def test_broadcast_rejects_unsupported_album_and_long_caption_then_can_cancel(self):
        photo = [dict(file_id='FAKE_PHOTO', width=800)]
        for content in (dict(document={'file_id': 'FAKE_FILE'}, caption='文件'),
                        dict(video={'file_id': 'FAKE_VIDEO'}, caption='广播 视频'),
                        dict(sticker={'file_id': 'FAKE_STICKER'}),
                        dict(photo=photo, media_group_id='FAKE_ALBUM'),
                        dict(photo=photo, caption='字'*1025)):
            with self.subTest(content=content):
                self._broadcast_begin()
                self._broadcast_message(**content)
                self.assertTrue(self.r._bc[111]['waiting'])
                self.assertFalse(any(method == 'sendPhoto' for method, _ in self.calls))
                with patch('runners.ledger.runner.threading.Thread') as worker:
                    self.r.broadcast_callback('cb', 111, 2, 'broadcast:confirm')
                    worker.assert_not_called()
                self._broadcast_message(photo=photo, caption='字'*1024)
                self.assertFalse(self.r._bc[111]['waiting'])
                self.r.broadcast_callback('cb', 111, 2, 'broadcast:cancel')
                self.assertNotIn(111, self.r._bc)
                self.assertFalse(any(kw.get('chat_id', 0) < 0 for _, kw in self.calls))
        self._broadcast_begin()
        self._broadcast_message(text='取消')
        self.assertNotIn(111, self.r._bc)

    def test_broadcast_inline_photo_is_preserved(self):
        photo = [dict(file_id='FAKE_PHOTO', width=800)]
        self._broadcast_message(photo=photo, caption='广播 图文通知')
        self.r.broadcast_callback('cb', 111, 1, 'broadcast:groups')
        self.r.broadcast_callback('cb', 111, 1, 'broadcast:all')
        self.r.broadcast_callback('cb', 111, 1, 'broadcast:next')
        previews = [kw for method, kw in self.calls if method == 'sendPhoto']
        self.assertEqual(len(previews), 1)
        self.assertEqual(previews[0]['photo'], 'FAKE_PHOTO')
        self.assertIn('图文通知', previews[0]['caption'])
        self.assertIn('广播预览', previews[0]['caption'])
        self.assertFalse(any(method == 'sendMessage' for method, _ in self.calls))
        self.assertFalse(any(kw.get('chat_id', 0) < 0 for _, kw in self.calls))

    def test_broadcast_photo_revocation_and_inactive_group_are_respected(self):
        photo = [dict(file_id='FAKE_PHOTO', width=800)]
        for before_input in (True, False):
            self.grant(557, broadcast=True)
            self._broadcast_begin(557)
            if not before_input:
                self._broadcast_message(557, photo=photo, caption='通知')
                self._broadcast_select(557)
            miniapp.action(self.mgr, self.bot, 111, 'staff', dict(user_id=557, add=False))
            self.calls.clear()
            if before_input:
                self._broadcast_message(557, photo=photo, caption='通知')
                self.assertNotIn(557, self.r._bc)
            with patch('runners.ledger.runner.threading.Thread') as worker:
                self.r.broadcast_callback('cb', 557, 2, 'broadcast:confirm')
                worker.assert_not_called()
            self.assertFalse(any(method == 'sendPhoto' for method, _ in self.calls))
        self._broadcast_begin()
        self._broadcast_message(photo=photo)
        self._broadcast_select()
        self.r.store.deactivate_bot_chat(-10011)
        with patch('runners.ledger.runner.threading.Thread') as worker:
            self.r.broadcast_callback('cb', 111, 2, 'broadcast:confirm')
            worker.assert_not_called()
        self.assertIn('群列表已更新', str(self.calls[-1]))
        self.calls.clear()
        with patch('runners.ledger.runner.time.sleep'):
            self.r._run_broadcast(111, 2, [-10011, -10022], '通知', 'FAKE_PHOTO')
        self.assertEqual([kw['chat_id'] for method, kw in self.calls if method == 'sendPhoto'], [-10022])

    def test_broadcast_photo_failures_do_not_fall_back_to_text_or_report_success(self):
        photo = [dict(file_id='FAKE_PHOTO', width=800)]
        for failure in (core.TgError('fake photo error'), None):
            self._broadcast_begin()
            def fail_photo(method, **kw):
                if method == 'sendPhoto' and kw['chat_id'] in (111, -10011):
                    if failure:
                        raise failure
                    return None
                return self.call(method, **kw)
            with patch.object(self.r.api, 'call', side_effect=fail_photo):
                self._broadcast_message(photo=photo, caption='通知')
                self.assertTrue(self.r._bc[111]['waiting'])
                self.assertIn('图片预览失败', self.calls[-1][1]['text'])
                with patch('runners.ledger.runner.threading.Thread') as worker:
                    self.r.broadcast_callback('cb', 111, 2, 'broadcast:confirm')
                    worker.assert_not_called()
                self.calls.clear()
                with patch('runners.ledger.runner.time.sleep'):
                    self.r._run_broadcast(111, 2, [-10011, -10022], '通知', 'FAKE_PHOTO')
                self.assertEqual([kw['chat_id'] for method, kw in self.calls if method == 'sendPhoto'], [-10022])
                self.assertFalse(any(method == 'sendMessage' and kw.get('chat_id', 0) < 0 for method, kw in self.calls))
                self.assertIn('成功：1\n失败：1', self.calls[-1][1].get('caption', self.calls[-1][1].get('text', '')))
            self._broadcast_message(photo=photo, caption='重试')
            self.assertFalse(self.r._bc[111]['waiting'])

    def test_broadcast_templates_permissions_validation_revision_and_persistence(self):
        buttons = [[dict(text='客服', url='https://t.me/example')],
                   [dict(text='官网', url='https://example.com'), dict(text='帮助', url='http://example.com/help')]]
        self.grant(557, broadcast=True)
        self.save('broadcast_templates', [dict(name='常用', buttons=buttons)], uid=557)
        saved = CC.settings(self.bot)['broadcast_templates']
        self.assertEqual(saved[0]['buttons'], buttons)
        self.assertTrue(saved[0]['id'])
        self.assertEqual(miniapp.overview(self.mgr, self.bot, 557)['customer']['broadcast_templates'], saved)
        for uid in (222, 999):
            self.assertNotIn('broadcast_templates', miniapp.overview(self.mgr, self.bot, uid)['customer'])
            with self.assertRaises(PermissionError):
                self.save('broadcast_templates', [], uid=uid)
        with self.assertRaises(ValueError):
            self.save('broadcast_templates', [], revision=0)
        for value in (None, [dict(name='', buttons=buttons)], [dict(name='x', buttons=[])],
                      [dict(name='x', buttons=[buttons[0]*4])], [dict(name='x', buttons=buttons*4)],
                      [saved[0], saved[0]], [dict(name='x', buttons=buttons)]*21):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.save('broadcast_templates', value)
        for url in ('javascript:alert(1)', 'https://', 'https://user:pass@example.com', 'https://example.com/\n', 'tg://user?id=1'):
            with self.subTest(url=url), self.assertRaises(ValueError):
                self.save('broadcast_templates', [dict(name='x', buttons=[[dict(text='按钮', url=url)]])])
        self.assertEqual(CC.settings(self.bot)['broadcast_templates'], saved)
        self.save('basics', CC.settings(self.bot)['basics'])
        persisted = core.load_json(core.BOTS_FILE, [])
        self.assertEqual(next(b for b in persisted if b['id']==self.bot['id'])['ledger']['customer']['broadcast_templates'], saved)
        self.assertEqual(CC.settings(self.mgr.find('ledger2'))['broadcast_templates'], [])
        self.grant(558, manage=True)
        self.save('broadcast_templates', [], uid=558)
        self.assertEqual(CC.settings(self.bot)['broadcast_templates'], [])

    def test_broadcast_preview_lines_and_full_length_photo_caption(self):
        from html import unescape
        self._broadcast_begin()
        self._broadcast_message(text='测试 <原样> & 内容')
        preview = self.calls[-1][1]['text']
        self.assertEqual(preview.splitlines(), ['<b>广播预览</b>', '─'*20,
            '测试 &lt;原样&gt; &amp; 内容', '─'*20, '请核对内容，然后选择目标群。'])
        self.assertNotIn('广播内容：', preview)
        for content in ('', '图文 <内容> & 测试', '&'*1024):
            self._broadcast_begin()
            self._broadcast_message(photo=[dict(file_id='FAKE_PHOTO', width=800)], caption=content)
            previews = [kw for method,kw in self.calls if method=='sendPhoto']
            self.assertEqual(len(previews), 1)
            self.assertFalse(any(method=='sendMessage' for method,_ in self.calls))
            caption = unescape(previews[0]['caption'].replace('<b>', '').replace('</b>', ''))
            self.assertLessEqual(len(caption), 1024)
            self.assertIn(content, caption)
            self.assertNotIn('[图片]', caption)
            if len(content) == 1024:
                self.assertEqual(caption, content)
            else:
                self.assertEqual(caption.splitlines()[2], '🖼️ 已附图片')
                if content:
                    self.assertEqual(caption.splitlines()[3], content)
            self.assertEqual(previews[0]['reply_markup']['inline_keyboard'][-1][0]['callback_data'], 'broadcast:groups')
            self._broadcast_select()
            self.assertTrue(self.r._bc[111]['confirm_ready'])
            self.assertLessEqual(len(unescape(self.calls[-1][1]['caption'].replace('<b>', '').replace('</b>', ''))), 1024)

    def test_broadcast_photo_edits_and_completion_replace_same_message(self):
        self._broadcast_begin()
        self._broadcast_message(photo=[dict(file_id='FAKE_PHOTO', width=800)], caption='正文')
        mid = self.r._bc[111]['photo_mid']
        self._broadcast_select()
        edits = [(method,kw) for method,kw in self.calls if method.startswith('editMessage')]
        self.assertFalse(any(method=='editMessageText' for method,_ in edits))
        self.assertTrue(all(kw['message_id']==mid for method,kw in edits if method=='editMessageCaption'))
        with patch('runners.ledger.runner.threading.Thread') as worker:
            self.r.broadcast_callback('cb', 111, mid, 'broadcast:confirm')
            args = worker.call_args.kwargs['args']
        self.assertEqual(self.calls[-2][1]['caption'], '正在广播，请稍候……')
        self.assertEqual(self.calls[-2][1]['reply_markup'], {'inline_keyboard': []})
        self.calls.clear()
        with patch('runners.ledger.runner.time.sleep'):
            self.r._run_broadcast(*args)
        method, complete = self.calls[-1]
        self.assertEqual(method, 'editMessageCaption')
        self.assertEqual(complete['message_id'], mid)
        self.assertIn('广播完成\n成功：1\n失败：0', complete['caption'])
        self.assertEqual(complete['reply_markup'], {'inline_keyboard': []})
        self.assertFalse(any(method=='sendMessage' for method,_ in self.calls))
        self._broadcast_begin()
        self._broadcast_message(photo=[dict(file_id='FAKE_PHOTO', width=800)])
        self.r.broadcast_callback('cb', 111, 2, 'broadcast:cancel')
        self.assertEqual(self.calls[-1][0], 'editMessageCaption')
        self.assertEqual(self.calls[-1][1]['reply_markup'], {'inline_keyboard': []})

    def test_broadcast_failed_photo_edit_blocks_send_until_preview_succeeds(self):
        self._broadcast_begin()
        self._broadcast_message(photo=[dict(file_id='FAKE_PHOTO', width=800)], caption='正文')
        self.r.broadcast_callback('cb', 111, 2, 'broadcast:all')
        def fail_edit(method, **kw):
            if method=='editMessageCaption':
                raise core.TgError('mock edit failure')
            return self.call(method, **kw)
        with patch.object(self.r.api, 'call', side_effect=fail_edit):
            self.r.broadcast_callback('cb', 111, 2, 'broadcast:next')
            self.assertFalse(self.r._bc[111]['confirm_ready'])
            with patch('runners.ledger.runner.threading.Thread') as worker:
                self.r.broadcast_callback('cb', 111, 2, 'broadcast:confirm')
                worker.assert_not_called()
        self.r.broadcast_callback('cb', 111, 2, 'broadcast:next')
        self.assertTrue(self.r._bc[111]['confirm_ready'])
        with patch.object(self.r.api, 'call', side_effect=fail_edit):
            with patch('runners.ledger.runner.threading.Thread') as worker:
                self.r.broadcast_callback('cb', 111, 2, 'broadcast:confirm')
                worker.assert_not_called()
        self.assertIn(111, self.r._bc)

    def test_broadcast_button_layout_preview_send_and_template_snapshot(self):
        buttons = [[dict(text='客服', url='https://t.me/example')],
                   [dict(text=str(i), url='https://example.com/'+str(i)) for i in range(3)]]
        self.save('broadcast_templates', [dict(name='客服与帮助', buttons=buttons)])
        tid = CC.settings(self.bot)['broadcast_templates'][0]['id']
        self.save('broadcast_template_id', tid)
        for photo in ('', 'FAKE_PHOTO'):
            self._broadcast_begin()
            self._broadcast_message(**(dict(photo=[dict(file_id=photo, width=800)], caption='通知') if photo else dict(text='通知')))
            self.assertEqual(self.r._bc[111]['buttons'], buttons)
            self.assertNotIn('broadcast:templates', str(self.calls))
            self.assertNotIn('broadcast:buttons', str(self.calls))
            with patch('runners.ledger.runner.threading.Thread') as worker:
                self.r.broadcast_callback('cb', 111, 2, 'broadcast:confirm')
                worker.assert_not_called()
            preview = next(kw for method, kw in reversed(self.calls) if method in ('sendMessage','editMessageText','sendPhoto'))
            self.assertEqual(preview['reply_markup']['inline_keyboard'][:2], buttons)
            self.assertIn('广播预览', preview.get('caption', preview.get('text', '')))
            changed = CC.settings(self.bot)['broadcast_templates']
            changed[0]['buttons'][0][0]['text'] = '已更新'
            self.save('broadcast_templates', changed)
            self._broadcast_select()
            with patch('runners.ledger.runner.threading.Thread') as worker:
                self.r.broadcast_callback('cb', 111, 2, 'broadcast:confirm')
                self.r.broadcast_callback('cb', 111, 2, 'broadcast:confirm')
                worker.assert_called_once()
                args = worker.call_args.kwargs['args']
            self.calls.clear()
            with patch('runners.ledger.runner.time.sleep'):
                self.r._run_broadcast(*args)
            sent = [(method, kw) for method, kw in self.calls if kw.get('chat_id',0)<0]
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0][0], 'sendPhoto' if photo else 'sendMessage')
            self.assertEqual(sent[0][1]['reply_markup'], {'inline_keyboard': buttons})
            self.assertNotIn('callback_data', str(sent))
            self.save('broadcast_templates', [dict(id=tid, name='客服与帮助', buttons=buttons)])

    def test_broadcast_template_default_disable_delete_and_permission(self):
        buttons = [[dict(text='客服', url='https://t.me/example')]]
        self.save('broadcast_templates', [dict(name='客服', buttons=buttons)])
        tid = CC.settings(self.bot)['broadcast_templates'][0]['id']
        self._broadcast_begin()
        self._broadcast_message(text='广播 正文')
        self.assertEqual(self.r._bc[111]['text'], '广播 正文')
        self.assertEqual(self.r._bc[111]['buttons'], [])
        self.grant(557, broadcast=True)
        self.save('broadcast_template_id', tid, uid=557)
        self.assertEqual(self.r._bc[111]['buttons'], [])
        for uid in (222, 999):
            with self.assertRaises(PermissionError):
                self.save('broadcast_template_id', tid, uid=uid)
        with self.assertRaises(ValueError):
            self.save('broadcast_template_id', 'missing')
        self.r.broadcast_callback('cb', 111, 2, 'broadcast:cancel')
        self.assertNotIn(111, self.r._bc)
        self._broadcast_begin(557)
        self._broadcast_message(557, text='正文')
        self.assertEqual(self.r._bc[557]['buttons'], buttons)
        self.save('broadcast_template_id', '')
        self.assertEqual(self.r._bc[557]['buttons'], buttons)
        self.save('broadcast_template_id', tid)
        self.save('broadcast_templates', [])
        self.assertEqual(CC.settings(self.bot)['broadcast_template_id'], '')
        self.assertEqual(self.r._bc[557]['buttons'], buttons)
        self._broadcast_select(557)
        self.grant(557, global_ops=True)
        with patch('runners.ledger.runner.threading.Thread') as worker:
            self.r.broadcast_callback('cb', 557, 2, 'broadcast:confirm')
            worker.assert_not_called()
        self.assertFalse(any(kw.get('chat_id',0)<0 for _, kw in self.calls))

    def test_broadcast_migrated_groups_are_hidden_and_not_sent_twice(self):
        old, new = -10011, -10099999
        self._broadcast_begin()
        self._broadcast_message(text='正文')
        self._broadcast_select()
        before = len(self.r.store.entries(old))
        self.r.handle({'message': dict(message_id=999, chat=dict(id=new, type='supergroup', title='升级后的群'),
            migrate_from_chat_id=old, **{'from': dict(id=111, first_name='测试')})})
        self.r.store.remember_bot_chat(old, '旧群延迟消息', 'group')
        with patch('runners.ledger.runner.threading.Thread') as worker:
            self.r.broadcast_callback('cb', 111, 2, 'broadcast:confirm')
            worker.assert_not_called()
        self.assertIn('群列表已更新', str(self.calls[-1]))
        self.assertNotIn(old, {g['chat_id'] for g in self.r._bc[111]['groups']})
        self.assertIn(new, {g['chat_id'] for g in self.r._bc[111]['groups']})
        self.assertEqual(len(self.r.store.entries(old)), before)
        self.calls.clear()
        with patch('runners.ledger.runner.time.sleep'):
            self.r._run_broadcast(111, 2, [old, new, new], '正文')
        self.assertEqual([kw['chat_id'] for method,kw in self.calls if kw.get('chat_id',0)<0], [new])

    def test_defaults_only_affect_new_groups_and_welcome_toggles(self):
        self.r.store.set_rate(-10011,'10')
        old_hour = self.r.store.get_ledger_reset_hour(-10011)
        before = [tuple(row) for row in self.r.store.conn.execute('SELECT * FROM entries')]
        b = CC.settings(self.bot)['basics']
        b.update(cutoff_hour=5,view_mode='compact',currency='U',welcome_enabled=True,
                 welcome_mention=False,welcome_nickname=True,welcome_text='你好{name}')
        self.save('basics',b)
        self.r.customer.new_group(-10011)
        self.assertEqual(self.r.store.get_ledger_reset_hour(-10011),old_hour)
        self.r.customer.new_group(-10077)
        self.assertEqual(self.r.store.get_ledger_reset_hour(-10077),5)
        self.r.customer.sync()
        C.handle_text(self.r.store,-10077,C.Actor(111,'boss','老板'),'+50',{111})
        self.assertEqual(self.r.store.entries(-10077)[0].currency,'U')
        line = self.r._welcome_line(dict(id=555,first_name='<新>',username='new_user'))
        self.assertIn('(@new_user)',line)
        self.assertNotIn('<a ',line)
        self.assertIn('&lt;新&gt;',line)
        b['welcome_enabled']=False
        self.save('basics',b)
        self.assertEqual(self.r._welcome_line(dict(id=555,first_name='新')),'')
        self.assertEqual([tuple(row) for row in self.r.store.conn.execute('SELECT * FROM entries WHERE chat_id=-10011')],before)

    def test_member_messages_defaults_customization_and_leave_switch(self):
        from runners.ledger import group_admin as G
        self.assertEqual(CC.settings(self.bot)['basics']['welcome_text'],'{name} 已加入该群。')
        self.assertEqual(G.DEFAULT_NEWBIE_WELCOME,'{name} 已加入该群。')
        member=dict(id=555,first_name='<成员>')
        self.assertEqual(self.r._welcome_line(member),G.member_mention_html(member)+' 已加入该群。')
        chat=dict(id=-10011,type='supergroup',title='测试')
        self.assertTrue(self.r._service_message(-10011,chat,dict(left_chat_member=member),dict(id=111)))
        self.assertEqual(self.calls[-1][1]['text'],G.member_mention_html(member)+' 已离开该群。')
        b=CC.settings(self.bot)['basics']
        b.update(welcome_text='自定义欢迎{name}',leave_text='再见{name} <注意>',leave_enabled=False)
        self.save('basics',b)
        self.assertIn('自定义欢迎',self.r._welcome_line(member))
        before=len(self.calls)
        self.r._service_message(-10011,chat,dict(left_chat_member=member),dict(id=111))
        self.assertEqual(len(self.calls),before)
        b['leave_enabled']=True
        self.save('basics',b)
        self.r._service_message(-10011,chat,dict(left_chat_member=member),dict(id=111))
        self.assertEqual(self.calls[-1][1]['text'],'再见'+G.member_mention_html(member)+' &lt;注意&gt;')
        before=len(self.calls)
        self.r._service_message(-10011,chat,dict(left_chat_member=dict(id=999,is_bot=True,first_name='bot')),dict(id=111))
        self.assertEqual(len(self.calls),before)
        for value in (dict(b,leave_enabled='false'),dict(b,leave_text='x'*301)):
            with self.assertRaises(ValueError):
                self.save('basics',value)
        self.r.bot['ledger']['newbie_welcome']='已有欢迎{name}'
        CC.sync_welcome(self.bot)
        self.assertEqual(CC.settings(self.bot)['basics']['welcome_text'],'已有欢迎{name}')
        self.r.bot['ledger']['newbie_welcome']=None
        CC.sync_welcome(self.bot)
        self.assertEqual(CC.settings(self.bot)['basics']['welcome_text'],'{name} 已加入该群。')
        self.assertEqual(CC.settings(self.bot)['basics']['leave_text'],'再见{name} <注意>')

    def test_welcome_images_permissions_validation_preview_and_real_send(self):
        import base64,io
        from PIL import Image
        import customer_images as images
        output=io.BytesIO()
        Image.new('RGB',(24,16),'blue').save(output,format='PNG')
        encoded='data:image/png;base64,'+base64.b64encode(output.getvalue()).decode()
        def photo(mode,uid=111,**extra):
            return miniapp.action(self.mgr,self.bot,uid,'welcomephoto',dict(mode=mode,revision=CC.settings(self.bot)['revision'],**extra))
        before=CC.settings(self.bot)['basics']['welcome_text']
        with self.assertRaises(PermissionError):
            photo('upload',uid=222,image=encoded)
        with self.assertRaises(ValueError):
            photo('upload',image='data:image/png;base64,aW52YWxpZA==')
        photo('upload',image=encoded)
        self.assertTrue(images.image_path(self.bot).exists())
        self.assertTrue(photo('preview')['image'].startswith('data:image/jpeg;base64,'))
        self.assertEqual(CC.settings(self.bot)['basics']['welcome_text'],before)
        self.assertTrue(miniapp.overview(self.mgr,self.bot,111)['welcome_photo_exists'])
        self.assertFalse(miniapp.overview(self.mgr,self.bot,222)['welcome_photo_exists'])
        upload=[]
        def send_file(method,field,filename,fileobj,**kw):
            upload.append((method,field,filename,fileobj.read(),kw))
        self.r.api.call_file=send_file
        member=dict(id=555,first_name='新人')
        self.r._service_message(-10011,dict(id=-10011,type='supergroup',title='测试'),dict(new_chat_members=[member]),dict(id=111))
        self.assertEqual(upload[0][0:3],('sendPhoto','photo','welcome.jpg'))
        self.assertIn('新人 已加入该群。',upload[0][4]['caption'])
        photo('remove')
        self.assertIsNone(photo('preview')['image'])
        self.assertEqual(CC.settings(self.bot)['basics']['welcome_text'],before)
        self.r.bot['ledger']['newbie_welcome_photo']='old_file_id'
        class Response:
            def __enter__(self): return self
            def __exit__(self,*args): pass
            def raise_for_status(self): pass
            def iter_content(self,*args): return [output.getvalue()]
        with patch('core.TgAPI.call',return_value=dict(file_path='photos/welcome.jpg',file_size=len(output.getvalue()))),patch('customer_images.requests.get',return_value=Response()) as get:
            self.assertTrue(photo('preview')['image'].startswith('data:image/jpeg;base64,'))
            self.assertIn('api.telegram.org/file/bot',get.call_args[0][0])
        with patch('core.TgAPI.call',side_effect=Exception('secret')):
            with self.assertRaisesRegex(ValueError,'暂时无法读取'):
                photo('preview')
        self.grant(555,manage=True)
        photo('upload',uid=555,image=encoded)
        self.assertEqual(self.bot['ledger']['newbie_welcome_photo'],images.LOCAL_PHOTO)

    def test_confirmation_is_atomic_and_cannot_be_used_by_another_user(self):
        original_mid = self.send('+100u')
        original = self.r.store.entry_for_source_message(-10011,original_mid)
        self.send('+70u',reply=original_mid)
        token = next(iter(self.r.customer.pending))
        self.assertEqual(self.r.store.get_entry(original.id).amount,Decimal(100))
        callback = dict(id='fake',data='lc:edit:'+token,message=dict(chat=dict(id=-10011)),**{'from':dict(id=222)})
        self.r.customer.callback(callback)
        self.assertEqual(self.r.store.get_entry(original.id).amount,Decimal(100))
        callback['from']['id']=111
        self.r.customer.callback(callback)
        updated = self.r.store.get_entry(original.id)
        self.assertEqual(updated.amount,Decimal(70))
        self.assertEqual(updated.source_message_id,original_mid)
        self.assertEqual(updated.created_at,original.created_at)
        self.features(edit_confirm=False)
        self.send('+30u',reply=original_mid)
        self.assertEqual(self.r.store.get_entry(original.id).amount,Decimal(30))
        self.send('+40u',reply=original_mid)
        self.assertEqual(self.r.store.get_entry(original.id).amount,Decimal(40))

    def test_switch_stale_callback_and_archives(self):
        self.features(bill_switch=False,archive_bill=True)
        self.assertEqual(len(self.r.bill_keyboard(-10011)['inline_keyboard']),1)
        mode=self.r.store.get_ledger_view_mode(-10011)
        self.r._do_callback('fake',-10011,1,'ledger:view:compact:today')
        self.assertEqual(self.r.store.get_ledger_view_mode(-10011),mode)
        self.send('清空')
        self.assertEqual(self.r.store.entries(-10011),[])
        row=self.r.store.conn.execute('SELECT body FROM customer_bill_archives').fetchone()
        self.assertIn('业务回归',row[0])
        self.assertTrue(any('lc:archive:' in str(p) for _,p in self.calls))

    def test_balance_and_categories_do_not_generate_entries(self):
        self.features(carry_balance=True,categories=True,category_settlement=True)
        st=self.r.store
        self.r.customer.sync()
        entry=st.entries(-10011)[0]
        with st.conn:
            st.conn.execute('UPDATE entries SET accounting_date=? WHERE id=?',(st.previous_accounting_date(-10011),entry.id))
        self.send('+50u 采购')
        count=st.conn.execute('SELECT COUNT(*) FROM entries').fetchone()[0]
        bill=C.format_bill(st,-10011,scope='full')
        self.assertIn('上期结余（期初）',bill)
        self.assertIn('采购',bill)
        self.assertIn('备注分类结算',bill)
        self.assertEqual(st.conn.execute('SELECT COUNT(*) FROM entries').fetchone()[0],count)

    def test_deposit_thresholds_are_deduplicated(self):
        self.r.store.clear_entries(-10011)
        self.save('deposits',{'-10011':'100'})
        self.features(deposit_notice=True)
        self.send('+80u')
        self.send('+1u')
        self.send('+20u')
        notices=[p['text'] for _,p in self.calls if p.get('text','').startswith('⚠️')]
        self.assertEqual(len(notices),2)
        self.assertIn('80%',notices[0])
        self.assertIn('风险预警',notices[1])

    def test_pure_u_requires_blank_history_and_silences_old_payout(self):
        with self.assertRaises(ValueError):
            self.features(pure_u=True)
        self.bot=self.mgr.find('ledger2')
        self.r.close_db()
        self.r=LedgerRunner(self.mgr,self.bot)
        self.r.api=SimpleNamespace(call=self.call)
        self.save('features',dict(CC.settings(self.bot)['features'],pure_u=True),uid=333)
        self.send('+100',333,-10033)
        self.send('分红20',333,-10033)
        before=len(self.calls)
        self.send('下发10',333,-10033)
        self.assertEqual(len(self.calls),before)
        entries=self.r.store.entries(-10033)
        self.assertEqual([(e.kind,e.currency,e.net_amount) for e in entries], [('income','U',Decimal(100)),('payout','U',Decimal(20))])
        with self.assertRaises(ValueError):
            self.save('features',dict(CC.settings(self.bot)['features'],pure_u=False),uid=333)

    def test_rules_validate_and_stop_when_authorization_is_revoked(self):
        self.grant(555,broadcast=True)
        rule=dict(title='说明',keyword='hello',match='contains',content='回复',groups=[-10011],enabled=True)
        self.save('replies',[rule],uid=555)
        self.send('hello world',222)
        self.assertEqual(self.calls[-1][1]['text'],'回复')
        miniapp.action(self.mgr,self.bot,111,'staff',dict(user_id=555,add=False))
        self.r.customer.replied.clear()
        before=len(self.calls)
        self.send('hello again',222)
        self.assertEqual(len(self.calls),before)
        with self.assertRaises(ValueError):
            self.save('replies',[dict(rule,groups=[-999])])
        with self.assertRaises(ValueError):
            self.save('replies',[],revision=-1)

    def test_scheduled_sends_are_durable_and_targets_are_checked(self):
        self.grant(555,broadcast=True)
        now=1700000000
        rule=dict(title='广告',content='广告内容',groups=[-10011,-10022],enabled=True,
                  mode='once',at=datetime.fromtimestamp(now,TZ).isoformat(),interval=60)
        self.save('ads',[rule],uid=555)
        rt=self.r.customer
        rt.run_jobs(now-1)
        self.r.store.deactivate_bot_chat(-10022)
        rt.run_jobs(now+1)
        ads=[p for _,p in self.calls if p.get('text')=='广告内容']
        self.assertEqual([p['chat_id'] for p in ads],[-10011])
        CustomerRuntime(self.r).run_jobs(now+100)
        self.assertEqual(len([p for _,p in self.calls if p.get('text')=='广告内容']),1)

    def test_advertisement_images_and_multiple_keywords_run(self):
        import base64,io
        from PIL import Image
        from customer_images import ad_path
        self.grant(555,broadcast=True)
        output=io.BytesIO();Image.new('RGB',(24,16),'green').save(output,format='PNG')
        image='data:image/png;base64,'+base64.b64encode(output.getvalue()).decode()
        with self.assertRaises(PermissionError):
            miniapp.action(self.mgr,self.bot,222,'adphoto',dict(mode='upload',image=image))
        ref=miniapp.action(self.mgr,self.bot,555,'adphoto',dict(mode='upload',image=image))['ref']
        self.assertTrue(ad_path(self.bot,ref).is_file())
        self.assertTrue(miniapp.action(self.mgr,self.bot,555,'adphoto',dict(mode='preview',ref=ref))['image'].startswith('data:image/jpeg;base64,'))
        with self.assertRaises(ValueError):
            miniapp.action(self.mgr,self.bot,555,'adphoto',dict(mode='preview',ref='../bad'))
        now=1700000000
        rule=dict(title='图片广告',content='广告内容',image=ref,groups=[-10011],enabled=True,
                  mode='once',at=datetime.fromtimestamp(now,TZ).isoformat(),interval=60)
        self.save('ads',[rule],uid=555)
        files=[]
        self.r.api.call_file=lambda method,field,name,source,**kw:files.append((method,field,name,source.read(),kw))
        self.r.customer.run_jobs(now-1);self.r.customer.run_jobs(now+1);self.r.customer.run_jobs(now+2)
        self.assertEqual(len(files),1)
        self.assertEqual(files[0][0:3],('sendPhoto','photo','advertisement.jpg'))
        self.assertEqual(files[0][4]['caption'],'广告内容')
        self.save('ads',[dict(rule,content='')],uid=555)
        for mode,positive,negative in [('exact','欢迎','欢迎大家'),('contains','大家你好','普通消息'),('prefix','欢迎大家','大家欢迎')]:
            self.save('replies',[dict(title='多关键词',keyword='你好  欢迎',match=mode,content='匹配回复',groups=[-10011],enabled=True)],uid=555)
            self.r.customer.replied.clear()
            self.r.customer.reply(-10011,positive,500)
            self.assertEqual(self.calls[-1][1]['text'],'匹配回复')
            before=len(self.calls);self.r.customer.replied.clear()
            self.r.customer.reply(-10011,negative,501)
            self.assertEqual(len(self.calls),before)

    def test_query_and_address_gates_use_existing_handlers(self):
        address='TJRabPrwbZy45sbavfcjinPJC18kjpRTv8'
        with patch('runners.ledger.trc20.reply_trc20_verify_image') as verify, patch.object(self.r.tronw,'send_card') as card:
            self.send(address)
            verify.assert_called_once()
            card.assert_not_called()
            self.features(tron_balance=True)
            self.send(address)
            card.assert_called_once_with(-10011,address)
        self.features(lookup=False,okx=False,tron_verify=False,show_address=False)
        with patch.object(self.r,'reply_lookup') as lookup, patch.object(self.r,'reply_price') as price, patch('runners.ledger.trc20.reply_trc20_verify_image') as verify:
            self.send('13800138000')
            self.send('币价')
            self.send('TJRabPrwbZy45sbavfcjinPJC18kjpRTv8')
            self.send('下发地址')
            lookup.assert_not_called();price.assert_not_called();verify.assert_not_called()
        self.assertNotIn('火币',str(CC.FEATURES))
        self.assertNotIn('距离',str(CC.FEATURES))

    def test_group_address_flow_is_scoped_confirmed_and_local_overrides_default(self):
        address='TJRabPrwbZy45sbavfcjinPJC18kjpRTv8'
        b=CC.settings(self.bot)['basics']
        b['payout_address']=address
        self.save('basics',b)
        self.send('下发地址',uid=999)
        self.assertEqual(self.calls[-1][1]['text'],'✅️本群下发地址：\n<code>'+address+'</code>\n⚠️请认真核对该地址再进行转入。')
        self.send('设置下发地址',uid=999)
        self.assertIn('没有',self.calls[-1][1]['text'])
        self.send('设置下发地址')
        self.assertIn('请输入地址',self.calls[-1][1]['text'])
        self.send('invalid')
        self.assertIn('地址无效',self.calls[-1][1]['text'])
        self.send(address)
        self.assertIn('设置成功',self.calls[-1][1]['text'])
        self.send('删除下发地址')
        self.send('1')
        self.assertIn('请输入“确认”',self.calls[-1][1]['text'])
        self.send('确认',uid=999)
        self.assertEqual(self.r.customer.addresses(-10011),[address])
        self.send('确认')
        self.assertEqual(self.r.customer.addresses(-10011),[])
        self.assertEqual(self.r.customer.addresses(-10022),[address])
        self.send('下发地址',uid=999)
        self.assertIn('尚未设置',self.calls[-1][1]['text'])
        self.assertIn('设置下发地址', __import__('customer_ui').help_view(self.r, 111, 'tools')[0])

    def test_panel_addresses_merge_legacy_and_sync_every_group(self):
        a='TJRabPrwbZy45sbavfcjinPJC18kjpRTv8'
        b='TFMsoNbmzTEU7toDB8LvUhicPHhVQN1KWf'
        basics=CC.settings(self.bot)['basics']
        basics['payout_address']=a
        self.save('basics',basics)
        self.bot['ledger']['group_addresses']={'-10011':[b],'-10022':[]}
        panel=miniapp.overview(self.mgr,self.bot,111)
        self.assertEqual(panel['customer']['addresses'],[a,b])
        self.assertEqual(self.r.customer.addresses(-10011),[b])
        with self.assertRaises(PermissionError):
            self.save('addresses',[a,b],uid=222)
        with self.assertRaises(ValueError):
            self.save('addresses',[a,a])
        self.save('addresses',[a,b])
        for cid in (-10011,-10022,-10077):
            self.assertEqual(self.r.customer.addresses(cid),[a,b])
        self.assertEqual(self.bot['ledger']['group_addresses'],{})
        self.save('addresses',[b])
        for cid in (-10011,-10022):
            self.assertEqual(self.r.customer.addresses(cid),[b])
        self.save('addresses',[])
        for cid in (-10011,-10022):
            self.assertEqual(self.r.customer.addresses(cid),[])
        # Older cached miniapps still save a single address through basics.
        basics=CC.settings(self.bot)['basics'];basics['payout_address']=a
        self.bot['ledger']['group_addresses']={'-10011':[b]}
        self.save('basics',basics)
        self.assertEqual(self.r.customer.addresses(-10011),[a])
        self.assertEqual(self.r.customer.addresses(-10022),[a])

    def test_delete_bills_clears_all_periods_only_for_selected_group(self):
        st = self.r.store
        st.customer_options = {'archive_bill': True}
        st.add_entry(-10022, 'income', '20', 'U', '', 111, '老板')
        for cid in (-10011, -10022):
            st.clear_entries(cid)
            st.add_entry(cid, 'income', '7', 'U', '', 111, '老板', source_message_id=901)
            st.add_entry(cid, 'payout', '3', 'U', '', 111, '老板')
        voided = st.add_entry(-10011, 'income', '1', 'U', '', 111, '老板')
        st.void_entry(-10011, voided.id)
        with st.conn:
            st.conn.execute("UPDATE entries SET created_at='2000-01-01T00:00:00+00:00', accounting_date='2000-01-01' WHERE source_message_id=901")
            st.conn.execute('CREATE TABLE IF NOT EXISTS customer_opening_balances(chat_id INTEGER, period TEXT, balance TEXT, PRIMARY KEY(chat_id,period))')
            for cid in (-10011, -10022):
                st.conn.execute('INSERT INTO customer_opening_balances VALUES(?,?,?)', (cid, '2000-01-01', '9'))
                st.conn.execute('INSERT INTO ledger_cutoff_reminders(chat_id,accounting_date,cutoff_at,balance_usdt,status) VALUES(?,?,?,?,?)',
                                (cid, '2000-01-01', '2000-01-02', '-9', 'sent'))
        tables = ('entries', 'customer_month_entries', 'customer_opening_balances',
                  'customer_bill_archives', 'ledger_cutoff_reminders')
        other = {t: [tuple(r) for r in st.conn.execute('SELECT * FROM '+t+' WHERE chat_id=-10022')] for t in tables}
        kept = ('chat_settings', 'operators', 'user_pricing', 'bot_chats', 'ledger_entry_messages')
        settings = {t: [tuple(r) for r in st.conn.execute('SELECT * FROM '+t)] for t in kept}
        self.calls.clear()
        result = miniapp.action(self.mgr, self.bot, 111, 'deletebills', dict(chat_id=-10011, confirm=True))
        self.assertEqual(result, {'deleted': 4})
        for table in tables:
            self.assertEqual(st.conn.execute('SELECT COUNT(*) FROM '+table+' WHERE chat_id=-10011').fetchone()[0], 0)
            self.assertEqual([tuple(r) for r in st.conn.execute('SELECT * FROM '+table+' WHERE chat_id=-10022')], other[table])
        for table in kept:
            self.assertEqual([tuple(r) for r in st.conn.execute('SELECT * FROM '+table)], settings[table])
        self.assertEqual(miniapp.bill_query(self.bot, 111, dict(chat_id=-10011))['bills'], [])
        self.assertEqual(miniapp.statistics(self.bot, 111, dict(chat_id=-10011))['summary'], miniapp.monetary([]))
        self.assertIsNone(st.add_entry(-10011, 'income', '7', 'U', '', 111, '老板', source_message_id=901))
        self.assertEqual(self.calls, [])

    def test_delete_bill_removes_only_exact_period_including_cleared_rows(self):
        st = self.r.store
        day = miniapp.month_bounds()[0]
        period = day + 'T00:00:00+08:00'
        st.customer_options = {'archive_bill': True}
        with st.conn:
            st.conn.execute('UPDATE entries SET accounting_date=? WHERE chat_id=-10011', (period,))
        other = st.add_entry(-10011, 'income', '9', 'U', '其他账期', 111, '老板')
        with st.conn:
            st.conn.execute('UPDATE entries SET accounting_date=? WHERE id=?', (day, other.id))
        st.clear_entries(-10011)
        active = st.add_entry(-10011, 'income', '7', 'U', '', 111, '老板', source_message_id=902)
        voided = st.add_entry(-10011, 'payout', '1', 'U', '', 111, '老板')
        st.void_entry(-10011, voided.id)
        other_group = st.add_entry(-10022, 'income', '8', 'U', '', 111, '老板')
        with st.conn:
            st.conn.execute('UPDATE entries SET accounting_date=? WHERE id IN (?,?,?)', (period, active.id, voided.id, other_group.id))
            st.conn.execute('CREATE TABLE IF NOT EXISTS customer_opening_balances(chat_id INTEGER, period TEXT, balance TEXT, PRIMARY KEY(chat_id,period))')
            for cid, key in ((-10011, period), (-10011, day), (-10022, period)):
                st.conn.execute('INSERT INTO customer_opening_balances VALUES(?,?,?)', (cid, key, '9'))
                st.conn.execute('INSERT INTO ledger_cutoff_reminders(chat_id,accounting_date,cutoff_at,balance_usdt,status) VALUES(?,?,?,?,?)',
                                (cid, key, day, '-9', 'sent'))
        columns = {'entries': 'accounting_date', 'customer_month_entries': 'accounting_date',
                   'customer_opening_balances': 'period', 'ledger_cutoff_reminders': 'accounting_date'}
        retained = {table: [tuple(r) for r in st.conn.execute(
            'SELECT * FROM '+table+' WHERE NOT (chat_id=? AND '+column+'=?)', (-10011, period))]
            for table, column in columns.items()}
        archives = [tuple(r) for r in st.conn.execute('SELECT * FROM customer_bill_archives')]
        result = miniapp.action(self.mgr, self.bot, 111, 'deletebill', dict(chat_id=-10011, period=period, confirm=True))
        self.assertEqual(result, {'deleted': 3})
        for table, rows in retained.items():
            self.assertEqual([tuple(r) for r in st.conn.execute('SELECT * FROM '+table)], rows)
        self.assertEqual([tuple(r) for r in st.conn.execute('SELECT * FROM customer_bill_archives')], archives)
        self.assertEqual([b['period'] for b in miniapp.bill_query(self.bot, 111, dict(chat_id=-10011))['bills']], [day])
        self.assertIsNone(st.add_entry(-10011, 'income', '7', 'U', '', 111, '老板', source_message_id=902))

    def test_delete_bill_requires_period_confirmation_and_group_permission(self):
        st = self.r.store
        period = st.entries(-10011)[0].accounting_date
        before = [tuple(r) for r in st.conn.execute('SELECT * FROM entries')]
        for invalid in (None, '', 'all', '2026-99-99', ['2026-10-01']):
            with self.subTest(period=invalid), self.assertRaises(ValueError):
                miniapp.action(self.mgr, self.bot, 111, 'deletebill', dict(chat_id=-10011, period=invalid, confirm=True))
        with self.assertRaises(ValueError):
            miniapp.action(self.mgr, self.bot, 111, 'deletebill', dict(chat_id=-10011, period=period))
        for uid, cid in ((999, -10011), (222, -10022)):
            with self.assertRaises(PermissionError):
                miniapp.action(self.mgr, self.bot, uid, 'deletebill', dict(chat_id=cid, period=period, confirm=True))
        self.assertEqual([tuple(r) for r in st.conn.execute('SELECT * FROM entries')], before)
        self.assertEqual(miniapp.action(self.mgr, self.bot, 222, 'deletebill', dict(chat_id=-10011, period=period, confirm=True)), {'deleted': 1})

    def test_delete_bills_requires_confirmation_and_current_group_permission(self):
        st = self.r.store
        self.grant(555, manage=True)
        self.grant(556, global_ops=True)
        self.grant(558, broadcast=True)
        before = [tuple(r) for r in st.conn.execute('SELECT * FROM entries')]
        for confirm in (None, False, 1, 'true'):
            with self.subTest(confirm=confirm), self.assertRaises(ValueError):
                miniapp.action(self.mgr, self.bot, 111, 'deletebills', dict(chat_id=-10011, confirm=confirm))
        for cid in (None, '', 0, True, -1.5):
            with self.subTest(cid=cid), self.assertRaises(ValueError):
                miniapp.action(self.mgr, self.bot, 111, 'deletebills', dict(chat_id=cid, confirm=True))
        for uid, cid in ((999, -10011), (555, -10011), (558, -10011), (222, -10022), (111, -99999)):
            with self.subTest(uid=uid, cid=cid), self.assertRaises(PermissionError):
                miniapp.action(self.mgr, self.bot, uid, 'deletebills', dict(chat_id=cid, confirm=True))
        with self.assertRaises(PermissionError):
            miniapp.action(self.mgr, self.mgr.find('ledger2'), 111, 'deletebills', dict(chat_id=-10011, confirm=True))
        self.assertFalse(miniapp.ledger_path(self.mgr.find('ledger2')).exists())
        self.assertEqual([tuple(r) for r in st.conn.execute('SELECT * FROM entries')], before)
        self.assertEqual(miniapp.action(self.mgr, self.bot, 222, 'deletebills', dict(chat_id=-10011, confirm=True)), {'deleted': 1})
        st.remove_operator(-10011, 222)
        with self.assertRaises(PermissionError):
            miniapp.action(self.mgr, self.bot, 222, 'deletebills', dict(chat_id=-10011, confirm=True))
        st.add_entry(-10022, 'income', '10', 'U', '', 111, '老板')
        self.assertEqual(miniapp.action(self.mgr, self.bot, 556, 'deletebills', dict(chat_id=-10022, confirm=True)), {'deleted': 1})

    def test_delete_bills_rolls_back_when_any_table_fails(self):
        import sqlite3
        st = self.r.store
        st.clear_entries(-10011)
        st.add_entry(-10011, 'income', '10', 'U', '', 111, '老板')
        before = {t: [tuple(r) for r in st.conn.execute('SELECT * FROM '+t)] for t in ('entries', 'customer_month_entries')}
        with st.conn:
            st.conn.execute("CREATE TRIGGER fail_delete BEFORE DELETE ON customer_month_entries BEGIN SELECT RAISE(ABORT, 'test rollback'); END")
        period = st.entries(-10011)[0].accounting_date
        for name in ('deletebills', 'deletebill'):
            with self.subTest(action=name), self.assertRaises(sqlite3.IntegrityError):
                miniapp.action(self.mgr, self.bot, 111, name, dict(chat_id=-10011, period=period, confirm=True))
            for table, rows in before.items():
                self.assertEqual([tuple(r) for r in st.conn.execute('SELECT * FROM '+table)], rows)

    def test_statistics_keep_cleared_rows_exclude_voids_and_use_natural_dates(self):
        st=self.r.store
        self.r.customer.sync()
        st.clear_entries(-10011)
        self.send('+90u')
        old=st.entries(-10011)[-1]
        st.void_entry(-10011,old.id)
        self.send('+30u')
        st.clear_entries(-10011)
        self.send('+20u')
        month,today=miniapp.month_bounds()
        stats=miniapp.statistics(self.bot,111,dict(start=month,end=today,chat_id=''))
        # fixture's 1000/9 remains in monthly statistics after the first clear.
        self.assertEqual(Decimal(stats['summary']['payable']),Decimal('161.11'))
        bills=miniapp.bill_query(self.bot,111,dict(chat_id=''))['bills']
        records=[r for bill in bills for r in bill['entries']]
        self.assertFalse(any(r['id']==old.id for r in records))
        self.assertTrue(any(r['cleared'] and r['amount']=='30.00' for r in records))
        self.assertTrue(any(not r['cleared'] and r['amount']=='20.00' for r in records))
        with self.assertRaises(PermissionError):
            miniapp.statistics(self.bot,222,dict(start=month,end=today,chat_id=-10022))
        with self.assertRaises(ValueError):
            miniapp.statistics(self.bot,111,dict(start='2000-01-01',end=today))

    def test_month_cleanup_preserves_financial_opening_and_purges_old_bills(self):
        st=self.r.store
        st.set_ledger_cutoff_enabled(-10011,False)
        current=st.current_accounting_date(-10011)
        entry=st.add_entry(-10011,'income','100','U','旧月',111,'老板',source_message_id=901,rate='1')
        with st.conn:
            st.conn.execute("UPDATE entries SET created_at='2000-01-01T00:00:00+00:00',accounting_date=? WHERE id=?",(current,entry.id))
        st.prune_month()
        self.assertIsNone(st.conn.execute('SELECT id FROM entries WHERE id=?',(entry.id,)).fetchone())
        self.assertEqual(st.opening_balance(-10011,current),Decimal(100))
        self.assertIn('月初结转余额：100',C.format_bill(st,-10011))
        st.prune_month()
        self.assertEqual(st.opening_balance(-10011,current),Decimal(100))
        st.clear_entries(-10011)
        self.assertEqual(st.opening_balance(-10011,current),Decimal(0))

    def test_personal_configuration_preserves_snapshots_and_source_commands_share_settings(self):
        st=self.r.store
        before=[tuple(r) for r in st.conn.execute('SELECT * FROM entries')]
        miniapp.action(self.mgr,self.bot,111,'pricing',dict(chat_id=-10011,user_id=222,settings=dict(rate='10',fee_percent='3')))
        self.assertEqual(st.get_user_settings(-10011,222),(Decimal(10),Decimal(3)))
        self.assertEqual([tuple(r) for r in st.conn.execute('SELECT * FROM entries')],before)
        self.send('+1000',uid=222)
        self.assertEqual(st.entries(-10011)[-1].net_amount,Decimal(97))
        self.send('出款10')
        self.send('下发20')
        out=miniapp.bill_query(self.bot,111,dict(kind='out'))['bills']
        self.assertEqual(sum(len(b['entries']) for b in out),1)
        payout=miniapp.bill_query(self.bot,111,dict(kind='payout'))['bills']
        self.assertEqual(sum(len(b['entries']) for b in payout),1)


    def test_statistics_group_detail_matches_totals_and_limits_permissions(self):
        today = miniapp.month_bounds()[1]
        payload = dict(chat_id=-10011, start=today, end=today)
        before = [tuple(r) for r in self.r.store.conn.execute('SELECT * FROM entries')]
        detail = miniapp.statistics(self.bot, 222, payload)
        self.assertEqual([g['chat_id'] for g in detail['groups']], [-10011])
        self.assertEqual(len(detail['entries']), detail['summary']['count'])
        self.assertEqual(miniapp.monetary(detail['entries']), detail['summary'])
        self.assertTrue(detail['entries'])
        self.assertTrue(all('token' not in row and 'chat_id' not in row for row in detail['entries']))
        self.assertNotIn('entries', miniapp.statistics(self.bot, 111, dict(start=today, end=today)))
        with self.assertRaises(PermissionError):
            miniapp.statistics(self.bot, 222, dict(payload, chat_id=-10022))
        self.assertEqual([tuple(r) for r in self.r.store.conn.execute('SELECT * FROM entries')], before)


    def test_user_changes_notify_group_once_with_before_and_after_values(self):
        self.features(user_notice=True)
        self.r.store.remember_user(-10011, 222, 'old_user', '原昵称')
        self.calls.clear()
        msg = dict(message_id=501, chat=dict(id=-10011, type='supergroup', title='有权限测试群'),
                   text='普通消息', **{'from': dict(id=222, username='new_user', first_name='新<昵称>')})
        self.r.handle({'message': msg})
        notices = [kw for method, kw in self.calls if method == 'sendMessage']
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0]['chat_id'], -10011)
        self.assertEqual(notices[0]['text'], '用户修改信息通知：@new_user\n用户名：@old_user → @new_user\n昵称：原昵称 → 新&lt;昵称&gt;')
        self.calls.clear()
        msg['message_id'] += 1
        self.r.handle({'message': msg})
        self.assertFalse(self.calls)
        msg['message_id'] += 1
        msg['from']['first_name'] = '再改昵称'
        self.r.handle({'message': msg})
        notice = [kw for method, kw in self.calls if method == 'sendMessage'][0]
        self.assertEqual(notice['text'], '用户修改信息通知：@new_user\n昵称：新&lt;昵称&gt; → 再改昵称')
        self.assertEqual(notice['chat_id'], -10011)
        self.features(user_notice=False)
        self.calls.clear()
        msg['from']['username'] = 'disabled_notice'
        self.r.handle({'message': msg})
        self.assertFalse(self.calls)


if __name__=='__main__':
    unittest.main()
