"""纸面固定名义资金费。共享离线 bridge；公开费率不是账户收付凭证。"""
from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from functools import partial
from urllib.parse import urlencode

from . import venues

TIME_FIELD = {'bybit': 'fundingRateTimestamp', 'bitget': 'fundingTime'}
HOUR = 3_600_000


class FundingDeferred(ValueError):
    """本次日结应只记录失败原因，不写交易、净值或资金费。"""


def _timestamp(value):
    if type(value) is int or (isinstance(value, str) and value.isascii() and value.isdigit()):
        return int(value)
    raise ValueError('结算时间必须为整数毫秒')


def bridge(long_rows, short_rows, long_symbol, short_symbol, start, end, long_ms, short_ms,
           notional, *, long_venue='bybit', short_venue='bitget') -> list[dict]:
    """两腿分别按 UTC 整点周期校验 (start, end]，再按时间并集记账。"""
    if start >= end or min(long_ms, short_ms) <= 0 or not notional.is_finite() or notional <= 0:
        raise ValueError('时间区间、周期或名义不合法')

    def index(rows, symbol, field, step):
        expected = range((start // step + 1) * step, end + 1, step)
        found = {}
        for row in rows:
            time = _timestamp(row[field])
            if not start < time <= end:
                continue
            raw = str(row['fundingRate'])
            if not re.fullmatch(r'[+-]?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?', raw):
                raise ValueError(f'{symbol} 费率格式无效: {time}')
            rate = Decimal(raw)
            if row['symbol'] != symbol or time in found or not rate.is_finite():
                raise ValueError(f'{symbol} 合约不符、重复或费率无效: {time}')
            if time not in expected:
                raise ValueError(f'{symbol} 结算周期不符: {time}')
            found[time] = rate
        if len(found) != len(expected):
            missing = next(t for t in expected if t not in found)
            raise ValueError(f'{symbol} 结算缺失: {missing}')
        return found

    long = index(long_rows, long_symbol, TIME_FIELD[long_venue], long_ms)
    short = index(short_rows, short_symbol, TIME_FIELD[short_venue], short_ms)
    return [dict(utc=datetime.fromtimestamp(t / 1000, timezone.utc).isoformat(),
                 long_rate=long.get(t, ''), short_rate=short.get(t, ''),
                 net_usd=notional * (short.get(t, 0) - long.get(t, 0)))
            for t in sorted(long.keys() | short.keys())]


@dataclass(frozen=True)
class Funding:
    amount: float
    source: str
    start_ms: int | None = None
    end_ms: int | None = None
    events: tuple = ()


def utc_ms(t: datetime) -> int:
    if t.tzinfo is None:
        raise ValueError('日结时间缺少时区')
    return (t - datetime(1970, 1, 1, tzinfo=timezone.utc)) // timedelta(milliseconds=1)


def _window(store, day, started):
    prev = store.q("SELECT day, started_at FROM runs WHERE day < ? AND status='ok' "
                   "ORDER BY day DESC LIMIT 1", (day,))
    nav = store.nav_series(1)
    if not prev or not nav or prev[0]['day'] != nav[0]['day']:
        raise ValueError('前次成功 run 与净值无法核对')
    start, end = (utc_ms(datetime.fromisoformat(t.replace('Z', '+00:00')))
                  for t in (prev[0]['started_at'], started))
    if start >= end:
        raise ValueError('日结时间未递增')
    return prev[0]['day'], start, end


def _period(store, previous_day, row):
    # stream 的原生合约 ID、结算周期必须与前次有价格的快照一致，不能取预热日均值。
    prior = store.q('SELECT symbol, settlements_per_day FROM market WHERE day=? AND venue=? '
                    'AND underlying=? AND mark>0', (previous_day, row['venue'], row['underlying']))
    n = row['settlements_per_day']
    if (len(prior) != 1 or not row['symbol'] or row['symbol'] != prior[0]['symbol']
            or n != prior[0]['settlements_per_day'] or n not in range(1, 25) or 24 % n):
        raise ValueError(f"{row['venue']} 合约或整点周期无法核对")
    return 24 // int(n) * HOUR


def fetch_history(venue, symbol, start_ms, end_ms, *, proxy='') -> list[dict]:
    """只访问公开历史。返回原始行；完整性与 (start, end] 过滤统一交给 bridge。"""
    if venue not in TIME_FIELD or start_ms >= end_ms:
        raise ValueError('不支持的场所或时间范围')
    bybit = venue == 'bybit'
    limit = 200 if bybit else 100
    result = []
    until = end_ms
    oldest = None
    # 有界翻页，避免上游异常时在日结写锁内无限等待。
    for page in range(1, 11):
        if bybit:
            # https://bybit-exchange.github.io/docs/v5/market/history-fund-rate
            url = 'https://api.bybit.com/v5/market/funding/history?'
            params = dict(symbol=symbol, category='linear', startTime=start_ms, endTime=until, limit=limit)
        else:
            # https://www.bitget.com/legacy-docs/classic/contract/market/Get-History-Funding-Rate
            url = 'https://api.bitget.com/api/v2/mix/market/history-fund-rate?'
            params = dict(symbol=symbol, productType='USDT-FUTURES', pageSize=limit, pageNo=page)
        reply = venues.get_json(url + urlencode(params), proxy=proxy, timeout=5)
        if bybit:
            if type(reply.get('retCode')) is not int or reply['retCode'] != 0:
                raise ValueError('Bybit 历史接口失败')
            if reply['result'].get('category') != 'linear':
                raise ValueError('Bybit 历史合约类型不符')
            rows = reply['result']['list']
        else:
            if reply.get('code') != '00000':
                raise ValueError('Bitget 历史接口失败')
            rows = reply['data']
        if not isinstance(rows, list) or len(rows) > limit:
            raise ValueError('历史响应格式异常')
        result.extend(rows)
        if len(rows) < limit:
            return result
        stamp = min(_timestamp(r[TIME_FIELD[venue]]) for r in rows)
        if oldest is not None and stamp >= oldest:
            raise ValueError('历史翻页未前进')
        if stamp <= start_ms + 1:
            return result
        oldest, until = stamp, stamp - 1
    raise ValueError('历史超出分页范围')


def _history_funding(store, p, long, short, window, fetch):
    prev, start, end = window
    if p['entry_day'] > prev:
        raise ValueError('前次成功日结早于开仓')
    long_ms, short_ms = (_period(store, prev, leg) for leg in (long, short))

    def history(leg):
        venue, symbol = leg['venue'], leg['symbol']
        try:
            return fetch(venue, symbol, start, end)
        except Exception as exc:
            # 不向 runs/logs 写入异常中的 URL、代理或响应内容。
            raise ValueError(f'{venue}:{symbol} 历史请求失败: {type(exc).__name__}') from None

    events = bridge(history(long), history(short), long['symbol'], short['symbol'],
                    start, end, long_ms, short_ms, Decimal(str(p['notional'])),
                    long_venue=long['venue'], short_venue=short['venue'])
    return Funding(float(sum(e['net_usd'] for e in events)),
                   'public_funding_history', start, end, tuple(events))


def prepare_funding(store, day, started, rows, *, live, fetch=None, proxy='') -> dict[int, Funding]:
    """只读预检。live 只用于实时快照；离线 rows/fixture 不联网，仍为快照估算。

    fetch(venue, raw_symbol, start_ms, end_ms) 返回该所原始事件列表。
    整个账户预检通过才返回计划，调用者须在同一事务中记账。
    """
    plan = {}
    if fetch is None:
        fetch = partial(fetch_history, proxy=proxy)
    window = None
    lookup = {(r['venue'], r['underlying']): r for r in rows}
    counts = Counter((r['venue'], r['underlying']) for r in rows)
    for p in store.open_positions():
        lv, sv = p['long_venue'], p['short_venue']
        try:
            long, short = (lookup[v, p['underlying']] for v in (lv, sv))
            if not live or {lv, sv} != TIME_FIELD.keys():
                amount = p['notional'] * (short['rate'] * short['settlements_per_day']
                                          - long['rate'] * long['settlements_per_day'])
                item = Funding(amount, 'snapshot_estimate')
            else:
                if any(counts[v, p['underlying']] != 1 for v in (lv, sv)):
                    raise ValueError('持仓合约映射不唯一')
                if window is None:
                    window = _window(store, day, started)
                item = _history_funding(store, p, long, short, window, fetch)
            if not math.isfinite(item.amount):
                raise ValueError('资金费金额无效')
            plan[p['id']] = item
        except (ValueError, KeyError, TypeError, ArithmeticError, AttributeError) as exc:
            raise FundingDeferred(f"暂缓结算 P{p['id']:03d} {lv}/{sv} 资金费: {exc}") from exc
    return plan
