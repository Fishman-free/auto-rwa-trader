# -*- coding: utf-8 -*-
"""把纸面账户库导出成团队格式的三张核心表 + 每日净值。

输出（与 modules/02_funding_mechanism/artifacts/tables/w5_paper_3d 同结构）：
  trades.csv      交易表（按合约腿展开，含 action=open/close、exit_mark）
  positions.csv   日末持仓表（含 margin_usd / reserve_usd / deployed_usd 三列）
  cashflows.csv   逐日现金流表（含 exit_cost_usd、funding_status、settlement_id）
  daily_nav.csv   逐日净值

口径：
  - 交易腿取 fills 表；平仓沿用开仓的美元名义，entry_mark 取原建仓价、exit_mark 取平仓价。
  - 资金费按 engine 同一公式从 market 表逐日重算：notional ×（空腿费率×次数 − 多腿费率×次数），
    开仓当日不计（先结算旧仓、再开新仓）。
  - 基差损益取日末盯市累计价格损益的差分；平仓日取已实现值。
  - 保证金按 config.margin_leverage（杠杆 ETF 5 倍、其余 10 倍），备用金按 reserve_pct，已部署 = 保证金。
  - modeled_fee_usd / modeled_slippage_usd 是配置口径的模型成本（fee_bp、slippage_bp），
    与实际扣费不同：实际成本看 cashflows 的 entry_cost_usd / exit_cost_usd。

用法：
  python scripts/export_team_tables.py --db data/paper/ma_netcarry.db \\
      --start 2026-12-20 --end 2026-12-22 --out build/w5_paper_3d --source paper_ma_netcarry
"""
from __future__ import annotations

import argparse
import csv
import json
import sqlite3
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def _days(start: str, end: str) -> list[str]:
    a, b = date.fromisoformat(start), date.fromisoformat(end)
    out = []
    while a <= b:
        out.append(a.isoformat())
        a += timedelta(days=1)
    return out


def load_config(path: str | Path | None = None) -> dict:
    p = Path(path) if path else ROOT / "config" / "config.json"
    return json.loads(p.read_text(encoding="utf-8"))


def leverage(cfg: dict, underlying: str) -> float:
    m = cfg.get("margin_leverage") or {}
    return float(m.get(underlying, m.get("default", 10)))


def export(db: Path, start: str, end: str, out: Path, *, source: str | None = None,
           cfg: dict | None = None, max_days: int = 120) -> dict:
    cfg = cfg or load_config()
    fee_bp, slip_bp = float(cfg["fee_bp"]), float(cfg["slippage_bp"])
    days = _days(start, end)
    if len(days) > max_days:
        raise SystemExit(f"区间过长：{len(days)} 天，最多 {max_days} 天")
    out.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(Path(db).resolve().as_uri() + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    pos = {r["id"]: dict(r) for r in con.execute("select * from positions")}
    fills = [dict(r) for r in con.execute("select * from fills order by rowid")]
    nav = {r["day"]: dict(r) for r in con.execute("select * from nav where day between ? and ?",
                                                 (start, end))}
    marks = {(r["day"], r["venue"], r["underlying"]): r["mark"]
             for r in con.execute("select day, venue, underlying, mark from market "
                                  "where day between ? and ?", (start, end))}
    sym = {(r["day"], r["venue"], r["underlying"]): r["symbol"]
           for r in con.execute("select day, venue, underlying, symbol from market "
                                "where day between ? and ?", (start, end))}
    rate = {(r["day"], r["venue"], r["underlying"]): (r["rate"], r["settlements_per_day"])
            for r in con.execute("select day, venue, underlying, rate, settlements_per_day "
                                 "from market where day between ? and ?", (start, end))}
    missing_nav = [d for d in days if d not in nav]
    if missing_nav:
        raise SystemExit(f"nav 表缺少这些日期的结算：{missing_nav}")
    source = source or f"paper_{Path(db).stem}"

    def instrument(p, leg, day):
        v = p["long_venue"] if leg == "long" else p["short_venue"]
        s = sym.get((day, v, p["underlying"])) or p["underlying"]
        return f"{v}:{s}"

    # ---------------- trades ----------------
    trades, tid = [], 0
    for f in fills:
        if not (start <= f["day"] <= end):
            continue
        tid += 1
        p = pos[f["position_id"]]
        notional = p["notional"]
        row = dict(day=f["day"], trade_id=f"T{tid:03d}", position_id=f"P{f['position_id']:03d}",
                   instrument_id=instrument(p, f["leg"], f["day"]), side=f["leg"],
                   notional_usd=f"{notional:.6f}", entry_mark=f"{f['mark']:.8f}",
                   modeled_fee_usd=f"{notional * fee_bp / 1e4:.6f}",
                   modeled_slippage_usd=f"{notional * slip_bp / 1e4:.6f}",
                   source_pair_id=f["position_id"], source=source,
                   action=f["side"], exit_mark="")
        if f["side"] == "close":
            key = "entry_long_mark" if f["leg"] == "long" else "entry_short_mark"
            row["entry_mark"] = f"{p[key]:.8f}"
            row["exit_mark"] = f"{f['mark']:.8f}"
        trades.append(row)
    if not trades:
        raise SystemExit("区间内没有成交")

    def ppnl(p, day):
        """该日末累计价格损益（相对建仓价）；平仓日取已实现值。"""
        if p["status"] == "closed" and day == p["exit_day"]:
            return p["price_pnl"]
        lm = marks.get((day, p["long_venue"], p["underlying"]))
        sm = marks.get((day, p["short_venue"], p["underlying"]))
        if lm is None or sm is None:
            return 0.0
        return p["notional"] * (lm / p["entry_long_mark"] - sm / p["entry_short_mark"])

    def active_days(p):
        last = p["exit_day"] if p["status"] == "closed" and p["exit_day"] in days else days[-1]
        if p["entry_day"] not in days:
            return []
        i, j = days.index(p["entry_day"]), days.index(last)
        return days[i:j + 1]

    act = {i: active_days(p) for i, p in pos.items()}
    # ---------------- funding / basis ----------------
    funding, basis = {d: {} for d in days}, {d: {} for d in days}
    prev = {i: 0.0 for i in pos}
    for d in days:
        for i, p in pos.items():
            if d not in act[i]:
                continue
            cur = ppnl(p, d)
            basis[d][i] = cur - prev[i]
            prev[i] = cur
            if d > p["entry_day"]:
                s = rate.get((d, p["short_venue"], p["underlying"]))
                l = rate.get((d, p["long_venue"], p["underlying"]))
                funding[d][i] = p["notional"] * (s[0] * s[1] - l[0] * l[1]) if s and l else 0.0

    # ---------------- cashflows ----------------
    cf = []
    for d in days:
        for i, p in pos.items():
            if d not in act[i]:
                continue
            day_trades = [t["trade_id"] for t in trades
                          if t["day"] == d and t["position_id"] == f"P{i:03d}"]
            closing = p["status"] == "closed" and d == p["exit_day"]
            fund, bas = round(funding[d].get(i, 0.0), 6), round(basis[d].get(i, 0.0), 6)
            if closing:
                entry_cost, exit_cost = 0.0, round(p["exit_fee"], 6)
            else:
                entry_cost = p["entry_fee"] if d == p["entry_day"] else 0.0
                exit_cost = 0.0
            net = round(fund + bas - entry_cost - exit_cost, 6)
            cf.append(dict(day=d, position_id=f"P{i:03d}", funding_usd=f"{fund:.6f}",
                           interest_usd="0", basis_usd=f"{bas:.6f}",
                           entry_cost_usd=f"{entry_cost:.6f}", rebalance_cost_usd="0",
                           exit_cost_usd=f"{exit_cost:.6f}", net_usd=f"{net:.6f}",
                           source_trades=";".join(day_trades),
                           funding_status=("confirmed" if fund != 0 else ""),
                           settlement_id=(f"F{days.index(d)}" if fund != 0 else "")))
        cf.append(dict(day=d, position_id="CASH", funding_usd="0", interest_usd="0", basis_usd="0",
                       entry_cost_usd="0", rebalance_cost_usd="0", exit_cost_usd="0", net_usd="0",
                       source_trades="", funding_status="", settlement_id=""))

    # ---------------- positions ----------------
    rows = []
    for d in days:
        for i, p in pos.items():
            if d not in act[i] or (p["status"] == "closed" and d == p["exit_day"]):
                continue
            for leg in ("long", "short"):
                signed = p["notional"] if leg == "long" else -p["notional"]
                margin = p["notional"] / leverage(cfg, p["underlying"])
                reserve = margin * float(cfg.get("reserve_pct") or 0.0)
                tid_open = next(t["trade_id"] for t in trades
                                if t["day"] == p["entry_day"] and t["position_id"] == f"P{i:03d}"
                                and t["side"] == leg)
                rows.append(dict(day=d, position_id=f"P{i:03d}",
                                 instrument_id=instrument(p, leg, d), side=leg,
                                 signed_notional_usd=f"{signed:.6f}", spot_usd="0",
                                 margin_usd=f"{margin:.6f}",
                                 reserve_usd=f"{reserve:.6f}" if reserve else "0",
                                 deployed_usd=f"{margin + reserve:.6f}", book_cash_usd="",
                                 source_trade=tid_open))
        day_rows = [r for r in rows if r["day"] == d]
        tot = sum(float(r["margin_usd"]) + float(r["reserve_usd"]) for r in day_rows)
        rows.append(dict(day=d, position_id="CASH", instrument_id="USD", side="cash",
                         signed_notional_usd="", spot_usd="0", margin_usd=f"{tot:.6f}",
                         reserve_usd="0", deployed_usd=f"{tot:.6f}",
                         book_cash_usd=f"{nav[d]['nav']:.6f}", source_trade=""))

    def write(name, data, fields=None):
        fields = fields or list(data[0])
        with (out / name).open("w", encoding="utf-8-sig", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=fields, lineterminator="\r\n")
            w.writeheader()
            w.writerows(data)

    write("trades.csv", trades)
    write("positions.csv", rows)
    write("cashflows.csv", cf)
    with (out / "daily_nav.csv").open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh, lineterminator="\r\n")
        w.writerow(["day", "nav", "cash", "unrealized", "gross_exposure", "note"])
        for d in days:
            w.writerow([d, f"{nav[d]['nav']:.6f}", f"{nav[d]['cash']:.6f}",
                        f"{nav[d]['unrealized']:.6f}", f"{nav[d]['gross_exposure']:.6f}",
                        nav[d].get("note") or ""])
    return dict(days=len(days), trades=len(trades), positions=len(rows), cashflows=len(cf))


def main(argv=None):
    ap = argparse.ArgumentParser(description="导出团队格式三张核心表")
    ap.add_argument("--db", required=True, help="纸面账户库，例如 data/paper/ma_netcarry.db")
    ap.add_argument("--start", required=True, help="起始日 YYYY-MM-DD")
    ap.add_argument("--end", required=True, help="结束日 YYYY-MM-DD")
    ap.add_argument("--out", required=True, help="输出目录")
    ap.add_argument("--source", default=None, help="source 列，默认 paper_<库名>")
    ap.add_argument("--config", default=None, help="配置文件，默认 config/config.json")
    a = ap.parse_args(argv)
    r = export(Path(a.db), a.start, a.end, Path(a.out), source=a.source,
               cfg=load_config(a.config))
    print(json.dumps(r, ensure_ascii=False))


if __name__ == "__main__":
    main()
