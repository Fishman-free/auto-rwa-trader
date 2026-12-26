"""SIM-02 starts flat. Synthetic rows here exercise the gates, not performance."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from rwa_trader import engine, guarded, realtime, strategies
from rwa_trader.store import Store


@pytest.fixture
def db(tmp_path):
    st = Store(tmp_path / 'sim02.db')
    yield st
    st.close()


def cfg():
    return strategies.strategy_cfg(engine.load_config(), 'sim02')


def quotes(rate=.001, short=100., u='MU'):
    return [dict(venue=v, underlying=u, symbol=u, rate=r, settlements_per_day=3,
                 mark=px, volume_usd_24h=1e6, age_s=0) for v, r, px in
            [('binance', 0., 100.), ('bybit', rate, short)]]


def warm(db, u='MU', reversals=0, priced=7, rate=.001):
    for d in range(1, 8):
        for r in quotes(-rate if d <= reversals else rate, u=u):
            db.x('INSERT INTO market VALUES(?,?,?,?,?,?,?,?)',
                 (f'2026-12-{d:02}', r['venue'], u, u, r['rate'], 3, 100 if d > 7-priced else 0, 1e6))


def test_new_strategy_is_independent_and_starts_flat(db):
    assert 'sim02' in strategies.ORDER
    assert cfg()['optimize_locked'] and strategies.meta('sim02')['benchmark'] is None
    result = engine.run_day(cfg(), db, '2026-12-08', quotes())
    assert result['open_positions'] == 0 and result['nav'] == cfg()['capital_usd']
    assert result['risk']['fast50_pct'] == 0
    assert result['screen']['history'] == 1


@pytest.mark.parametrize('settings,short,reason', [
    ({'reversals': 2}, 100, 'direction'), ({'priced': 2}, 100, 'marks'),
    ({}, 100.24, 'basis'), ({'rate': .0001}, 100, 'cost'),
    ({'reversals': 1}, 100, 'passed')])
def test_screen_prior_week_not_today(db, settings, short, reason):
    warm(db, **settings)
    out = engine.run_day(cfg(), db, '2026-12-08', quotes(.02, short))
    assert out['screen'] == {reason: 1}
    assert out['open_positions'] == int(reason == 'passed')
    if reason == 'passed':
        assert db.open_positions()[0]['notional'] == 2000
        c = db.q('select * from candidates')[0]
        assert c['persistence'] == pytest.approx(6/7)
        assert c['net_apr'] < c['gross_apr'] - c['cost_apr']


@pytest.mark.parametrize('center,short,allowed', [
    (99.7, 99.7, True), (99.7, 99.699999, False),
    (99.8, 99.9, True), (99.8, 99.900001, False)])
def test_basis_boundary(db, center, short, allowed):
    warm(db)
    db.x("UPDATE market SET mark=? WHERE venue='bybit'", (center,))
    result = engine.run_day(cfg(), db, '2026-12-08', quotes(short=short))
    assert result['screen'] == {('passed' if allowed else 'basis'): 1}
    assert len(db.q('SELECT * FROM fills')) == (2 if allowed else 0)


@pytest.mark.parametrize('opening', [True, False])
@pytest.mark.parametrize('bid,allowed', [(9.995, True), (9.994999, False)])
def test_slippage_boundary(db, opening, bid, allowed):
    warm(db)
    rows = [dict(r, mark=10.) for r in quotes()]
    if not opening:
        engine.run_day(cfg(), db, '2026-12-08', rows)
        rows[1]['rate'] = 0.
    books = {(v, 'MU'): dict(bids=[[bid, 500]], asks=[[20. - bid, 500]], age_s=0)
             for v in ('binance', 'bybit')}
    result = engine.run_day(cfg(), db, '2026-12-09' if not opening else '2026-12-08', rows, books=books)
    assert result['open_positions'] == int(opening == allowed)
    fills = db.q('SELECT leg FROM fills WHERE side=?', ('open' if opening else 'close',))
    assert sorted(f[0] for f in fills) == (['long', 'short'] if allowed else [])


def test_missing_day_not_replaced_by_old_day(db):
    warm(db)
    db.x("UPDATE market SET day='2026-11-30' WHERE day='2026-12-07'")
    out = engine.run_day(cfg(), db, '2026-12-08', quotes())
    assert out['screen'] == {'history': 1}


def test_actual_fill_cost_can_veto_entry(db):
    warm(db, rate=.00027)
    books = {(v,'MU'): dict(bids=[[99.951,100]], asks=[[100.049,100]], age_s=0)
             for v in ('binance', 'bybit')}
    q = quotes(.00027)
    out = engine.run_day(cfg(), db, '2026-12-08', q, books=books)
    assert out['screen'] == {'passed': 1, 'execution_cost': 1}
    assert not db.open_positions() and not db.q('select * from fills')
    view = realtime._account(cfg(), db, q, {(r['venue'], 'MU'):r for r in q}, books, '2026-12-08')
    assert not view['signals'][0]['pass_entry']


@pytest.mark.parametrize('rate,price,reason', [
    (-.001, 100., 'carry_reversal'), (.000001, 100., 'carry_decay'),
    (.001, 100.3, 'basis_stop'), (.001, 100.25, 'basis_stop'),
    (.001, 100.249, None), (.001, 99.7, None)])
def test_exit_uses_held_pair_and_no_reentry(db, rate, price, reason):
    warm(db)
    warm(db, u='OTHER')
    db.x("UPDATE market SET venue='gate',underlying='MU',symbol='MU' WHERE venue='bybit' AND underlying='OTHER'")
    engine.run_day(cfg(), db, '2026-12-08', quotes()+[dict(quotes(.0005)[1], venue='gate')])
    assert db.open_positions()[0]['short_venue'] == 'bybit'
    rows = quotes(rate, price) + [dict(quotes(.005)[1], venue='gate')]
    engine.run_day(cfg(), db, '2026-12-09', rows)
    assert [r[0] for r in db.q('SELECT close_reason FROM positions')] == [reason]
    assert len(db.q('SELECT * FROM fills')) == (4 if reason else 2)


def test_stress_budget_and_per_venue_cap(db):
    rows = []
    for u in ['SOXL', 'TQQQ', 'SQQQ', 'MU']:
        warm(db, u=u)
        rows += quotes(u=u)
    out = engine.run_day(cfg(), db, '2026-12-08', rows)
    assert out['risk']['fast50_pct'] == pytest.approx(.01)
    assert out['open_positions'] == 3 and out['gross_exposure'] <= 12000


def test_newer_quote_cannot_mask_older_expensive_depth(db):
    warm(db)
    books = {('binance', 'MU'): dict(bids=[[101.98, 100]], asks=[[102.02, 100]], age_s=10),
             ('bybit', 'MU'): dict(bids=[[99.98, 100]], asks=[[100.02, 100]], age_s=0)}
    result = engine.run_day(cfg(), db, '2026-12-08', quotes(), books=books)
    assert not result['open_positions'] and not db.q('SELECT * FROM fills')
    assert result['screen']['depth_or_slippage'] == 1


def test_screen_counts_small_nonzero_volume(db):
    rows = quotes()
    rows[1]['volume_usd_24h'] = 1
    assert engine.run_day(cfg(), db, '2026-12-08', rows)['screen'] == {'volume': 1}


def test_reduction_waits_for_both_legs(db):
    warm(db)
    engine.run_day(cfg(), db, '2026-12-08', quotes())
    limits = cfg()
    limits['sim01_risk']['max_fast50_pct'] = .0001
    books = {('binance', 'MU'): dict(bids=[[99.98, 100]], asks=[[100.02, 100]], age_s=0)}
    first = engine.run_day(limits, db, '2026-12-09', quotes(), books=books)
    assert first['open_positions'] == 1 and len(db.q('SELECT * FROM fills')) == 2
    books['bybit', 'MU'] = dict(bids=[[101.98, 100]], asks=[[102.02, 100]], age_s=10)
    stale = engine.run_day(limits, db, '2026-12-10', quotes(), books=books)
    assert stale['open_positions'] == 1 and len(db.q('SELECT * FROM fills')) == 2
    books['bybit', 'MU'] = books['binance', 'MU']
    second = engine.run_day(limits, db, '2026-12-11', quotes(), books=books)
    assert second['open_positions'] == 0 and len(db.q('SELECT * FROM fills')) == 4
    assert db.q('SELECT close_reason FROM positions')[0][0] == 'risk_reduce'


def test_live_attribution_includes_closed_costs_and_missing_leg(db):
    warm(db)
    engine.run_day(cfg(), db, '2026-12-08', quotes())
    engine.run_day(cfg(), db, '2026-12-09', quotes(.001, 99.5))
    engine.run_day(cfg(), db, '2026-12-10', quotes(0, 99.3))
    closed = db.q('select * from positions')[0]
    assert closed['realized_pnl'] > 0
    warm(db, u='NVDA')
    # 新仓与已平仓并存，校验剔除最大盈利仅扣净利润。

    for d in range(8, 11):
        engine_day = f'2026-12-{d:02}'
        for r in quotes(u='NVDA'):
            db.x('INSERT INTO market VALUES(?,?,?,?,?,?,?,?)',
                 (engine_day, r['venue'], 'NVDA', 'NVDA', r['rate'], 3, 100, 1e6))
    engine.run_day(cfg(), db, '2026-12-11', quotes(u='NVDA'))
    rows = quotes(short=100.1, u='NVDA')
    def view(q):
        return realtime._account(cfg(), db, q, {(r['venue'], 'NVDA'): r for r in q}, {}, '2026-12-11')
    result = view(rows)
    a = result['attribution']
    assert a['best_symbol'] == 'MU' and a['fees'] > closed['entry_fee'] + closed['exit_fee']
    assert a['without_best'] == pytest.approx(result['positions'][0]['net_pnl'])
    assert a['funding'] + a['closed_basis'] - a['fees'] + result['unrealized'] == pytest.approx(a['net'])
    missing = view(rows[:1])
    assert missing['attribution']['net'] is None and missing['attribution']['without_best'] is None
    assert missing['positions'][0]['net_pnl'] is None


def test_depth_slippage_is_memo_only_and_shows_coverage(db):
    warm(db)
    books = {(v, 'MU'): dict(bids=[[99.98, 100]], asks=[[100.02, 100]], age_s=0)
             for v in ('binance', 'bybit')}
    day = '2026-12-08'
    out = engine.run_day(cfg(), db, day, quotes(), books=books)
    def attribution():
        return realtime._attribution(db, out['nav'], cfg()['capital_usd'])
    a = attribution()
    assert a['priced_fills'] == a['total_fills'] == 2
    assert a['slippage_usd'] == pytest.approx(-out['unrealized'])
    assert a['net'] == pytest.approx(out['unrealized'] - a['fees'])
    db.x("DELETE FROM fill_quotes WHERE leg='short'")
    assert attribution()['priced_fills'] == 1
    assert attribution()['slippage_usd'] == pytest.approx(2000 * .02 / 100.02)
    db.x('DELETE FROM fill_quotes')
    assert attribution()['slippage_usd'] is None and attribution()['total_fills'] == 2


def test_prior_marks_are_read_only_no_account_inheritance(db, tmp_path):
    warm(db, priced=0)
    other = Store(tmp_path/'ma_netcarry.db')
    warm(other)
    for day in ['2026-12-05', '2026-12-06', '2026-12-07']:
        other.x('INSERT INTO nav VALUES(?,?,?,?,?,?)', (day, 115000, 115000, 0, 0, ''))
    before = list(other.db.iterdump())
    assert guarded.seed_marks(db, other.path, '2026-12-08') == 6
    out = engine.run_day(cfg(), db, '2026-12-08', quotes())
    assert out['open_positions'] == 1 and out['cash'] < 100000
    assert len(db.nav_series(-1)) == 1
    assert not db.q("select * from market where day<'2026-12-08' and mark>0")
    assert list(other.db.iterdump()) == before
    with pytest.raises(ValueError):
        guarded.seed_marks(db, other.path, '2026-12-09')
    other.close()
