"""RWA 永续交易机器人：信号、记账、风控上限、自优化、看板状态。"""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rwa_trader import signals  # noqa: E402
from rwa_trader.engine import load_config, maybe_optimize, run_day  # noqa: E402
from rwa_trader.store import Store  # noqa: E402

FIXTURE = ROOT / "data" / "fixtures" / "snapshot_2026-12-20.json"
RATE = 0.0005  # 每次结算 0.05%：毛年化 0.0005×3×365 = 54.75%，14 天摊薄成本 7.3%


def row(venue, u, rate, mark=100.0, vol=1e7, spd=3):
    return dict(venue=venue, underlying=u, symbol=f"{u}USDT", rate=rate,
                settlements_per_day=spd, mark=mark, volume_usd_24h=vol, ok=True)


def cfg_tmp(**over):
    cfg = load_config(ROOT / "config" / "config.json")
    cfg.update(dict(capital_usd=100000.0, position_pct=0.10, max_positions=2,
                    max_venue_pct=0.30, open_threshold_apr=0.05, close_threshold_apr=0.02,
                    max_hold_days=14, fee_bp=5.0, slippage_bp=2.0,
                    optimize={"enabled": False}))
    cfg.update(over)
    return cfg


# ---------------------------------------------------------------- 信号
def test_gross_and_net_carry_direction():
    cfg = cfg_tmp()
    rows = [row("binance", "AAA", 0.0), row("bybit", "AAA", RATE)]
    c = signals.find_candidates(rows, cfg)[0]
    # 正费率方向空头收费率：做空 bybit，做多 binance
    assert c["long_venue"] == "binance" and c["short_venue"] == "bybit"
    assert abs(c["gross_apr"] - RATE * 3 * 365) < 1e-12
    assert abs(c["cost_apr"] - 4 * 7e-4 * 365 / 14) < 1e-12
    assert abs(c["net_apr"] - (c["gross_apr"] - c["cost_apr"])) < 1e-12


def test_single_venue_and_thin_volume_excluded():
    cfg = cfg_tmp()
    assert signals.find_candidates([row("binance", "AAA", 0.0001)], cfg) == []
    thin = [row("binance", "AAA", 0.0, vol=1000.0), row("bybit", "AAA", RATE, vol=1000.0)]
    assert signals.find_candidates(thin, cfg) == []


def test_fixture_has_candidates():
    if not FIXTURE.exists():
        pytest.skip("fixture missing")
    cfg = load_config(ROOT / "config" / "config.json")
    rows = json.loads(FIXTURE.read_text(encoding="utf-8"))
    c = signals.find_candidates(rows, cfg)
    assert c and c[0]["net_apr"] >= c[-1]["net_apr"]
    assert all(x["long_venue"] != x["short_venue"] for x in c)


# ---------------------------------------------------------------- 引擎记账
def test_open_funding_close_accounting(tmp_path):
    st = Store(tmp_path / "t.db")
    cfg = cfg_tmp()
    d1 = [row("binance", "AAA", 0.0), row("bybit", "AAA", RATE)]
    r1 = run_day(cfg, st, day="2026-12-01", rows=d1)
    assert r1["open_positions"] == 1 and abs(r1["nav"] - (100000 - 7.0)) < 1e-6
    pos = st.open_positions()[0]
    assert pos["long_venue"] == "binance" and abs(pos["notional"] - 10000.0) < 1e-9

    r2 = run_day(cfg, st, day="2026-12-02", rows=d1)
    # 空腿每结算收 0.05% × 3 次：当日资金费 +15 美元
    assert abs(r2["cash"] - (99993.0 + 15.0)) < 1e-6
    assert st.open_positions()[0]["funding_accrued"] == pytest.approx(15.0)

    # 信号消失 → 平仓，退出费 7 美元
    d3 = [row("binance", "AAA", 0.0), row("bybit", "AAA", 0.0)]
    r3 = run_day(cfg, st, day="2026-12-03", rows=d3)
    assert r3["open_positions"] == 0 and abs(r3["cash"] - (100008.0 - 7.0)) < 1e-6
    closed = st.q("SELECT * FROM positions WHERE status='closed'")[0]
    assert closed["close_reason"] == "signal_gone"
    assert closed["realized_pnl"] == pytest.approx(15.0 - 7.0 - 7.0)
    st.close()


def test_max_hold_and_price_pnl(tmp_path):
    st = Store(tmp_path / "t.db")
    cfg = cfg_tmp(max_hold_days=2)
    rate = 0.001  # 2 天摊薄成本 51.1%，毛 109.5% 仍过门槛
    d1 = [row("binance", "AAA", 0.0), row("bybit", "AAA", rate)]
    run_day(cfg, st, day="2026-12-01", rows=d1)
    d2 = [row("binance", "AAA", 0.0, mark=90.0), row("bybit", "AAA", rate, mark=100.0)]
    r2 = run_day(cfg, st, day="2026-12-02", rows=d2)
    pos = st.open_positions()[0]
    # 多腿（binance）跌 10% → -1000；空腿价不动
    assert pos["price_pnl"] == pytest.approx(-1000.0)
    assert r2["unrealized"] == pytest.approx(-1000.0)
    r3 = run_day(cfg, st, day="2026-12-03", rows=d2)
    closed = st.q("SELECT * FROM positions WHERE status='closed' ORDER BY id DESC")[0]
    assert closed["close_reason"] == "max_hold"
    # 资金费 2 天 × 30 美元 = 60，价格 -1000，进出费各 7
    assert closed["realized_pnl"] == pytest.approx(-1000.0 + 60.0 - 14.0)
    st.close()


def test_venue_cap_and_max_positions(tmp_path):
    st = Store(tmp_path / "t.db")
    cfg = cfg_tmp(max_positions=5, max_venue_pct=0.15)
    rows = [row("binance", "AAA", 0.0), row("bybit", "AAA", RATE),
            row("binance", "BBB", 0.0), row("bybit", "BBB", RATE),
            row("gate", "CCC", 0.0), row("bybit", "CCC", RATE)]
    r = run_day(cfg, st, day="2026-12-01", rows=rows)
    # 每仓 1 万美元；binance / bybit 各限 1.5 万 → 只能开 1 仓
    assert r["open_positions"] == 1
    st.close()


def test_max_positions_limit(tmp_path):
    st = Store(tmp_path / "t.db")
    cfg = cfg_tmp(max_positions=1, max_venue_pct=0.90)
    rows = [row("binance", "AAA", 0.0), row("bybit", "AAA", RATE),
            row("binance", "BBB", 0.0), row("bybit", "BBB", RATE)]
    r = run_day(cfg, st, day="2026-12-01", rows=rows)
    assert r["open_positions"] == 1
    st.close()


def test_same_day_rerun_is_skipped(tmp_path):
    st = Store(tmp_path / "t.db")
    cfg = cfg_tmp()
    d1 = [row("binance", "AAA", 0.0), row("bybit", "AAA", RATE)]
    run_day(cfg, st, day="2026-12-01", rows=d1)
    again = run_day(cfg, st, day="2026-12-01", rows=d1)
    assert again["status"] == "skipped"
    assert len(st.q("SELECT * FROM nav")) == 1
    assert st.q("SELECT COUNT(*) c FROM positions")[0]["c"] == 1
    # force 才重跑
    assert run_day(cfg, st, day="2026-12-01", rows=d1, force=True)["status"] == "ok"
    st.close()


def test_no_market_data_is_failed_not_silent(tmp_path):
    st = Store(tmp_path / "t.db")
    cfg = cfg_tmp()
    r = run_day(cfg, st, day="2026-12-01", rows=[])
    assert r["status"] == "failed"
    assert st.q("SELECT * FROM runs WHERE day='2026-12-01'")[0]["status"] == "failed"
    st.close()


# ---------------------------------------------------------------- 自优化
def _seed_history(st, days=25, gross=0.5):
    for i in range(days):
        d = f"2026-11-{i + 1:02d}"
        st.x("INSERT INTO candidates VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
             (d, "AAA", "bybit", "binance", gross, 0.0, gross, 0.0,
              "AAAUSDT", "AAAUSDT", 100.0, 100.0))
        st.x("INSERT INTO nav VALUES(?,?,?,?,?,?)", (d, 100000.0, 100000.0, 0.0, 0.0, ""))


def test_optimizer_adopts_better_params(tmp_path):
    st = Store(tmp_path / "t.db")
    cfg = cfg_tmp(open_threshold_apr=0.99, close_threshold_apr=0.02,
                  optimize={"enabled": True, "every_days": 7, "min_history_days": 21,
                            "window_days": 60, "improve_by": 0.10,
                            "grid": {"open_threshold_apr": [0.04, 0.99],
                                     "close_threshold_apr": [0.02],
                                     "max_positions": [2], "max_hold_days": [3]}})
    _seed_history(st)
    out = maybe_optimize(cfg, st, "2026-12-20")
    assert out["adopted"] is True
    assert st.get_param("open_threshold_apr") == 0.04
    assert st.q("SELECT adopted FROM optimize_log")[0]["adopted"] == 1
    st.close()


def test_optimizer_keeps_current_when_no_gain(tmp_path):
    st = Store(tmp_path / "t.db")
    cfg = cfg_tmp(open_threshold_apr=0.04,
                  optimize={"enabled": True, "every_days": 7, "min_history_days": 21,
                            "window_days": 60, "improve_by": 0.10,
                            "grid": {"open_threshold_apr": [0.04, 0.99],
                                     "close_threshold_apr": [0.02],
                                     "max_positions": [2], "max_hold_days": [3]}})
    _seed_history(st)
    out = maybe_optimize(cfg, st, "2026-12-20")
    assert out["adopted"] is False
    assert st.q("SELECT adopted FROM optimize_log")[0]["adopted"] == 0
    st.close()


# ---------------------------------------------------------------- 看板
def test_dashboard_state(tmp_path):
    from rwa_trader.dashboard import PAGE, build_state
    db = tmp_path / "t.db"
    st = Store(db)
    cfg = cfg_tmp()
    run_day(cfg, st, day="2026-12-01", rows=[row("binance", "AAA", 0.0),
                                             row("bybit", "AAA", RATE)])
    st.close()
    s = build_state(db, load_config(ROOT / "config" / "config.json"))
    assert s["summary"]["day"] == "2026-12-01"
    assert s["summary"]["nav"] == pytest.approx(99993.0)
    assert len(s["positions"]) == 1 and s["candidates"]
    assert "forced-color-adjust" in PAGE and "fetch('/api/state'" in PAGE
