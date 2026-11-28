from __future__ import annotations

import threading
import time
from decimal import Decimal, InvalidOperation
from html import escape

import httpx

OKX_C2C_USDT_CNY_URL = (
    "https://www.okx.com/v3/c2c/tradingOrders/books"
    "?quoteCurrency=cny&baseCurrency=usdt&side=sell&paymentMethod=all&userType=all&showTrade=false"
)
OKX_HTTP_HEADERS = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}

# ★ 抓价是**联网**，而调用它的地方是「收消息的主线程」——
#   卡住一秒，群里所有人的消息就晚一秒。所以：
#     · 超时短（8 秒）：宁可报失败，也不能把记账拖住
#     · 结果缓存 30 秒：连发几次「bj」不该打三次网络
FETCH_TIMEOUT = 8.0
CACHE_TTL = 30.0
CHOICE_TTL = 120.0
QUOTE_LIMIT = 10
PAYMENT_METHODS = {'all': '所有', 'bank': '银行卡', 'aliPay': '支付宝', 'wxPay': '微信'}
OKX_QUOTE_ICON = '<tg-emoji emoji-id="5361822088401265282">🪙</tg-emoji> '
SELECTED_METHOD_ICON = '5776375003280838798'

_cache_lock = threading.Lock()
_quote_cache = {}


def parse_quotes(payload, method):
    if payload.get('code') not in (0, '0'):
        raise ValueError('欧易报价暂不可用')
    orders = (payload.get('data') or {}).get('sell')
    if not isinstance(orders, list):
        raise ValueError('欧易报价返回异常')
    rows = []
    for order in orders:
        if method != 'all' and method not in (order.get('paymentMethods') or []):
            continue
        try:
            value = Decimal(str(order.get('price')))
        except InvalidOperation:
            continue
        if not value.is_finite() or value <= 0:
            continue
        name = ' '.join(str(order.get('nickName') or '').split())[:40] or '商家未署名'
        rows.append((value, name))
    return sorted(rows, key=lambda row: row[0])[:QUOTE_LIMIT]


def fetch_quotes(method='all', timeout=FETCH_TIMEOUT):
    if method not in PAYMENT_METHODS:
        raise ValueError('付款方式无效')
    with _cache_lock:
        cached = _quote_cache.get(method)
        if cached and time.monotonic() - cached[0] < CACHE_TTL:
            return cached[1]
    with httpx.Client(timeout=timeout, headers=OKX_HTTP_HEADERS) as client:
        url = OKX_C2C_USDT_CNY_URL.replace('paymentMethod=all', 'paymentMethod=' + method)
        response = client.get(url)
        response.raise_for_status()
        rows = parse_quotes(response.json(), method)
    with _cache_lock:
        _quote_cache[method] = (time.monotonic(), rows)
    return rows


def quote_view(rows, method, choose=False, selected=None):
    label = '所有商家' if method == 'all' else PAYMENT_METHODS[method]
    title = f'<b>欧易 → {label}卖价 Top10</b>'
    lines = []
    for i, (value, name) in enumerate(rows, 1):
        amount = format(value, 'f')
        if '.' not in amount:
            amount += '.00'
        elif len(amount.rsplit('.', 1)[1]) == 1:
            amount += '0'
        quote = f'{i:02d})  {amount}  {name}'
        mark = ' ←' if i == selected else ''
        lines.append(f'<code>{escape(quote)}</code>{mark}')
    body = '\n'.join(lines) if lines else '暂无卖单。'
    hint = '\n\n请选择第几档。' if choose and rows else ''
    return f'{title}\n\n{body}{hint}'


def quote_keyboard(method, native=False, *, nonce=None, count=0):
    buttons = []
    for key, label in PAYMENT_METHODS.items():
        action = f'ledger:rate:{nonce}:{key}' if nonce else 'ledger:quote:' + key
        button = dict(text=label, callback_data=action)
        if key == method:
            button['style'] = 'success'
            if native:
                button['icon_custom_emoji_id'] = SELECTED_METHOD_ICON
        buttons.append(button)
    rows = [buttons]
    if nonce:
        ranks = [dict(text=f'第{i}档', callback_data=f'ledger:rate:{nonce}:{i}') for i in range(1, count + 1)]
        rows.extend(ranks[i:i + 5] for i in range(0, count, 5))
    return {'inline_keyboard': rows}


def is_price_command(text: str) -> bool:
    normalized = text.strip()
    lowered = normalized.lower()
    return normalized == "币价" or lowered in {"bj", "z0"}


def is_realtime_rate_command(text: str) -> bool:
    return text.strip() == "设置实时汇率"
