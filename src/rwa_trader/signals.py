"""信号发现：同一底层在两个场所的资金费差 → 做空高费率腿、做多低费率腿的年化净 carry。

口径：
  gross_apr = (rate_short × 日结算次数_short − rate_long × 日结算次数_long) × 365
  cost_apr  = 往返成本 / 预计持有天数 × 365；往返成本 = 4 边 × (taker 费 + 滑点)
  net_apr   = gross_apr − cost_apr
只对成交额达标的两腿配对；方向取毛费率差最大的一侧。
"""
from __future__ import annotations

from itertools import permutations
from datetime import date, timedelta

from . import guarded


def leg_fee_bp(cfg: dict, venue: str | None = None, underlying: str | None = None) -> float:
    """单腿吃单费：先按「场所:标的」覆盖，再按场所覆盖，最后回落全局 fee_bp。

    trade.xyz（Hyperliquid）官方只有成长模式 0.9 bp 与标准模式 9 bp 两档，
    现用 3/5 bp 无出处；按 2026-12 复核，57 个 HL 合约里 56 个是 0.9 bp，MSTR 是 9 bp。
    """
    if venue:
        sym = (cfg.get("venue_symbol_fee_bp") or {}).get(f"{venue}:{underlying}") if underlying else None
        if sym is not None:
            return float(sym)
        v = (cfg.get("venue_fee_bp") or {}).get(venue)
        if v is not None:
            return float(v)
    return float(cfg["fee_bp"])


def roundtrip_cost_bp(cfg: dict, long_venue: str | None = None,
                      short_venue: str | None = None, underlying: str | None = None) -> float:
    """双腿往返成本（bp）：2 次进出 × (两腿手续费 + 2 × 滑点)。"""
    if long_venue is None and short_venue is None:
        return 4.0 * (cfg["fee_bp"] + cfg["slippage_bp"])
    fees = leg_fee_bp(cfg, long_venue, underlying) + leg_fee_bp(cfg, short_venue, underlying)
    return 2.0 * (fees + 2.0 * cfg["slippage_bp"])


def cost_apr(cfg: dict, hold_days: float, long_venue: str | None = None,
             short_venue: str | None = None, underlying: str | None = None) -> float:
    return roundtrip_cost_bp(cfg, long_venue, short_venue, underlying) / 1e4 * 365.0 / max(hold_days or 14, 1.0)


def annual_funding(row: dict) -> float:
    return row["rate"] * row["settlements_per_day"] * 365.0


def _enrich(cand: dict, history: dict | None, lookback: int = 14):
    """补历史量：history_days / persistence / weak_week_apr（不含今天）。"""
    cand.update(history_days=0, persistence=None, weak_week_apr=None)
    if not history:
        return cand
    ls = history.get((cand["long_venue"], cand["underlying"])) or {}
    ss = history.get((cand["short_venue"], cand["underlying"])) or {}
    common = sorted(set(ls) & set(ss))[-lookback:]
    if not common:
        return cand
    diffs = [ss[d] - ls[d] for d in common]
    cand["history_days"] = len(diffs)
    cand["persistence"] = sum(1 for x in diffs if x > 0) / len(diffs)
    last7 = diffs[-7:]
    prev7 = diffs[:-7][-7:]
    means = [sum(last7) / len(last7)]
    if prev7:
        means.append(sum(prev7) / len(prev7))
    cand["weak_week_apr"] = min(means)
    return cand


def historical_edge(c, cfg, history, day):
    """前十四个完整日期，不能跳过最近缺失日、偷用更早的记录。"""
    if not history or not day or abs(c['basis_bp']) > cfg['max_basis_bp']:
        return False
    if min(c['long_volume'], c['short_volume']) < cfg['min_volume_usd_24h']:
        return False
    end = date.fromisoformat(day)
    days = [(end - timedelta(days=i)).isoformat() for i in range(14, 0, -1)]
    legs = [history.get((c[k+'_venue'], c['underlying']), {}) for k in ('long','short')]
    if not all(d in leg for leg in legs for d in days):
        return False
    _enrich(c, history)
    if c['weak_week_apr'] <= 0:
        return False
    forecast = c['weak_week_apr'] if cfg['forecast']=='weak' else sum(legs[1][d]-legs[0][d] for d in days)/14
    c['cost_apr'] += cfg.get('hurdle', 0.)
    c['net_apr'] = forecast - c['cost_apr']
    return True


def find_candidates(rows: list[dict], cfg: dict, history: dict | None = None, *, day=None, held=None,
                    screen=None, past=None) -> list[dict]:
    by: dict[str, dict[str, dict]] = {}
    for r in rows:
        if not r.get("ok", True):
            continue
        v = r.get("volume_usd_24h") or 0.0
        if cfg.get('entry_filter') != 'guarded' and v and v < cfg["min_volume_usd_24h"]:
            continue
        by.setdefault(r["underlying"], {})[r["venue"]] = r

    hold = cfg.get("cost_horizon_days") or cfg.get("max_hold_days") or 14
    out = []
    for u, legs in by.items():
        if len(legs) < 2:
            continue
        best = None
        for sv, lv in permutations(sorted(legs), 2):
            s, l = legs[sv], legs[lv]
            gross = annual_funding(s) - annual_funding(l)
            if gross <= 0:
                continue
            c_apr = cost_apr(cfg, hold, lv, sv, u)
            basis_bp = (s["mark"] / l["mark"] - 1.0) * 1e4 if l["mark"] else 0.0
            cand: dict = dict(underlying=u, long_venue=lv, short_venue=sv,
                        gross_apr=gross, cost_apr=c_apr, net_apr=gross - c_apr,
                        long_mark=l["mark"], short_mark=s["mark"],
                        basis_bp=basis_bp,
                        long_symbol=l["symbol"], short_symbol=s["symbol"],
                        long_volume=l.get("volume_usd_24h") or 0.0,
                        short_volume=s.get("volume_usd_24h") or 0.0)
            if cfg.get('entry_filter') == 'guarded':
                reason = guarded.qualify(cand, cfg, past or {})
                if screen is not None:
                    screen[reason] = screen.get(reason, 0) + 1
                if reason != 'passed':
                    continue
            if cfg.get('entry_filter') == 'two_weeks':
                if not historical_edge(cand, cfg, history, day):
                    continue
                if held is not None:
                    held[u, lv, sv] = cand
            if best is None or cand['net_apr'] > best['net_apr']:
                best = cand
        if best:
            out.append(best if cfg.get('entry_filter') == 'guarded' else _enrich(best, history))
    out.sort(key=lambda c: c["net_apr"], reverse=True)
    return out
