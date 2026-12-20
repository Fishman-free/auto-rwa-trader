"""信号发现：同一底层在两个场所的资金费差 → 做空高费率腿、做多低费率腿的年化净 carry。

口径：
  gross_apr = (rate_short × 日结算次数_short − rate_long × 日结算次数_long) × 365
  cost_apr  = 往返成本 / 预计持有天数 × 365；往返成本 = 4 边 × (taker 费 + 滑点)
  net_apr   = gross_apr − cost_apr
只对成交额达标的两腿配对；方向取毛费率差最大的一侧。
"""
from __future__ import annotations

from itertools import permutations


def roundtrip_cost_bp(cfg: dict) -> float:
    return 4.0 * (cfg["fee_bp"] + cfg["slippage_bp"])


def cost_apr(cfg: dict, hold_days: float) -> float:
    return roundtrip_cost_bp(cfg) / 1e4 * 365.0 / max(hold_days or 14, 1.0)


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


def find_candidates(rows: list[dict], cfg: dict, history: dict | None = None) -> list[dict]:
    by: dict[str, dict[str, dict]] = {}
    for r in rows:
        if not r.get("ok", True):
            continue
        v = r.get("volume_usd_24h") or 0.0
        if v and v < cfg["min_volume_usd_24h"]:
            continue
        by.setdefault(r["underlying"], {})[r["venue"]] = r

    hold = cfg.get("cost_horizon_days") or cfg.get("max_hold_days") or 14
    c_apr = cost_apr(cfg, hold)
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
            basis_bp = (s["mark"] / l["mark"] - 1.0) * 1e4 if l["mark"] else 0.0
            cand = dict(underlying=u, long_venue=lv, short_venue=sv,
                        gross_apr=gross, cost_apr=c_apr, net_apr=gross - c_apr,
                        long_mark=l["mark"], short_mark=s["mark"],
                        basis_bp=basis_bp,
                        long_symbol=l["symbol"], short_symbol=s["symbol"],
                        long_volume=l.get("volume_usd_24h") or 0.0,
                        short_volume=s.get("volume_usd_24h") or 0.0)
            if best is None or cand["gross_apr"] > best["gross_apr"]:
                best = cand
        if best:
            out.append(_enrich(best, history))
    out.sort(key=lambda c: c["net_apr"], reverse=True)
    return out
