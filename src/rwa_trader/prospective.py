"""Prospective SIM-01 tournament. One frozen pair at a time, never backfill a test."""
import hashlib
import itertools
import json
import math
from datetime import date, timedelta

from . import engine
from .evidence import deflated, measure
from .risk import PortfolioRisk


DAYS = 28
VERSION = 'paired-v1'
KEYS = sorted(engine.TUNABLE)


def dump(obj):
    return json.dumps(obj, sort_keys=True, allow_nan=False, ensure_ascii=False)


def policy(cfg):
    # A parameter update is not a new optimizer. Exclude credentials and runtime paths.
    fields = ('optimize', 'capital_usd', 'position_pct', 'max_venue_pct', 'margin_leverage',
              'sim01_risk', 'fee_bp', 'slippage_bp', 'venue_fee_bp', 'venue_symbol_fee_bp',
              'min_volume_usd_24h', 'venues', 'universe', 'entry_filter', 'rank_by')
    spec = dump([VERSION, DAYS, {k: cfg.get(k) for k in fields}])
    return hashlib.sha256(spec.encode()).hexdigest()


def params(cfg):
    return {k: cfg[k] for k in KEYS}


def counts(st):
    return st.q('SELECT coalesce(sum(weight),0) FROM opt_trials')[0][0]


def status(st) -> dict:
    row = st.q('SELECT * FROM opt_rounds ORDER BY day DESC LIMIT 1')
    result: dict = dict(deployed=None, n=counts(st), phase='warmup', oos_days=0, rule_stats=None)
    if row:
        r = row[0]
        last = st.q("SELECT detail FROM opt_rounds WHERE rule=? AND phase='closed' "
                    'ORDER BY day DESC LIMIT 1', (r['rule'],))
        latest = json.loads(last[0][0]) if last else {}
        stats = latest.get('rule_stats')
        result['deployed'] = latest.get('deployed')
        result.update(phase=r['phase'], frozen=r['day'], end=r['end'],
                      rule_stats=stats, oos_days=stats['days'] if stats else 0)
    return result


def register(st, day, rule, kind, data, sr=None, weight=1):
    st.x('INSERT INTO opt_trials(day,rule,kind,data,sr,weight) VALUES(?,?,?,?,?,?)',
         (day, rule, kind, dump(data), sr, weight))


def migrate(st):
    if st.q('SELECT 1 FROM opt_trials LIMIT 1'):
        return
    for r in st.q('SELECT day,detail FROM optimize_log ORDER BY day'):
        detail = json.loads(r['detail'])
        grid = detail.get('grid')
        if not grid:
            raise ValueError('legacy trial count unknown; reconcile before optimizing')
        register(st, r['day'], 'legacy', 'legacy', grid,
                 weight=1 + math.prod(len(v) for v in grid.values()))


def add_external(st, day, batch_id, count):
    """Register previously unobserved human/AI searches before reviewing a decision."""
    if not batch_id.strip() or type(count) is not int or count < 1:
        raise ValueError('batch id and positive trial count required')
    if not st.db.in_transaction:
        with st.db:
            st.db.execute('BEGIN IMMEDIATE')
            return add_external(st, day, batch_id, count)
    migrate(st)
    previous = st.q("SELECT weight FROM opt_trials WHERE kind='external' AND rule=?", (batch_id,))
    if previous:
        if previous[0][0] != count:
            raise ValueError('batch size mismatch')
        return
    register(st, day, batch_id, 'external', {}, weight=count)


def deployed(st, rule, n, trials):
    # Actual post-decision paper account, including rejected and unchanged rounds.
    # No reset of positions at block boundaries; do not convert gaps into daily returns.
    rows = st.q('SELECT o.day, a.nav, b.nav FROM opt_oos o '
                'LEFT JOIN nav a ON a.day=o.day LEFT JOIN nav b ON b.day=date(o.day, ? ) '
                'WHERE o.rule=? ORDER BY o.day', ('-1 day', rule))
    if not rows or any(not a or not b or min(a,b) <= 0 for _, a, b in rows):
        return None
    r = [a/b - 1 for _, a, b in rows]
    result = measure(r, [0.] * len(r), n, trials)
    result.update(days=len(r), start=rows[0][0], end=rows[-1][0])
    return result


def record(st, day, chosen, detail, adopt=False):
    before, after = detail['current']['sharpe'], detail['best']['sharpe']
    st.x('INSERT INTO optimize_log VALUES(?,?,?,?,?,?)',
         (day, dump(chosen), int(adopt), before, after, dump(detail)))
    if adopt:
        st.save_params(day, chosen, 'optimizer')
    reasons = detail['reasons']
    st.log(day, 'info', f'optimizer N={detail["n"]} adopted={adopt} {reasons}')
    return dict(adopted=adopt, reasons=reasons, current_sharpe=before, best_sharpe=after)


def scores(st):
    return [r[0] for r in st.q('SELECT sr FROM opt_trials WHERE sr IS NOT NULL')]


def train(st, cfg, hist, rule):
    day = hist[-1][0]
    o = cfg['optimize']
    prior = st.q("SELECT rule FROM opt_trials WHERE kind='rule' ORDER BY rowid DESC LIMIT 1")
    if not prior or prior[0][0] != rule:
        register(st, day, rule, 'rule', o)
    grid = {k: v for k, v in o['grid'].items() if k in KEYS}
    current = engine._simulate(hist, cfg, cfg)
    winner, chosen = current, params(cfg)
    limits = PortfolioRisk(cfg)
    for values in itertools.product(*grid.values()) if grid else ():
        p = dict(cfg, **dict(zip(grid, values)))
        m = engine._simulate(hist, cfg, p)
        daily = m['sharpe'] / math.sqrt(365) if not m['error'] else None
        register(st, day, rule, 'grid', dict(params=params(p), error=m['error'],
                 max_drawdown=m['max_drawdown'], max_fast50_pct=m['max_fast50_pct'],
                 trades=m['trades'], net=m['total_return']), daily)
        if (not m['error'] and m['trades'] >= 2 and m['total_return'] > 0
                and m['max_drawdown'] <= limits.dd_limit and m['max_fast50_pct'] <= limits.fast_limit
                and m['sharpe'] > winner['sharpe'] + 1e-9):
            winner, chosen = m, params(p)
    n = counts(st)
    reasons = []
    if current['error']:
        reasons.append(current['error'])
    if winner is current or winner['sharpe'] <= max(0., current['sharpe']) * (1 + o['improve_by']):
        reasons.append('no_train_improvement')
    if reasons:
        chosen, winner = params(cfg), current
    detail = dict(n=n, grid=grid, days=len(hist), reasons=reasons or ['frozen'],
                  current=current, best=winner, baseline_params=params(cfg),
                  train=dict(start=hist[0][0], end=day, baseline=current, candidate=winner),
                  train_dsr=deflated(winner['returns'], n, scores(st)))
    end = (date.fromisoformat(day) + timedelta(days=2 * DAYS)).isoformat()
    st.x('INSERT INTO opt_rounds VALUES(?,?,?,?,?,?,?,?)',
         (day, end, rule, 'sealed', dump(params(cfg)), dump(chosen), dump(detail), None))
    return detail, chosen


def check(stage, pair, limits):
    old, new = pair['baseline'], pair['candidate']
    tests = {'trades': new['trades'] >= 2,
             'return': new['total_return'] > max(0., old['total_return']),
             'sharpe': new['sharpe'] > max(.5, old['sharpe']),
             'drawdown': new['max_drawdown'] <= min(limits.dd_limit, old['max_drawdown']),
             'fast50': new['max_fast50_pct'] <= min(limits.fast_limit, old['max_fast50_pct']),
             'venue': new['worst_venue_pct'] <= old['worst_venue_pct'],
             'ci': pair['stats']['delta_ci'][0] > 0,
             'dsr': (pair['stats']['dsr'] or 0.) >= .95}
    return [stage + '_' + k for k, passed in tests.items() if not passed]


def finish(st, cfg, row):
    # Only open once both blocks are complete. No interim selection or early stopping.
    hist = engine.load_history(st, 2 * DAYS, row['end'])
    if (len(hist) != 2 * DAYS or engine._days(row['day'], hist[0][0]) != 1
            or hist[-1][0] != row['end']):
        return None, 'missing_day'
    chosen = json.loads(row['chosen'])
    n, trials = counts(st), scores(st)
    detail: dict = dict(n=n, reasons=[], frozen=row['day'], baseline_params=params(cfg))
    if chosen == params(cfg):
        detail['reasons'].append('no_train_improvement')
    daily = []
    for stage, block in [('validation', hist[:DAYS]), ('final', hist[DAYS:])]:
        old = engine._simulate(block, cfg, cfg)
        new = engine._simulate(block, cfg, dict(cfg, **chosen))
        error = old['error'] or new['error']
        if error:
            return None, error
        stats = measure(new['returns'], old['returns'], n, trials)
        pair = dict(start=block[0][0], end=block[-1][0], baseline=old, candidate=new, stats=stats)
        detail[stage] = pair
        detail['reasons'].extend(check(stage, pair, PortfolioRisk(cfg)))
        daily.extend((day, row['rule'], row['day'], x, y) for (day, _, _), x, y
                     in zip(block, new['returns'], old['returns']))
    st.db.executemany('INSERT INTO opt_oos VALUES(?,?,?,?,?)', daily)
    # Include rejected and no-change proposals. Do not pool different optimizer policies.
    returns = st.q('SELECT candidate,baseline FROM opt_oos WHERE rule=? ORDER BY day', (row['rule'],))
    stats = measure([r[0] for r in returns], [r[1] for r in returns], n, trials)
    stats['days'] = len(returns)
    if (stats['dsr'] or 0.) < .95 or stats['delta_ci'][0] <= 0 or not stats['sharpe_ci']:
        detail['reasons'].append('rule_evidence')
    detail['deployed'] = deployed(st, row['rule'], n, trials)
    detail.update(rule_stats=stats, current=detail['final']['baseline'], best=detail['final']['candidate'])
    return detail, None


def advance(cfg, st, day):
    if cfg.get('mode', 'paper') != 'paper':
        return None
    if (cfg.get('strategy', 'ma_netcarry') != 'ma_netcarry' or cfg.get('optimize_locked')
            or not cfg['optimize'].get('enabled', True)):
        return None
    if not st.db.in_transaction:
        with st.db:
            st.db.execute('BEGIN IMMEDIATE')
            return advance(cfg, st, day)
    migrate(st)
    cfg = engine.active_params(cfg, st)
    rule = policy(cfg)
    o = cfg['optimize']
    last = st.q('SELECT * FROM opt_rounds ORDER BY day DESC LIMIT 1')
    result = None
    if last:
        row = last[0]
        if day <= row['day'] or (row['consumed'] and day <= row['consumed']):
            return None
        if row['phase'] == 'sealed':
            if row['rule'] != rule or params(cfg) != json.loads(row['baseline']):
                detail, error = None, 'policy_changed'
            elif day < row['end']:
                return None
            elif day > row['end']:
                detail, error = None, 'missed_end'
            else:
                detail, error = finish(st, cfg, row)
            if error:
                detail = dict(n=counts(st), reasons=[error], current={'sharpe': None},
                              best={'sharpe': None}, frozen=row['day'])
            assert detail is not None
            st.x('UPDATE opt_rounds SET phase=?, detail=?, consumed=? WHERE day=?',
                 ('invalid' if error else 'closed', dump(detail), day, row['day']))
            result = record(st, day, json.loads(row['chosen']), detail, not detail['reasons'])
            cfg = engine.active_params(cfg, st)
    hist = engine.load_history(st, o['window_days'], day)
    if not hist or hist[-1][0] != day:
        return result
    # A missing calendar day restarts warmup, not the cumulative trial ledger.
    for i in range(len(hist)-1, 0, -1):
        if engine._days(hist[i-1][0], hist[i][0]) != 1:
            hist = hist[i:]
            break
    if sum(bool(pool) for _, _, pool in hist) < o['min_history_days']:
        return result
    if any(not market or any(c[3] is None for c in pool) for _, market, pool in hist):
        return result
    detail, chosen = train(st, cfg, hist, rule)
    return result or record(st, day, chosen, detail)
