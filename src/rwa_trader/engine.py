"""每日主循环：取行情 → 发现信号 → 记账（资金费/基差/费用）→ 开平仓 → 净值 → 周度自优化。"""
from __future__ import annotations

import itertools
import json
import math
import os
import statistics
from datetime import date, datetime, timezone
from pathlib import Path

from . import execution, guarded, settlements, signals, venues
from .risk import PortfolioRisk, reduction_plan

ROOT = Path(__file__).resolve().parents[2]
TUNABLE = {'open_threshold_apr', 'close_threshold_apr', 'max_positions', 'max_hold_days'}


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
    grid = cfg.get('optimize', {}).get('grid', {})
    allowed = TUNABLE.intersection(grid) if cfg.get('strategy') == 'ma_netcarry' else grid
    merged.update({k: v for k, v in p.items() if k in allowed})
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
    if f == 'two_weeks':
        return c['history_days'] == 14 and c['weak_week_apr'] > 0 and c['net_apr'] > thr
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


def review_due(cfg, store, day):
    interval = cfg.get('review_days', 1)
    if interval == 1:
        return True
    first = store.q('SELECT min(day) FROM nav')[0][0]
    return not first or _days(first, day) % interval == 0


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
    plan: dict[int, settlements.Funding] = {}

    required = {(p[leg], p['underlying']) for p in store.open_positions()
                for leg in ('long_venue', 'short_venue')}

    def checked_market(rows, books):
        if snapshot is not None:
            from . import realtime
            fresh = realtime.settlement_snapshot(snapshot)
            rows, books = fresh['rows'], fresh['books']
            if not set(cfg['venues']).issubset(fresh['status']) or not realtime.ready(fresh):
                errors.append('行情未就绪，逐所报价或深度覆盖率不足 90%，暂缓结算')
        elif books is not None:
            rows = [r for r in rows if r.get('age_s', 0) <= 15 and r.get('rate_age_s', 0) <= 150]
        missing = required - {(r['venue'], r['underlying']) for r in rows}
        if not rows or missing:
            errors.append(f'行情不完整，暂缓结算，缺少持仓腿：{sorted(missing)}')
        return rows, books

    rows, books = checked_market(rows, books)
    if not errors:
        try:
            plan = settlements.prepare_funding(store, day, started, rows,
                                               live=snapshot is not None, proxy=cfg.get('proxy', ''))
        except settlements.FundingDeferred as exc:
            errors.append(str(exc))
        if snapshot is not None and any(item.start_ms is not None for item in plan.values()):
            # 历史接口可能耗时超过盘口有效期，写账前按原始采集时钟重新筛选。
            rows, books = checked_market(rows, books)
    if errors:
        store.log(day, 'error', errors[0])
        store.x("UPDATE runs SET status='failed', note=? WHERE day=?", ("; ".join(errors), day))
        return {"day": day, "status": "failed", "errors": errors,
                "retry_market": snapshot is not None and bool(plan)}

    for r in rows:
        store.x("INSERT OR REPLACE INTO market VALUES(?,?,?,?,?,?,?,?)",
                (day, r["venue"], r["underlying"], r["symbol"], r["rate"],
                 r["settlements_per_day"], r["mark"], r.get("volume_usd_24h") or 0.0))
    hist = load_rate_history(store, day)
    pairs = {}
    screen = {}
    past = guarded.history(store, day) if cfg.get('entry_filter') == 'guarded' else None
    cands = signals.find_candidates(rows, cfg, history=hist, day=day, held=pairs, screen=screen, past=past)
    review = review_due(cfg, store, day)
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
    store.record_funding(day, plan)
    for p in store.open_positions():
        s = lookup.get((p["short_venue"], p["underlying"]))
        l = lookup.get((p["long_venue"], p["underlying"]))
        fund = plan[p['id']].amount
        ppnl = p["price_pnl"] or 0.0
        if s and l and p["entry_long_mark"]:
            ppnl = (p["notional"] * (l["mark"] / p["entry_long_mark"] - 1.0)
                    + p["notional"] * (1.0 - s["mark"] / p["entry_short_mark"]))
        cash += fund
        store.x("UPDATE positions SET funding_accrued=?, price_pnl=? WHERE id=?",
                (p["funding_accrued"] + fund, ppnl, p["id"]))

    # 2) 平仓：到期或信号衰减
    remaining = {}  # 本账户本次日结的逐档余量，平仓与随后开仓共用。
    by_u = {c["underlying"]: c for c in cands}
    expired = set()
    risk = PortfolioRisk(cfg) if cfg.get('strategy') in ('ma_netcarry', 'sim02') else None
    risk_code = 'SIM-02' if cfg.get('strategy') == 'sim02' else 'SIM-01'
    positions = store.open_positions()
    margins = reduction_plan(cfg, positions)
    reducing = bool(margins)
    used = math.fsum(margins.values())
    if reducing:
        # 旧仓整对退出，保证金贡献大者优先；只有两腿都成交才释放额度。
        positions.sort(key=lambda p: (-margins[p['id']], p['id']))
        store.log(day, 'warn', f'{risk_code} 旧仓快损 {used:.2f} 超预算，今日只减仓')
    for p in positions:
        age = _days(p["entry_day"], day)
        c = by_u.get(p["underlying"])
        reason = None
        if risk and reducing and used > risk.budget:
            reason = 'risk_reduce'
        elif cfg.get("max_hold_days") and age >= cfg["max_hold_days"]:
            reason = "max_hold"
            if cfg.get('fixed_term'):
                expired.add(p['underlying'])
        elif cfg.get('fixed_term') or not review:
            continue
        elif past is not None:
            # 按原腿判断；开仓费用已发生，不再从续持收益扣第二次。
            long, short = (lookup[p[k+'_venue'], p['underlying']] for k in ('long', 'short'))
            carry = signals.annual_funding(short) - signals.annual_funding(long)
            basis = short['mark'] / long['mark']
            entry = p['entry_short_mark'] / p['entry_long_mark']
            if round((basis - entry) * 1e4, 9) >= cfg['adverse_basis_bp']:
                reason = 'basis_stop'
            elif carry <= 0:
                reason = 'carry_reversal'
            elif carry < cfg['close_threshold_apr']:
                reason = 'carry_decay'
        elif cfg.get('entry_filter') == 'two_weeks':
            held = pairs.get((p['underlying'], p['long_venue'], p['short_venue']))
            if cfg.get('incremental'):
                if not held or held['weak_week_apr'] <= cfg['hurdle']:
                    reason = 'carry_lost'
            elif not held or held is not c or not entry_ok(held, cfg):
                reason = 'weekly_exit'
        elif cfg.get('strategy') == 'ma_netcarry' and c is not None:
            u, lv, sv = p['underlying'], p['long_venue'], p['short_venue']
            gross = signals.annual_funding(lookup[sv, u]) - signals.annual_funding(lookup[lv, u])
            cost = signals.cost_apr(cfg, cfg.get('cost_horizon_days') or cfg['max_hold_days'], lv, sv, u)
            if gross - cost < cfg['close_threshold_apr']:
                reason = 'signal_faded'
        elif c is not None and c["net_apr"] < cfg["close_threshold_apr"]:
            reason = "signal_faded"
        elif (c is None
              and (p["short_venue"], p["underlying"]) in lookup
              and (p["long_venue"], p["underlying"]) in lookup):
            reason = "signal_gone"
        if not reason:
            continue
        if past is not None:
            expired.add(p['underlying'])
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
        if reducing:
            used -= margins[p['id']]
        store.log(day, "info", f"close {p['underlying']} {p['long_venue']}/{p['short_venue']} "
                               f"{reason} pnl={realized:.2f}")

    # 3) 开仓：净 carry 达标、仓位与单所上限
    open_pos = store.open_positions()
    floating = 0.
    if risk:
        for r in store.q('SELECT nav FROM nav ORDER BY day'):
            risk.settle(r['nav'])
    exposure: dict[str, float] = {}
    for p in open_pos:
        if risk:
            risk.add(p['underlying'], p['long_venue'], p['short_venue'], p['notional'])
            floating += p['price_pnl'] or 0.
        exposure[p["long_venue"]] = exposure.get(p["long_venue"], 0.0) + p["notional"]
        exposure[p["short_venue"]] = exposure.get(p["short_venue"], 0.0) + p["notional"]
    holds = {p["underlying"] for p in open_pos}
    target = capital * cfg["position_pct"]
    pool = [c for c in cands if not reducing and review and c['underlying'] not in expired and entry_ok(c, cfg)]
    pool.sort(key=lambda c: rank_value(c, cfg), reverse=True)
    for c in pool:
        if len(open_pos) >= cfg["max_positions"]:
            break
        if c["underlying"] in holds:
            continue
        if risk and not risk.allows(cash + floating):
            store.log(day, 'warn', risk_code + ' 日结回撤超限，停止新开仓')
            break
        notional = risk.size(c['underlying'], target) if risk else target
        if risk and notional <= 0:
            store.log(day, 'warn', risk_code + ' 快损预算已用尽，停止新开仓')
            break
        if (exposure.get(c["long_venue"], 0.0) + notional > capital * cfg["max_venue_pct"]
                or exposure.get(c["short_venue"], 0.0) + notional > capital * cfg["max_venue_pct"]):
            continue
        # match 只替换触及的盘口侧；试算被拒时不提交其余量。
        pending = remaining.copy() if risk else remaining
        legs = execution.match(c, notional, cfg, books, opening=True, remaining=pending,
                               marks={'long': c['long_mark'], 'short': c['short_mark']})
        if not legs:
            if past is not None:
                screen['depth_or_slippage'] = screen.get('depth_or_slippage', 0) + 1
            store.log(day, 'warn', f"{c['underlying']} 深度不足或滑点超限，跳过双腿开仓")
            continue
        if past is not None and not guarded.executable(c, legs, cfg):
            screen['execution_cost'] = screen.get('execution_cost', 0) + 1
            store.log(day, 'info', f"{c['underlying']} 实际盘口滑点复核后净费差不足，拒开")
            continue
        entry_fee = sum(f['fee'] for f in legs)
        pnl = notional * (c['long_mark']/legs[0]['mark'] - c['short_mark']/legs[1]['mark'])
        if risk:
            if not risk.allows(cash - entry_fee + (floating + pnl)):
                store.log(day, 'warn', f"{c['underlying']} 计入成交成本后日结回撤超限，拒开")
                continue
            remaining = pending
            floating += pnl
        cash -= entry_fee
        cur = store.db.execute("""INSERT INTO positions(underlying,long_venue,short_venue,
            notional,entry_day,entry_long_mark,entry_short_mark,entry_fee)
            VALUES(?,?,?,?,?,?,?,?)""",
            (c["underlying"], c["long_venue"], c["short_venue"], notional, day,
             legs[0]['mark'], legs[1]['mark'], entry_fee))
        pid = cur.lastrowid
        store.x('UPDATE positions SET price_pnl=? WHERE id=?', (pnl, pid))
        execution.record(store, day, pid, 'open', legs)
        if risk:
            risk.add(c['underlying'], c['long_venue'], c['short_venue'], notional)
            if notional < target:
                store.log(day, 'info', f"{c['underlying']} 快损限仓：每腿 {target:.2f} → {notional:.2f} USD")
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
    result = {"day": day, "status": "ok", "nav": nav, "cash": cash,
              "unrealized": unreal, "gross_exposure": gross,
              "open_positions": len(open_pos), "candidates": len(cands),
              "errors": errors, "optimized": opt}
    if risk:
        risk.settle(nav)
        result['risk'] = risk.report()
        store.log(day, 'info', risk_code + ' risk ' + json.dumps(result['risk']))
    if cfg.get('entry_filter') == 'guarded':
        result['screen'] = screen
        store.log(day, 'info', 'SIM-02 screen ' + json.dumps(screen))
    return result


# ---------------------------------------------------------------- 自优化
def load_history(store, window_days: int, asof: str = '9999-12-31') -> list:
    """合并候选、日结和市场日历；预计算每腿日费率、价格与当日候选排序。"""
    # 仅有费率的预热日不进入回放；有候选或日结的缺价日仍保留并拒绝采纳。
    days = store.q('''SELECT day FROM candidates WHERE day<=? UNION
                      SELECT day FROM market WHERE day<=? AND mark>0 UNION
                      SELECT day FROM nav WHERE day<=? ORDER BY day DESC LIMIT ?''',
                   (asof, asof, asof, window_days))
    if not days:
        return []
    hist = {r['day']: ({}, []) for r in reversed(days)}
    bounds = (days[-1]['day'], asof)
    for r in store.q('SELECT * FROM market WHERE day BETWEEN ? AND ?', bounds):
        mark, rate, n = r['mark'], r['rate'], r['settlements_per_day']
        if (mark and mark > 0 and n and n > 0 and rate is not None
                and math.isfinite(mark) and math.isfinite(rate * n)):
            hist[r['day']][0][r['underlying'], r['venue']] = (mark, rate * n)
    for r in store.q('SELECT day, underlying, long_venue, short_venue FROM candidates '
                     'WHERE day BETWEEN ? AND ?', bounds):
        market, pool = hist[r['day']]
        u, lv, sv = r['underlying'], r['long_venue'], r['short_venue']
        long, short = market.get((u, lv)), market.get((u, sv))
        gross = (short[1] - long[1]) * 365 if long and short else None
        pool.append((u, lv, sv, gross))
    return [(day, market, sorted(pool, key=lambda c: c[3] or 0, reverse=True))
            for day, (market, pool) in hist.items()]


def _simulate(hist: list, cfg: dict, p: dict) -> dict:
    """SIM-01：每笔用实际限仓后的名义记账，日结先收付资金费再平开；窗口末清仓计费。"""
    risk = PortfolioRisk(cfg)  # 训练和留出各自空仓起算，网格不得改变本金、保证金和风险线。
    capital = cash = nav = risk.capital
    target = capital * cfg['position_pct']
    limit = capital * cfg['max_venue_pct']
    hold = p['max_hold_days']

    def pair_cost(u, lv, sv):
        return signals.cost_apr(p, hold or p.get('cost_horizon_days') or 14, lv, sv, u)

    positions, exposure, returns = {}, {}, []
    trades = 0
    max_fast50 = max_venue = 0.
    error = None
    for day, market, pool in hist:
        if not market or any(gross is None for _, _, _, gross in pool):
            error = f'missing_market:{day}'
            break
        last = day == hist[-1][0]
        # 场所和合约费率不同，按净费差选仓，不能按毛费差提前截断。
        net_by_u = {u: gross - pair_cost(u, lv, sv) for u, lv, sv, gross in pool}
        risk.reset_positions()
        unreal = 0.
        for u, (opened, lv, sv, lp, sp, fee_u, notional) in list(positions.items()):
            long, short = market.get((u, lv)), market.get((u, sv))
            if not long or not short:
                error = f'missing_leg:{day}:{u}'
                break
            cash += notional * (short[1] - long[1])
            pnl = notional * (long[0] / lp - short[0] / sp)
            held_net = (short[1] - long[1]) * 365 - pair_cost(u, lv, sv)
            close = ((hold and _days(opened, day) >= hold) or u not in net_by_u
                     or held_net < p['close_threshold_apr'])
            if close or last:
                cash += pnl - fee_u
                trades += int(close)  # 不用期末强平凑成交样本
                del positions[u]
                for v in (lv, sv):
                    exposure[v] -= notional
            else:
                unreal += pnl
                risk.add(u, lv, sv, notional)
        if error:
            break
        for u, lv, sv, _ in sorted(pool, key=lambda c: net_by_u[c[0]], reverse=True):
            if last or len(positions) >= p['max_positions'] or net_by_u[u] < p['open_threshold_apr']:
                break
            if u in positions:
                continue
            notional = risk.size(u, target)
            if notional <= 0 or not risk.allows(cash + unreal):
                break
            if max(exposure.get(lv, 0), exposure.get(sv, 0)) + notional > limit:
                continue
            fee_u = notional * signals.roundtrip_cost_bp(p, lv, sv, u) / 2e4
            if not risk.allows(cash - fee_u + unreal):
                continue
            positions[u] = day, lv, sv, market[u, lv][0], market[u, sv][0], fee_u, notional
            risk.add(u, lv, sv, notional)
            cash -= fee_u
            for v in (lv, sv):
                exposure[v] = exposure.get(v, 0) + notional
        prev, nav = nav, cash + unreal
        if not math.isfinite(nav) or nav <= 0:
            nav, error = prev, f'invalid_nav:{day}'
            break
        risk.settle(nav)
        report = risk.report()
        max_fast50 = max(max_fast50, report['fast50_pct'])
        max_venue = max(max_venue, report['worst_venue_pct'])
        returns.append(nav / prev - 1)
    sd = statistics.pstdev(returns) if returns else 0.
    sharpe = statistics.fmean(returns) / sd * math.sqrt(365) if sd > 1e-12 else 0.
    failed = risk.daily_dd > risk.dd_limit or max_fast50 > risk.fast_limit
    return dict(sharpe=sharpe, total_return=nav / capital - 1, max_drawdown=risk.daily_dd,
                max_fast50_pct=max_fast50, worst_venue_pct=max_venue, hourly_max_drawdown=None,
                joint_status='failed' if failed else 'unverified',
                trades=trades, error=error)


def maybe_optimize(cfg: dict, store, day: str) -> dict | None:
    """只在时间靠前的训练段选一个组合，后段独立空仓起算，只能否决。"""
    o = cfg["optimize"]
    if cfg.get('optimize_locked') or not o.get('enabled', True):
        return None
    last = store.q("SELECT day FROM optimize_log ORDER BY day DESC LIMIT 1")
    if last and _days(last[0]["day"], day) < o["every_days"]:
        return None
    days = store.q('SELECT DISTINCT day FROM candidates WHERE day<=? ORDER BY day DESC LIMIT ?',
                   (day, o['min_history_days']))
    if len(days) < o['min_history_days']:
        return None
    hist = load_history(store, o['window_days'], day)
    n = max(7, len(hist) // 3)
    train, validation = hist[:-n], hist[-n:]
    if len(train) < 2:
        return None
    baseline = _simulate(train, cfg, cfg)
    limits = PortfolioRisk(cfg)
    grid = {k: v for k, v in o['grid'].items() if k in TUNABLE}
    keys = list(grid)
    best_p, winner = cfg, baseline
    if not baseline['error']:
        for combo in itertools.product(*grid.values()):
            p = {**cfg, **dict(zip(keys, combo))}
            m = _simulate(train, cfg, p)
            if (not m['error'] and m['trades'] >= 2 and m['total_return'] > 0
                    and m['sharpe'] > winner['sharpe'] + 1e-9):
                best_p, winner = p, m

    cur = _simulate(validation, cfg, cfg)
    best = _simulate(validation, cfg, best_p) if best_p is not cfg else cur
    reasons = list(dict.fromkeys(m['error'] for m in (baseline, cur, best) if m['error']))
    if _days(hist[0][0], hist[-1][0]) != len(hist) - 1:
        reasons.append('missing_day')
    if best_p is cfg or winner['sharpe'] <= max(0., baseline['sharpe']) * (1 + o['improve_by']):
        reasons.append('no_train_improvement')
    if best['trades'] < 2:
        reasons.append('validation_trades')
    if best['total_return'] <= max(0., cur['total_return']):
        reasons.append('validation_return')
    if best['sharpe'] <= max(.5, cur['sharpe'] * (1 + o['improve_by'])):
        reasons.append('validation_sharpe')
    # 保留额外回撤至多 5 bp 的独立约束。两段只要已知超限，就不能采纳。
    if winner['max_drawdown'] > limits.dd_limit:
        reasons.append('train_drawdown')
    if best['max_drawdown'] > min(limits.dd_limit, cur['max_drawdown'] + .0005):
        reasons.append('validation_drawdown')
    for stage, metrics in (('train', winner), ('validation', best)):
        if metrics['max_fast50_pct'] > limits.fast_limit:
            reasons.append(stage + '_fast50')
    adopt = not reasons
    chosen = {k: best_p[k] for k in keys}
    detail = dict(current=cur, best=best, grid=grid, days=len(hist), reasons=reasons,
                  baseline_params={k: cfg[k] for k in keys},
                  train=dict(start=train[0][0], end=train[-1][0], baseline=baseline, candidate=winner),
                  validation=dict(start=validation[0][0], end=validation[-1][0], baseline=cur, candidate=best))
    store.x("INSERT INTO optimize_log VALUES(?,?,?,?,?,?)",
            (day, json.dumps(chosen, ensure_ascii=False),
             int(adopt), cur["sharpe"], best["sharpe"],
             json.dumps(detail, ensure_ascii=False)))
    if adopt:
        store.save_params(day, chosen, 'optimizer')
    decision = 'adopted' if adopt else 'kept current: ' + ', '.join(reasons)
    store.log(day, 'info', f"optimizer {decision}; validation sharpe {cur['sharpe']:.3f} -> "
                           f"{best['sharpe']:.3f} params={json.dumps(chosen)}")
    return dict(adopted=adopt, current_sharpe=cur['sharpe'], best_sharpe=best['sharpe'], reasons=reasons)
