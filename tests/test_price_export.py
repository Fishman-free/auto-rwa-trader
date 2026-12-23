"""逐腿价格审计：仅使用临时纸面账和本地盘口。"""
import csv
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
sys.path.insert(0, str(ROOT / 'scripts'))

import export_team_tables as team
from rwa_trader import engine
from rwa_trader.store import Store

CFG = dict(engine.load_config(), optimize={'enabled': False})
D1, D2, D3 = '2026-12-20', '2026-12-21', '2026-12-22'


def settle(st, day, long_mark, short_mark, *, mids=None, rate=.002, long_rate=0.0):
    rows, books = [], {}
    for i, (venue, mark) in enumerate([('bybit', long_mark), ('bitget', short_mark)]):
        rows.append(dict(venue=venue, underlying='SQQQ', symbol='SQQQUSDT', rate=rate if i else long_rate,
                         mark=mark, settlements_per_day=3, volume_usd_24h=1e7))
        if mids:
            books[venue, 'SQQQ'] = dict(bids=[[mids[i] - .1, 200]],
                                        asks=[[mids[i] + .1, 200]], age_s=.25)
    assert engine.run_day(CFG, st, day, rows, books=books or None)['status'] == 'ok'


def read(folder, name):
    with (folder / f'{name}.csv').open(encoding='utf-8-sig', newline='') as fh:
        return list(csv.DictReader(fh))


def test_legacy_export_marks_are_leg_specific_and_do_not_create_quotes(tmp_path):
    db = tmp_path / 'legacy.db'
    st = Store(db)
    settle(st, D1, 100, 100.1, mids=(99.8, 100.2))
    settle(st, D2, 105, 106)
    st.x('DROP TABLE IF EXISTS fill_quotes')  # 旧版只有成交和舍入的滑点日志
    st.close()
    before = db.read_bytes()
    team.export(db, D1, D2, tmp_path)
    assert db.read_bytes() == before
    pos = read(tmp_path, 'positions')
    legs = [r for r in pos if r['side'] != 'cash']
    assert [float(r['eod_mark']) for r in legs] == [100, 100.1, 105, 106]
    assert all(not r['eod_mark'] and not r['eod_mark_source'] for r in pos if r['side'] == 'cash')
    trades = read(tmp_path, 'trades')
    assert [float(r['eod_mark']) for r in trades] == [100, 100.1]
    assert {r['eod_mark_source'] for r in legs + trades} == {'market.mark'}
    for t in trades:
        assert t['fill_ref_source'] == 'missing_legacy'
        assert not t['fill_ref_mark'] and not t['slippage_usd'] and not t['post_fill_basis_usd']
    for cf in read(tmp_path, 'cashflows'):
        if cf['position_id'] != 'CASH':
            total = sum(float(r['leg_basis_usd']) for r in legs if r['day'] == cf['day'])
            assert total == pytest.approx(float(cf['basis_usd']), abs=2e-6)


def test_book_mid_separates_open_and_close_slippage_from_market_moves(tmp_path):
    db = tmp_path / 'paper.db'
    st = Store(db)
    settle(st, D1, 100, 100.1, mids=(99.8, 100.2))
    settle(st, D2, 105, 106)
    settle(st, D3, 110, 111, mids=(107, 108), rate=0)
    st.close()
    team.export(db, D1, D3, tmp_path)
    trades = read(tmp_path, 'trades')
    pos = [p for p in read(tmp_path, 'positions') if p['side'] != 'cash']
    assert [float(t['fill_ref_mark']) for t in trades] == [99.8, 100.2, 107, 108]
    assert [float(p['entry_ref_mark']) for p in pos] == [99.8, 100.2] * 2
    assert all(p['entry_ref_source'] == 'book_mid' for p in pos)
    assert [float(t['eod_mark']) for t in trades] == [100, 100.1, 110, 111]
    for t in trades:
        assert t['fill_ref_source'] == 'book_mid' and float(t['book_age_s']) == .25
        sign = 1 if t['side'] == 'long' else -1
        qty = sign * 10000 / float(t['entry_mark'])
        slip = float(t['slippage_usd'])
        assert slip == pytest.approx(abs(qty) * .1)
        if t['action'] == 'open':
            move = float(t['post_fill_basis_usd'])
            assert not t['pre_exit_basis_usd']
            assert move == pytest.approx(qty * (float(t['eod_mark']) - float(t['fill_ref_mark'])))
        else:
            move = float(t['pre_exit_basis_usd'])
            assert not t['post_fill_basis_usd']
            assert move == pytest.approx(qty * 2)
        assert move - slip == pytest.approx(float(t['leg_basis_usd']), abs=2e-9)
    for cf in read(tmp_path, 'cashflows'):
        if cf['position_id'] != 'CASH':
            total = sum(float(r['leg_basis_usd']) for r in pos + trades[2:] if r['day'] == cf['day'])
            assert total == pytest.approx(float(cf['basis_usd']), abs=2e-6)


def test_funding_is_local_snapshot_after_entry_through_exit(tmp_path):
    db = tmp_path / 'paper.db'
    st = Store(db)
    settle(st, D1, 38.76, 38.905, rate=.000494, long_rate=-.00167597)
    settle(st, D2, 40.425, 40.655, rate=.000202, long_rate=-.00438858)
    settle(st, D3, 41, 41, rate=0, long_rate=.000001)
    st.x('DROP TABLE IF EXISTS funding_ledger')  # 旧账无逐日明细
    st.close()
    team.export(db, D1, D3, tmp_path)
    opened, held, closed = [r for r in read(tmp_path, 'cashflows') if r['position_id'] != 'CASH']
    assert float(opened['funding_usd']) == 0 and not opened['settlement_id']
    assert float(held['funding_usd']) == pytest.approx(137.7174)
    assert float(closed['funding_usd']) == pytest.approx(-.03)
    assert [r['settlement_id'] for r in (held, closed)] == ['F1', 'F2']
    for r in (held, closed):
        assert r['funding_status'] == 'confirmed'  # v2.1 对非零入账的约束
        assert r['funding_source'] == 'snapshot_estimate'
        assert r['funding_record'] == 'legacy_market_reconstruction'
        assert r['settlement_scope'] == 'local_paper_batch'
        assert r['exchange_confirmation'] == 'unverified'
    assert all(not r['funding_source'] for r in read(tmp_path, 'cashflows')
               if r['position_id'] == 'CASH' or r['day'] == D1)
    for t in read(tmp_path, 'trades'):
        assert t['fill_ref_source'] == 'no_book' and not t['fill_ref_mark']


def test_invalid_or_stale_quote_is_not_a_reference(tmp_path):
    db = tmp_path / 'paper.db'
    st = Store(db)
    settle(st, D1, 100, 100.1, mids=(99.8, 100.2))
    st.x("UPDATE fill_quotes SET ask=? WHERE leg='long'", (float('inf'),))
    st.x("UPDATE fill_quotes SET book_age_s=16 WHERE leg='short'")
    st.close()
    team.export(db, D1, D1, tmp_path)
    for t in read(tmp_path, 'trades'):
        assert t['fill_ref_source'] == 'invalid_book'
        assert not t['fill_ref_mark'] and not t['slippage_usd']


def test_missing_prior_mark_cannot_wrap_to_last_export_day(tmp_path):
    db = tmp_path / 'paper.db'
    st = Store(db)
    settle(st, D1, 100, 100.1)
    settle(st, D2, 102, 102, mids=(101, 102), rate=0)
    st.close()
    with pytest.raises(SystemExit, match='开仓日'):
        team.export(db, D2, D2, tmp_path)


def test_export_prefers_booked_funding_including_zero_and_exit(tmp_path):
    start, hold, exit_day = '2030-02-01', '2030-02-02', '2030-02-03'
    db = tmp_path / 'paper.db'
    st = Store(db)
    settle(st, start, 100, 100)
    settle(st, hold, 100, 100)
    settle(st, exit_day, 100, 100, rate=0)
    # 模拟历史、快照混合的账本；当前引擎若已写入测试日估算，仅替换该临时账明细。
    st.x('DELETE FROM funding_ledger')
    st.x("INSERT INTO funding_ledger VALUES(?,1,0,'public_funding_history',1000,2000,'[]')", (hold,))
    st.x("INSERT INTO funding_ledger VALUES(?,1,-1.25,'snapshot_estimate',NULL,NULL,'[]')", (exit_day,))
    st.close()
    before = db.read_bytes()
    team.export(db, start, exit_day, tmp_path)
    assert db.read_bytes() == before
    opened, held, closed = [r for r in read(tmp_path, 'cashflows') if r['position_id'] != 'CASH']
    assert not opened['funding_record']
    assert [float(r['funding_usd']) for r in (held, closed)] == [0, -1.25]
    assert held['funding_source'] == 'public_funding_history'
    assert (held['funding_start_ms'], held['funding_end_ms']) == ('1000', '2000')
    assert closed['funding_source'] == 'snapshot_estimate' and not closed['funding_start_ms']
    assert closed['funding_status'] == 'confirmed' and closed['settlement_scope'] == 'local_paper_batch'
    assert all(r['funding_record'] == 'funding_ledger' and r['exchange_confirmation'] == 'unverified'
               for r in (held, closed))
