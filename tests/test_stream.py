"""离线测试；仅使用合成的公开行情，不访问账户。"""
import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))


def test_reconnect_redetects_local_proxy_without_overriding_config(monkeypatch):
    from rwa_trader import stream
    states = iter([False, True])
    monkeypatch.setattr(stream.venues, '_local_proxy_open', lambda: next(states))
    feed = stream.Feed({'venues': ['gate'], 'universe': ['MU']})
    assert feed._connection_proxy() is None
    assert feed._connection_proxy() == 'http://127.0.0.1:7897'
    feed.proxy = 'http://localhost:9000'
    assert feed._connection_proxy() == feed.proxy


def test_binance_does_not_publish_rest_seed():
    from rwa_trader import stream
    feed = stream.Feed({'venues': ['binance'], 'universe': ['SOXL']})
    exchange = AsyncMock()
    exchange.watch_order_book.side_effect = [dict(bids=[[1, 1]], asks=[[2, 1]]), TimeoutError()]
    with pytest.raises(TimeoutError):
        asyncio.run(feed._watch('binance', exchange, 'SOXL/USDT:USDT', 'SOXL', 1, 0))
    assert not feed.snapshot()['books']


def test_rest_intervals_and_no_ws_without_books():
    from rwa_trader import stream
    feed = stream.Feed({'venues': ['binance', 'gate', 'bybit', 'bitget'], 'universe': ['ZHIPU']})
    exchange = AsyncMock()
    tick = dict(symbol='ZHIPUUSDT', contract='ZHIPU_USDT', fundingRate='0.0002',
                funding_rate='0.0002', lastFundingRate='0.0002', fundingIntervalHours=4)
    exchange.fapiPublicGetFundingInfo.return_value = [tick]
    exchange.fapiPublicGetPremiumIndex.return_value = [tick]
    exchange.fapiPublicGetTicker24hr.return_value = [tick]
    exchange.publicGetV5MarketTickers.return_value = {'result': {'list': [tick]}}
    exchange.publicFuturesGetSettleTickers.return_value = [tick]
    exchange.publicMixGetV2MixMarketTickers.return_value = {'data': [tick]}
    for venue in feed.venues:
        raw = tick['contract' if venue == 'gate' else 'symbol']
        meta = dict(fundingInterval=240, funding_interval=14400, fundInterval='4')
        markets = {'ZHIPU/USDT:USDT': ('ZHIPU', raw, {'info': meta})}
        asyncio.run(feed._rest(venue, exchange, markets))
        assert not feed.snapshot()['status'][venue]['ws']
        feed._book((venue, 'ZHIPU'), {'bids': [[60, 2]], 'asks': [[61, 3]]}, 1)
    rows = feed.snapshot()['rows']
    assert len(rows) == 4
    assert all(r['rate'] == .0002 and r['settlements_per_day'] == 6 for r in rows)


def test_snapshot_detached_base_units_and_independent_expiry(monkeypatch):
    from rwa_trader import stream
    now = [1000.0]
    monkeypatch.setattr(stream, 'monotonic', lambda: now[0])
    feed = stream.Feed({'venues': ['gate'], 'universe': ['AMD']})
    key = ('gate', 'AMD')
    book = {'bids': [[99, 200, 4]], 'asks': [[101, 300]]}
    feed._book(key, book, .01)
    assert not feed.snapshot()['rows']
    feed._rate(key, 'AMD_USDT', '0', 4, 123, 'rest')
    snapshot = feed.snapshot()
    assert snapshot['status']['gate']['ws']
    assert snapshot['books'][key]['bids'] == [[99., 2.]]
    assert snapshot['books'][key]['asks'] == [[101., 3.]]
    row, = snapshot['rows']
    assert row['ok'] and row['rate'] == 0 and row['mark'] == 100
    assert row['settlements_per_day'] == 6 and row['age_s'] == 0
    assert row['rate_source'] == 'rest' and row['price_source'] == 'ws_mid'
    snapshot['books'][key]['bids'][0][0] = 1
    assert feed.snapshot()['books'][key]['bids'][0][0] == 99
    now[0] += stream.BOOK_TTL + 1
    assert not feed.snapshot()['books'] and not feed.snapshot()['rows']
    assert not feed.snapshot()['status']['gate']['ws']
    now[0] += stream.RATE_TTL
    feed._book(key, book, .01)
    assert feed.snapshot()['books'] and not feed.snapshot()['rows']


def test_lighter_hourly_percent_and_hip3():
    from rwa_trader import stream
    feed = stream.Feed({'venues': ['lighter', 'hyperliquid'], 'universe': ['SOXL', 'ZHIPU']})
    m = dict(baseName='xyz:ZHIPU', base='XYZ-ZHIPU', symbol='XYZ-ZHIPU/USDC:USDC', swap=True)
    assert feed._markets('hyperliquid', [m]) == {m['symbol']: ('ZHIPU', 'xyz:ZHIPU', m)}
    feed._book(('lighter', 'SOXL'), {'bids': [[44, 2]], 'asks': [[45, 3]]}, 1)
    feed._lighter('SOXL', {'current_funding_rate': '-0.0028', 'funding_rate': '-0.0097'})
    row, = feed.snapshot()['rows']
    assert row['rate'] == pytest.approx(-.000028)
    assert row['settlements_per_day'] == 24 and row['rate_source'] == 'ws'


def test_hyperliquid_fresh_mid_does_not_refresh_expired_depth(monkeypatch):
    from rwa_trader import realtime, stream
    now = [1000.0]
    monkeypatch.setattr(stream, 'monotonic', lambda: now[0])
    feed = stream.Feed({'venues': ['hyperliquid'], 'universe': ['ZHIPU']})
    feed._targets['hyperliquid'] = 1
    key = ('hyperliquid', 'ZHIPU')
    feed._book(key, {'bids': [[60, 2]], 'asks': [[61, 3]]}, 1)
    now[0] += 16
    ex = AsyncMock()
    ex.watch_ticker.side_effect = [dict(info=dict(midPx='61.5', funding='.00012', dayNtlVlm='42')), TimeoutError()]
    with pytest.raises(TimeoutError):
        asyncio.run(feed._funding('hyperliquid', ex, {'XYZ-ZHIPU/USDC:USDC': ('ZHIPU', 'xyz:ZHIPU', {})}))
    snap = feed.snapshot()
    row, = snap['rows']
    assert row['mark'] == 61.5 and row['rate'] == .00012 and row['rate_source'] == 'ws'
    assert row['settlements_per_day'] == 24 and row['book_age_s'] is None
    assert not snap['books'] and not realtime.ready(snap)
    now[0] += 16
    assert not feed.snapshot()['rows']


def test_close_idempotent_and_secret_free_errors():
    from rwa_trader import stream
    feed = stream.Feed({'venues': [], 'universe': [], 'proxy': 'http://example.invalid'})
    feed.start()
    feed.start()
    assert feed._thread and feed._thread.daemon
    feed.close()
    feed.close()
    assert not feed._thread.is_alive()
    snap = feed.snapshot()
    assert snap.pop('captured') <= stream.monotonic()
    assert snap == {'rows': [], 'books': {}, 'status': {}}
    feed = stream.Feed({'venues': ['gate'], 'universe': ['AMD']})
    feed._error('gate', 'books', ValueError('confidential'))
    assert feed.snapshot()['status']['gate']['error'] == 'books: ValueError'
