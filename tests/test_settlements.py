"""只用内存账本和合成事件，不访问交易所。"""
from datetime import datetime
from urllib.parse import parse_qs, urlparse
import json
import sqlite3
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from rwa_trader.store import Store

H = 3_600_000
PREV = '2030-01-01'
DAY = '2030-01-03'
START = '2030-01-02T00:00:00+08:00'  # UTC 16:00，左边界
END = DAY + 'T00:00:00+00:00'
T = int(datetime.fromisoformat(START).timestamp()) * 1000
ROWS = [dict(venue='bybit', underlying='ABC', symbol='ABCUSDT', settlements_per_day=6, rate=.01),
        dict(venue='bitget', underlying='ABC', symbol='ABCSTOCKUSDT', settlements_per_day=3, rate=.01)]


@pytest.fixture
def account():
    st = Store(':memory:')
    st.x("INSERT INTO runs VALUES(?,?,'ok','')", (PREV, START))
    st.x("INSERT INTO nav VALUES(?,100000,100000,0,0,'')", (PREV,))
    st.x("INSERT INTO runs VALUES('2030-01-02','2030-01-02T07:12:05Z','failed','')")
    for r in ROWS:
        st.x('INSERT INTO market VALUES(?,?,?,?,?,?,100,0)',
             (PREV, r['venue'], 'ABC', r['symbol'], r['rate'], r['settlements_per_day']))
    st.x("INSERT INTO positions(underlying,long_venue,short_venue,notional,entry_day) "
         "VALUES('ABC','bybit','bitget',10000,?)", (PREV,))
    yield st
    st.close()


def events(venue, symbol, start_ms, end_ms) -> list[dict]:
    assert (start_ms, end_ms) == (T, T + 32*H)
    if venue == 'bybit':
        assert symbol == 'ABCUSDT'
        return [dict(symbol=symbol, fundingRateTimestamp=str(T+i*H), fundingRate='-0.0001')
                for i in range(0, 37, 4)]
    assert venue == 'bitget' and symbol == 'ABCSTOCKUSDT'
    return [dict(symbol=symbol, fundingTime=str(T+i*H), fundingRate='0.0002')
            for i in (40, 32, 24, 16, 8, 0)]


def test_engine_live_preflight_retry_and_idempotence(account, monkeypatch):
    from rwa_trader import engine, strategies, settlements, realtime

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(END)

    monkeypatch.setattr(engine, 'datetime', Clock)
    monkeypatch.setattr(realtime, 'settlement_snapshot', lambda snap: snap)
    monkeypatch.setattr(realtime, 'ready', lambda snap: True)
    cfg = strategies.strategy_cfg(engine.load_config(), 'ma_netcarry')
    cfg.update(venues=['bybit', 'bitget'], optimize={'enabled': False})
    account.x('UPDATE positions SET entry_long_mark=100,entry_short_mark=100')
    snap = dict(rows=[dict(r, mark=100., volume_usd_24h=1e7) for r in ROWS],
                books={}, status=dict.fromkeys(cfg['venues']))
    monkeypatch.setattr(settlements, 'fetch_history', lambda *a, **kw: [])
    assert engine.run_day(cfg, account, DAY, snapshot=snap)['status'] == 'failed'
    assert account.open_positions()[0]['funding_accrued'] == 0
    for table in ('market', 'nav', 'funding_ledger', 'fills', 'candidates'):
        assert not account.q(f'SELECT * FROM {table} WHERE day=?', (DAY,))
    monkeypatch.setattr(settlements, 'fetch_history', lambda *a, **kw: events(*a))
    result = engine.run_day(cfg, account, DAY, snapshot=snap)
    assert result['status'] == 'ok' and result['cash'] == 100016
    assert engine.run_day(cfg, account, DAY, snapshot=snap)['status'] == 'skipped'
    item, = account.q('SELECT * FROM funding_ledger')
    assert item['amount'] == 16 and len(json.loads(item['events_json'])) == 8
    assert account.open_positions()[0]['funding_accrued'] == 16


def test_history_wait_expires_snapshot_before_posting(account, monkeypatch):
    from rwa_trader import engine, strategies, settlements, realtime

    clock = [100.0]
    monkeypatch.setattr(realtime.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(settlements, '_window', lambda *args: (PREV, T, T+32*H))

    def slow_history(*args, **kwargs):
        clock[0] += 8
        return events(*args)

    monkeypatch.setattr(settlements, 'fetch_history', slow_history)
    cfg = strategies.strategy_cfg(engine.load_config(), 'ma_netcarry')
    cfg.update(venues=['bybit', 'bitget'], optimize={'enabled': False})
    account.x('UPDATE positions SET entry_long_mark=100,entry_short_mark=100')
    snap = dict(captured=clock[0], rows=[dict(r, mark=100., volume_usd_24h=1e7,
                age_s=0, rate_age_s=0) for r in ROWS],
                books={(v, 'ABC'): dict(age_s=0, bids=[], asks=[]) for v in cfg['venues']},
                status={v: dict(targets=1, ws=True) for v in cfg['venues']})
    result = engine.run_day(cfg, account, DAY, snapshot=snap)
    assert result['status'] == 'failed' and clock[0] == 116
    assert result['retry_market'] is True
    assert not account.q('SELECT * FROM funding_ledger')
    assert not account.q('SELECT * FROM market WHERE day=?', (DAY,))
    assert account.nav_series(1)[0]['day'] == PREV


@pytest.mark.parametrize('reverse,expected', [(False, 16), (True, -16)])
def test_prepare_both_directions_from_last_success(account, reverse, expected):
    from rwa_trader import settlements
    if reverse:
        account.x('UPDATE positions SET long_venue=short_venue, short_venue=long_venue')
    before = account.db.total_changes
    plan = settlements.prepare_funding(account, DAY, END, ROWS, live=True, fetch=events)
    assert account.db.total_changes == before
    item = plan[1]
    assert (item.amount, item.source) == (expected, 'public_funding_history')
    assert (item.start_ms, item.end_ms) == (T, T + 32*H)
    assert len(item.events) == 8
    assert item.events[-1]['utc'] == END
    assert item.events[-1]['net_usd'] == (-3 if reverse else 3)
    assert item.events[0]['short_rate' if reverse else 'long_rate'] != ''


@pytest.mark.parametrize('bad', ['missing', 'duplicate', 'symbol', 'rate', 'time', 'timeout', 'format'])
def test_failed_second_leg_returns_no_plan_and_writes_nothing(account, bad):
    from rwa_trader import settlements
    account.x("INSERT INTO positions(underlying,long_venue,short_venue,notional,entry_day) "
              "VALUES('ABC','bybit','gate',10000,?)", (PREV,))
    rows = ROWS + [dict(ROWS[0], venue='gate')]
    before = account.db.total_changes

    def wrong(v, *args):
        result = events(v, *args)
        if v == 'bitget':
            if bad == 'timeout':
                raise TimeoutError('do_not_log_proxy')
            if bad == 'format':
                return None
            if bad == 'missing':
                result.pop(1)
            if bad == 'duplicate':
                result.append(result[1])
            if bad == 'symbol':
                result[1]['symbol'] = 'OTHERUSDT'
            if bad == 'rate':
                result[1]['fundingRate'] = 'NaN'
            if bad == 'time':
                result[1]['fundingTime'] = T + 32*H + .5
        return result

    with pytest.raises(settlements.FundingDeferred, match='暂缓') as err:
        settlements.prepare_funding(account, DAY, END, rows, live=True, fetch=wrong)
    assert 'do_not_log_proxy' not in str(err.value)
    assert before == account.db.total_changes


@pytest.mark.parametrize('sql', ["DELETE FROM runs WHERE status='ok'",
                                 "UPDATE runs SET started_at='2030-01-01T16:00:00'",
                                 "UPDATE runs SET started_at='2030-01-03T00:00:00Z'",
                                 'UPDATE market SET settlements_per_day=2',
                                 "UPDATE market SET symbol='WRONG'",
                                 "UPDATE market SET mark=0"])
def test_unverifiable_window_or_contract_deferred_before_fetch(account, sql):
    from rwa_trader import settlements
    account.x(sql)
    with pytest.raises(settlements.FundingDeferred, match='暂缓'):
        settlements.prepare_funding(account, DAY, END, ROWS, live=True,
                                    fetch=lambda *args: pytest.fail('must not fetch'))


@pytest.mark.parametrize('live', [False, True])
def test_fixture_and_uncovered_pair_estimates_are_explicit_and_offline(account, live):
    from rwa_trader import settlements
    rows = [dict(r) for r in ROWS]
    if live:
        account.x("UPDATE positions SET short_venue='gate'")
        rows[1]['venue'] = 'gate'
    account.x('DELETE FROM runs')
    plan = settlements.prepare_funding(account, DAY, END, rows, live=live,
                                       fetch=lambda *a: pytest.fail('unexpected history I/O'))
    assert plan[1].amount == pytest.approx(-300)
    assert plan[1].source == 'snapshot_estimate' and not plan[1].events
    assert plan[1].start_ms is None and plan[1].end_ms is None


def test_submillisecond_left_edge_does_not_round_up(account):
    from rwa_trader import settlements
    started = '2030-01-01T23:59:59.999999+00:00'
    account.x('UPDATE runs SET started_at=? WHERE day=?', (started, PREV))

    def fetch(v, symbol, start, end):
        assert start == end - 1
        return [events(v, symbol, T, T+32*H)[2 if v == 'bybit' else 4]]

    plan = settlements.prepare_funding(account, '2030-01-02', '2030-01-02T00:00:00Z', ROWS,
                                       live=True, fetch=fetch)
    assert plan[1].amount == 3


def test_public_history_wire_format(account, monkeypatch):
    from rwa_trader import settlements, venues

    def get(url, *, proxy, timeout):
        assert proxy == 'test-proxy' and 0 < timeout < 15
        parsed = urlparse(url)
        q = parse_qs(parsed.query)
        if parsed.hostname == 'api.bybit.com':
            assert parsed.path == '/v5/market/funding/history'
            assert q['category'] == ['linear'] and q['startTime'] == [str(T)]
            assert q['endTime'] == [str(T + 32*H)]
            rows = events('bybit', q['symbol'][0], T, T+32*H)
            return dict(retCode=0, result=dict(category='linear', list=rows))
        assert parsed.hostname == 'api.bitget.com'
        assert parsed.path == '/api/v2/mix/market/history-fund-rate'
        assert q['productType'] == ['USDT-FUTURES'] and q['pageSize'] == ['100']
        return dict(code='00000', data=events('bitget', q['symbol'][0], T, T+32*H))

    monkeypatch.setattr(venues, 'get_json', get)
    plan = settlements.prepare_funding(account, DAY, END, ROWS, live=True, proxy='test-proxy')
    assert plan[1].amount == 16


@pytest.mark.parametrize('venue,reply', [('bybit', dict(retCode=1, result={'list': []})),
                                         ('bybit', dict(retCode=0, result={'category': 'inverse', 'list': []})),
                                         ('bitget', dict(code='40000', data=[])),
                                         ('bitget', dict(code='00000', data={}))])
def test_public_history_rejects_api_errors(monkeypatch, venue, reply):
    from rwa_trader import settlements, venues
    monkeypatch.setattr(venues, 'get_json', lambda *a, **k: reply)
    with pytest.raises(ValueError):
        settlements.fetch_history(venue, 'ABCUSDT', T, T+H)


def test_bitget_pagination_and_stalled_page(monkeypatch):
    from rwa_trader import settlements, venues
    first = [dict(symbol='ABCUSDT', fundingTime=str(T+i*H), fundingRate='0') for i in range(101, 1, -1)]
    second = [dict(first[0], fundingTime=str(T+H))]

    def get(url, **kwargs):
        page = parse_qs(urlparse(url).query)['pageNo']
        assert page in (['1'], ['2'])
        return dict(code='00000', data=first if page == ['1'] else second)

    monkeypatch.setattr(venues, 'get_json', get)
    assert settlements.fetch_history('bitget', 'ABCUSDT', T, T+101*H) == first + second
    second = first
    with pytest.raises(ValueError):
        settlements.fetch_history('bitget', 'ABCUSDT', T, T+101*H)


def test_ledger_is_part_of_callers_transaction(account):
    from rwa_trader import settlements
    plan = settlements.prepare_funding(account, DAY, END, ROWS, live=True, fetch=events)
    with pytest.raises(RuntimeError):
        account.record_funding(DAY, plan)
    with pytest.raises(sqlite3.IntegrityError), account.db:
        account.db.execute('BEGIN IMMEDIATE')
        account.record_funding(DAY, plan)
        account.record_funding(DAY, plan)
    assert not account.q('SELECT * FROM funding_ledger')
    with account.db:
        account.db.execute('BEGIN IMMEDIATE')
        account.record_funding(DAY, plan)
    row, = account.q('SELECT * FROM funding_ledger')
    assert (row['day'], row['position_id'], row['amount'], row['source']) == (DAY, 1, 16, 'public_funding_history')
    assert (row['start_ms'], row['end_ms']) == (T, T+32*H)
    assert json.loads(row['events_json'])[-1]['long_rate'] == '-0.0001'


def test_reject_ambiguous_snapshot(account):
    from rwa_trader import settlements
    rows = [dict(ROWS[0], symbol='OTHERUSDT'), *ROWS]
    with pytest.raises(settlements.FundingDeferred, match='暂缓'):
        settlements.prepare_funding(account, DAY, END, rows, live=True, fetch=events)


def test_error_identifies_failing_venue_not_raw_response(account):
    from rwa_trader import settlements

    def fetch(v, *args):
        if v == 'bitget':
            raise TimeoutError('do_not_log_proxy')
        return events(v, *args)

    with pytest.raises(settlements.FundingDeferred, match='bitget:ABCSTOCKUSDT.*TimeoutError'):
        settlements.prepare_funding(account, DAY, END, ROWS, live=True, fetch=fetch)


def test_bybit_paginates_backwards_without_overlap(monkeypatch):
    from rwa_trader import settlements, venues
    first = [dict(symbol='ABCUSDT', fundingRateTimestamp=str(T+i*H), fundingRate='0')
             for i in range(201, 1, -1)]
    last = [dict(first[0], fundingRateTimestamp=str(T+H))]
    ends = iter([T+201*H, T+2*H-1])

    def get(url, **kwargs):
        q = parse_qs(urlparse(url).query)
        end = next(ends)
        assert q['endTime'] == [str(end)] and q['startTime'] == [str(T)]
        return dict(retCode=0, result=dict(category='linear', list=first if end > T+2*H else last))

    monkeypatch.setattr(venues, 'get_json', get)
    assert settlements.fetch_history('bybit', 'ABCUSDT', T, T+201*H) == first + last
