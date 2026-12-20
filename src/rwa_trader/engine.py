"""每日主循环：取行情 → 发现信号 → 记账（资金费/基差/费用）→ 开平仓 → 净值 → 周度自优化。"""
from __future__ import annotations

import itertools
import json
import math
import os
import statistics
from datetime import date, datetime, timezone
from pathlib import Path

from . import execution, signals, venues

ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------- 配置
def load_config(path: str | Path | None = None) -> dict:
    p = Path(path) if path else ROOT / "config" / "config.json"
    with p.open(encoding="utf-8") as f:
        cfg = json.load(f)
    if os.environ.get("RWA_HTTP_PROXY"):
        cfg["proxy"] = os.environ["RWA_HTTP_PROXY"]
    return cfg


def active_params(cfg: dict, store) -> dict:
    """最近一次写入的参数（含自优化结果）覆盖配置默认值。"""
    rows = store.q("SELECT params FROM params ORDER BY day DESC LIMIT 1")
    if not rows:
        return dict(cfg)
    p = json.loads(rows[0]["params"])
    merged = dict(cfg)
    merged.update({k: v for k, v in p.items() if k in cfg.get('optimize', {}).get('grid', {})})
    if cfg.get('max_hold_days') and merged.get('max_hold_days'):
        merged['cost_horizon_days'] = merged['max_hold_days']
    return merged


def _days(a: str, b: str) -> int:
    return (date.fromisoformat(b) - date.fromisoformat(a)).days


# ---------------------------------------------------------------- 策略规则
def load_rate_history(store, exclude_day: str, lookback: int = 30) -> dict:
    """从 market 表取今天之前的每日年化资金费：{(venue, underlying): {day: annual}}。"""
    rows = store.q(
        "SELECT day, venue, underlying, rate, settlements_per_day FROM market "
        "WHERE day < ? ORDER BY day", (exclude_day,))
    hist: dict = {}
    for r in rows:
        hist.setdefault((r["venue"], r["underlying"]), {})[r["day"]] = (
            r["rate"] * r["settlements_per_day"] * 365.0)
    today = datetime.fromisoformat(exclude_day).date()
    for k in list(hist):
        keep = [d for d in hist[k] if (today - date.fromisoformat(d)).days <= lookback]
        hist[k] = {d: hist[k][d] for d in keep}
    return hist


def entry_ok(c: dict, cfg: dict) -> bool:
    """按策略的开仓口径判断一个候选。"""
    f = cfg.get("entry_filter", "net")
    thr = cfg.get("open_threshold_apr", 0.0)
    if f == "gross":
        return c["gross_apr"] >= thr
    if f == "persistent":
        hd = c.get("history_days") or 0
        return (c["net_apr"] >= thr and hd >= cfg.get("min_history_days", 5)
                and (c.get("persistence") or 0.0) >= cfg.get("persistence_min", 0.8))
    if f == "weak_week":
        w = c.get("weak_week_apr")
        hd = c.get("history_days") or 0
        return (w is not None and hd >= cfg.get("min_history_days", 5)
                and w >= thr and c["net_apr"] > 0)
    return c["net_apr"] >= thr


def rank_value(c: dict, cfg: dict) -> float:
    k = cfg.get("rank_by", "net_apr")
    if k == "gross_apr":
        return c["gross_apr"]
    if k == "weak_week":
        w = c.get("weak_week_apr")
        return w if w is not None else -9e9
    return c["net_apr"]


# ---------------------------------------------------------------- 单日
def run_day(cfg: dict, store, day: str | None = None, rows: list[dict] | None = None,
            fixture: str | None = None, force: bool = False, *, books=None, snapshot=None) -> dict:
    if cfg.get('mode') != 'paper':
        raise ValueError('只支持模拟账户')
    day = day or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if rows is None and snapshot is None:
        if fixture:
            rows = venues.load_fixture(Path(fixture))
        else:
            from .realtime import capture
            snapshot = capture(cfg)
    # Serialize scheduler and dashboard, including the idempotency check.
    with store.db:
        store.db.execute('BEGIN IMMEDIATE')
        return _settle(cfg, store, day, rows, books, snapshot)


def _settle(cfg, store, day, rows, books, snapshot):
    started = datetime.now(timezone.utc).isoformat(timespec="seconds")
    cfg = active_params(cfg, store)
    if store.q("SELECT 1 FROM nav WHERE day>=?", (day,)):
        return {"day": day, "status": "skipped", "note": "该日已记账，不重复扣费与计息"}
    store.x("INSERT OR REPLACE INTO runs VALUES(?,?,?,?)", (day, started, "running", ""))
    errors: list[str] = []

    if snapshot is not None:
        from . import realtime
        fresh = realtime.settlement_snapshot(snapshot)
        rows, books = fresh['rows'], fresh['books']
        if not set(cfg['venues']).issubset(fresh['status']) or not realtime.ready(fresh):
            errors.append('行情未就绪，逐所报价或深度覆盖率不足 90%，暂缓结算')
    elif books is not None:
        rows = [r for r in rows if r.get('age_s', 0) <= 15 and r.get('rate_age_s', 0) <= 150]
    available = {(r['venue'], r['underlying']) for r in rows}
    missing = {(p[leg], p['underlying']) for p in store.open_positions()
               for leg in ('long_venue','short_venue')} - available
    if not rows or missing:
        errors.append(f'行情不完整，暂缓结算，缺少持仓腿：{sorted(missing)}')
    if errors:
        store.log(day, 'error', errors[0])
        store.x("UPDATE runs SET status='failed', note=? WHERE day=?", ("; ".join(errors), day))
        return {"day": day, "status": "failed", "errors": errors}

    for r in rows:
        store.x("INSERT OR REPLACE INTO market VALUES(?,?,?,?,?,?,?,?)",
                (day, r["venue"], r["underlying"], r["symbol"], r["rate"],
                 r["settlements_per_day"], r["mark"], r.get("volume_usd_24h") or 0.0))
    hist = load_rate_history(store, day)
    cands = signals.find_candidates(rows, cfg, history=hist)
    for c in cands[:100]:
        store.x("INSERT OR REPLACE INTO candidates(day, underlying, long_venue, short_venue, "
                "gross_apr, cost_apr, net_apr, basis_bp, long_symbol, short_symbol, long_mark, "
                "short_mark, history_days, persistence, weak_week_apr) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (day, c["underlying"], c["long_venue"], c["short_venue"], c["gross_apr"],
                 c["cost_apr"], c["net_apr"], c["basis_bp"], c["long_symbol"],
                 c["short_symbol"], c["long_mark"], c["short_mark"],
                 c.get("history_days"), c.get("persistence"), c.get("weak_week_apr")))
    lookup = {(r["venue"], r["underlying"]): r for r in rows}
    capital = float(cfg["capital_usd"])
    prev = store.nav_series(1)
    cash = float(prev[0]["cash"]) if prev else capital

    # 1) 已持仓：资金费、盯市
    for p in store.open_positions():
        s = lookup.get((p["short_venue"], p["underlying"]))
        l = lookup.get((p["long_venue"], p["underlying"]))
        fund = 0.0
        ppnl = p["price_pnl"] or 0.0
        if s and l and p["entry_long_mark"]:
            fund = p["notional"] * (s["rate"] * s["settlements_per_day"]
                                    - l["rate"] * l["settlements_per_day"])
            ppnl = (p["notional"] * (l["mark"] / p["entry_long_mark"] - 1.0)
                    + p["notional"] * (1.0 - s["mark"] / p["entry_short_mark"]))
        cash += fund
        store.x("UPDATE positions SET funding_accrued=?, price_pnl=? WHERE id=?",
                (p["funding_accrued"] + fund, ppnl, p["id"]))

    # 2) 平仓：到期或信号衰减
    remaining = {}  # 本账户本次日结的逐档余量，平仓与随后开仓共用。
    by_u = {c["underlying"]: c for c in cands}
    for p in store.open_positions():
        age = _days(p["entry_day"], day)
        c = by_u.get(p["underlying"])
        reason = None
        if cfg.get("max_hold_days") and age >= cfg["max_hold_days"]:
            reason = "max_hold"
        elif c is not None and c["net_apr"] < cfg["close_threshold_apr"]:
            reason = "signal_faded"
        elif (c is None
              and (p["short_venue"], p["underlying"]) in lookup
              and (p["long_venue"], p["underlying"]) in lookup):
            reason = "signal_gone"
        if not reason:
            continue
        marks = {leg: lookup[p[leg+'_venue'], p['underlying']]['mark'] for leg in ('long', 'short')}
        legs = execution.match(p, p['notional'], cfg, books, opening=False, marks=marks,
                               remaining=remaining)
        if not legs:
            store.log(day, 'warn', f"{p['underlying']} 深度不足或滑点超限，暂缓双腿平仓")
            continue
        exit_fee = sum(f['fee'] for f in legs)
        pnl = execution.price_pnl(p, legs[0]['mark'], legs[1]['mark'])
        cash += pnl - exit_fee
        realized = p["funding_accrued"] + pnl - p["entry_fee"] - exit_fee
        store.x("""UPDATE positions SET status='closed', exit_day=?, exit_fee=?, price_pnl=?,
                   realized_pnl=?, close_reason=? WHERE id=?""",
                (day, exit_fee, pnl, realized, reason, p["id"]))
        execution.record(store, day, p['id'], 'close', legs)
        store.log(day, "info", f"close {p['underlying']} {p['long_venue']}/{p['short_venue']} "
                               f"{reason} pnl={realized:.2f}")

    # 3) 开仓：净 carry 达标、仓位与单所上限
    open_pos = store.open_positions()
    exposure: dict[str, float] = {}
    for p in open_pos:
        exposure[p["long_venue"]] = exposure.get(p["long_venue"], 0.0) + p["notional"]
        exposure[p["short_venue"]] = exposure.get(p["short_venue"], 0.0) + p["notional"]
    holds = {p["underlying"] for p in open_pos}
    notional = capital * cfg["position_pct"]
    pool = [c for c in cands if entry_ok(c, cfg)]
    pool.sort(key=lambda c: rank_value(c, cfg), reverse=True)
    for c in pool:
        if len(open_pos) >= cfg["max_positions"]:
            break
        if c["underlying"] in holds:
            continue
        if (exposure.get(c["long_venue"], 0.0) + notional > capital * cfg["max_venue_pct"]
                or exposure.get(c["short_venue"], 0.0) + notional > capital * cfg["max_venue_pct"]):
            continue
        legs = execution.match(c, notional, cfg, books, opening=True, remaining=remaining,
                               marks={'long': c['long_mark'], 'short': c['short_mark']})
        if not legs:
            store.log(day, 'warn', f"{c['underlying']} 深度不足或滑点超限，跳过双腿开仓")
            continue
        entry_fee = sum(f['fee'] for f in legs)
        cash -= entry_fee
        cur = store.db.execute("""INSERT INTO positions(underlying,long_venue,short_venue,
            notional,entry_day,entry_long_mark,entry_short_mark,entry_fee)
            VALUES(?,?,?,?,?,?,?,?)""",
            (c["underlying"], c["long_venue"], c["short_venue"], notional, day,
             legs[0]['mark'], legs[1]['mark'], entry_fee))
        pid = cur.lastrowid
        pnl = notional * (c['long_mark']/legs[0]['mark'] - c['short_mark']/legs[1]['mark'])
        store.x('UPDATE positions SET price_pnl=? WHERE id=?', (pnl, pid))
        execution.record(store, day, pid, 'open', legs)
        open_pos.append({"underlying": c["underlying"], "notional": notional})
        exposure[c["long_venue"]] = exposure.get(c["long_venue"], 0.0) + notional
        exposure[c["short_venue"]] = exposure.get(c["short_venue"], 0.0) + notional
        holds.add(c["underlying"])
        store.log(day, "info", f"open {c['underlying']} long {c['long_venue']} short "
                               f"{c['short_venue']} gross={c['gross_apr']:.2%} net={c['net_apr']:.2%}")

    # 4) 净值
    open_pos = store.open_positions()
    unreal = sum(p["price_pnl"] or 0.0 for p in open_pos)
    gross = sum(2.0 * p["notional"] for p in open_pos)
    nav = cash + unreal
    store.x("INSERT OR REPLACE INTO nav VALUES(?,?,?,?,?,?)",
            (day, nav, cash, unreal, gross, ""))
    store.x("UPDATE runs SET status='ok', note=? WHERE day=?", ("; ".join(errors), day))

    # 5) 自优化
    opt = None
    if cfg.get("optimize", {}).get("enabled") and not cfg.get("optimize_locked"):
        opt = maybe_optimize(cfg, store, day)
    return {"day": day, "status": "ok", "nav": nav, "cash": cash,
            "unrealized": unreal, "gross_exposure": gross,
            "open_positions": len(open_pos), "candidates": len(cands),
            "errors": errors, "optimized": opt}


# ---------------------------------------------------------------- 自优化
def _simulate(hist: list[tuple[str, list[dict]]], cfg: dict, p: dict) -> dict:
    """在历史候选上回放一套参数。费差按建仓日 gross_apr 持续到平仓计；不含价格波动。"""
    capital = float(cfg["capital_usd"])
    notional = capital * p["position_pct"]
    fee_rate = (cfg["fee_bp"] + cfg["slippage_bp"]) / 1e4 * 2  # 两条腿各一边
    open_: dict[str, dict] = {}
    rets, trades = [], 0
    for day, cands in hist:
        by = {c["underlying"]: c for c in cands}
        r = 0.0
        for u in list(open_):
            pos = open_[u]
            r += pos["notional"] / capital * pos["gross_apr"] / 365.0
            age = _days(pos["day"], day)
            c = by.get(u)
            mh = p.get("max_hold_days")
            if (mh and age >= mh) or (c and c["net_apr"] < p.get("close_threshold_apr", 0.0)):
                cost = pos["notional"] * fee_rate
                r -= cost / capital
                trades += 1
                open_.pop(u)
        ranked = sorted([c for c in cands if entry_ok(c, p)],
                        key=lambda c: rank_value(c, p), reverse=True)
        for c in ranked:
            if len(open_) >= p["max_positions"]:
                break
            if c["underlying"] in open_:
                continue
            cost = notional * fee_rate
            r -= cost / capital
            open_[c["underlying"]] = {"day": day, "notional": notional,
                                      "gross_apr": c["gross_apr"]}
        rets.append(r)
    if len(rets) < 2:
        return {"sharpe": 0.0, "total_return": sum(rets), "trades": trades}
    sd = statistics.pstdev(rets)
    sharpe = (statistics.fmean(rets) / sd * math.sqrt(365)) if sd > 1e-12 else 0.0
    return {"sharpe": sharpe, "total_return": sum(rets), "trades": trades}


def load_history(store, window_days: int) -> list[tuple[str, list[dict]]]:
    days = [r["day"] for r in store.q(
        "SELECT DISTINCT day FROM candidates ORDER BY day DESC LIMIT ?", (window_days,))][::-1]
    out = []
    for d in days:
        rows = store.q("SELECT * FROM candidates WHERE day=? ORDER BY net_apr DESC", (d,))
        out.append((d, [dict(x) for x in rows]))
    return out


def maybe_optimize(cfg: dict, store, day: str) -> dict | None:
    o = cfg["optimize"]
    days = [r["day"] for r in store.q("SELECT DISTINCT day FROM candidates ORDER BY day")]
    if len(days) < o["min_history_days"]:
        return None
    last = store.q("SELECT day FROM optimize_log ORDER BY day DESC LIMIT 1")
    if last and _days(last[0]["day"], day) < o["every_days"]:
        return None
    hist = load_history(store, o["window_days"])
    cur = _simulate(hist, cfg, cfg)
    keys = list(o["grid"])
    best_p, best = dict(cfg), cur
    for combo in itertools.product(*(o["grid"][k] for k in keys)):
        p = dict(cfg)
        p.update(dict(zip(keys, combo)))
        m = _simulate(hist, cfg, p)
        if m["trades"] == 0:
            continue
        if m["sharpe"] > best["sharpe"] + 1e-9:
            best_p, best = p, m
    adopt = bool(best is not cur and best["sharpe"] > cur["sharpe"] * (1 + o["improve_by"]))
    detail = {"current": cur, "best": best, "grid": o["grid"], "days": len(hist)}
    store.x("INSERT INTO optimize_log VALUES(?,?,?,?,?,?)",
            (day, json.dumps({k: best_p[k] for k in keys}, ensure_ascii=False),
             int(adopt), cur["sharpe"], best["sharpe"],
             json.dumps(detail, ensure_ascii=False)))
    if adopt:
        store.save_params(day, best_p, "optimizer")
        store.log(day, "info", f"optimizer adopted: sharpe {cur['sharpe']:.3f} -> "
                               f"{best['sharpe']:.3f} params={json.dumps({k: best_p[k] for k in keys})}")
    else:
        store.log(day, "info", f"optimizer kept current (sharpe {cur['sharpe']:.3f}, "
                               f"best {best['sharpe']:.3f})")
    return {"adopted": adopt, "current_sharpe": cur["sharpe"], "best_sharpe": best["sharpe"]}
