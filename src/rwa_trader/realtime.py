"""共享行情，独立估值。盘中只读，唯一的成交入口仍是 run_day。"""
from __future__ import annotations

import threading
import time
from collections import Counter
from datetime import datetime, timezone

from . import engine, execution, guarded, signals, strategies
from .risk import reduction_plan
from .store import Store
from .stream import Feed, BOOK_TTL, RATE_TTL


def ready(snap):
    # Do not settle on the first two contracts received during WS warm-up.
    return bool(snap['status']) and all(
        v['ws'] and v['targets'] and min(v['rows'], v['books']) >= .9 * v['targets']
        for v in snap['status'].values())


def settlement_snapshot(snap: dict) -> dict:
    """Re-age from the original feed clock, never from a previous account's view."""
    elapsed = time.monotonic() - snap['captured']
    books = {key: dict(book, age_s=book['age_s'] + elapsed)
             for key, book in snap['books'].items() if 0 <= book['age_s'] + elapsed <= BOOK_TTL}
    rows = []
    for r in snap['rows']:
        age, rate_age = r['age_s'] + elapsed, r['rate_age_s'] + elapsed
        if 0 <= age <= BOOK_TTL and 0 <= rate_age <= RATE_TTL and r['mark'] > 0:
            book = books.get((r['venue'], r['underlying']))
            rows.append(dict(r, age_s=age, rate_age_s=rate_age, book_age_s=book['age_s'] if book else None))
    quotes = Counter(r['venue'] for r in rows)
    depth = Counter(v for v, _ in books)
    status = {v: dict(s, rows=quotes[v], books=depth[v]) for v, s in snap['status'].items()}
    return dict(rows=rows, books=books, status=status)


def wait_ready(feed, timeout=90, *, required: set | frozenset = frozenset()):
    deadline = time.monotonic() + timeout
    while True:
        snap = feed.snapshot()
        missing = required - {(r['venue'], r['underlying']) for r in snap['rows']}
        if ready(snap) and not missing:
            return snap
        if time.monotonic() >= deadline:
            if ready(snap):
                return snap  # 交给写锁内的持仓检查，记录缺腿并继续其他账户。
            raise RuntimeError('行情未就绪，未结算：' + str(snap['status']))
        time.sleep(.5)


def capture(cfg, timeout=90):
    """Scheduled CLI without a persistent feed. Never fall back to fictitious fills."""
    feed = Feed(cfg).start()
    try:
        return wait_ready(feed, timeout)
    finally:
        feed.close()


def _attribution(store, nav, capital):
    funding, fees, basis = store.q('''SELECT COALESCE(SUM(funding_accrued),0),
        COALESCE(SUM(entry_fee + COALESCE(exit_fee,0)),0),
        COALESCE(SUM(CASE WHEN status='closed' THEN price_pnl ELSE 0 END),0) FROM positions''')[0]
    best = store.q("SELECT underlying, realized_pnl FROM positions WHERE status='closed' "
                   "AND realized_pnl>0 ORDER BY realized_pnl DESC, id LIMIT 1")
    # 成交数量 × 成交价偏离中价。仅作备查，已含在开平仓价和盯市盈亏中。
    total, priced, slip = store.q('''SELECT COUNT(*), COUNT(cost), SUM(cost) FROM (
        SELECT CASE WHEN f.mark > 0 AND q.bid > 0 AND q.ask > q.bid THEN
            f.notional * ABS(1.0 - (q.ask + q.bid) / (2.0 * f.mark)) END AS cost
        FROM fills f LEFT JOIN fill_quotes q USING(day, position_id, leg, venue, side))''')[0]
    net = nav - capital if nav is not None else None
    return dict(funding=funding, fees=fees, closed_basis=basis, net=net,
                total_fills=total, priced_fills=priced, slippage_usd=slip,
                best_symbol=best[0][0] if best else None, best_profit=best[0][1] if best else None,
                without_best=net-best[0][1] if net is not None and best else None)


def _account(cfg, store, rows, lookup, books, day) -> dict:
    cfg = engine.active_params(cfg, store)
    last = store.nav_series(1)
    cash = last[-1]['cash'] if last else None
    pos = store.open_positions()
    for p in pos:
        long = lookup.get((p['long_venue'], p['underlying']))
        short = lookup.get((p['short_venue'], p['underlying']))
        p.update(price_pnl=None, basis_bp=None, long_mid=None, short_mid=None)
        if long and short:
            l, s = long['mark'], short['mark']
            p.update(long_mid=l, short_mid=s, price_pnl=execution.price_pnl(p, l, s),
                     basis_bp=(s / l - 1) * 1e4, age_s=max(long['age_s'], short['age_s']))
        p['net_pnl'] = (p['funding_accrued'] + p['price_pnl'] - p['entry_fee']
                        if p['price_pnl'] is not None else None)
    complete = cash is not None and all(p['price_pnl'] is not None for p in pos)
    unrealized = sum(p['price_pnl'] for p in pos) if complete else None
    nav = cash + unrealized if cash is not None and unrealized is not None else None
    history = engine.load_rate_history(store, day)
    screen = {}
    past = guarded.history(store, day) if cfg.get('entry_filter') == 'guarded' else None
    candidates = signals.find_candidates(rows, cfg, history, day=day, screen=screen, past=past)
    reducing = bool(reduction_plan(cfg, pos))
    review = not reducing and engine.review_due(cfg, store, day)
    candidates.sort(key=lambda c: engine.rank_value(c, cfg), reverse=True)
    notional = cfg['position_pct'] * cfg['capital_usd']
    for c in candidates:
        for leg in ('long', 'short'):
            r = lookup[c[leg + '_venue'], c['underlying']]
            c[leg + '_daily'] = r['rate'] * r['settlements_per_day']
        fills = execution.match(c, notional, cfg, books, opening=True, marks={})
        executable = past is None or guarded.executable(c, fills, cfg)
        c.update(pass_entry=bool(review and executable and engine.entry_ok(c, cfg)),
                 slip_bp=sum(f['slip_bp'] for f in fills) if fills else None,
                 fee=sum(f['fee'] for f in fills) if fills else None)
    return dict(nav=nav, cash=cash, unrealized=unrealized, positions=pos, signals=candidates, reduce_only=reducing,
                screen=screen, attribution=_attribution(store, nav, cfg['capital_usd']),
                return_pct=(nav / cfg['capital_usd'] - 1)*100 if nav is not None else None)


def evaluate(cfg, data_dir, snap, day):
    rows = [r for r in snap['rows'] if 0 <= r['age_s'] <= BOOK_TTL
            and 0 <= r.get('rate_age_s', 0) <= RATE_TTL and r['mark'] > 0]
    lookup = {(r['venue'], r['underlying']): r for r in rows}
    accounts = {}
    for sid in strategies.ORDER:
        path = strategies.db_path(sid, data_dir)
        st = Store(path)
        try:
            st.db.execute('BEGIN')
            accounts[sid] = _account(strategies.strategy_cfg(cfg, sid), st, rows, lookup, snap['books'], day)
        finally:
            st.close()
    return dict(accounts=accounts, status=snap['status'], quotes=rows, ready=ready(snap),
                asof=time.time(), mode='paper')


class Monitor:
    def __init__(self, cfg, data_dir):
        if cfg['mode'] != 'paper':
            raise ValueError('只支持模拟账户')
        self.cfg, self.data_dir = cfg, data_dir
        self.feed = Feed(cfg)
        self.stop = threading.Event()
        self.current = {}
        self.thread = threading.Thread(target=self._loop, daemon=True, name='paper-marks')

    def start(self):
        self.feed.start()
        self.thread.start()

    def _loop(self):
        while not self.stop.is_set():
            start = time.monotonic()
            try:
                today = datetime.now(timezone.utc).date().isoformat()
                self.current = evaluate(self.cfg, self.data_dir, self.feed.snapshot(), today)
            except Exception as e:
                self.current = {'error': type(e).__name__}
            self.stop.wait(max(.1, start + 1 - time.monotonic()))

    def close(self):
        self.stop.set()
        self.thread.join(timeout=3)
        self.feed.close()
