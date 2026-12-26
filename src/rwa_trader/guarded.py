"""SIM-02 只使用决策日前七个 UTC 日。年化为小数，价差与压力以 bp 计。"""
from datetime import date, timedelta
from contextlib import closing
import math
import sqlite3
from statistics import median


def seed_marks(store, reference, day):
    """仅在实验启动前冻结旧盘的历史中价，独立存放，绝不写入 market 或净值。"""
    start = (date.fromisoformat(day) - timedelta(days=7)).isoformat()
    with closing(sqlite3.connect(reference.resolve().as_uri()+'?mode=ro', uri=True)) as source:
        marks = source.execute('''SELECT day, venue, underlying, symbol, mark FROM market
            JOIN nav USING(day) WHERE day>=? AND day<? AND mark>0''', (start, day)).fetchall()
    with store.db:
        store.db.execute('BEGIN IMMEDIATE')
        if store.nav_series(1) or store.open_positions() or store.path.name != 'sim02.db':
            raise ValueError('只允许在空白 SIM-02 启动前预热')
        store.db.execute('''CREATE TABLE reference_marks(day TEXT, venue TEXT, underlying TEXT,
                          symbol TEXT, mark REAL, PRIMARY KEY(day, venue, symbol))''')
        store.db.executemany('INSERT INTO reference_marks VALUES(?,?,?,?,?)', marks)
    return len(marks)


def history(store, day):
    start = (date.fromisoformat(day) - timedelta(days=7)).isoformat()
    result = {}
    for r in store.q('SELECT * FROM market WHERE day>=? AND day<?', (start, day)):
        key = (r['venue'], r['underlying'], r['symbol'])
        annual = r['rate'] * r['settlements_per_day'] * 365
        result.setdefault(key, {})[r['day']] = (annual, r['mark'])
    if store.q("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reference_marks'"):
        for r in store.q('SELECT * FROM reference_marks WHERE day>=? AND day<?', (start, day)):
            leg = result.get((r['venue'], r['underlying'], r['symbol']), {})
            d = r['day']
            if d in leg and leg[d][1] == 0:
                leg[d] = (leg[d][0], r['mark'])
    return result


def exceeds_bp(value, limit):
    """与价差止损统一到小数点后九位 bp，只在判断上限时消除浮点尾差。"""
    return not math.isfinite(value) or round(value - limit, 9) > 0


def qualify(c, cfg, past):
    if not all(math.isfinite(v) and v >= cfg['min_volume_usd_24h']
               for v in (c['long_volume'], c['short_volume'])):
        return 'volume'
    long, short = (past.get((c[k+'_venue'], c['underlying'], c[k+'_symbol']), {})
                   for k in ('long', 'short'))
    days = sorted(long.keys() & short.keys())
    if len(days) != 7:
        return 'history'
    spreads = [short[d][0] - long[d][0] for d in days]
    positive = sum(x > 0 for x in spreads)
    if positive < 6 or not all(map(math.isfinite, spreads)):
        return 'direction'
    bases = [(short[d][1]/long[d][1] - 1)*1e4 for d in days
             if min(long[d][1], short[d][1]) > 0]
    if len(bases) < 3:
        return 'marks'
    center = median(bases)
    mad = median(abs(x-center) for x in bases)
    if (min(c['long_mark'], c['short_mark']) <= 0
            or exceeds_bp(abs(c['basis_bp']), cfg['max_basis_bp'])
            or exceeds_bp(abs(c['basis_bp']-center), max(10., 3*mad))):
        return 'basis'
    # 假设价差向历史中心回归时只扣潜在损失，不把回归当作确定收益。
    reserve = max(5., mad, center-c['basis_bp'])
    forecast = min(c['gross_apr'], sum(spreads)/7, median(spreads))
    cost = c['cost_apr'] + reserve / 1e4 * 365 / cfg['cost_horizon_days']
    c.update(history_days=7, persistence=positive/7, weak_week_apr=None,
             forecast_apr=forecast, cost_apr=cost, net_apr=forecast-cost,
             basis_center_bp=center, basis_reserve_bp=reserve)
    return 'passed' if c['net_apr'] >= cfg['open_threshold_apr'] else 'cost'


def executable(c, fills, cfg):
    """按可成交 VWAP 复核；超出预算的滑点也留给退出腿，不从账本重复扣。"""
    if not fills or len(fills) != 2:
        return False
    extra = sum(max(0., f['slip_bp']-cfg['slippage_bp']) for f in fills)
    net = c['net_apr'] - 2*extra / 1e4 * 365 / cfg['cost_horizon_days']
    return net >= cfg['open_threshold_apr']
