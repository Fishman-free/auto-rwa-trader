import sys
from pathlib import Path
from datetime import date, timedelta

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from rwa_trader import engine, signals, strategies
from rwa_trader.store import Store


def quotes(r=.001):
    return [dict(venue=v, underlying='MU', symbol='MU', rate=x, settlements_per_day=3,
                 mark=100., volume_usd_24h=1e6) for v,x in [('binance',0.),('bybit',r)]]


def setup_account(tmp_path, sid):
    cfg = strategies.strategy_cfg(engine.load_config(), sid)
    st = Store(tmp_path / (sid + '.db'))
    for i in range(14):
        for q in quotes():
            st.x('INSERT INTO market VALUES(?,?,?,?,?,?,?,?)',
                 (str(date(2026,12,1)+timedelta(i)),q['venue'],'MU','MU',q['rate'],3,0,0))
    return cfg, st


def test_independent_research_variants(tmp_path):
    for sid, code in [('f7_p0','F7_P0_100M'),('l1','L1_10M'),('cr','CR_10M')]:
        assert sid in strategies.ORDER
        cfg, st = setup_account(tmp_path, sid)
        ref = strategies.meta(sid)['references'][0]
        assert cfg['optimize_locked'] and ref['code']==code and ref['profit']>0
        assert engine.run_day(cfg,st,'2026-12-15',quotes())['open_positions']==1
        assert len(st.q('select * from fills'))==2
        for i in range(16,22):
            assert engine.run_day(cfg,st,f'2026-12-{i}',quotes(-.00001))['open_positions']==1
        assert engine.run_day(cfg,st,'2026-12-22',quotes(.001 if sid=='f7_p0' else -.001))['open_positions']==0
        reason = {'f7_p0':'max_hold','l1':'weekly_exit','cr':'carry_lost'}[sid]
        assert st.q('select close_reason from positions')[0][0]==reason
        st.close()


def test_history_must_be_consecutive_and_liquid(tmp_path):
    cfg, st = setup_account(tmp_path, 'cr')
    hist = engine.load_rate_history(st, '2026-12-15')
    for q in [dict(quotes()[1], mark=108),dict(quotes()[1],volume_usd_24h=0)]:
        assert not signals.find_candidates([quotes()[0],q],cfg,hist,day='2026-12-15')
    hist['bybit','MU']['2026-11-30'] = hist['bybit','MU'].pop('2026-12-07')
    assert not signals.find_candidates(quotes(), cfg, hist, day='2026-12-15')
    st.close()


def test_dashboard_research_and_review(tmp_path):
    from rwa_trader.dashboard import build_multi_state, PAGE
    s = build_multi_state(tmp_path, engine.load_config(), 'cr')
    assert s['strategy']['benchmark']['code']=='CR_10M'
    assert s['strategy_options'][0]['benchmark'] is None
    assert s['summary']['candidate_days']==0
    assert '研究账户库' in PAGE and '历史90天' in PAGE and '/api/research' in PAGE


def test_rate_warmup_preserves_execution_marks(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'scripts'))
    from importlib import import_module
    backfill_history = import_module('backfill_history')
    ts = datetime.now(timezone.utc) - timedelta(days=1)
    st = Store(tmp_path / 'cr.db')
    engine.run_day(strategies.strategy_cfg(engine.load_config(),'cr'),st,str(ts.date()),quotes())
    monkeypatch.setattr(backfill_history,'fetch_events',lambda *args: [(int(ts.timestamp()*1000), .1)])
    monkeypatch.setattr(backfill_history.venues,'_local_proxy_open',lambda:False)
    assert backfill_history.main(['--strategy','cr','--data-dir',str(tmp_path)]) == 0
    assert all(row['mark']==100 for row in st.q('select mark from market'))
    st.close()
