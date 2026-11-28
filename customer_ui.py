"""Customer navigation; existing accounting and checkout handlers remain in charge."""
import os
import time
from functools import lru_cache
from html import escape
from urllib.parse import urlsplit

CONFIG_BUTTON = '⚙️ 配置管理'
HELP_BUTTON = '📖 使用说明'
OWNER_ONLY = '配置中心仅对本机器人的拥有者开放。'
JOIN_GROUP = '进群记账'
GROUP_INVITE_RIGHTS = '+'.join((
    'manage_chat', 'change_info', 'delete_messages', 'restrict_members', 'invite_users',
    'pin_messages', 'manage_topics', 'post_stories', 'edit_stories', 'delete_stories',
    'manage_video_chats', 'manage_tags', 'manage_welcome_messages', 'anonymous', 'promote_members',
))
LEDGER_ICONS = {'使用说明': '▤', '消息清理': '⌫', '配置管理': '▣',
                '群发广播': '▷', '分组统计': '▦', '自助续费': '◎',
                '监听 / 查U': '⌁', '联系运营': '☏', '克隆同款': '⧉',
                '地址簿': '⌕', '我的账目': '▤'}
LEDGER_LABELS = {f'{icon} {name}': name for name, icon in LEDGER_ICONS.items()}
LEDGER_LABELS.update({'监听/查U': '监听 / 查U', '联系客服': '联系运营'})
CLONE_COMMANDS = ('创建同款', '克隆同款', '申请试用')
LEDGER_ICON_NAMES = {'使用说明': 'help', '消息清理': 'cleanup', '配置管理': 'config',
                     '群发广播': 'broadcast', JOIN_GROUP: 'clone', '自助续费': 'renew',
                     '监听/查U': 'monitor', '联系客服': 'support', '克隆同款': 'clone',
                     '地址簿': 'monitor', '我的账目': 'stats'}
LEDGER_NATIVE_ICON_IDS = {
    'help': '5994473545650934240', 'cleanup': '5845947563601041174',
    'config': '5877318502947229960', 'broadcast': '5884123981706956210',
    'stats': '6008258140108231117', 'renew': '5992430854909989581',
    'monitor': '5909015791088439934', 'support': '5987661379627128559',
    'clone': '5931614414351372818', 'tag': '5985433648810171091',
    'tag_selected': '5987802868734760945',
    'join_group': '5944970130554359187',
}


def ledger_command(text):
    return LEDGER_LABELS.get(text, text)


@lru_cache(maxsize=256)
def _telegram_native_icons(token, owner, username, window):
    from core import TgAPI, TgError

    api = TgAPI(token)
    if owner:
        try:
            member = api.call('getChatMember', chat_id=owner, user_id=owner, _attempts=1, _timeout=4)
            if isinstance(member, dict) and (member.get('user') or {}).get('is_premium'):
                return True
        except TgError:
            pass
    if not username:
        return False
    try:
        chat = api.call('getChat', chat_id='@' + username, _attempts=1, _timeout=4)
        return isinstance(chat, dict) and len(chat.get('active_usernames') or []) > 1
    except TgError:
        return False


def native_ledger_icons(api, bot):
    token = getattr(api, 'token', None)
    return bool(token and _telegram_native_icons(
        token, bot.get('owner_id'), bot.get('username'), int(time.monotonic() // 300)))


def ledger_button(label, icon, native, **options):
    if native:
        options['icon_custom_emoji_id'] = LEDGER_NATIVE_ICON_IDS[icon]
    return {'text': label, **options}


def call_button_markup(api, method, *, reply_markup, **params):
    from core import TgError

    try:
        return api.call(method, reply_markup=reply_markup, **params)
    except TgError as exc:
        error = str(exc).lower()
        if not error.startswith('400') or ('emoji' not in error and 'button' not in error):
            raise
        key = 'inline_keyboard' if 'inline_keyboard' in reply_markup else 'keyboard'
        rows = reply_markup[key]
        if not any('icon_custom_emoji_id' in b for row in rows for b in row):
            raise
        plain = {**reply_markup, key: [[{k: v for k, v in b.items() if k != 'icon_custom_emoji_id'}
                                       for b in row] for row in rows]}
        return api.call(method, reply_markup=plain, **params)


def send_ledger_ui(r, uid, text, *, reply_markup, **params):
    from core import TgError, log

    rows = reply_markup.get('inline_keyboard') or reply_markup.get('keyboard') or []
    if not any('icon_custom_emoji_id' in b for row in rows for b in row):
        return r.send(uid, text, reply_markup=reply_markup, **params)
    try:
        return call_button_markup(r.api, 'sendMessage', chat_id=uid, text=text, disable_web_page_preview=True,
                                  reply_markup=reply_markup, **params)
    except TgError:
        log('记账菜单发送失败')

BOT_DESCRIPTIONS = {
    'ledger': ('这是一款面向 Telegram 群组的专业记账机器人，支持入款、减分、下发、'
               '汇率费率、个人统计与小程序账单查看。\n\n'
               '它可以帮助团队快速记录每一笔资金变动，自动生成清晰账单，减少人工统计错误，'
               '让群内财务管理更高效、更透明。\n\n'
               '适合：\n• 群组记账\n• 团队收支管理\n• 多操作员协作\n• 每日对账与账单留存\n\n'
               '激活后，点击底部配置管理，即可自行配置机器人。\n\n'
               '把繁琐的记账交给机器人，把时间留给真正重要的业务。'),
    'shop': ('这是一款 Telegram 自助商城机器人，支持能量充值、订单查询，'
             '以及按商家设置开放的笔数套餐和 Telegram 会员。\n\n'
             '客户按提示付款，机器人自动识别订单并发货，方便随时查询购买记录。\n\n'
             '适合：\n• 自助能量充值\n• 笔数套餐购买\n• Telegram 会员开通\n• 商家订单管理\n\n'
             '商家激活后，点击底部配置管理，即可自行设置商品与收款信息。\n\n'
             '把重复的订单处理交给机器人，把时间留给客户服务。'),
}


def configure_description(r):
    if supported(r):
        try:
            text = BOT_DESCRIPTIONS[r.bot['type']]
            for lang in ('', 'zh'):
                current = r.api.call('getMyDescription', language_code=lang)
                if current.get('description') != text:
                    r.api.call('setMyDescription', description=text, language_code=lang)
        except Exception:
            # Profile setup must not interrupt accounting or checkout.
            from core import log
            log('[%s] 机器人简介更新失败，可重启后重试' % r.bid)


def base_url(mgr):
    url = os.environ.get('CUSTOMER_MINIAPP_BASE_URL',
                         mgr.cfg.get('miniapp_base_url', '')).rstrip('/')
    p = urlsplit(url)
    return url if p.scheme == 'https' and p.hostname and not p.username and not p.query and not p.fragment else ''


def app_url(r):
    return base_url(r.mgr) + '/miniapp/' + r.bid


def supported(r):
    return r.bot.get('type') in ('ledger', 'shop') and bool(base_url(r.mgr))


def configure_menu(r, uid=None):
    if supported(r):
        menu = {'type': 'web_app', 'text': '配置中心', 'web_app': {'url': app_url(r)}}
        if r.bot['type'] == 'ledger' and (not uid or not r.is_owner(uid)):
            menu = {'type': 'commands'}
        params = {'menu_button': menu}
        if uid:
            params['chat_id'] = uid
        try:
            r.api.call('setChatMenuButton', **params)
        except Exception:
            # A missing Mini App menu must not stop the bot's existing poller.
            pass


def keyboard(r, uid):
    if r.bot.get('type') == 'shop':
        kb = r.menu()
        if uid in r.admins():
            kb['keyboard'].append([{'text': CONFIG_BUTTON}, {'text': HELP_BUTTON}])
        return kb
    return ledger_keyboard(r.is_owner(uid), service_hub(r), os.environ.get('PANEL_LEDGER_SERVICE_MAIN') == '1',
                           native=native_ledger_icons(r.api, r.bot))


def ledger_keyboard(owner, hub, main, *, native=False):
    if hub and owner:
        labels = [[JOIN_GROUP, '使用说明', '配置管理'],
                  ['群发广播', '消息清理', '监听/查U'],
                  ['联系客服', '自助续费', '克隆同款']]
    elif hub:
        middle = '自助续费' if main else '我的账目'
        labels = [[JOIN_GROUP, '使用说明', '克隆同款'], ['消息清理', '监听/查U', '联系客服'], [middle]]
    else:
        labels = ([[JOIN_GROUP, '使用说明', '配置管理'], ['群发广播', '地址簿', '我的账目']]
                  if owner else [[JOIN_GROUP, '使用说明', '地址簿'], ['我的账目']])
    rows = [[ledger_button(label, LEDGER_ICON_NAMES[label], native) for label in row] for row in labels]
    return {'keyboard': rows,
            'resize_keyboard': True, 'is_persistent': True}


def open_config(r, uid):
    configure_menu(r, uid)
    if r.bot['type'] == 'ledger' and not r.is_owner(uid):
        r.send(uid, OWNER_ONLY)
        return
    ledger = r.bot['type'] == 'ledger'
    native = ledger and native_ledger_icons(r.api, r.bot)
    button = ledger_button('打开配置管理', 'config', native, web_app={'url': app_url(r)})
    if ledger:
        send_ledger_ui(r, uid, '配置中心', reply_markup={'inline_keyboard': [[button]]})
    else:
        r.send(uid, '⚙️ 配置中心', reply_markup={'inline_keyboard': [[button]]})


def help_sections(r, uid):
    if r.bot.get('type') == 'ledger':
        return LEDGER_HELP
    sections = [('shop', '商城说明', help_text('商城说明', [
        ('能量充值', '钱包转 TRX', '从自己的钱包转至商城收款地址，能量发往付款地址'),
        ('充值记录', '📊 我的记录', '点击底部按钮查看自己的充值记录'),
        ('转账费用', '💲 查手续费', '点击底部按钮查询转账需要的能量'),
        ('实时币价', '📈 实时U价', '点击底部按钮查询 USDT 行情'),
        ('联系商家', '☎️ 联系客服', '点击底部按钮联系商家'),
    ]) + '\n\n⚠️ 请使用自己的钱包付款；从交易所转账，能量会发到交易所地址。')]
    if r.store.cfg.get('auto_enabled'):
        sections.append(('auto', '笔数套餐', help_text('笔数套餐', [
            ('购买套餐', '🔥 笔数套餐', '选择档位、填写地址，按订单金额转 TRX'),
            ('查询余量', '🔢 剩余笔数', '发送购买地址，查看剩余笔数'),
        ])))
    if r.store.cfg.get('premium_enabled'):
        sections.append(('premium', '会员开通', help_text('会员开通', [
            ('购买会员', '🎁 开通会员', '选择时长，填写用户名和付款地址，按订单指定币种与精确金额付款'),
            ('会员订单', '/会员', '查看自己下过的会员订单'),
        ])))
    if uid in r.admins():
        sections.append(('shop_admin', '运营管理', help_text('运营管理', [
            ('收款配置', '/收款', '查看收款信息与扫描状态'),
            ('查看流水', '/流水', '查看最近十笔流水'),
            ('今日统计', '/统计', '查看今日汇总'),
            ('上游余额', '/余额', '查看发货上游的账户余额'),
        ]) + '\n\n仅管理员可执行运营命令；商家配置请点击最下方按钮。'))
    return sections


def help_text(title, rows):
    heading = title if title.endswith('说明') else title + '说明'
    lines = ['<blockquote><b>📖 %s</b></blockquote>' % escape(heading)]
    for label, command, description in rows:
        commands = ' / '.join('<code>%s</code>' % escape(c) for c in command.split(' / '))
        lines.append('<b>%s</b> ▪️ %s（%s）' %
                     (escape(label), commands, escape(description)))
    return '\n'.join(lines)


def ledger_help_text(title, rows):
    lines = [f'<blockquote><b>▤ {escape(title)}说明</b></blockquote>']
    for label, command in rows:
        commands = ' / '.join(f'<code>{escape(c)}</code>' for c in command.split(' / '))
        lines.append(f'{escape(label)} ▪ {commands}')
    return '\n\n'.join(lines)


LEDGER_HELP = [
    ('permissions', '操作权限', ledger_help_text('操作权限', [
        ('启停记账（机器人需为群管理员）', '上课 / 下课'),
        ('添加人员', '添加操作人 @aaa @bbb'),
        ('删除人员', '删除操作人 @aaa @bbb'),
        ('回复成员', '添加操作人 / 删除操作人'),
        ('查看人员', '显示操作人'),
        ('全员记账', '设置全员 / 取消全员'),
    ])),
    ('display', '账单显示', ledger_help_text('账单显示', [
        ('今日账单', '账单 / 今日账单'),
        ('昨日账单', '昨日账单'),
        ('完整账单', '完整账单 / +0'),
        ('显示模式', '账单底部 → 简洁／详细'),
        ('个人明细', '/我'),
        ('人员统计（拥有者私聊）', '/统计'),
        ('切换开关', '功能开关 → 详细／简洁账单切换'),
        ('期初结余', '功能开关 → 上期结余未下发'),
        ('分类明细', '功能开关 → 分类明细'),
        ('分类结算', '功能开关 → 完整账单备注分类结算'),
        ('本月统计', '小程序 → 统计'),
    ])),
    ('params', '账单参数', ledger_help_text('账单参数', [
        ('日切时间（北京时间 0–23 点）', '设置日切时间3'),
        ('关闭日切', '关闭日切'),
        ('查看日切', '显示日切'),
        ('显示范围', '当前账期、下次日切、汇率、费率'),
        ('群组配置', '配置中心 → 群组'),
        ('新群默认', '配置中心 → 基础配置'),
        ('群组押金', '群组 → 群押金'),
    ])),
    ('query', '账单查询', ledger_help_text('账单查询', [
        ('查询账目', '账单'),
        ('撤销流水（回复原记账消息）', '撤销'),
        ('清空账单（需管理权限）', '清空'),
        ('查询标识', '/id'),
        ('清账存档', '功能开关 → 删除账单完整账单存档'),
    ])),
    ('rates', '汇率费率', ledger_help_text('汇率费率', [
        ('固定汇率', '设置汇率7.3'),
        ('入款费率', '设置费率3'),
        ('个人汇率', '设置汇率 @aaaa 7.3'),
        ('个人费率', '设置费率 @aaaa 3'),
        ('恢复默认', '设置汇率 @aaaa 默认 / 设置费率 @aaaa 默认'),
        ('查看费率', '查看费率 / 查看费率 @aaaa'),
        ('实时汇率', '设置实时汇率'),
        ('查询币价', '币价 / bj / z0'),
        ('汇率开关', '功能开关 → 查询欧易汇率'),
        ('单笔汇率', '+9000/9 备注'),
    ])),
    ('entries', '账单记录', ledger_help_text('账单记录', [
        ('记录入款', '+1000'),
        ('单笔汇率', '+1000/7.3'),
        ('单笔费率', '+1000*0.12'),
        ('返佣入款', '+1000*-5'),
        ('U 币入款', '+1000u'),
        ('U 币换算', '+1000u/7.3'),
        ('回复入款（回复成员消息）', '+1000'),
        ('备注入款', '+1000 备注'),
        ('入款修正', '-1000'),
        ('记账下发', '下发100 / 下发100u / /下发1000'),
        ('指定下发', '张三下发1000'),
        ('回复下发（回复成员消息）', '下发1000'),
        ('备注下发', '下发1000 备注'),
        ('下发修正', '下发-1000'),
        ('纯U分红', '分红100 / 分红-100'),
        ('修改原账（回复原记账消息）', '+金额 / 分红金额'),
        ('修改确认', '功能开关 → 修改账单二次确认'),
        ('模式设置', '功能开关 → 纯U／分红模式（记账前设置）'),
        ('入款币种', '群组 → 默认入款币种'),
    ])),
    ('examples', '配置指南', ledger_help_text('配置指南', [
        ('激活绑定（私聊）', '/admin 激活码'),
        ('进入面板', '私聊 → 配置中心（仅拥有者）'),
        ('群组配置', '配置中心 → 群组'),
        ('人员管理', '概览 → 内部人员'),
        ('记账授权', '群组 → 群操作人'),
        ('功能开关', '配置中心 → 功能开关'),
        ('进群欢迎', '基础配置 → 进群欢迎'),
        ('欢迎图片', '基础配置 → 管理欢迎图片'),
        ('退群提醒', '基础配置 → 退群提醒'),
        ('通知设置', '功能开关 → 通知类'),
        ('全局地址', '基础配置 → 下发地址'),
        ('保存设置', '保存配置'),
    ])),
    ('tools', '辅助功能', ledger_help_text('辅助功能', [
        ('通知全员', '通知所有人 内容'),
        ('消息清理（私聊选择群组）', '/del'),
        ('算式计算', '1000/9'),
        ('贵金属价', 'G'),
        ('号码归属', '直接发送手机号／身份证号／银行卡号'),
        ('查U监听', '私聊发送 TRC20 地址'),
        ('小程序查询', '配置中心 → 地址查询与密钥'),
        ('地址核对', '群内发送 TRC20 地址'),
        ('地址管理', '私聊 → 地址簿'),
        ('设置欢迎（私聊）', '设置欢迎语'),
        ('成员名称', '{name}'),
        ('欢迎选项', '默认 / 关闭'),
        ('新增地址', '设置下发地址'),
        ('查看地址', '下发地址'),
        ('删除地址', '删除下发地址'),
        ('取消操作', '取消'),
        ('号码开关', '功能开关 → 外部数字查询'),
        ('地址核验', '功能开关 → USDT 防篡改验证'),
        ('管理确认', '功能开关 → 允许群管理员确认'),
    ])),
    ('manage', '管理权限', ledger_help_text('管理权限', [
        ('配置管理（仅拥有者）', '配置管理'),
        ('激活绑定（私聊）', '/admin 激活码'),
        ('基础配置', '概览 → 基础配置'),
        ('内部人员', '概览 → 内部人员（仅拥有者授权）'),
        ('群组配置', '配置中心 → 群组'),
        ('群组授权', '添加操作人 / 删除操作人'),
        ('群发广播（私聊）', '广播'),
        ('人员统计（拥有者私聊）', '/统计'),
        ('定时广告', '概览 → 定时广告'),
        ('自动回复', '概览 → 自动回复'),
        ('规则管理', '编辑／删除／启用（需管理或广播权限）'),
    ])),
]


LEDGER_HELP_ORDER = ('permissions', 'display', 'params', 'query', 'rates', 'entries',
                     'examples', 'tools', 'manage')
LEDGER_PRIVATE_SHORTCUTS = {'📊 我的账目': '/我', '我的账目': '/我',
                            '群发广播': '广播', '分组统计': '/统计', '消息清理': '/del'}


def help_view(r, uid, key='home'):
    ledger = r.bot.get('type') == 'ledger'
    if ledger:
        key = {'welcome': 'tools', 'addresses': 'tools', 'config': 'examples', 'rules': 'manage'}.get(key, key)
        if key == 'home':
            key = 'permissions'
    sections = help_sections(r, uid)
    if ledger:
        sections = sorted(sections, key=lambda section: LEDGER_HELP_ORDER.index(section[0]))
    if key != 'home':
        section = next((s for s in sections if s[0] == key), None)
        if not section:
            return None
        text = section[2]
        if ledger and key == 'permissions':
            heading = '▤ 群组命令</b>' if uid < 0 else '▤ 使用说明</b>'
            text = text.replace('▤ 操作权限说明</b>', heading, 1)
    else:
        text = ('<blockquote><b>📖 群组命令</b></blockquote>\n'
                '请选择命令模块，进入后可复制命令发到群里。\n'
                '后台配置：请私聊机器人打开「使用说明」。\n'
                '群里可发送：帮助 或 群组命令。') if uid < 0 else (
                '<blockquote><b>📖 使用说明</b></blockquote>\n'
                '请选择命令模块，点击命令可复制后发送到群里。\n'
                '后台配置：点击底部「打开配置管理」。')
    native = ledger and native_ledger_icons(r.api, r.bot)
    buttons = []
    for name, title, _ in sections:
        selected = ledger and name == key
        label = title if ledger else '🏷 ' + title
        button = ledger_button(label, 'tag_selected' if selected else 'tag', native,
                               callback_data='customer:help:' + name)
        if selected:
            button['style'] = 'primary'
        buttons.append(button)
    if ledger:
        rows = [buttons[i:i+3] for i in range(0, len(buttons), 3)]
        if uid > 0 and supported(r) and r.is_owner(uid):
            rows.append([ledger_button('打开配置管理', 'config', native, web_app={'url': app_url(r)})])
        return text, {'inline_keyboard': rows}
    rows = [[{'text': '返回目录', 'callback_data': 'customer:help:home'}]] if key != 'home' else []
    rows += [buttons[i:i+3] for i in range(0, len(buttons), 3)]
    rows.append([{'text': '返回目录', 'callback_data': 'customer:help:home'}] if uid < 0 else
                [{'text': '打开配置管理', 'web_app': {'url': app_url(r)}}])
    return text, {'inline_keyboard': rows}


def help_menu(r, uid):
    text, kb = help_view(r, uid)
    send_ledger_ui(r, uid, text, parse_mode='HTML', reply_markup=kb)


def service_hub(r):
    return r.bot.get('self_service_hub') or os.environ.get('PANEL_LEDGER_HUB', '')


def service_link(r, uid, text):
    hub = service_hub(r)
    if not hub:
        return False
    if text == '自助续费':
        if r.expired() and r.is_owner(uid) and os.environ.get('PANEL_LEDGER_SERVICE_PORT'):
            send_ledger_ui(r, uid, '已到期，请点击下方「自助续费」。', reply_markup=keyboard(r, uid))
        else:
            r.send(uid, '当前无法自助续费，请联系运营。')
        return True
    elif text == '联系运营':
        buttons = [{'text': '联系运营', 'url': f'https://t.me/{hub}?start=support'}]
        r.send(uid, '联系运营处理使用或付款问题。', reply_markup={'inline_keyboard': [buttons]})
    else:
        send_ledger_ui(r, uid, '克隆服务暂时无法连接，请稍后重试。', reply_markup=keyboard(r, uid))
    return True


def handle(r, update):
    ledger = r.bot.get('type') == 'ledger'
    if not supported(r) and not ledger:
        return False
    cq = update.get('callback_query')
    if cq and (str(cq.get('data', '')).startswith('customer:help:') or
               (cq.get('data') == 'ledger:help' and r.bot.get('type') == 'ledger')):
        uid = (cq.get('from') or {}).get('id')
        chat = (cq.get('message') or {}).get('chat') or {}
        group = (r.bot.get('type') == 'ledger' and chat.get('type') in ('group', 'supergroup')
                 and int(chat.get('id') or 0) < 0)
        if not group and (chat.get('type') != 'private' or chat.get('id') != uid):
            return False
        key = 'home' if cq['data'] == 'ledger:help' else cq['data'].rsplit(':', 1)[1]
        # Keep the six indexed buttons in older messages usable.
        if key.isdigit():
            legacy = ['entries', 'params', 'permissions', 'tools', 'welcome', 'tools']
            i = int(key)
            if r.bot['type'] == 'ledger':
                key = legacy[i] if i < len(legacy) else ''
            else:
                key = 'shop' if i == 0 else ''
        view = help_view(r, chat['id'], key)
        if not view:
            r.api.call('answerCallbackQuery', callback_query_id=cq['id'], text='该说明已更新，请重新打开使用说明。')
            return True
        from core import TgError
        try:
            call_button_markup(r.api, 'editMessageText', chat_id=chat['id'], message_id=cq['message']['message_id'],
                               text=view[0], parse_mode='HTML', reply_markup=view[1])
        except TgError as exc:
            if 'message is not modified' not in str(exc).lower():
                r.api.call('answerCallbackQuery', callback_query_id=cq['id'],
                           text='暂时无法更新，请重新打开使用说明。', show_alert=True)
                return True
        r.api.call('answerCallbackQuery', callback_query_id=cq['id'])
        return True
    msg = update.get('message') or {}
    chat = msg.get('chat') or {}
    uid = (msg.get('from') or {}).get('id')
    text = (msg.get('text') or '').strip()
    if ledger:
        text = ledger_command(text)
    if (msg.get('from') or {}).get('is_bot') or not uid:
        return False
    if ledger and chat.get('type') == 'private' and chat.get('id') == uid:
        if text in (*CLONE_COMMANDS, '自助续费', '联系运营') and service_link(r, uid, text):
            return True
        if r.expired() and r.is_owner(uid) and text in ('/start', '/help'):
            return service_link(r, uid, '自助续费')
    if r.expired():
        return False
    if chat.get('type') in ('group', 'supergroup'):
        if r.bot.get('type') == 'ledger' and text in ('帮助', '群组命令', '使用说明', '菜单', '/help', '/使用说明'):
            help_menu(r, chat['id'])
            return True
        return False
    if chat.get('type') != 'private':
        return False
    if ledger and chat.get('id') == uid and text == JOIN_GROUP:
        username = r.bot.get('username')
        if not username:
            r.send(uid, '暂时无法生成进群链接。')
            return True
        link = f'https://t.me/{username}?startgroup&admin={GROUP_INVITE_RIGHTS}'
        icon = '👥'
        if native_ledger_icons(r.api, r.bot):
            icon = f'<tg-emoji emoji-id="{LEDGER_NATIVE_ICON_IDS["join_group"]}">{icon}</tg-emoji>'
        button = {'text': '加入群组开始记账', 'url': link}
        send_ledger_ui(r, uid, f'{icon} 请选择要记账的群组', parse_mode='HTML',
                       reply_markup={'inline_keyboard': [[button]]})
        return True
    if text in (CONFIG_BUTTON, '配置管理'):
        if supported(r):
            open_config(r, uid)
        else:
            r.send(uid, '配置中心暂未启用。' if r.is_owner(uid) else OWNER_ONLY)
        return True
    if text in (HELP_BUTTON, '使用说明'):
        help_menu(r, uid)
        return True
    if r.bot.get('type') == 'ledger' and text in ('帮助', '菜单', '群组命令', '/使用说明', 'help'):
        help_menu(r, uid)
        return True
    if r.bot.get('type') == 'ledger' and text in ('/start', '/help'):
        configure_menu(r, uid)
        view, kb = help_view(r, uid)
        if text == '/start':
            kb = keyboard(r, uid)
        send_ledger_ui(r, uid, view, parse_mode='HTML', reply_markup=kb)
        return True
    if ledger and text in LEDGER_PRIVATE_SHORTCUTS:
        msg = dict(msg, text=LEDGER_PRIVATE_SHORTCUTS[text])
        r.on_owner(msg) if uid in r.admins() else r.on_guest(msg)
        return True
    if r.bot.get('type') == 'ledger' and text in ('📡 地址簿', '地址簿', '监听 / 查U'):
        content, kb = r.tronw.book_view(uid)
        r.send_html(uid, content, kb=kb)
        if text == '监听 / 查U':
            r.send(uid, '发送 TRON 地址即可查 U，也可以在地址簿中管理监听。')
        return True
    return False
