import json
import sys
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from rwa_trader import dashboard, engine, execution, realtime, strategies, stream
from rwa_trader.store import Store
from rwa_trader.dashboard import build_state

DAY = '2026-12-20'
CFG = strategies.strategy_cfg(engine.load_config(), 'ma_netcarry')
ROWS = [dict(venue=v, underlying='MU', symbol='MU', mark=100., rate=r,
             settlements_per_day=3, volume_usd_24h=1e7, age_s=1)
        for v, r in [('binance', 0.), ('lighter', .002)]]
BOOKS = {(v, 'MU'): dict(asks=[[100.01, 50], [100.02, 1000]], bids=[[99.99, 200]], age_s=.5)
         for v in ('binance', 'lighter')}


def test_dashboard_gap_not_counted_as_one_day(tmp_path):
    db = tmp_path/'gap.db'
    st = Store(db)
    try:
        for day, amount in [('2026-12-22', 100000), ('2026-12-25', 100190), ('2026-12-26', 100200)]:
            st.x('INSERT INTO nav VALUES(?,?,?,?,?,?)', (day, amount, amount, 0, 0, ''))
            st.db.commit()
            summary = build_state(db, CFG)['summary']
            assert summary['daily_pnl'] == (10 if day == '2026-12-26' else None)
    finally:
        st.close()


def test_cli_retries_expired_market_after_history_once(tmp_path, monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'scripts'))
    from importlib import import_module
    cli = import_module('run_daily')
    monkeypatch.setattr(cli, 'load_config', lambda _: dict(CFG, venues=['binance', 'lighter']))
    frames = []
    def snapshot(self):
        frames.append(len(frames))
        return dict(captured=realtime.time.monotonic() - (20 if len(frames) == 1 else 0),
                    rows=[dict(r, rate_age_s=1) for r in ROWS], books=BOOKS,
                    status={v: dict(ws=True, targets=1, rows=1, books=1) for v in ['binance', 'lighter']})
    monkeypatch.setattr(stream.Feed, 'start', lambda self: self)
    monkeypatch.setattr(stream.Feed, 'snapshot', snapshot)
    # 只在资金费预检成功、随后盘口过期时重试；初检不合格仍拒绝入账。
    monkeypatch.setattr(cli, 'run_day', lambda *a, **kw: dict(status='failed', retry_market=True)
                        if len(frames) == 1 else engine.run_day(*a, **kw))
    assert cli.main(['--strategy', 'ma_netcarry', '--data-dir', str(tmp_path), '--day', DAY]) == 0
    assert json.loads(capsys.readouterr().out)['status'] == 'ok'
    assert len(frames) == 2


def test_wait_skips_warmup_missing_held_leg(monkeypatch):
    status = {'gate': dict(ws=True, targets=10, rows=9, books=9)}
    partial = dict(status=status, rows=[], books={})
    full = dict(status=status, rows=[dict(venue='gate', underlying='PAXG')], books={('gate','PAXG'): {}})
    frames = iter([partial, full])
    monkeypatch.setattr(realtime.time, 'sleep', lambda _: None)
    assert realtime.wait_ready(SimpleNamespace(snapshot=lambda: next(frames)),
                               required={('gate', 'PAXG')}) is full


def test_cli_fresh_books_per_account_with_one_feed(tmp_path, monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'scripts'))
    from importlib import import_module
    run_daily = import_module('run_daily')
    venues = ['binance', 'lighter']
    monkeypatch.setattr(run_daily, 'load_config', lambda _: dict(CFG, venues=venues))
    calls = []
    def snapshot(self):
        calls.append('snap')
        return dict(captured=realtime.time.monotonic(), books=BOOKS,
                    rows=[dict(r, rate_age_s=1) for r in ROWS],
                    status={v: dict(ws=True, targets=1, rows=1, books=1) for v in venues})
    monkeypatch.setattr(stream.Feed, 'start', lambda self: calls.append('start') or self)
    monkeypatch.setattr(stream.Feed, 'snapshot', snapshot)
    monkeypatch.setattr(stream.Feed, 'close', lambda self: calls.append('close'))
    assert run_daily.main(['--data-dir', str(tmp_path), '--day', DAY]) == 0
    assert calls == ['start'] + ['snap'] * len(strategies.ORDER) + ['close']
    assert all(r['status'] == 'ok' for r in json.loads(capsys.readouterr().out))


@pytest.mark.parametrize('clock', ['age_s', 'rate_age_s', 'depth'])
def test_cli_rechecks_each_venue_after_account_lock(tmp_path, monkeypatch, capsys, clock):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'scripts'))
    import run_daily
    venues = ['binance', 'lighter']
    rows, books = [], {}
    for r in ROWS:
        for i in range(10):
            v, u = r['venue'], f'MU{i}'
            rows.append(dict(r, underlying=u, symbol=u, rate_age_s=1))
            books[v, u] = deepcopy(BOOKS[v, 'MU'])
    # First venue drops to 9/10, then 8/10 (still 90% across both venues).
    for i, ttl_left in enumerate([1, 9]):
        if clock == 'depth':
            books['binance', f'MU{i}']['age_s'] = stream.BOOK_TTL - ttl_left
        else:
            rows[i][clock] = (stream.RATE_TTL if clock == 'rate_age_s' else stream.BOOK_TTL) - ttl_left
    snap = dict(captured=100, rows=rows, books=books,
                status={v: dict(ws=True, targets=10, rows=10, books=10) for v in venues})
    original = deepcopy(snap)
    monkeypatch.setattr(run_daily, 'load_config', lambda _: dict(CFG, venues=venues))
    monkeypatch.setattr(stream.Feed, 'start', lambda self: self)
    monkeypatch.setattr(stream.Feed, 'snapshot', lambda self: snap)
    now, query = [100], Store.q
    monkeypatch.setattr(realtime.time, 'monotonic', lambda: now[0])
    def after_check(st, sql, args=()):
        result = query(st, sql, args)
        if 'SELECT 1 FROM nav' in sql:
            assert st.db.in_transaction
            now[0] += 3
        return result
    monkeypatch.setattr(Store, 'q', after_check)
    rc = run_daily.main(['--data-dir', str(tmp_path), '--day', DAY])
    results = json.loads(capsys.readouterr().out)
    assert [r['status'] for r in results] == ['ok'] * 3 + ['failed'] * (len(strategies.ORDER)-3)
    assert rc == 1 and snap == original
    st = Store(strategies.db_path(strategies.ORDER[-1], tmp_path))
    assert not st.nav_series() and not st.q('select * from market') and not st.q('select * from fills')
    st.close()


def test_manual_run_expires_after_snapshot_and_skips_settled_day(tmp_path, monkeypatch):
    cfg = dict(CFG, venues=['binance'])
    feed = stream.Feed(cfg)
    now = [100]
    monkeypatch.setattr(stream, 'monotonic', lambda: now[0])
    monkeypatch.setattr(realtime.time, 'monotonic', lambda: now[0])
    monkeypatch.setattr(dashboard, 'load_config', lambda _: cfg)
    feed._targets['binance'] = 1
    key = ('binance', 'MU')
    feed._book(key, BOOKS[key], 1)
    feed._rate(key, 'MU', 0, 8, 1e7, 'ws')
    snap = feed.snapshot()
    monitor = SimpleNamespace(feed=SimpleNamespace(snapshot=lambda: snap))
    def run():
        assert dashboard._start_run(tmp_path/'manual.db', None, monitor=monitor)['started']
        assert dashboard._RUN_LOCK.acquire(timeout=5)
        dashboard._RUN_LOCK.release()
        return dashboard._RUN_STATE['result']['status']
    now[0] += 16
    assert run() == 'failed'
    feed._book(key, BOOKS[key], 1)
    snap = feed.snapshot()
    assert run() == 'ok'
    now[0] += 16
    snap = feed.snapshot()
    assert run() == 'skipped'


def test_two_leg_entry_exit(tmp_path):
    st = Store(tmp_path/'x.db')
    assert engine.run_day(CFG, st, DAY, ROWS)['cash'] == 99986
    assert engine.run_day(CFG, st, '2026-12-21', [dict(r, rate=0) for r in ROWS])['cash'] == 99972
    assert len(st.q('select * from fills')) == 4
    st.close()


def test_depth_vwap_and_exact_exit_quantity(tmp_path):
    st = Store(tmp_path/'x.db')
    result = engine.run_day(CFG, st, DAY, ROWS, books=BOOKS)
    pos = st.open_positions()[0]
    assert pos['entry_long_mark'] == pytest.approx(10000 / (50 + (10000-5000.5)/100.02))
    assert pos['entry_short_mark'] == pytest.approx(99.99)
    assert result['cash'] == 99990  # commission only; spread in VWAP
    assert result['unrealized'] < 0
    assert len(st.q('select * from fills where mark is not null')) == 2
    moved = {k: dict(v, bids=[[110, 150]], asks=[[110.01, 150]]) for k,v in BOOKS.items()}
    result = engine.run_day(CFG, st, '2026-12-21', [dict(r, rate=0, mark=110) for r in ROWS], books=moved)
    l, s = 10000/pos['entry_long_mark'], 10000/pos['entry_short_mark']
    assert result['nav'] == pytest.approx(99990+l*110-s*110.01-(l*110+s*110.01)*.0005)
    assert result['nav']-100000 == pytest.approx(st.q('select realized_pnl from positions')[0][0])
    st.close()


@pytest.mark.parametrize('bad', [{}, dict(age_s=90), dict(asks=[]), dict(bids=[[99, .1]]), dict(asks=[[98,200]]), dict(asks=[[108,200]])])
def test_no_or_bad_depth_no_fill(tmp_path, bad):
    st = Store(tmp_path/'x.db')
    books = dict(BOOKS)
    if bad:
        books['lighter', 'MU'] = dict(BOOKS['lighter', 'MU'], **bad)
    else:
        books.clear()
    engine.run_day(CFG, st, DAY, ROWS, books=books)
    assert not st.open_positions() and not st.q('select * from fills')
    st.close()


@pytest.mark.parametrize('extra', [False, True])
def test_reversal_only_sweeps_remaining_levels(tmp_path, extra):
    cfg = dict(CFG, max_hold_days=1)
    reverse = [dict(r, rate=-r['rate']) for r in ROWS]
    books = deepcopy(BOOKS)
    books['binance', 'MU']['bids'] = [[99.99, 100], [99.98, 200]]
    books['lighter', 'MU']['asks'] = [[100.01, 30], [100.02, 120]]
    if extra:
        books['lighter', 'MU']['asks'].append([100.03, 100])
    original = deepcopy(books)
    for sid in ('a', 'b'):
        st = Store(tmp_path/f'{sid}.db')
        engine.run_day(cfg, st, DAY, ROWS)  # Exactly 100 base units per leg.
        result = engine.run_day(cfg, st, '2026-12-21', reverse, books=books)
        assert result['status'] == 'ok' and books == original
        assert len(st.q("select * from fills where side='close'")) == 2
        if extra:
            pos, = st.open_positions()
            assert pos['entry_long_mark'] == pytest.approx(10000 / (50 + (10000-50*100.02)/100.03))
            assert pos['entry_short_mark'] == pytest.approx(99.98)
        else:
            assert not st.open_positions() and len(st.q('select * from fills')) == 4
        st.close()


def test_rejected_pair_does_not_reserve_first_leg():
    pair = dict(underlying='MU', long_venue='binance', short_venue='lighter')
    books = deepcopy(BOOKS)
    books['binance', 'MU']['asks'] = [[100.01, 100]]
    books['lighter', 'MU']['bids'] = [[99.99, 1]]
    remaining = {}
    def match():
        return execution.match(pair, 10000, CFG, books, opening=True, marks={}, remaining=remaining)
    assert match() is None and not remaining
    books['lighter', 'MU']['bids'] = [[99.99, 200]]
    assert match() and match() is None


def test_drawdown_from_inception_not_last_day(tmp_path):
    st = Store(tmp_path/'x.db')
    for d,n in enumerate([98000, 110000, 88000, 112000], 1):
        st.x('insert into nav values(?,?,?,?,?,?)', (f'2026-12-0{d}', n, n, 0, 0, ''))
        expected = 2 if d < 3 else 20
        assert build_state(st.path, CFG)['summary']['max_drawdown_pct'] == pytest.approx(expected)
    st.close()


def test_no_double_run_or_partial_write(tmp_path, monkeypatch):
    st = Store(tmp_path/'x.db')
    monkeypatch.setattr(engine, 'maybe_optimize', lambda *a: 1/0)
    with pytest.raises(ZeroDivisionError):
        engine.run_day(CFG, st, DAY, ROWS)
    assert not st.q('select * from nav') and not st.open_positions()
    monkeypatch.undo()
    engine.run_day(CFG, st, DAY, ROWS)
    assert engine.run_day(CFG, st, DAY, ROWS, force=True)['status'] == 'skipped'
    assert st.open_positions()[0]['funding_accrued'] == 0
    st.close()


def test_read_only_live_all_strategies_and_missing_leg(tmp_path):
    from rwa_trader.realtime import evaluate
    for sid in strategies.ORDER:
        st = Store(strategies.db_path(sid, tmp_path))
        engine.run_day(strategies.strategy_cfg(engine.load_config(), sid), st, DAY, ROWS)
        st.close()
    snap = dict(rows=[dict(ROWS[0], mark=101), ROWS[1]], books=BOOKS, status={})
    original = deepcopy(snap)
    for _ in range(2):
        data = evaluate(engine.load_config(), tmp_path, snap, DAY)
        assert snap == original
        assert list(data['accounts']) == strategies.ORDER
        a = data['accounts']['ma_netcarry']
        assert a['nav'] == pytest.approx(100086) and a['positions'][0]['basis_bp'] < 0
        assert a['signals'][0]['gross_apr'] == pytest.approx(2.19)
        assert data['accounts']['pan_h']['nav'] == 100000
    for missing in ([], [ROWS[0], dict(ROWS[1], age_s=600)]):
        a = evaluate(engine.load_config(), tmp_path, dict(snap, rows=missing), DAY)['accounts']['ma_netcarry']
        assert a['nav'] is None and a['unrealized'] is None
    st = Store(strategies.db_path('ma_netcarry', tmp_path))
    assert st.nav_series()[0]['nav'] == 99986 and len(st.q('select * from fills')) == 2
    st.close()
