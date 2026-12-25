"""SIM-01 新仓限额：仅合成行情、内存纸面账。"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from rwa_trader import engine, strategies
from rwa_trader.store import Store


@pytest.fixture
def db():
    st = Store(':memory:')
    yield st
    st.close()


def config(sid='ma_netcarry', **overrides) -> dict:
    cfg = strategies.strategy_cfg(engine.load_config(), sid)
    return dict(cfg, optimize={'enabled': False}, **overrides)


def pair(u, rate=.002, long=100., short=100., lv='binance', sv='bybit'):
    return [dict(venue=v, underlying=u, symbol=u, rate=r, settlements_per_day=1,
                 mark=m, volume_usd_24h=1e7) for v, r, m in ((lv, 0., long), (sv, rate, short))]


def test_combined_directional_budget_scales_then_stops(db):
    rows = pair('A', .004) + pair('SOXL', .003) + pair('B')
    out = engine.run_day(config(position_pct=.06), db, '2026-11-01', rows)
    # 同向损失 600 + 400；不是双腿之和、也不是各仓单独限额。
    assert [(p['underlying'], p['notional']) for p in db.open_positions()] == [('A', 6000), ('SOXL', 2000)]
    assert [r[0] for r in db.q('SELECT notional FROM fills ORDER BY rowid')] == [6000, 6000, 2000, 2000]
    assert out['cash'] == pytest.approx(100000 - 8000 * .0014)
    report = out['risk']
    assert report['up50_usd'] == report['down50_usd'] == 1000
    assert report['fast50_pct'] == report['worst_venue_pct'] == .01
    assert report['hourly_max_drawdown'] is None and report['joint_status'] == 'unverified'
    assert db.q("SELECT 1 FROM logs WHERE msg LIKE '%fast50_pct%'")


@pytest.mark.parametrize('history,expected', [([98999, 100000], 0), ([101500, 100400, 101500], 0),
                                              ([99000, 100000], 1), ([99002], 0)])
def test_daily_max_drawdown_includes_initial_previous_peaks_and_entry_cost(db, history, expected):
    for i, nav in enumerate(history, 1):
        db.x('INSERT INTO nav VALUES(?,?,?,?,?,?)', (f'2026-10-{i:02}', nav, nav, 0, 0, ''))
    out = engine.run_day(config(), db, '2026-11-01', pair('A'))
    assert out['open_positions'] == expected
    assert len(db.q('SELECT * FROM fills')) == expected * 2
    assert out['cash'] == history[-1] - expected * 14
    assert out['risk']['daily_max_drawdown'] == pytest.approx(max(
        (max([100000] + history[:i+1]) - x) / max([100000] + history[:i+1])
        for i, x in enumerate(history + [out['nav']])))


def test_current_mark_blocks_new_pair_not_old_exit(db):
    cfg = config(position_pct=.05)
    engine.run_day(cfg, db, '2026-11-01', pair('A'))
    out = engine.run_day(cfg, db, '2026-11-02', pair('A', long=78) + pair('B'))
    assert [p['underlying'] for p in db.open_positions()] == ['A']
    assert out['risk']['daily_max_drawdown'] > .01 and out['risk']['joint_status'] == 'failed'
    out = engine.run_day(cfg, db, '2026-11-03', pair('A', 0.) + pair('B'))
    assert not db.open_positions() and out['cash'] == 99996
    assert db.q('SELECT close_reason FROM positions')[0][0] == 'signal_gone'


def test_entry_check_includes_vwap_loss_without_booking_rejected_fills(db):
    db.x('INSERT INTO nav VALUES(?,?,?,?,?,?)', ('2026-10-31', 99020, 99020, 0, 0, ''))
    rows = pair('A', .004) + pair('B')
    books = {(r['venue'], r['underlying']): dict(bids=[[100-d, 500]], asks=[[100+d, 500]], age_s=1)
             for r in rows for d in [.25 if r['underlying'] == 'A' else .01]}
    engine.run_day(config(), db, '2026-11-01', rows, books=books)
    assert [p['underlying'] for p in db.open_positions()] == ['B']
    assert len(db.q('SELECT * FROM fills')) == 2


def test_replay_matches_scaled_multiday_accounting_and_net_order(db):
    cfg = config(position_pct=.06)
    # A 毛费差略低但费率便宜，净费差更高，先占 600；A 退出后 B 可用释放的 600。
    def day(a, b, c, mark=100):
        return pair('SOXL', b) + pair('A', a, lv='hyperliquid') + pair('B', c, short=mark)
    for i, rows in enumerate([day(.003, .00301, .002), day(0, .003, .002),
                              day(0, .003, .002, 101), day(0, 0, 0, 101)], 1):
        engine.run_day(cfg, db, f'2026-11-{i:02}', rows)
    assert [(r[0], r[1]) for r in db.q('SELECT underlying, notional FROM positions ORDER BY id')] == [
        ('A', 6000), ('SOXL', 2000), ('B', 6000)]
    replay = engine._simulate(engine.load_history(db, 60), cfg, cfg)
    assert replay['trades'] == 3 and not replay['error']
    assert replay['total_return'] == pytest.approx(db.nav_series(1)[0]['nav']/cfg['capital_usd']-1)
    assert replay['max_fast50_pct'] == .01 and replay['hourly_max_drawdown'] is None


def test_replay_daily_breach_blocks_even_after_recovery(db):
    cfg = config(position_pct=.05)
    for i, rows in enumerate([pair('A'), pair('A', long=78) + pair('B'),
                              pair('A', 0) + pair('B'), pair('B', 0)], 1):
        engine.run_day(cfg, db, f'2026-11-{i:02}', rows)
    replay = engine._simulate(engine.load_history(db, 60), cfg, cfg)
    assert replay['trades'] == 1 and replay['max_drawdown'] > .01
    assert replay['total_return'] == pytest.approx(db.nav_series(1)[0]['nav']/cfg['capital_usd']-1)


def test_strategy_params_and_grid_cannot_override_risk_or_identity(db):
    cfg = config()
    cfg['optimize']['grid'] = {'max_positions': [8], 'strategy': ['cr'],
                               'margin_leverage': [{'default': 1000}], 'sim01_risk': [{}]}
    db.save_params('2026-10-31', {k: v[0] for k, v in cfg['optimize']['grid'].items()}, 'optimizer')
    effective = engine.active_params(cfg, db)
    assert effective['max_positions'] == 8
    for key in ('strategy', 'margin_leverage', 'sim01_risk'):
        assert effective[key] == cfg[key]
    out = engine.run_day(cfg, db, '2026-11-01', pair('SOXL', .004) + pair('B'))
    assert out['gross_exposure'] == 10000


@pytest.mark.parametrize('dip', [None, 12, 20])
def test_walk_forward_rejects_known_drawdown_in_either_window(db, dip):
    cfg = config(open_threshold_apr=.99)
    for i in range(1, 22):
        engine.run_day(cfg, db, f'2026-11-{i:02}', pair('SOXL', .002, long=75 if i == dip else 100))
    cfg['optimize'] = dict(enabled=True, every_days=7, min_history_days=21, window_days=60,
                           improve_by=.1, grid={'open_threshold_apr': [.04], 'max_hold_days': [2],
                                                'margin_leverage': [{'SOXL': 100}]})
    out = engine.maybe_optimize(cfg, db, '2026-11-21')
    detail = json.loads(db.q('SELECT detail FROM optimize_log')[0][0])
    assert 'margin_leverage' not in detail['grid']
    assert out and out['adopted'] is (dip is None)
    if dip == 12:
        assert 'train_drawdown' in out['reasons']
    if dip == 20:
        assert 'validation_drawdown' in out['reasons']
    if dip is None:
        for stage in ('train', 'validation'):
            winner = detail[stage]['candidate']
            assert winner['max_fast50_pct'] == .01
            assert winner['hourly_max_drawdown'] is None and winner['joint_status'] == 'unverified'


def test_old_positions_block_dashboard_entries_until_reduced(tmp_path, request):
    from rwa_trader import dashboard, realtime
    db = Store(tmp_path/'old.db')
    request.addfinalizer(db.close)
    cfg = config()
    rows = pair('A', .004) + pair('B', .005)
    engine.run_day(cfg, db, '2026-12-01', rows)
    db.x('UPDATE positions SET notional=20000')
    db.db.commit()
    assert dashboard.build_state(db.path, cfg)['summary']['signals_pass'] == 0
    quotes = [dict(r, age_s=0) for r in rows]
    view = realtime._account(cfg, db, quotes, {(r['venue'], r['underlying']): r for r in quotes}, {}, '2026-12-02')
    assert view['signals'] and not any(s['pass_entry'] for s in view['signals'])


def test_sim01_dashboard_describes_actual_exit_rule():
    note = strategies.meta('ma_netcarry')['note']
    assert '原交易腿净费差' in note and '当日最佳组合' not in note


def test_sim01_exit_uses_held_pair_not_better_replacement(db):
    cfg = config()
    engine.run_day(cfg, db, '2026-12-01', pair('A'))
    # 原空腿变为付费；另一所高费率不能让旧仓通过续持判断。
    rows = pair('A', -.001) + pair('A', .004, sv='gate')[1:]
    engine.run_day(cfg, db, '2026-12-02', rows)
    first = db.q('SELECT * FROM positions WHERE id=1')[0]
    assert first['exit_day'] == '2026-12-02' and first['close_reason'] == 'signal_faded'
    assert db.open_positions()[0]['short_venue'] == 'gate'
    engine.run_day(cfg, db, '2026-12-03', pair('A', 0) + pair('A', 0, sv='gate')[1:])
    replay = engine._simulate(engine.load_history(db, 60), cfg, cfg)
    assert replay['trades'] == 2
    assert replay['total_return'] == pytest.approx(db.nav_series(1)[0]['nav']/cfg['capital_usd']-1)


@pytest.mark.parametrize('blocked', [False, True])
def test_daily_deleveraging_respects_depth_and_never_reopens(db, blocked):
    cfg = config()
    for u in ('A', 'SOXL'):
        db.x('''INSERT INTO positions(underlying,long_venue,short_venue,entry_day,notional,
                entry_long_mark,entry_short_mark,entry_fee) VALUES(?,?,?,?,?,?,?,?)''',
             (u, 'binance', 'bybit', '2026-12-01', 10000, 100, 100, 14))
    rows = pair('A', .004) + pair('SOXL') + pair('B', .008)
    books = {(r['venue'], r['underlying']): dict(bids=[[99.99, 200]], asks=[[100.01, 200]], age_s=0)
             for r in rows}
    if blocked:
        del books['bybit', 'SOXL']
    out = engine.run_day(cfg, db, '2026-12-02', rows, books=books)
    assert [p['underlying'] for p in db.open_positions()] == (['SOXL'] if blocked else ['A'])
    assert out['risk']['fast50_pct'] == (.02 if blocked else .01)
    assert len(db.q('SELECT * FROM fills')) == 2
    assert db.q('SELECT close_reason FROM positions WHERE exit_day IS NOT NULL')[0][0] == 'risk_reduce'
    assert engine.run_day(cfg, db, '2026-12-02', rows, books=books)['status'] == 'skipped'


def test_legacy_overage_no_resize_normal_exit_releases_budget(db):
    cfg = config(sim01_risk={'reduce_excess': False})
    db.x('''INSERT INTO positions(underlying,long_venue,short_venue,entry_day,notional,
            entry_long_mark,entry_short_mark,entry_fee) VALUES(?,?,?,?,?,?,?,?)''',
         ('SOXL', 'binance', 'bybit', '2026-10-31', 10000, 100, 100, 14))
    result = engine.run_day(cfg, db, '2026-11-01', pair('SOXL') + pair('B'))
    assert result['risk']['fast50_pct'] == .02 and result['risk']['joint_status'] == 'failed'
    assert db.open_positions()[0]['notional'] == 10000 and not db.q('SELECT * FROM fills')
    engine.run_day(cfg, db, '2026-11-02', pair('SOXL', 0) + pair('B'))
    assert [(p['underlying'], p['notional']) for p in db.open_positions()] == [('B', 10000)]


def test_non_sim01_unchanged(db):
    cfg = config('yuan_v3b')
    result = engine.run_day(cfg, db, '2026-11-01', pair('A') + pair('SOXL'))
    assert 'risk' not in result and result['gross_exposure'] == 40000
    assert all(config(sid)['optimize_locked'] for sid in strategies.ORDER if sid != 'ma_netcarry')
    cfg['optimize']['grid'] = {'position_pct': [.08]}
    db.save_params('2026-11-01', {'position_pct': .08}, 'manual')
    assert engine.active_params(cfg, db)['position_pct'] == .08


def test_original_venue_limit_still_independent(db):
    cfg = config(position_pct=.04, max_venue_pct=.05)
    rows = pair('A', .004) + pair('B', .003) + pair('C', lv='okx', sv='gate')
    result = engine.run_day(cfg, db, '2026-11-01', rows)
    assert [p['underlying'] for p in db.open_positions()] == ['A', 'C']
    assert result['risk']['worst_venue_pct'] == .004


@pytest.mark.parametrize('capital', [100000.04, 100000.07, 100000.10])
def test_fractional_capital_cannot_create_dust_or_round_past_limit(db, capital):
    out = engine.run_day(config(capital_usd=capital), db, '2026-11-01', pair('SOXL', .003) + pair('A'))
    assert out['open_positions'] == 1
    assert out['risk']['fast50_pct'] <= .01
    assert out['risk']['joint_status'] == 'unverified'
    assert db.open_positions()[0]['notional'] == pytest.approx(capital * .05)


def test_invalid_fast_limit_must_not_disable_cap(db):
    cfg = config(sim01_risk={'max_fast50_pct': float('nan')})
    with pytest.raises(ValueError, match='sim01_risk'):
        engine.run_day(cfg, db, '2026-11-01', pair('SOXL'))
    assert not db.q('SELECT * FROM fills')
