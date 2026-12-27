import json
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from rwa_trader import engine, strategies
from rwa_trader.store import Store


def test_selection_penalty_and_paired_ci():
    from rwa_trader.evidence import measure
    r = [.001, -.001, .002, 0., -.0005] * 12
    a = measure(r, [0.] * len(r), 2, [.1, .2, .4])
    b = measure(r, [0.] * len(r), 1000, [.1, .2, .4])
    assert 0 <= b['dsr'] < a['dsr'] <= 1
    assert measure(r, r, 20, [])['delta_ci'] == [0., 0.]
    assert measure([.001] * 40, [0.] * 40, 2, [])['dsr'] is None
    assert measure(r, [x - .001 for x in r], 3, [])['delta_ci'][0] > 0
    assert a['sharpe_ci'][0] < a['sharpe'] < a['sharpe_ci'][1]


def cfg():
    c = strategies.strategy_cfg(engine.load_config(), 'ma_netcarry')
    c['optimize']['grid'] = {'open_threshold_apr': [.04, .9], 'max_hold_days': [3]}
    c['open_threshold_apr'] = .99
    return c


def day(i):
    return (date(2026, 1, 1) + timedelta(days=i)).isoformat()


def seed(st, start, end):
    for i in range(start, end):
        d = day(i)
        for v, rate in [('L', 0.), ('S', .002 + (i % 5)*.0001)]:
            st.x('INSERT INTO market VALUES(?,?,?,?,?,?,?,?)', (d, v, 'A', 'A', rate, 1, 100., 1e7))
        st.x('INSERT INTO candidates(day,underlying,long_venue,short_venue) VALUES(?,?,?,?)',
             (d, 'A', 'L', 'S'))


def test_seal_restart_and_count_even_failed_trials(tmp_path):
    from rwa_trader.prospective import status
    path = tmp_path / 'paper.db'
    st = Store(path)
    c = cfg()
    seed(st, 0, 21)
    out = engine.maybe_optimize(c, st, day(20))
    assert out and not out['adopted'] and not st.q('SELECT * FROM params')
    assert status(st)['n'] == 3  # one rule + both grid points
    st.close()
    st = Store(path)
    seed(st, 21, 77)
    for i in range(21, 76):
        assert engine.maybe_optimize(c, st, day(i)) is None
    assert status(st)['oos_days'] == 0
    out = engine.maybe_optimize(c, st, day(76))
    assert out and not out['adopted']  # idle baseline, higher fast-loss exposure
    assert 'final_fast50' in out['reasons']
    assert status(st)['oos_days'] == 56 and status(st)['n'] == 5
    assert engine.maybe_optimize(c, st, day(76)) is None
    c['optimize']['window_days'] += 1
    seed(st, 77, 78)
    engine.maybe_optimize(c, st, day(77))
    assert status(st)['n'] == 8 and status(st)['oos_days'] == 0
    st.close()


def test_resident_retries_only_missing_accounts(tmp_path):
    from rwa_trader.resident import tick
    calls = []
    def settle(sid, today):
        calls.append(sid)
        return 'failed' if sid == 'sim02' else 'ok'
    done = {}
    tick(day(1), done, settle)
    tick(day(1), done, settle)
    assert calls == list(strategies.ORDER) + ['sim02']
    tick(day(2), done, settle)
    assert calls[-len(strategies.ORDER):] == list(strategies.ORDER)


def test_strong_gain_adopted_once_and_deployed_curve_separate():
    from rwa_trader.prospective import status
    c = cfg()
    c.update(open_threshold_apr=.04, max_hold_days=3, cost_horizon_days=3)
    c['optimize']['grid'] = {'max_hold_days': [3, 7]}
    st = Store(':memory:')
    seed(st, 0, 21)
    st.x("UPDATE market SET rate=.003 WHERE venue='S'")
    engine.maybe_optimize(c, st, day(20))
    seed(st, 21, 77)
    st.x("UPDATE market SET rate=.003 WHERE venue='S'")
    for i in range(20, 77):
        st.x('INSERT INTO nav VALUES(?,?,?,?,?,?)', (day(i), 100000 + i%5, 0, 0, 0, ''))
    out = engine.maybe_optimize(c, st, day(76))
    assert out and out['adopted'], out
    assert st.get_param('max_hold_days') == 7
    assert status(st)['deployed']['days'] == 56
    assert status(st)['deployed']['sharpe'] != status(st)['rule_stats']['sharpe']
    assert engine.maybe_optimize(c, st, day(76)) is None
    assert len(st.q('SELECT * FROM params')) == 1
    st.close()


def test_reject_zero_ci_and_low_dsr():
    from rwa_trader.prospective import check
    from rwa_trader.risk import PortfolioRisk
    old = dict(trades=4, sharpe=1., total_return=.001, max_drawdown=.004,
               max_fast50_pct=.008, worst_venue_pct=.008)
    new = dict(old, sharpe=3., total_return=.003)
    pair: dict = dict(baseline=old, candidate=new, stats=dict(delta_ci=[0., .001], dsr=.94999))
    assert check('final', pair, PortfolioRisk(cfg())) == ['final_ci', 'final_dsr']
    pair['stats'].update(delta_ci=[1e-7, .002], dsr=.95)
    assert not check('final', pair, PortfolioRisk(cfg()))


def test_legacy_external_and_failed_counts():
    from rwa_trader.prospective import add_external, counts
    st = Store(':memory:')
    st.x('INSERT INTO optimize_log VALUES(?,?,?,?,?,?)',
         (day(0), '{}', 0, 0, 0, json.dumps({'grid': {'a': [0, 1]}})))
    add_external(st, day(1), 'agent-17', 9)
    add_external(st, day(1), 'agent-17', 9)
    assert counts(st) == 12
    seed(st, 0, 21)
    engine.maybe_optimize(cfg(), st, day(20))
    assert counts(st) == 15
    st.close()
