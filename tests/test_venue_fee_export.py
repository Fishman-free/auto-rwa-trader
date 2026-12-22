"""按所费率与团队三表导出：Hyperliquid 费率档位、双腿计费、三表与净值复原。"""
import csv
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from rwa_trader import signals  # noqa: E402
from rwa_trader.engine import load_config, run_day  # noqa: E402
from rwa_trader.store import Store  # noqa: E402
import export_team_tables as team  # noqa: E402

RATE = 0.0005


def row(venue, u, rate, mark=100.0, vol=1e7, spd=3, symbol=None):
    return dict(venue=venue, underlying=u, symbol=symbol or f"{u}USDT", rate=rate,
                settlements_per_day=spd, mark=mark, volume_usd_24h=vol, ok=True)


def cfg_tmp(**over):
    cfg = load_config(ROOT / "config" / "config.json")
    cfg.update(dict(capital_usd=100000.0, position_pct=0.10, max_positions=2,
                    max_venue_pct=0.30, open_threshold_apr=0.05, close_threshold_apr=0.02,
                    max_hold_days=14, fee_bp=5.0, slippage_bp=2.0,
                    optimize={"enabled": False}))
    cfg.update(over)
    return cfg


def test_venue_fee_precedence():
    cfg = cfg_tmp()
    assert signals.leg_fee_bp(cfg, "binance", "AAA") == 5.0
    assert signals.leg_fee_bp(cfg, "hyperliquid", "AAA") == 0.9
    assert signals.leg_fee_bp(cfg, "hyperliquid", "MSTR") == 9.0  # 标准模式
    assert signals.leg_fee_bp(cfg, None) == 5.0
    # 默认两腿仍等于原 4 ×（费 + 滑点）
    assert signals.roundtrip_cost_bp(cfg) == pytest.approx(4 * (5.0 + 2.0))
    assert signals.roundtrip_cost_bp(cfg, "binance", "bybit", "AAA") == pytest.approx(28.0)
    # 空 HL、多 binance：2 ×（0.9 + 5 + 2×2）
    assert signals.roundtrip_cost_bp(cfg, "binance", "hyperliquid", "AAA") == pytest.approx(19.8)
    assert signals.roundtrip_cost_bp(cfg, "binance", "hyperliquid", "MSTR") == pytest.approx(36.0)


def test_hyperliquid_leg_charges_its_own_fee(tmp_path):
    st = Store(tmp_path / "t.db")
    cfg = cfg_tmp()
    rows = [row("binance", "AAA", 0.0), row("hyperliquid", "AAA", RATE, symbol="xyz:AAA")]
    r = run_day(cfg, st, day="2026-12-01", rows=rows)
    # binance 腿 5+2=7 bp → 7 美元；hyperliquid 腿 0.9+2=2.9 bp → 2.9 美元
    assert r["open_positions"] == 1
    assert r["nav"] == pytest.approx(100000 - 7.0 - 2.9)
    fees = [x["fee"] for x in st.q("SELECT fee FROM fills ORDER BY rowid")]
    assert fees == pytest.approx([7.0, 2.9])


def test_export_rebuilds_team_tables(tmp_path):
    db = tmp_path / "ma_netcarry.db"
    st = Store(db)
    cfg = cfg_tmp()
    d1 = [row("binance", "AAA", 0.0), row("hyperliquid", "AAA", RATE, symbol="xyz:AAA")]
    run_day(cfg, st, day="2026-12-01", rows=d1)
    run_day(cfg, st, day="2026-12-02", rows=d1)
    d3 = [row("binance", "AAA", 0.0), row("hyperliquid", "AAA", 0.0, symbol="xyz:AAA")]
    run_day(cfg, st, day="2026-12-03", rows=d3)
    st.close()

    out = tmp_path / "out"
    n = team.export(db, "2026-12-01", "2026-12-03", out, cfg=cfg)
    assert n == dict(days=3, trades=4, positions=7, cashflows=6)

    def read(name):
        with (out / name).open(encoding="utf-8-sig", newline="") as fh:
            return list(csv.DictReader(fh))

    tr, pos, cf, nav = read("trades.csv"), read("positions.csv"), read("cashflows.csv"), read("daily_nav.csv")
    assert [t["action"] for t in tr] == ["open", "open", "close", "close"]
    assert tr[2]["entry_mark"] == tr[0]["entry_mark"] and tr[2]["exit_mark"] == tr[0]["entry_mark"]
    # 保证金按 config.margin_leverage，AAA 走 default=10 倍
    legs = [r for r in pos if r["side"] != "cash"]
    assert {r["margin_usd"] for r in legs} == {"1000.000000"}
    # 资金费按 engine 同式重算，与仓位累计一致
    fund = sum(float(r["funding_usd"]) for r in cf if r["position_id"] != "CASH")
    assert fund == pytest.approx(15.0)
    # 本金 + 各仓位净额 = 末日净值
    net = sum(float(r["net_usd"]) for r in cf if r["position_id"] != "CASH")
    assert 100000.0 + net == pytest.approx(float(nav[-1]["nav"]), abs=1e-6)
    # 开仓日不计资金费，12-02 起才有结算记录
    assert all(float(r["funding_usd"]) == 0.0 for r in cf if r["day"] == "2026-12-01")
    assert any(r["funding_status"] == "confirmed" for r in cf if r["day"] == "2026-12-02")


def test_export_rejects_missing_nav(tmp_path):
    db = tmp_path / "ma_netcarry.db"
    st = Store(db)
    run_day(cfg_tmp(), st, day="2026-12-01",
            rows=[row("binance", "AAA", 0.0), row("hyperliquid", "AAA", RATE, symbol="xyz:AAA")])
    st.close()
    with pytest.raises(SystemExit):
        team.export(db, "2026-12-01", "2026-12-02", tmp_path / "out", cfg=cfg_tmp())
