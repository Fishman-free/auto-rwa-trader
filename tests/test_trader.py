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
    assert r1["open_positions"] == 1 and abs(r1["nav"] - (100000 - 14.0)) < 1e-6
    pos = st.open_positions()[0]
    assert pos["long_venue"] == "binance" and abs(pos["notional"] - 10000.0) < 1e-9

    r2 = run_day(cfg, st, day="2026-12-02", rows=d1)
    # 空腿每结算收 0.05% × 3 次：当日资金费 +15 美元
    assert abs(r2["cash"] - (99986.0 + 15.0)) < 1e-6
    assert st.open_positions()[0]["funding_accrued"] == pytest.approx(15.0)

    # 信号消失 → 平仓，双腿退出费 14 美元
    d3 = [row("binance", "AAA", 0.0), row("bybit", "AAA", 0.0)]
    r3 = run_day(cfg, st, day="2026-12-03", rows=d3)
    assert r3["open_positions"] == 0 and abs(r3["cash"] - (100001.0 - 14.0)) < 1e-6
    closed = st.q("SELECT * FROM positions WHERE status='closed'")[0]
    assert closed["close_reason"] == "signal_gone"
    assert closed["realized_pnl"] == pytest.approx(15.0 - 14.0 - 14.0)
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
    # 资金费 2 天 × 30 美元 = 60，价格 -1000，进出费各 14
    assert closed["realized_pnl"] == pytest.approx(-1000.0 + 60.0 - 28.0)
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
    # 即使强制刷新，也不允许重复计息。
    assert run_day(cfg, st, day="2026-12-01", rows=d1, force=True)["status"] == "skipped"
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
        st.x("INSERT INTO candidates(day, underlying, long_venue, short_venue, gross_apr, "
             "cost_apr, net_apr, basis_bp, long_symbol, short_symbol, long_mark, short_mark) "
             "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
             (d, "AAA", "bybit", "binance", gross, 0.0, gross, 0.0,
              "AAAUSDT", "AAAUSDT", 100.0, 100.0))
        for venue, rate in (("bybit", 0.0), ("binance", gross / (365 * 3))):
            st.x("INSERT INTO market VALUES(?,?,?,?,?,?,?,?)",
                 (d, venue, "AAA", "AAAUSDT", rate, 3, 100.0, 1e7))
        st.x("INSERT INTO nav VALUES(?,?,?,?,?,?)", (d, 100000.0, 100000.0, 0.0, 0.0, ""))


def test_optimizer_freezes_before_future_evidence(tmp_path):
    st = Store(tmp_path / "t.db")
    cfg = cfg_tmp(open_threshold_apr=0.99, close_threshold_apr=0.02,
                  optimize={"enabled": True, "every_days": 7, "min_history_days": 21,
                            "window_days": 60, "improve_by": 0.10,
                            "grid": {"open_threshold_apr": [0.04, 0.99],
                                     "close_threshold_apr": [0.02],
                                     "max_positions": [2], "max_hold_days": [3]}})
    _seed_history(st)
    out = maybe_optimize(cfg, st, "2026-11-25")
    assert out and not out["adopted"]
    assert st.get_param("open_threshold_apr") is None
    assert st.q("SELECT adopted FROM optimize_log")[0]["adopted"] == 0
    assert st.q("SELECT phase FROM opt_rounds")[0][0] == 'sealed'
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
    out = maybe_optimize(cfg, st, "2026-11-25")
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
    assert s["summary"]["nav"] == pytest.approx(99986.0)
    assert len(s["positions"]) == 1 and s["candidates"]
    assert "forced-color-adjust" in PAGE and "fetch('/api/state'" in PAGE


# ---------------------------------------------------------------- 多策略
def test_strategy_registry_and_cfg():
    from rwa_trader import strategies
    assert strategies.ORDER == ["ma_netcarry", "yuan_v3b", "pan_h", "chen_s5", "f7_p0", "l1", "cr", "sim02"]
    base = load_config(ROOT / "config" / "config.json")
    a = strategies.strategy_cfg(base, "yuan_v3b")
    b = strategies.strategy_cfg(base, "pan_h")
    assert a["entry_filter"] == "gross" and a["fee_bp"] == 1.5 and a["max_hold_days"] == 42
    assert b["entry_filter"] == "persistent" and b["max_hold_days"] is None
    assert b["cost_horizon_days"] == 7
    assert base["open_threshold_apr"] == 0.08  # 基础配置不被改
    for sid in strategies.ORDER:
        m = strategies.meta(sid)
        assert m["owner"] and m["title"] and m["source"]
    try:
        strategies.strategy_cfg(base, "nope")
    except KeyError:
        pass
    else:
        raise AssertionError("未知策略应报错")


def test_entry_filters():
    from rwa_trader.engine import entry_ok, rank_value
    c = dict(gross_apr=0.30, net_apr=0.05, history_days=8, persistence=0.9, weak_week_apr=0.12)
    assert entry_ok(c, {"entry_filter": "net", "open_threshold_apr": 0.05})
    assert entry_ok(c, {"entry_filter": "gross", "open_threshold_apr": 0.25})
    assert entry_ok(c, {"entry_filter": "persistent", "open_threshold_apr": 0.0,
                        "min_history_days": 5, "persistence_min": 0.8})
    assert entry_ok(c, {"entry_filter": "weak_week", "open_threshold_apr": 0.10,
                        "min_history_days": 5})
    # 历史不够或持续性不足就不开
    c2 = dict(c, history_days=2)
    assert not entry_ok(c2, {"entry_filter": "persistent", "open_threshold_apr": 0.0,
                             "min_history_days": 5, "persistence_min": 0.8})
    c3 = dict(c, persistence=0.5)
    assert not entry_ok(c3, {"entry_filter": "persistent", "open_threshold_apr": 0.0,
                             "min_history_days": 5, "persistence_min": 0.8})
    assert rank_value(c, {"rank_by": "gross_apr"}) == 0.30
    assert rank_value(c, {"rank_by": "weak_week"}) == 0.12
    assert rank_value(c, {"rank_by": "net_apr"}) == 0.05


def test_history_metrics_from_store(tmp_path):
    st = Store(tmp_path / "t.db")
    cfg = cfg_tmp()
    # 先记 6 天历史：binance 0，bybit 0.0005 → 费差为正
    for i in range(6):
        d = f"2026-11-0{i + 1}"
        run_day(cfg, st, day=d, rows=[row("binance", "AAA", 0.0), row("bybit", "AAA", RATE)])
    # 第 7 天同方向：历史 6 天都为正
    r = run_day(cfg, st, day="2026-11-08",
                rows=[row("binance", "AAA", 0.0), row("bybit", "AAA", RATE)])
    st.close()
    assert r["status"] == "ok"
    st2 = Store(tmp_path / "t.db")
    cand = [dict(x) for x in st2.q(
        "SELECT * FROM candidates WHERE day='2026-11-08'")][0]
    assert cand["history_days"] == 6
    assert cand["persistence"] == pytest.approx(1.0)
    assert cand["weak_week_apr"] == pytest.approx(RATE * 3 * 365)
    st2.close()


def test_single_strategy_run(tmp_path, capsys):
    sys.path.insert(0, str(ROOT / "scripts"))
    import run_daily  # noqa: E402
    import json as _json
    rc = run_daily.main(["--strategy", "yuan_v3b", "--data-dir", str(tmp_path),
                         "--day", "2026-12-01",
                         "--fixture", str(FIXTURE)])
    out = _json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert rc == 0 and out["strategy"] == "yuan_v3b"
    assert (tmp_path / "yuan_v3b.db").exists()
    assert not (tmp_path / "ma_netcarry.db").exists()


def test_multi_state_lists_all_strategies(tmp_path):
    from rwa_trader.dashboard import build_multi_state
    base = load_config(ROOT / "config" / "config.json")
    cfg = strategies_strategy_cfg(base, "ma_netcarry")
    st = Store(tmp_path / "ma_netcarry.db")
    run_day(cfg, st, day="2026-12-01", rows=[row("binance", "AAA", 0.0), row("bybit", "AAA", RATE)])
    st.close()
    s = build_multi_state(tmp_path, base, "nope")  # 未知 id 回落到默认
    assert s["strategy_id"] == "ma_netcarry"
    assert len(s["strategy_options"]) == 8
    me = [o for o in s["strategy_options"] if o["id"] == "ma_netcarry"][0]
    assert me["day"] == "2026-12-01" and me["nav"] == pytest.approx(99986.0)
    others = [o for o in s["strategy_options"] if o["id"] != "ma_netcarry"]
    assert all(o["status"] == "未运行" for o in others)
    assert s["strategy_params"]["entry_filter"] == "net"


def strategies_strategy_cfg(base, sid):
    from rwa_trader import strategies
    return strategies.strategy_cfg(base, sid)
