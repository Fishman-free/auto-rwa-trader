"""SIM-01 纸面组合风险。比例用小数；保证金按导出表的开仓名义和标的杠杆估算。"""
from __future__ import annotations

import math


def reduction_plan(cfg, positions):
    if cfg.get('strategy') not in ('ma_netcarry', 'sim02') or not cfg.get('sim01_risk', {}).get('reduce_excess'):
        return {}
    risk = PortfolioRisk(cfg)
    margins = {p['id']: p['notional'] / risk.leverage(p['underlying']) for p in positions}
    return margins if math.fsum(margins.values()) > risk.budget else {}


class PortfolioRisk:
    """没有逐腿维持率，±50% 时分别假定全部空腿/多腿触发，不用盈利腿抵销。"""

    def __init__(self, cfg):
        self.capital = float(cfg['capital_usd'])
        self.leverages = cfg.get('margin_leverage') or {}
        limits = cfg.get('sim01_risk', {})
        if not math.isfinite(self.capital) or self.capital <= 0:
            raise ValueError('capital_usd 必须是有限正数')

        def limit(key):
            value = float(limits.get(key, .01))
            if not math.isfinite(value) or value < 0:
                raise ValueError(f'sim01_risk.{key} 必须是有限非负数')
            return min(.01, value)  # 只可收紧，不可放宽统一上限。

        self.fast_limit = limit('max_fast50_pct')
        self.dd_limit = limit('max_drawdown')
        self.budget = self.capital * self.fast_limit
        self.peak, self.daily_dd = self.capital, 0.
        self.reset_positions()

    def reset_positions(self):
        self.up = self.down = 0.
        self.by_venue = {}

    def settle(self, nav):
        """只记已结算净值，试算订单不生成虚假高点或回撤。"""
        self.peak = max(self.peak, nav)
        self.daily_dd = max(self.daily_dd, (self.peak - nav) / self.peak)

    def allows(self, nav):
        return self.daily_dd <= self.dd_limit and nav >= self.peak * (1 - self.dd_limit)

    def leverage(self, u):
        value = float(self.leverages.get(u, self.leverages.get('default', 10)))
        if not math.isfinite(value) or value <= 0:
            raise ValueError(f'无效的保证金杠杆: {u}')
        return value

    def add(self, u, lv, sv, notional):
        margin = notional / self.leverage(u)
        self.down += margin  # 多腿
        self.up += margin    # 空腿；当前模型两腿等名义、同档杠杆
        for v in (lv, sv):
            self.by_venue[v] = self.by_venue.get(v, 0.) + margin

    def size(self, u, target):
        used = max(self.up, self.down)
        remaining = self.budget - used
        # 不把浮点舍入误差下成尾仓；贴线时按入账公式复核美元和比例两种口径。
        buffer = 4 * math.ulp(self.budget)
        if remaining <= buffer:
            return 0.
        leverage = self.leverage(u)
        size = min(target, remaining * leverage)
        after = used + size / leverage
        if after > self.budget or after / self.capital > self.fast_limit:
            size = min(target, (remaining - buffer) * leverage)
        return size

    def report(self) -> dict:
        worst = max(self.up, self.down)
        failed = worst > self.budget or self.daily_dd > self.dd_limit
        return dict(method='all_adverse_legs_upper_bound', budget_usd=self.budget,
                    up50_usd=self.up, down50_usd=self.down, fast50_pct=worst / self.capital,
                    worst_venue_pct=max(self.by_venue.values(), default=0.) / self.capital,
                    daily_max_drawdown=self.daily_dd, hourly_max_drawdown=None,
                    joint_status='failed' if failed else 'unverified')
