"""SIM-01 优化回放：只用内存数据库。"""
import json
from datetime import date, timedelta
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from rwa_trader import engine
from rwa_trader.store import Store


@pytest.fixture
def db():
    store = Store(':memory:')
    yield store
    store.close()


def config(**kwargs):
    cfg = dict(capital_usd=100000, position_pct=.1, max_positions=3, max_venue_pct=.1,
               fee_bp=5, slippage_bp=2, open_threshold_apr=.04, close_threshold_apr=.02,
               max_hold_days=14, cost_horizon_days=14,
               optimize=dict(enabled=True, every_days=7, min_history_days=21, window_days=60,
                             improve_by=.1, grid={'open_threshold_apr': [.04, .99], 'max_hold_days': [3]}))
    return dict(cfg, **kwargs)


def snapshot(db, i, rate=.0005, long=100., short=100., candidate=True, u='A'):
    day = (date(2026, 11, 1) + timedelta(days=i-1)).isoformat()
    for venue, mark, r, n in [('L', long, .0001, 1), ('S', short, rate, 3)]:
        db.x('INSERT INTO market VALUES(?,?,?,?,?,?,?,?)', (day, venue, u, u, r, n, mark, 1e7))
    if candidate:
        db.x('INSERT INTO candidates(day,underlying,long_venue,short_venue,gross_apr,net_apr) '
             'VALUES(?,?,?,?,?,?)', (day, u, 'L', 'S', rate * 1095 - .0365, .9))


def test_replay_daily_marks_funding_signal_gone_and_venue_limit(db):
    for u in ('A', 'B'):
        snapshot(db, 1, u=u)
        snapshot(db, 2, rate=.001, long=102, short=101, u=u)
        snapshot(db, 3, rate=-.0003, long=101, short=103, candidate=False, u=u)
        snapshot(db, 4, rate=.02, candidate=False, u=u)
    cfg = config()
    m = engine._simulate(engine.load_history(db, 60), cfg, cfg)
    # 只开一组，开平各两腿；第 3 天无信号但要按原腿结算、平仓。
    assert m['trades'] == 1
    assert m['total_return'] == pytest.approx((29 - 10 - 200 - 28) / 100000)
    assert m['max_drawdown'] == pytest.approx(1 - 99791 / 100115)


def test_horizon_and_terminal_liquidation(db):
    for i in range(1, 4):
        snapshot(db, i)
    cfg = config()
    hist = engine.load_history(db, 60)
    assert engine._simulate(hist, cfg, dict(cfg, max_hold_days=1))['total_return'] == 0
    m = engine._simulate(hist, cfg, cfg)
    assert m['trades'] == 0  # 期末清算不充当真实平仓
    assert m['total_return'] == pytest.approx((14 + 14 - 28) / 100000)


def test_missing_original_leg_even_with_replacement(db):
    snapshot(db, 1)
    snapshot(db, 2)
    db.x("UPDATE market SET venue='X' WHERE day='2026-11-02' AND venue='L'")
    db.x("UPDATE candidates SET long_venue='X' WHERE day='2026-11-02'")
    cfg = config()
    m = engine._simulate(engine.load_history(db, 60), cfg, cfg)
    assert m['error'].startswith('missing_leg')


def test_rate_only_warmup_does_not_block_first_validation(db):
    snapshot(db, 1, long=0, short=0, candidate=False)
    for i in range(2, 23):
        snapshot(db, i)
    out = engine.maybe_optimize(config(open_threshold_apr=.99), db, '2026-11-22')
    assert out and not out['adopted'] and out['reasons'] == ['frozen']
    detail = json.loads(db.q('SELECT detail FROM optimize_log')[0]['detail'])
    assert detail['days'] == 21 and detail['train']['start'] == '2026-11-02'


@pytest.mark.parametrize('scenario', ['gain', 'reversal', 'missing'])
def test_walk_forward_only_train_selects_and_holdout_can_veto(db, scenario):
    cfg = config(open_threshold_apr=.99)
    for i in range(1, 22):
        snapshot(db, i)
    assert engine.maybe_optimize(cfg, db, '2026-11-20') is None
    out = engine.maybe_optimize(cfg, db, '2026-11-21')
    assert out and not out['adopted']
    row, = db.q('SELECT * FROM optimize_log')
    detail = json.loads(row['detail'])
    assert json.loads(row['chosen'])['open_threshold_apr'] == .04
    assert detail['train']['end'] == '2026-11-21'
    for i in range(22, 78):
        snapshot(db, i, long=90 if i >= 25 and scenario == 'reversal' else 100)
    if scenario == 'missing':
        db.x("DELETE FROM market WHERE day='2026-11-28'")
    assert engine.maybe_optimize(cfg, db, '2026-11-27') is None
    result = engine.maybe_optimize(cfg, db, '2027-01-16')
    assert result and not result['adopted']
    decision = json.loads(db.q('SELECT detail FROM opt_rounds ORDER BY day')[0][0])
    if scenario == 'missing':
        assert decision['reasons'][0].startswith('missing_market')
    else:
        assert decision['validation']['start'] == '2026-11-22'
        assert decision['validation']['baseline']['trades'] == 0
        assert 'validation_fast50' in decision['reasons']  # flat baseline
        if scenario == 'reversal':
            assert 'validation_return' in decision['reasons']
    assert not db.q('SELECT * FROM params')


@pytest.mark.parametrize('case,reason', [('gap', 'missing_day'), ('few', 'validation_trades'),
                                        ('dip', 'validation_drawdown'), ('none', 'missing_market')])
def test_incomplete_history_or_risky_holdout_never_adopted(db, case, reason):
    cfg = config(open_threshold_apr=.99)
    for i in range(1, 22):
        snapshot(db, i)
    engine.maybe_optimize(cfg, db, '2026-11-21')
    for i in range(22, 78):
        if case == 'gap' and i == 26:
            continue
        snapshot(db, i, long=99 if case == 'dip' and i == 27 else 100,
                 rate=.0001 if case == 'few' and i >= 23 else .0005)
    if case == 'none':
        db.x("DELETE FROM market WHERE day>='2026-11-22'")
    out = engine.maybe_optimize(cfg, db, '2027-01-16')
    assert out and not out['adopted']
    assert any(r.startswith(reason) for r in out['reasons'])
    assert not db.q('SELECT * FROM params')
