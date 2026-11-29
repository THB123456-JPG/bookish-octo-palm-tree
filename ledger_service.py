"""Hosted ledger trials, referrals and confirmed TRC20 renewals."""
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from html import escape
import hmac
import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO
import os
from pathlib import Path
import re
import secrets
import threading
import time
from urllib.request import Request, urlopen
from urllib.parse import quote
import requests

import core
from customer_ui import (CLONE_COMMANDS, base_url, call_button_markup, ledger_command,
                         ledger_keyboard, native_ledger_icons)
from runners.ledger import tron_chain

PLANS = {'30d': ('月付', 30), '90d': ('季付', 90), '180d': ('半年', 180),
         '365d': ('一年', 365), 'forever': ('永久', 0)}
DEFAULT_PRICES = dict(zip(PLANS, (20, 58, 108, 218, 318)))
BEIJING = timezone(timedelta(hours=8))
PAYMENT_OFFSETS = (10_000, 20_000, 30_000, *(
    value for value in range(11_000, 30_000, 1_000) if value != 20_000
))


def relay_key(secret, bid):
    return hmac.digest(secret.encode(), bid.encode(), 'sha256').hex()


@lru_cache(maxsize=1024)
def confirmed_memo(txid):
    key = os.environ.get('TRON_API_KEY', '')
    try:
        result = requests.post('https://api.trongrid.io/walletsolidity/gettransactionbyid',
                               json={'value': txid}, timeout=tron_chain.TIMEOUT,
                               headers={'TRON-PRO-API-KEY': key} if key else {})
        result.raise_for_status()
        tx = result.json()
        if tx.get('txID', '').lower() != txid or not isinstance(tx.get('raw_data'), dict):
            raise ValueError('缺少已确认交易')
        if not tx.get('ret') or any(item.get('contractRet') != 'SUCCESS' for item in tx['ret']):
            return ''
        return bytes.fromhex(tx['raw_data'].get('data') or '').decode('ascii', errors='replace')
    except (requests.RequestException, ValueError, AttributeError, TypeError) as exc:
        raise tron_chain.ChainError('bad', '未能读取已确认交易的备注') from exc


def payment_qr(address, output):
    import qrcode
    from PIL import Image, ImageDraw, ImageFont

    background = '#f2faf4'
    qr = qrcode.QRCode(box_size=8, border=4)
    qr.add_data(address)
    qr.make(fit=True)
    code = qr.make_image(fill_color='#176c49', back_color=background).convert('RGB')
    font = ImageFont.load_default(size=15)
    left, top, right, bottom = font.getbbox(address)
    text_width = right - left
    width = max(code.width, text_width + 32)
    card = Image.new('RGB', (width, code.height + bottom - top + 24), background)
    card.paste(code, ((width - code.width) // 2, 0))
    ImageDraw.Draw(card).text(((width - text_width) // 2 - left, code.height + 6 - top),
                              address, font=font, fill='#185d42')
    card.save(output, format='PNG')


class LedgerService:
    def __init__(self, manager, bot, admin_id, address=''):
        self.manager = manager
        self.bot = bot
        self.api = core.TgAPI(bot['token'])
        self.admin_id = admin_id
        self.address = address
        self.lock = threading.RLock()
        self.scan_requested = threading.Event()
        self.clone_confirmations = {}
        self.path = Path(core.DATA_DIR) / 'ledger-service.json'
        self.state = json.loads(self.path.read_text(encoding='utf-8')) if self.path.exists() else {
            'prices': DEFAULT_PRICES.copy(), 'requests': {}, 'created': {}, 'orders': {},
        }
        self.username = bot['username']

    def save(self):
        core.save_json(str(self.path), self.state)

    def notify(self, uid, text, *, api=None, **params):
        try:
            api = api or self.api
            message = dict(chat_id=uid, text=text, _attempts=1, _timeout=12, **params)
            if 'reply_markup' in params:
                call_button_markup(api, 'sendMessage', **message)
            else:
                api.call('sendMessage', **message)
        except core.TgError:
            # The recipient may have blocked the bot. Do not replay completed operations.
            pass

    def managed(self, bid, uid=None):
        bot = self.manager.find(bid)
        if (bot and bot['type'] == 'ledger' and bot.get('self_service_hub', self.username) == self.username
                and not bot.get('remote')
                and not bot.get('node_id') and not bot.get('mid') and not bot.get('managed_owner_mismatch')
                and (uid is None or bot.get('owner_id') == uid)):
            return bot
        return None

    def offer(self, uid, parent, *, source=None, api=None):
        now = int(time.time())
        requests = self.state['requests']
        request = requests.get(str(uid))
        parent_bot = self.managed(parent) if parent else None
        parent = parent if parent_bot and parent != self.bot['id'] and parent_bot.get('owner_id') != uid else ''
        if not request or request['until'] <= now or (parent and not request['parent']):
            requests[str(uid)] = {'parent': parent, 'until': now + 3600}
            self.save()
        self.clone_list(uid, source=source, api=api)

    def clone_list(self, uid, page=0, *, source=None, api=None):
        bots = [b for row in reversed(list(self.manager.bots)) if row.get('owner_id') == uid
                and row.get('managed_telegram_id') and (b := self.own_clone(uid, row['id']))]
        page = min(page, max(0, (len(bots) - 1) // 8))
        rows = [[{'text': f'⧉ @{b["username"]}',
                  'callback_data': f'lr:clone:view:{b["id"]}'}] for b in bots[page * 8:page * 8 + 8]]
        nav = [{'text': text, 'callback_data': f'lr:clone:list:{n}'}
               for text, n in (('‹ 上一页', page - 1), ('下一页 ›', page + 1))
               if 0 <= n and n * 8 < len(bots)]
        if nav:
            rows.append(nav)
        rows.append([{'text': '⧉ 创建新机器人', 'callback_data': 'lr:clone:new:0'}])
        if source and self.managed(source, uid):
            rows.append([{'text': '▦ 邀请统计', 'callback_data': f'lr:clone:stats:{source}'}])
        self.notify(uid, '<b>⧉ 克隆同款机器人</b>\n\n'
                    '创建或接入自己的记账机器人，免费试用 1 天。\n\n'
                    '选择下方机器人查看状态，也可创建新机器人。\n\n'
                    '◷ 试用到期后，在自己的机器人里点击「自助续费」。',
                    api=api, parse_mode='HTML', reply_markup={'inline_keyboard': rows})

    def clone_options(self, uid, *, source=None, api=None):
        request = self.state['requests'].get(str(uid), {})
        self.state['requests'][str(uid)] = {'parent': request.get('parent', ''),
                                            'until': int(time.time()) + 3600, 'origin': source or ''}
        self.save()
        alias = 'Ledger' + secrets.token_hex(5) + 'Bot'
        url = f'https://t.me/newbot/{self.username}/{alias}?name={quote("记账机器人")}'
        buttons = []
        steps = []
        if self.api.call('getMe', _attempts=1, _timeout=5).get('can_manage_bots'):
            buttons.append({'text': '⧉ 快速创建', 'url': url})
            steps.append('<b>⧉ 快速创建</b>\n在 Telegram 弹窗里填写名称和用户名，确认后自动开通。')
        app = base_url(self.manager)
        if app:
            url = app + '/miniapp/ledger-setup'
            if source:
                url += '?source=' + quote(source, safe='')
            buttons.append({'text': '⧉ 填写 Token', 'web_app': {'url': url}})
            steps.append('<b>⧉ 使用已有 Token</b>\n从 @BotFather 获取 Token，打开小程序填写并提交。')
        rows = [buttons] if buttons else []
        rows.append([{'text': '↩ 返回我的机器人', 'callback_data': 'lr:clone:list:0'}])
        text = '\n\n'.join(['<b>部署新的记账机器人</b>\n开通后免费试用 24 小时。', *steps,
                           '试用结束后，在自己的机器人里点「自助续费」。'])
        self.notify(uid, text, api=api, parse_mode='HTML', reply_markup={'inline_keyboard': rows})

    def own_clone(self, uid, bid):
        bot = self.managed(bid, uid)
        return bot if bot and bot.get('managed_telegram_id') and bid != self.bot['id'] else None

    def clone_view(self, uid, bot, opened=False, *, api=None):
        bid = bot['id']
        expired = self.manager.is_expired(bot)
        enabled = bot.get('enabled', True)
        runner = self.manager.runners.get(bid)
        runtime = runner.info() if hasattr(runner, 'info') else {}
        status = ('已到期' if expired else '已暂停' if not enabled else
                  {'running': '○ 运行中', 'error': '启动失败', 'conflict': '已有其他服务在运行'}
                  .get(runtime.get('status') or bot.get('status'), '启动中'))
        expiry = bot.get('expire_at')
        until = datetime.fromtimestamp(expiry, BEIJING).strftime('%Y-%m-%d %H:%M') if expiry else '永久'
        username = bot['username']
        title = '⧉ 记账机器人已开通 · 免费试用 24 小时' if opened else '⧉ 我的记账机器人'
        rows = [[{'text': '↗ 进入我的机器人', 'url': f'https://t.me/{username}'}],
                [{'text': '▣ 群消息权限设置', 'url': 'https://t.me/BotFather'}]]
        controls = []
        if not expired:
            controls.append({'text': 'Ⅱ 暂停机器人' if enabled else '▷ 恢复机器人',
                             'callback_data': f'lr:clone:{"pause" if enabled else "resume"}:{bid}'})
        controls.append({'text': '⌫ 删除实例', 'callback_data': f'lr:clone:delete:{bid}'})
        rows.extend([controls, [{'text': '↩ 返回我的机器人', 'callback_data': 'lr:clone:list:0'}]])
        date_label = f'{until}（北京时间）' if expiry else until
        text = f'<b>{title}</b>\n\n机器人 @{escape(username)}\n有效期 {date_label}\n状态 {status}'
        text += ('\n\n<b>如何接收群消息</b>\n打开 @BotFather，发送 <code>/setprivacy</code>，'
                 f'选择 @{escape(username)} 后选 <b>Disable</b>。已加过群时，需要移出再重新加入。')
        if opened:
            text += '\n\n试用结束后，可在该机器人里点「自助续费」。'
        self.notify(uid, text, api=api, parse_mode='HTML', reply_markup={'inline_keyboard': rows})

    def clone_action(self, uid, action, target, confirmation='', *, source=None, api=None):
        if action == 'list' and target.isascii() and target.isdigit() and len(target) <= 6:
            self.clone_list(uid, int(target), source=source, api=api)
            return
        if action == 'new':
            self.clone_options(uid, source=source, api=api)
            return
        if action == 'stats' and source == target:
            self.referrals(uid, target, api=api)
            return
        with self.manager._lifecycle_lock, self.manager.lock:
            bot = self.own_clone(uid, target)
            if not bot:
                self.notify(uid, '这个实例不可管理，请返回「克隆同款」。', api=api)
                return
            if action == 'view':
                self.clone_confirmations.pop((uid, target), None)
                self.clone_view(uid, bot, api=api)
            elif action == 'resume':
                ok, _ = self.manager.set_enabled(target, True)
                if ok:
                    self.clone_view(uid, bot, api=api)
                else:
                    self.notify(uid, '暂时无法更改状态。已到期的机器人可通过自助续费恢复。', api=api)
            elif action in ('pause', 'delete'):
                now = time.monotonic()
                self.clone_confirmations = {k: v for k, v in self.clone_confirmations.items() if v[1] > now}
                nonce = secrets.token_hex(6)
                self.clone_confirmations[uid, target] = (nonce, now + 300, action)
                if action == 'pause':
                    label = '暂停'
                    details = '暂停后机器人将停止响应，恢复后可继续使用原有数据。'
                    if source == target:
                        details += '请在另一台运行中的记账机器人打开「克隆同款」恢复。'
                else:
                    label = '删除'
                    details = '账本、群设置和归档将一并永久删除。Telegram 上的机器人账号由你继续管理。'
                self.notify(uid, f'确认{label} @{bot["username"]} 的托管实例？\n\n{details}', api=api,
                            reply_markup={'inline_keyboard': [[
                                {'text': f'✓ 确认{label}', 'style': 'danger',
                                 'callback_data': f'lr:clone:confirm:{target}:{nonce}'},
                                {'text': '× 取消', 'callback_data': f'lr:clone:view:{target}'},
                            ]]})
            elif action == 'confirm':
                pending = self.clone_confirmations.get((uid, target))
                if not pending or pending[0] != confirmation or pending[1] <= time.monotonic():
                    self.notify(uid, '操作确认已失效，请重新发起。', api=api)
                    return
                self.clone_confirmations.pop((uid, target), None)
                if pending[2] == 'pause':
                    ok, _ = self.manager.set_enabled(target, False)
                    if ok and source == target:
                        self.notify(uid, '已暂停。请在另一台运行中的记账机器人打开「克隆同款」恢复。', api=api)
                    elif ok:
                        self.clone_view(uid, bot, api=api)
                    else:
                        self.notify(uid, '暂时无法暂停，请稍后重试。', api=api)
                    return
                cutoff = int(time.time() * 1000) - 86_400_000
                if any(o['bid'] == target and not o.get('txid') and o['until'] >= cutoff
                       for o in self.state['orders'].values()):
                    self.notify(uid, '这个机器人有待核对的续费订单，请先联系运营处理。', api=api)
                    return
                ok, _ = self.manager.remove(target)
                self.notify(uid, '托管实例已删除。' if ok else '暂未删除，请稍后重试。', api=api)
                if ok and source != target:
                    self.clone_list(uid, source=source, api=api)

    def create(self, update):
        owner, child = update['user'], update['bot']
        uid, telegram_id = owner['id'], child['id']
        if owner.get('is_bot') or not child.get('is_bot'):
            return
        known = self.state['created']
        request = self.state['requests'].get(str(uid), {})
        origin = request.get('origin', '')
        existing = next((b for b in self.manager.bots
                         if b.get('managed_telegram_id') == telegram_id), None)
        if existing:
            existing = self.manager.find(existing['id'])
            if not existing or existing.get('imported_token') or existing.get('self_service_hub') != self.username:
                return
            if existing.get('owner_id') != uid:
                with self.manager.lock:
                    existing.update(enabled=False, managed_owner_mismatch=True)
                    self.manager.save()
                self.manager.stop_bot(existing['id'])
                return
            if existing.get('managed_owner_mismatch'):
                return
            token = self.api.call('getManagedBotToken', user_id=telegram_id, _attempts=1, _timeout=10)
            if token != existing.get('token'):
                ok, _ = self.manager.set_token(existing['id'], token)
                if not ok:
                    raise OSError('托管机器人 Token 同步失败')
            bot = existing
            if str(telegram_id) in known:
                return
        else:
            if str(telegram_id) in known or not request or request['until'] <= time.time():
                return
            token = self.api.call('getManagedBotToken', user_id=telegram_id, _attempts=1, _timeout=6)
            try:
                self.notify(uid, '正在开通记账机器人，请稍候。', api=self.origin_api(origin))
                self.register(owner, telegram_id, token, request['parent'], native=True, origin=origin)
            except ValueError:
                self.notify(uid, '创建暂未完成，请联系平台运营人员。', api=self.origin_api(origin))
                core.log('托管记账机器人登记失败（Telegram ID %d）' % telegram_id)
            return
        self.record_creation(bot, telegram_id, uid, origin=origin)

    def register(self, owner, telegram_id, token, parent, *, native, origin=''):
        if str(telegram_id) in self.state['created']:
            raise ValueError('这台机器人已经开通过。')
        bot, _ = self.manager.add('', token, 'ledger', '1d', node_id='', managed={
            'telegram_id': telegram_id, 'owner': owner, 'hub': self.username,
            'parent': parent, 'native': native,
        })
        if not bot:
            raise ValueError('无法接入该机器人。请确认凭据有效，而且机器人尚未在平台登记。')
        self.record_creation(bot, telegram_id, owner['id'], origin=origin)
        return bot

    def origin_api(self, origin):
        bot = self.managed(origin) if origin else None
        return core.TgAPI(bot['token']) if bot else None

    def record_creation(self, bot, telegram_id, uid, *, origin=''):
        known = self.state['created']
        known[str(telegram_id)] = {'bid': bot['id'], 'parent': bot['referral_parent'], 'origin': origin}
        self.state['requests'].pop(str(uid), None)
        self.save()
        self.clone_view(uid, bot, opened=True, api=self.origin_api(origin))

    def send_renewal_reminder(self, bot, uid, text):
        origin = self.state['created'].get(str(bot['managed_telegram_id']), {}).get('origin')
        parent = self.origin_api(origin or bot.get('referral_parent'))
        primary = core.TgAPI(bot['token'])
        paused = not bot.get('enabled', True)
        channels = (self.api, parent, primary) if paused else (primary, parent, self.api)
        fallback = (f'https://t.me/{self.username}?start=pay_{bot["id"]}' if paused else
                    f'https://t.me/{bot["username"]}?start=renew')
        callback_api = self.api if paused else primary
        used = set()
        for api in channels:
            if api is None or api.token in used:
                continue
            used.add(api.token)
            action = {'callback_data': f'lr:plans:{bot["id"]}'} if api is callback_api else {'url': fallback}
            try:
                return api.call('sendMessage', chat_id=uid, text=text, parse_mode='HTML', _attempts=1, _timeout=15,
                                reply_markup={'inline_keyboard': [[{'text': '自助续费', **action}]]})
            except core.TgError as exc:
                detail = str(exc).lower()
                if not (detail.startswith('403 ') or (detail.startswith('400 ') and 'chat not found' in detail)):
                    raise
        return None

    def import_bot(self, raw, token, origin=''):
        from miniapp import identity
        if not isinstance(origin, str):
            raise PermissionError('无效的机器人入口。')
        current = self.managed(origin) if origin else self.manager.find(self.bot['id'])
        if not current:
            raise PermissionError('无效的机器人入口。')
        uid = identity(raw, current['token'])
        if not isinstance(token, str) or not re.fullmatch(r'[0-9]{5,20}:[A-Za-z0-9_-]{20,128}', token):
            raise ValueError('凭据格式有误，请从 BotFather 复制完整 Token。')
        with self.lock:
            request = self.state['requests'].get(str(uid))
            if not request or request['until'] <= time.time() or request.get('origin', '') != origin:
                raise PermissionError('请回到打开表单的机器人，重新选择「克隆同款」。')
            api = core.TgAPI(token)
            try:
                me = api.call('getMe', _attempts=1, _timeout=6)
                if api.call('getWebhookInfo', _attempts=1, _timeout=6).get('url'):
                    raise ValueError('该机器人仍设置了 Webhook，请先解除旧部署。')
            except core.TgError as exc:
                text = ('Token 无效或已被撤销，请到 BotFather 复制有效的 Token。'
                        if str(exc).startswith('401') else '暂时无法验证 Token，请稍后重试。')
                raise ValueError(text) from None
            if not me.get('is_bot') or not me.get('username'):
                raise ValueError('该凭据未对应可用的 Telegram 机器人。')
            return self.register({'id': uid}, me['id'], token, request['parent'], native=False, origin=origin)

    def referrals(self, uid, bid, *, api=None):
        bot = self.managed(bid, uid)
        if not bot:
            self.notify(uid, '仅机器人拥有者可查看邀请统计。', api=api)
            return
        children = {}
        for item in self.state['created'].values():
            children.setdefault(item['parent'], []).append(item['bid'])
        direct = children.get(bid, [])
        count, pending = 0, list(direct)
        while pending:
            child = pending.pop()
            count += 1
            pending.extend(children.get(child, []))
        self.notify(uid, f'直接邀请 {len(direct)} 台 · 间接邀请 {count - len(direct)} 台\n'
                         f'https://t.me/{bot["username"]}?start=ref_{bid}', api=api)

    def plans(self, uid, bid, *, api=None):
        bot = self.managed(bid, uid)
        rows = [[{'text': f'◇ {label}（{price} U）', 'callback_data': f'lr:buy:{bid}:{plan}'}]
                for plan, (label, _) in PLANS.items() if (price := self.state['prices'].get(plan))]
        if not (bot and bot.get('expire_at') and rows and self.address):
            self.notify(uid, '当前无法自助续费。请联系平台运营人员。', api=api)
            return
        expiry = datetime.fromtimestamp(bot['expire_at'], BEIJING).strftime('%Y-%m-%d %H:%M:%S')
        self.notify(uid, f"<b>◎ 自助续费</b>\n\n机器人 @{bot['username']}\n"
                    f"到期时间 <b>{expiry}</b>（北京时间）\n\n请选择续费时长。",
                    api=api, parse_mode='HTML', reply_markup={'inline_keyboard': rows})

    def invoice(self, uid, bid, plan, *, api=None):
        bot = self.managed(bid, uid)
        price = self.state['prices'].get(plan)
        if not (bot and bot.get('expire_at') and price and self.address):
            self.notify(uid, '此续费套餐暂不可用。', api=api)
            return
        now = int(time.time() * 1000)
        base = price * 1_000_000
        orders = self.state['orders']
        found = next(((key, o) for key, o in orders.items()
                      if o['uid'] == uid and o['bid'] == bid and o['plan'] == plan
                      and o['address'] == self.address
                      and not o.get('memo_required') and o['amount'] - base in PAYMENT_OFFSETS
                      and o['until'] > now and not o.get('txid')), None)
        if found:
            key, order = found
        else:
            # Reuse tails only for the same owner, bot and plan.
            reserved = {o['amount'] for o in orders.values() if o['address'] == self.address
                        and (o['uid'], o['bid'], o['plan']) != (uid, bid, plan)}
            amount = next((base + offset for offset in PAYMENT_OFFSETS if base + offset not in reserved), None)
            if amount is None:
                self.notify(uid, '这个套餐暂时无法创建新订单，请联系运营。', api=api)
                return
            key = secrets.token_hex(7).upper()
            order = dict(bid=bid, uid=uid, plan=plan, amount=amount,
                         address=self.address, created=now, until=now + 600_000)
            orders[key] = order
        needs_reply_route = api is not None and order.get('reply_bid') != bid
        if needs_reply_route:
            order['reply_bid'] = bid
        if not found or needs_reply_route:
            self.save()
        amount = tron_chain.amount(order['amount'])
        deadline = datetime.fromtimestamp(order['until'] / 1000, BEIJING).strftime('%H:%M:%S')
        address = order['address']
        label = PLANS[plan][0]
        message = (f'<b>◎ {label}续费 · @{bot["username"]}</b>\n\n'
                   f'订单号 <code>{key}</code>\n\n'
                   f'收款地址（TRON · TRC20）\n<code>{address}</code>\n\n'
                   f'订单金额 <b>{amount} USDT</b>\n'
                   f'付款截止 {deadline}（北京时间）\n\n'
                   '请按上方完整金额转账，无需填写备注。链上确认后自动续费。\n'
                   '转账后可点「我已付款」主动查询。')
        markup = {'inline_keyboard': [
            [{'text': '⧉ 复制收款地址', 'copy_text': {'text': address}},
             {'text': '⧉ 复制应付金额', 'copy_text': {'text': amount}}],
            [{'text': '✓ 我已付款', 'callback_data': f'lr:check:{bid}:{key}'}],
            [{'text': '↩ 返回重新选择套餐', 'callback_data': f'lr:plans:{bid}'}],
        ]}
        try:
            with BytesIO() as png:
                payment_qr(address, png)
                png.seek(0)
                (api or self.api).call_file('sendPhoto', 'photo', 'trc20.png', png,
                                   chat_id=uid, caption=message, parse_mode='HTML',
                                   reply_markup=json.dumps(markup), _attempts=1, _timeout=10)
        except (ImportError, core.TgError):
            self.notify(uid, message, api=api, parse_mode='HTML', reply_markup=markup)

    def scan(self):
        with self.lock:
            now = int(time.time() * 1000)
            oldest = {}
            memo_amounts = set()
            processed = {order.get('txid') for order in self.state['orders'].values()}
            for order in self.state['orders'].values():
                if not order.get('txid') and order['until'] + 86_400_000 >= now:
                    address = order['address']
                    oldest[address] = min(oldest.get(address, order['created']), order['created'])
                    if order.get('memo_required'):
                        memo_amounts.add((address, order['amount']))
        for address, since in oldest.items():
            transfers, _ = tron_chain.transfers(address, 'USDT', since, os.environ.get('TRON_API_KEY', ''))
            memo_error = None
            for tx in transfers:
                txid = tx['hash'].lower()
                if tx['to'] == address and (address, tx['amount']) in memo_amounts and txid not in processed:
                    if re.fullmatch(r'[a-f0-9]{64}', txid):
                        try:
                            tx = dict(tx, memo=confirmed_memo(txid))
                        except tron_chain.ChainError as exc:
                            memo_error = exc
                            continue
                with self.lock:
                    self.settle(address, tx)
            if memo_error:
                raise memo_error

    def settle(self, address, tx):
        if tx.get('coin') != 'USDT' or tx.get('to') != address:
            return
        txid = tx.get('hash', '')
        if not re.fullmatch(r'[a-fA-F0-9]{64}', txid):
            return
        txid = txid.lower()
        orders = self.state['orders']
        if any(o.get('txid') == txid for o in orders.values()):
            return
        candidates = ((key, o) for key, o in orders.items()
                      if not o.get('txid') and o['address'] == address and o['amount'] == tx['amount']
                      and o['created'] <= tx['timestamp']
                      and (tx.get('memo') == key if o.get('memo_required') else o['amount'] % 1_000_000))
        found = max(candidates, key=lambda item: item[1]['created'], default=None)
        if not found:
            return
        key, order = found
        manager = self.manager
        with manager._lifecycle_lock, manager.lock:
            uid, bid = order['uid'], order['bid']
            bot = self.managed(bid, uid)
            reply_api = core.TgAPI(bot['token']) if bot and order.get('reply_bid') == bid else self.api
            applied = bot.setdefault('self_service_payments', {}) if bot else {}
            if txid not in applied and (tx['timestamp'] > order['until'] or not bot or not bot.get('expire_at')):
                self.record_payment(order, txid, 'review')
                if bot or not order.get('reply_bid'):
                    self.notify(uid, f'订单 {key} 已检测到转账，需要人工核对。请发送 /paysupport。', api=reply_api)
                self.notify(self.admin_id, f'续费订单 {key} 需要人工核对。链上交易 {txid}')
                return
            label, days = PLANS[order['plan']]
            if txid not in applied:
                expiry = max(int(time.time()), int(bot['expire_at'])) + days * 86400 if days else 0
                applied[txid] = expiry
                was_expired = bool(bot.get('expired_at') or bot.get('status') == 'expired')
                bot.update(expire_at=expiry, expired_at=0, duration=order['plan'])
                if was_expired:
                    bot.update(enabled=True, status='starting')
            manager.save()
            self.record_payment(order, txid, 'paid')
        manager.start_bot(bid)
        self.notify(uid, f'续费成功，使用时间已增加 {days} 天。' if days else f'续费成功，已开通{label}。',
                    api=reply_api)

    def record_payment(self, order, txid, status):
        order.update(txid=txid, status=status)
        try:
            self.save()
        except OSError:
            del order['txid'], order['status']
            raise

    def callback(self, query, *, source=None, api=None):
        user = query.get('from') or {}
        chat = (query.get('message') or {}).get('chat') or {}
        uid = user.get('id')
        if not uid or user.get('is_bot') or chat.get('type') != 'private' or chat.get('id') != uid:
            return
        parts = query['data'].split(':')
        valid_source = not source or (len(parts) >= 3 and parts[2] == source)
        answer = {}
        if valid_source and len(parts) == 4 and parts[1] == 'check':
            order = self.state['orders'].get(parts[3])
            if order and order['uid'] == uid and order['bid'] == parts[2] and self.managed(parts[2], uid):
                status = order.get('status')
                if status == 'paid':
                    text = '已确认付款，续费成功。'
                elif status == 'review':
                    text = '已检测到付款，需要人工核对。请发送 /paysupport。'
                elif int(time.time() * 1000) > order['until'] + 86_400_000:
                    text = '订单已结束。如已转账，请发送 /paysupport。'
                else:
                    self.scan_requested.set()
                    text = '已发起查询。链上确认并对单后，本机器人会通知你。'
            else:
                text = '找不到你的这笔续费订单。'
            answer = {'text': text, 'show_alert': True}
        try:
            (api or self.api).call('answerCallbackQuery', callback_query_id=query['id'], _attempts=1,
                                   _timeout=4, **answer)
        except core.TgError:
            pass
        if parts[1] == 'clone' and len(parts) in (4, 5):
            self.clone_action(uid, *parts[2:], source=source, api=api)
            return
        if not valid_source:
            return
        if len(parts) == 4 and parts[1] == 'buy':
            self.invoice(uid, parts[2], parts[3], api=api)
        elif len(parts) == 3 and parts[1] == 'plans':
            self.plans(uid, parts[2], api=api)

    def handle(self, update, source=None):
        child = self.managed(source) if source and source != self.bot['id'] else None
        if source and source != self.bot['id'] and not child:
            return
        api = core.TgAPI(child['token']) if child else None
        current = self.manager.find(self.bot['id'])
        if current and self.api.token != current['token']:
            self.api = core.TgAPI(current['token'])
        if 'managed_bot' in update:
            if not child:
                self.create(update['managed_bot'])
            return
        query = update.get('callback_query') or {}
        if query.get('data', '').startswith('lr:'):
            self.callback(query, source=source if child else None, api=api)
            return
        msg = update.get('message') or {}
        user = msg.get('from') or {}
        uid = user.get('id')
        chat = msg.get('chat') or {}
        if not uid or user.get('is_bot') or chat.get('type') != 'private' or chat.get('id') != uid:
            return
        raw = (msg.get('text') or '').strip()
        text = ledger_command(raw)
        command, _, arg = text.partition(' ')
        if child and (command == '自助续费' or text == '/start renew'):
            self.plans(uid, source, api=api)
            return
        if text in CLONE_COMMANDS or (child and command == '/start' and arg == f'ref_{source}'):
            if raw != '克隆同款':
                origin = child or self.bot
                native = native_ledger_icons(api or self.api, origin)
                keyboard = ledger_keyboard(origin.get('owner_id') == uid, True, not child, native=native)
                self.notify(uid, '记账菜单已更新。', api=api, reply_markup=keyboard)
            self.offer(uid, source if child else '', source=source if child else None, api=api)
            return
        if child and command not in ('/paysupport', '联系运营'):
            return
        if command == '/price' and uid == self.admin_id:
            plan, _, amount = arg.strip().partition(' ')
            if plan in PLANS and re.fullmatch(r'[0-9]{1,5}', amount) and int(amount) <= 10000:
                self.state['prices'][plan] = int(amount)
                self.save()
            prices = '\n'.join(f"{label} {plan} · {self.state['prices'].get(plan, 0)} U"
                               for plan, (label, _) in PLANS.items())
            self.notify(uid, '用 /price 30d 金额设置。填写 0 暂停对应套餐。\n' + prices)
        elif command in ('/paysupport', '联系运营') or (command == '/start' and arg == 'support'):
            self.notify(uid, '付款问题请联系 @Rebot_No1，并提供订单时间。', api=api,
                        reply_markup={'inline_keyboard': [[{'text': '联系 @Rebot_No1',
                                                           'url': 'https://t.me/Rebot_No1'}]]})
        elif command == '自助续费':
            rows = []
            for bot in self.manager.bots:
                if bot.get('owner_id') == uid and self.managed(bot['id'], uid) and bot.get('expire_at'):
                    rows.append([{'text': '@' + bot['username'], 'url': f"https://t.me/{self.username}?start=pay_{bot['id']}"}])
            if rows:
                self.notify(uid, '选择要续费的机器人。', reply_markup={'inline_keyboard': rows[:50]})
            else:
                self.notify(uid, '当前没有可续费的机器人。')
        elif command == '/start':
            kind, _, bid = arg.partition('_')
            if kind == 'pay' and bid:
                self.plans(uid, bid)
            elif kind == 'stats' and bid:
                self.referrals(uid, bid)
            else:
                self.offer(uid, bid if kind == 'ref' else '')


def start_service(manager):
    username = os.environ.get('LEDGER_SERVICE_BOT', '').strip().lstrip('@')
    if not username:
        return None
    bot = next((b for b in manager.bots if b.get('username', '').casefold() == username.casefold()), None)
    try:
        if not bot or bot['type'] != 'ledger' or not bot.get('instance_folder') or bot.get('remote') or bot.get('node_id') or bot.get('mid'):
            raise ValueError
        admin_id = int(os.environ.get('LEDGER_SERVICE_ADMIN_ID') or bot.get('owner_id') or 0)
        if admin_id <= 0:
            raise ValueError
        address = os.environ.get('LEDGER_RENEW_ADDRESS', '').strip()
        if address and not tron_chain.address_valid(address):
            raise ValueError
        service = LedgerService(manager, bot, admin_id, address)
    except (OSError, ValueError, TypeError):
        core.log('记账服务启动失败，请检查主机器人、运营账号 ID 和服务数据')
        return None
    key = secrets.token_urlsafe(32)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            bid = self.path.removeprefix('/')
            if not re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', bid) or not secrets.compare_digest(
                    self.headers.get('X-Ledger-Service', ''), relay_key(key, bid)):
                self.send_error(403)
                return
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 65536:
                    self.send_error(400)
                    return
                update = json.loads(self.rfile.read(length))
                with service.lock:
                    service.handle(update, bid)
                self.send_response(204)
                self.end_headers()
            except Exception as exc:
                core.log('记账服务处理失败（%s），将重试' % type(exc).__name__)
                self.send_error(503)

    server = HTTPServer(('127.0.0.1', 0), Handler)
    stop = threading.Event()

    def scan_payments():
        while not stop.is_set():
            service.scan_requested.wait(12)
            if stop.is_set():
                break
            service.scan_requested.clear()
            try:
                service.scan()
            except (OSError, ValueError, tron_chain.ChainError, core.TgError) as exc:
                core.log('记账续费查链失败（%s），将重试' % type(exc).__name__)
                stop.wait(30)
            stop.wait(5)

    server.scanner_stop = stop
    threading.Thread(target=scan_payments, name='ledger-renewal-scan', daemon=True).start()
    manager.ledger_service = (bot['id'], service.username, server.server_port, key)
    manager.ledger_setup = service
    threading.Thread(target=server.serve_forever, name='ledger-service', daemon=True).start()
    return server


def forward(update, bid):
    endpoint = os.environ.get('PANEL_LEDGER_SERVICE_PORT')
    if not endpoint:
        return False
    main = os.environ.get('PANEL_LEDGER_SERVICE_MAIN') == '1'
    if 'managed_bot' in update and not main:
        return False
    query = update.get('callback_query') or {}
    if 'managed_bot' not in update and not query.get('data', '').startswith('lr:'):
        message = update.get('message') or {}
        user = message.get('from') or {}
        chat = message.get('chat') or {}
        if user.get('is_bot') or chat.get('type') != 'private' or chat.get('id') != user.get('id'):
            return False
        text = ledger_command((message.get('text') or '').strip())
        command = text.partition(' ')[0]
        if (not main and text not in (*CLONE_COMMANDS, '自助续费', '联系运营', '/start renew', f'/start ref_{bid}')
                and command != '/paysupport'):
            return False
        if (text not in (*CLONE_COMMANDS, '自助续费', '联系运营', '/start support', '/start renew')
                and command not in ('/price', '/paysupport')
                and not text.startswith(('/start ref_', '/start pay_', '/start stats_'))):
            return False
    request = Request(f'http://127.0.0.1:{endpoint}/{bid}', json.dumps(update).encode(),
                      {'X-Ledger-Service': os.environ['PANEL_LEDGER_SERVICE_KEY']})
    with urlopen(request, timeout=60):
        return True
